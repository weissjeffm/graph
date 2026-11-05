#!/usr/bin/env python3
"""
WhatsApp Multi-Device Direct Property Graph Synchronizer
Pairs directly with WhatsApp via Multi-Device protocol using Neonize (whatsmeow),
receives historical and real-time messages via HistorySync and Message events,
converts the conversation data into Property Graph datasets adhering to the
WhatsApp schema, and loads them into SQLite graph.db.
"""

import argparse
from datetime import datetime
import glob
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Set

from graph_engine import GraphEngine
from import_chat import (
    DEFAULT_CHAT_DIR,
    DEFAULT_DB,
    KNOWN_PERSON_MAP,
    STREAM_ID,
    build_graph_dataset,
    parse_vcard,
    slugify,
)
import phonenumbers
import segno

try:
    from neonize.client import NewClient
    import neonize.client as neonize_client
    from neonize.events import (
        ConnectedEv,
        DisconnectedEv,
        HistorySyncEv,
        LoggedOutEv,
        MessageEv,
        OfflineSyncCompletedEv,
        PairStatusEv,
        QREv,
    )
    from neonize.proto.waE2E import WAWebProtobufsE2E_pb2 as wa_e2e
    from neonize.proto.waHistorySync import WAWebProtobufsHistorySync_pb2 as wa_hs
    from neonize.proto.waWeb import WAWebProtobufsWeb_pb2 as wa_web
except ImportError as err:
    print(f"❌ Error: Required library 'neonize' is not installed: {err}")
    print("Run: pip install --user neonize")
    sys.exit(1)

DEFAULT_SESSION_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whatsapp_session.sqlite3")

# Suppress overly verbose underlying loggers by default
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("sync_whatsapp")


def parse_ts_to_datetime(ts_val: Any) -> datetime:
    """Safely converts seconds, milliseconds, microseconds, or nanoseconds to Python datetime."""
    if isinstance(ts_val, datetime):
        return ts_val
    if isinstance(ts_val, (int, float)):
        # Normalize nanoseconds, microseconds, milliseconds to seconds
        if ts_val > 1e16:
            ts_val /= 1e9
        elif ts_val > 1e13:
            ts_val /= 1e6
        elif ts_val > 1e10:
            ts_val /= 1e3
        try:
            return datetime.fromtimestamp(ts_val)
        except Exception:
            return datetime.now()
    return datetime.now()


def clean_jid(jid_str: str) -> str:
    """Removes device and agent suffixes from JID (e.g. 551199999999:12@s.whatsapp.net -> 551199999999@s.whatsapp.net)."""
    if not jid_str:
        return ""
    # Strip colon device suffix before @
    clean = re.sub(r":\d+@", "@", jid_str)
    # Strip server if present for bare numbers
    return clean.strip()


def jid_to_phone(jid_str: str) -> Optional[str]:
    """Extracts phone number digits from a JID if it is a personal WhatsApp endpoint."""
    cleaned = clean_jid(jid_str)
    if "@s.whatsapp.net" in cleaned or "@lid" not in cleaned and "@g.us" not in cleaned and "@broadcast" not in cleaned:
        raw_num = cleaned.split("@")[0]
        if raw_num.isdigit():
            return raw_num
    return None


def format_phone_number(raw: str) -> str:
    """Formats phone digits into clean international E.164 string."""
    if not raw:
        return ""
    digits = re.sub(r"[^\d]", "", raw)
    if not digits:
        return raw
    try:
        parsed = phonenumbers.parse(f"+{digits}", None)
        if phonenumbers.is_valid_number(parsed):
            return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.INTERNATIONAL)
    except Exception:
        pass
    return f"+{digits}"


def extract_message_content(msg_proto) -> tuple[str, str]:
    """Extracts (content_text, message_type) from a WhatsApp Message protobuf."""
    if not msg_proto:
        return "", "text"

    if msg_proto.conversation:
        return msg_proto.conversation.strip(), "text"

    if msg_proto.extendedTextMessage and msg_proto.extendedTextMessage.text:
        return msg_proto.extendedTextMessage.text.strip(), "text"

    if msg_proto.imageMessage:
        caption = msg_proto.imageMessage.caption or "<image omitted>"
        return caption.strip(), "image"

    if msg_proto.videoMessage:
        caption = msg_proto.videoMessage.caption or "<video omitted>"
        return caption.strip(), "video"

    if msg_proto.audioMessage:
        return "<audio omitted>", "audio"

    if msg_proto.documentMessage:
        doc = msg_proto.documentMessage
        title = doc.title or doc.fileName or "<document omitted>"
        if doc.caption:
            title = f"{title}\n{doc.caption}"
        return title.strip(), "document"

    if msg_proto.contactMessage and msg_proto.contactMessage.vcard:
        return msg_proto.contactMessage.vcard.strip(), "contact"

    if msg_proto.contactsArrayMessage and msg_proto.contactsArrayMessage.contacts:
        vcards = [c.vcard.strip() for c in msg_proto.contactsArrayMessage.contacts if c.vcard]
        return "\n\n".join(vcards), "contact"

    if msg_proto.locationMessage:
        loc = msg_proto.locationMessage
        name = loc.name or loc.address or "Location"
        return f"{name} ({loc.degreesLatitude}, {loc.degreesLongitude})", "location"

    return "", "unknown"


class WhatsAppSynchronizer:
    """Synchronizes WhatsApp history and incoming messages with the Property Graph."""

    def __init__(
        self,
        session_db: str = DEFAULT_SESSION_DB,
        graph_db: str = DEFAULT_DB,
        output_dir: str = DEFAULT_CHAT_DIR,
        since: Optional[str] = None,
        import_db: bool = True,
        save_txt: bool = True,
        save_json: bool = True,
        idle_timeout: int = 15,
        connect_timeout: int = 120,
        watch: bool = False,
    ):
        self.session_db = session_db
        self.graph_db = graph_db
        self.output_dir = output_dir
        self.since = since
        self.import_db = import_db
        self.save_txt = save_txt
        self.save_json = save_json
        self.idle_timeout = idle_timeout
        self.connect_timeout = connect_timeout
        self.watch = watch

        self.client: Optional[NewClient] = None
        self.is_connected = False
        self.is_paired = False
        self.history_sync_received = False
        self.idle_timer: Optional[threading.Timer] = None
        self.shutdown_flag = threading.Event()

        # Metadata stores
        # JID -> {"name": ..., "push_name": ..., "phone": ...}
        self.contacts_map: Dict[str, Dict[str, str]] = {}
        # LID -> Phone JID
        self.lid_to_phone_map: Dict[str, str] = {}
        # Chat JID -> {"title": ..., "entries": list[dict]}
        self.conversations: Dict[str, Dict[str, Any]] = {}

        self.cutoff_dt: Optional[datetime] = None
        if self.since:
            try:
                self.cutoff_dt = datetime.fromisoformat(self.since)
            except ValueError:
                print(f"⚠️  Invalid --since date format '{self.since}'. Using unfiltered.")

    def check_session_status(self) -> Dict[str, Any]:
        """Checks if an authenticated session exists in the session SQLite database."""
        if not os.path.exists(self.session_db):
            return {"exists": False, "paired": False, "devices": 0}

        try:
            conn = sqlite3.connect(self.session_db)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            # Check whatsmeow_device table
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='whatsmeow_device';")
            if not cursor.fetchone():
                conn.close()
                return {"exists": True, "paired": False, "devices": 0}

            cursor.execute("SELECT jid, push_name, platform FROM whatsmeow_device;")
            rows = cursor.fetchall()
            conn.close()
            if rows:
                return {
                    "exists": True,
                    "paired": True,
                    "devices": len(rows),
                    "jid": rows[0]["jid"],
                    "push_name": rows[0]["push_name"],
                    "platform": rows[0]["platform"],
                }
            return {"exists": True, "paired": False, "devices": 0}
        except Exception as e:
            return {"exists": True, "paired": False, "error": str(e)}

    def logout_session(self):
        """Clears the session database to unlink the companion device and force a fresh QR code."""
        removed = []
        for path in glob.glob(f"{self.session_db}*"):
            try:
                os.remove(path)
                removed.append(path)
            except Exception as e:
                print(f"❌ Failed to delete {path}: {e}")
        if removed:
            print(f"✓ Cleared WhatsApp session files: {', '.join(removed)}")
            print("Next run will generate a fresh QR code for pairing.")
        else:
            print(f"No existing session database found at {self.session_db}.")

    def _reset_idle_timer(self):
        """Resets the inactivity timer. When timer expires and watch is False, triggers sync completion."""
        if self.watch:
            return

        if self.idle_timer:
            self.idle_timer.cancel()

        def _on_idle():
            if (self.history_sync_received or self.conversations or self.is_connected) and not self.shutdown_flag.is_set():
                print(f"\n⏱️  No new sync messages received for {self.idle_timeout}s. Finalizing synchronization...")
                self._stop_and_finalize()

        self.idle_timer = threading.Timer(self.idle_timeout, _on_idle)
        self.idle_timer.daemon = True
        self.idle_timer.start()

    def _stop_and_finalize(self):
        """Signals the client to stop, allowing the main thread to process and persist conversations."""
        self.shutdown_flag.set()
        if self.idle_timer:
            self.idle_timer.cancel()
        try:
            neonize_client.stop_event.set()
            if self.client:
                self.client.stop()
        except Exception as e:
            logger.debug("Error while stopping client: %s", e)

    def on_qr(self, client: NewClient, qr_data: bytes):
        """Custom QR Code event handler with styled terminal display."""
        print("\n" + "=" * 76)
        print("📱 WHATSAPP MULTI-DEVICE AUTHENTICATION")
        print("=" * 76)
        print("1. Open WhatsApp on your primary phone.")
        print("2. Tap Settings (iOS) or Menu (Android) -> Linked Devices -> Link a Device.")
        print("3. Point your camera at the QR code displayed below:")
        print("-" * 76)
        try:
            qr = segno.make_qr(qr_data)
            qr.terminal(compact=True)
        except Exception:
            # Fallback to ascii representation
            print(qr_data.decode("utf-8", errors="replace"))
        print("-" * 76)
        print("⏳ Waiting for authorization scan from your phone...")
        print("=" * 76 + "\n")

    def on_connected(self, client: NewClient, ev: ConnectedEv):
        self.is_connected = True
        print("\n⚡ Connected to WhatsApp WebSocket network!")
        print("Session persistence: %s" % self.session_db)
        self._reset_idle_timer()

    def on_pair_status(self, client: NewClient, ev: PairStatusEv):
        self.is_paired = True
        print(f"🎉 Successfully paired! WhatsApp JID: {ev.ID} (Platform: {ev.Platform})")

    def on_disconnected(self, client: NewClient, ev: DisconnectedEv):
        self.is_connected = False
        print("ℹ️  Disconnected from WhatsApp.")

    def on_logged_out(self, client: NewClient, ev: LoggedOutEv):
        print("⚠️  Companion device logged out from phone.")
        self._stop_and_finalize()

    def on_offline_sync_completed(self, client: NewClient, ev: OfflineSyncCompletedEv):
        print(f"✓ Offline sync completed ({ev.Count} items processed).")
        self._reset_idle_timer()

    def on_history_sync(self, client: NewClient, ev: HistorySyncEv):
        """Handles incoming historical chat blobs sent by WhatsApp companion sync."""
        self.history_sync_received = True
        data = ev.Data
        sync_type_name = wa_hs.HistorySync.HistorySyncType.Name(data.syncType) if hasattr(wa_hs.HistorySync.HistorySyncType, "Name") else str(data.syncType)
        convs_count = len(data.conversations)
        contacts_count = len(data.inlineContacts)
        push_count = len(data.pushnames)

        print(f"📥 Received HistorySync chunk: {sync_type_name} ({convs_count} conversations, {contacts_count} contacts, {push_count} pushnames)...")

        # 1. Update LID to phone mappings
        for m in data.phoneNumberToLidMappings:
            if m.lidJID and m.pnJID:
                self.lid_to_phone_map[clean_jid(m.lidJID)] = clean_jid(m.pnJID)

        # 2. Update inline contacts
        for ic in data.inlineContacts:
            jid = clean_jid(ic.pnJID or ic.lidJID)
            if not jid:
                continue
            name = ic.fullName or ic.firstName or ic.username or ""
            phone = jid_to_phone(ic.pnJID or jid)
            self.contacts_map[jid] = {
                "name": name,
                "phone": format_phone_number(phone) if phone else "",
                "push_name": ""
            }

        # 3. Update pushnames
        for pn in data.pushnames:
            jid = clean_jid(pn.id)
            if jid:
                self.contacts_map.setdefault(jid, {})["push_name"] = pn.pushname

        # 4. Ingest conversations and messages
        total_msgs = 0
        for conv in data.conversations:
            cid = clean_jid(conv.ID)
            # Skip broadcast channels or status
            if "status@broadcast" in cid or "@broadcast" in cid:
                continue

            # Resolve chat title
            title = conv.name or conv.displayName
            if not title:
                contact_info = self.contacts_map.get(cid, {})
                title = contact_info.get("name") or contact_info.get("push_name")
            if not title:
                phone_num = jid_to_phone(cid)
                title = format_phone_number(phone_num) if phone_num else cid.split("@")[0]

            chat_rec = self.conversations.setdefault(cid, {"title": title, "entries": []})
            if title and chat_rec["title"] in (cid, cid.split("@")[0]):
                chat_rec["title"] = title

            for hs_msg in conv.messages:
                wmi = hs_msg.message
                entry = self._parse_web_message_info(cid, wmi)
                if entry:
                    chat_rec["entries"].append(entry)
                    total_msgs += 1

        print(f"   ✓ Processed {total_msgs} messages across {convs_count} conversations in this chunk.")
        self._reset_idle_timer()

    def on_message(self, client: NewClient, ev: MessageEv):
        """Handles live real-time or offline-queued incoming messages."""
        chat_jid = clean_jid(f"{ev.Info.MessageSource.Chat.User}@{ev.Info.MessageSource.Chat.Server}")
        if "status@broadcast" in chat_jid or "@broadcast" in chat_jid:
            return

        sender_jid = clean_jid(f"{ev.Info.MessageSource.Sender.User}@{ev.Info.MessageSource.Sender.Server}")
        is_from_me = bool(ev.Info.MessageSource.IsFromMe)
        push_name = ev.Info.Pushname or ""

        if push_name and sender_jid:
            self.contacts_map.setdefault(sender_jid, {})["push_name"] = push_name

        text, msg_type = extract_message_content(ev.Message)
        if not text and msg_type == "unknown":
            return

        author = self._resolve_author_name(is_from_me, sender_jid, push_name)
        ts_val = ev.Info.Timestamp
        dt = parse_ts_to_datetime(ts_val)

        if self.cutoff_dt and dt < self.cutoff_dt:
            return

        chat_rec = self.conversations.setdefault(chat_jid, {"title": self._resolve_chat_title(chat_jid), "entries": []})
        entry = {
            "timestamp": dt.isoformat(),
            "author": author,
            "text": text,
            "is_system": False,
            "message_id": ev.Info.ID,
            "msg_type": msg_type,
        }
        chat_rec["entries"].append(entry)
        print(f"💬 [{chat_rec['title']}] {author}: {text[:60]}")
        self._reset_idle_timer()

    def _resolve_author_name(self, is_from_me: bool, sender_jid: str, push_name: Optional[str] = None) -> str:
        """Determines author display label, mapping to Person where applicable."""
        if is_from_me:
            return "You"

        if push_name and push_name.strip():
            return push_name.strip()

        # Check LID mapping
        resolved_jid = self.lid_to_phone_map.get(sender_jid, sender_jid)
        contact = self.contacts_map.get(resolved_jid, {})
        if contact.get("name"):
            return contact["name"]
        if contact.get("push_name"):
            return contact["push_name"]

        phone = jid_to_phone(resolved_jid)
        if phone:
            return format_phone_number(phone)
        return sender_jid.split("@")[0]

    def _resolve_chat_title(self, chat_jid: str) -> str:
        """Determines title for a chat thread."""
        resolved_jid = self.lid_to_phone_map.get(chat_jid, chat_jid)
        contact = self.contacts_map.get(resolved_jid, {})
        if contact.get("name"):
            return contact["name"]
        if contact.get("push_name"):
            return contact["push_name"]
        phone = jid_to_phone(resolved_jid)
        if phone:
            return format_phone_number(phone)
        return chat_jid.split("@")[0]

    def _parse_web_message_info(self, chat_jid: str, wmi: wa_web.WebMessageInfo) -> Optional[Dict[str, Any]]:
        """Parses a WebMessageInfo proto into a normalized message entry."""
        if not wmi or not wmi.key:
            return None

        is_from_me = bool(wmi.key.fromMe)
        sender_jid = clean_jid(wmi.key.participant or wmi.key.remoteJID)
        push_name = wmi.pushName or ""

        if push_name and sender_jid:
            self.contacts_map.setdefault(sender_jid, {})["push_name"] = push_name

        text, msg_type = extract_message_content(wmi.message)
        if not text and msg_type == "unknown":
            return None

        ts_sec = wmi.messageTimestamp
        dt = parse_ts_to_datetime(ts_sec)

        if self.cutoff_dt and dt < self.cutoff_dt:
            return None

        author = self._resolve_author_name(is_from_me, sender_jid, push_name)
        return {
            "timestamp": dt.isoformat(),
            "author": author,
            "text": text,
            "is_system": False,
            "message_id": wmi.key.ID,
            "msg_type": msg_type,
        }

    def run(self):
        """Starts client connection, registers event listeners, and processes sync."""
        os.makedirs(self.output_dir, exist_ok=True)
        print("🚀 Initializing WhatsApp client...")
        print(f"Session database: {self.session_db}")

        session_info = self.check_session_status()
        if session_info["paired"]:
            print(f"✓ Found existing paired session for JID: {session_info['jid']}")
            print("Connecting to WhatsApp servers to synchronize messages...")
        else:
            print("ℹ️  No active session found. A QR code will be displayed below for authorization.")

        self.client = NewClient(self.session_db)
        self.client.qr(self.on_qr)

        # Register event handlers
        self.client.event(ConnectedEv)(self.on_connected)
        self.client.event(PairStatusEv)(self.on_pair_status)
        self.client.event(DisconnectedEv)(self.on_disconnected)
        self.client.event(LoggedOutEv)(self.on_logged_out)
        self.client.event(OfflineSyncCompletedEv)(self.on_offline_sync_completed)
        self.client.event(HistorySyncEv)(self.on_history_sync)
        self.client.event(MessageEv)(self.on_message)

        # Handle signals for clean shutdown
        def _sig_handler(sig, frame):
            print("\n🛑 Interrupt received. Shutting down cleanly...")
            self._stop_and_finalize()

        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)

        try:
            print("Connecting... (Press Ctrl+C at any time to exit)")
            self.client.connect()
        except KeyboardInterrupt:
            self._stop_and_finalize()
        except Exception as e:
            if "close to websocket" not in str(e).lower():
                print(f"Connection ended: {e}")

        # Post-sync processing
        self.persist_and_import()

    def persist_and_import(self):
        """Exports and imports all received conversations into Property Graph and files."""
        if not self.conversations:
            print("ℹ️  No conversations were synchronized in this session.")
            return

        print("\n" + "=" * 76)
        print("📊 PROCESSING SYNCHRONIZED CHAT DATA")
        print("=" * 76)

        total_chats = len(self.conversations)
        total_msgs = sum(len(c["entries"]) for c in self.conversations.values())
        print(f"Found {total_chats} chat thread(s) with {total_msgs} message(s).")

        engine = None
        if self.import_db and os.path.exists(self.graph_db):
            print(f"Connecting to Property Graph database at {self.graph_db}...")
            engine = GraphEngine(self.graph_db)

        total_imported_nodes = 0
        total_imported_edges = 0

        for cid, chat_data in self.conversations.items():
            title = chat_data["title"]
            entries = chat_data["entries"]
            if not entries:
                continue

            # Sort chronological
            entries.sort(key=lambda x: x["timestamp"])

            slug = slugify(title)[:40].strip("_")
            chat_id = f"chat_wa_{slug}"

            print(f"\n📂 Processing '{title}' ({len(entries)} messages)...")

            # 1. Save standard WhatsApp .txt export
            if self.save_txt:
                txt_filename = os.path.join(self.output_dir, f"{slug}.txt")
                with open(txt_filename, "w", encoding="utf-8") as f:
                    for e in entries:
                        try:
                            dt = datetime.fromisoformat(e["timestamp"])
                            dt_str = dt.strftime("%m/%d/%y, %I:%M:%S %p")
                        except Exception:
                            dt_str = e["timestamp"]
                        f.write(f"[{dt_str}] {e['author']}: {e['text']}\n")
                print(f"   ✓ Saved text archive: {txt_filename}")

            # 2. Build Property Graph dataset
            dataset = build_graph_dataset(
                entries,
                chat_title=title,
                chat_id=chat_id,
                since=self.since,
                db_engine=engine,
            )

            # 3. Validate against schema
            if engine:
                is_valid, errors, warnings = engine.validate_dataset(dataset)
                if not is_valid:
                    print(f"   ❌ Schema validation failed with {len(errors)} errors:")
                    for err in errors[:5]:
                        print(f"      - {err}")
                    continue

            # 4. Save JSON dataset
            if self.save_json:
                json_filename = os.path.join(self.output_dir, f"{slug}.json")
                with open(json_filename, "w", encoding="utf-8") as f:
                    json.dump(dataset, f, indent=2, ensure_ascii=False)
                print(f"   ✓ Saved graph dataset: {json_filename}")

            # 5. Import into SQLite graph database
            if engine and self.import_db:
                res = engine.load_json(dataset)
                total_imported_nodes += res["nodes"]
                total_imported_edges += res["edges"]
                print(f"   ✓ Ingested into database: {res['nodes']} nodes, {res['edges']} edges.")

        if engine:
            engine.close()

        print("\n" + "=" * 76)
        print("✨ WhatsApp synchronization finished successfully!")
        if self.import_db:
            print(f"Total Property Graph entities imported: {total_imported_nodes} nodes, {total_imported_edges} edges.")
        print("=" * 76)


def main():
    parser = argparse.ArgumentParser(description="WhatsApp Multi-Device Direct Property Graph Synchronizer")
    parser.add_argument("--session-db", default=DEFAULT_SESSION_DB, help="Path to WhatsApp session credentials SQLite DB")
    parser.add_argument("--db", default=DEFAULT_DB, help="Path to SQLite Property Graph database")
    parser.add_argument("--output-dir", default=DEFAULT_CHAT_DIR, help="Directory to save exported chat files (defaults to datasets/chats)")
    parser.add_argument("--since", default=None, help="Sync messages on or after this ISO date/datetime (e.g. 2026-08-01)")
    parser.add_argument("--no-import-db", action="store_true", help="Do not import into the SQLite database (only export files)")
    parser.add_argument("--no-save-txt", action="store_true", help="Do not save .txt chat files")
    parser.add_argument("--no-save-json", action="store_true", help="Do not save .json dataset files")
    parser.add_argument("--idle-timeout", type=int, default=15, help="Seconds of inactivity after history sync before completing (default: 15)")
    parser.add_argument("--watch", action="store_true", help="Run continuously in background listening for live messages")
    parser.add_argument("--status", action="store_true", help="Check if the session database is currently authenticated and exit")
    parser.add_argument("--logout", action="store_true", help="Unlink companion device and remove session database")

    args = parser.parse_args()

    syncer = WhatsAppSynchronizer(
        session_db=args.session_db,
        graph_db=args.db,
        output_dir=args.output_dir,
        since=args.since,
        import_db=not args.no_import_db,
        save_txt=not args.no_save_txt,
        save_json=not args.no_save_json,
        idle_timeout=args.idle_timeout,
        watch=args.watch,
    )

    if args.status:
        st = syncer.check_session_status()
        print("==================================================")
        print("📱 WhatsApp Session Status")
        print("==================================================")
        print(f"Session database path: {args.session_db}")
        if st["paired"]:
            print("Status: ✅ PAIRED & AUTHENTICATED")
            print(f"WhatsApp JID: {st.get('jid')}")
            print(f"Push Name:    {st.get('push_name')}")
            print(f"Platform:     {st.get('platform')}")
        elif st["exists"]:
            print("Status: ⚠️ Database exists but not paired (QR code required on next run)")
        else:
            print("Status: ❌ Not paired (No session file found)")
        print("==================================================")
        return

    if args.logout:
        syncer.logout_session()
        return

    syncer.run()


if __name__ == "__main__":
    main()
