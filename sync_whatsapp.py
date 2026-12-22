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
try:
    import phonenumbers
except ImportError:
    phonenumbers = None

try:
    import segno
except ImportError:
    segno = None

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
    if phonenumbers is not None:
        try:
            parsed = phonenumbers.parse(f"+{digits}", None)
            if phonenumbers.is_valid_number(parsed):
                return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.INTERNATIONAL)
        except Exception:
            pass
    return f"+{digits}"


def _br_alt_digits(digits: str) -> Optional[str]:
    """Returns alternate Brazilian mobile digits with/without the 9th digit after DDD."""
    if not digits or not digits.startswith("55"):
        return None
    if len(digits) == 12:
        return digits[:4] + "9" + digits[4:]
    if len(digits) == 13 and digits[4] == "9":
        return digits[:4] + digits[5:]
    return None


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
        self._conv_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._flush_timer: Optional[threading.Timer] = None
        self._flush_debounce_sec = 2.0
        self._contacts_dirty = False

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

        self._load_session_contacts()

    def _merge_contact(
        self,
        jid: str,
        name: str = "",
        push_name: str = "",
        business_name: str = "",
        phone: str = "",
    ):
        """Merges contact metadata into contacts_map without clobbering higher-priority names."""
        if not jid:
            return
        entry = self.contacts_map.setdefault(
            jid, {"name": "", "business_name": "", "push_name": "", "phone": ""}
        )
        if name and name.strip():
            entry["name"] = name.strip()
        if business_name and business_name.strip():
            entry["business_name"] = business_name.strip()
        if push_name and push_name.strip():
            entry["push_name"] = push_name.strip()
        if phone and phone.strip():
            entry["phone"] = phone.strip()

    def _load_session_contacts(self):
        """Loads contacts and LID-to-phone mappings persisted in whatsmeow's session SQLite DB."""
        if not os.path.exists(self.session_db):
            return
        try:
            conn = sqlite3.connect(self.session_db)
            conn.row_factory = sqlite3.Row
            tables = {
                r["name"]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
            }
            if "whatsmeow_lid_map" in tables:
                for row in conn.execute("SELECT lid, pn FROM whatsmeow_lid_map;").fetchall():
                    lid = (row["lid"] or "").strip()
                    pn = (row["pn"] or "").strip()
                    if lid and pn:
                        self.lid_to_phone_map[f"{lid}@lid"] = f"{pn}@s.whatsapp.net"

            if "whatsmeow_contacts" in tables:
                for row in conn.execute(
                    "SELECT their_jid, first_name, full_name, push_name, business_name FROM whatsmeow_contacts;"
                ).fetchall():
                    jid = clean_jid(row["their_jid"] or "")
                    if not jid:
                        continue
                    saved_name = (row["full_name"] or "").strip() or (row["first_name"] or "").strip()
                    business_name = (row["business_name"] or "").strip()
                    push_name = (row["push_name"] or "").strip()
                    resolved_jid = self.lid_to_phone_map.get(jid, jid)
                    phone_digits = jid_to_phone(resolved_jid)
                    phone = format_phone_number(phone_digits) if phone_digits else ""
                    self._merge_contact(
                        resolved_jid,
                        name=saved_name,
                        business_name=business_name,
                        push_name=push_name,
                        phone=phone,
                    )
            conn.close()
        except Exception as e:
            logger.debug("Could not load session contacts from %s: %s", self.session_db, e)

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
        if self._flush_timer:
            self._flush_timer.cancel()
        try:
            neonize_client.stop_event.set()
            if self.client:
                self.client.stop()
        except Exception as e:
            logger.debug("Error while stopping client: %s", e)

    def _schedule_watch_flush(self, delay: Optional[float] = None, sync_contacts: bool = False):
        """Schedules a debounced flush of buffered messages to graph.db when in --watch mode."""
        if not self.watch or self.shutdown_flag.is_set():
            return
        if sync_contacts:
            self._contacts_dirty = True
        wait_sec = self._flush_debounce_sec if delay is None else delay
        with self._conv_lock:
            if self._flush_timer:
                self._flush_timer.cancel()
            self._flush_timer = threading.Timer(wait_sec, self.flush_pending_to_graph)
            self._flush_timer.daemon = True
            self._flush_timer.start()

    def flush_pending_to_graph(self, sync_contacts: bool = False) -> Dict[str, int]:
        """Atomically drains buffered conversations and upserts them into graph.db."""
        with self._conv_lock:
            if not self.conversations and not (sync_contacts or self._contacts_dirty):
                return {"chats": 0, "messages": 0, "nodes": 0, "edges": 0}
            pending_convs = {}
            for cid, chat_data in self.conversations.items():
                if chat_data.get("entries"):
                    pending_convs[cid] = {
                        "title": chat_data["title"],
                        "entries": list(chat_data["entries"]),
                    }
                    chat_data["entries"].clear()
            do_contacts = sync_contacts or self._contacts_dirty
            self._contacts_dirty = False

        summary = {"chats": len(pending_convs), "messages": 0, "nodes": 0, "edges": 0}
        if not self.import_db or not os.path.exists(self.graph_db):
            return summary

        with self._flush_lock:
            engine = GraphEngine(self.graph_db)
            try:
                for cid, chat_data in pending_convs.items():
                    title = chat_data["title"]
                    entries = chat_data["entries"]
                    if not entries:
                        continue
                    entries.sort(key=lambda x: x["timestamp"])
                    summary["messages"] += len(entries)
                    slug = slugify(title)[:40].strip("_")
                    chat_id = f"chat_wa_{slug}"
                    dataset = build_graph_dataset(
                        entries,
                        chat_title=title,
                        chat_id=chat_id,
                        since=self.since,
                        db_engine=engine,
                    )
                    is_valid, errors, _warnings = engine.validate_dataset(dataset)
                    if not is_valid:
                        logger.warning("Schema validation failed for '%s': %s", title, errors[:3])
                        continue
                    res = engine.load_json(dataset)
                    summary["nodes"] += res.get("nodes", 0)
                    summary["edges"] += res.get("edges", 0)
                    logger.info(
                        "Flushed WhatsApp batch for '%s' (%d msgs -> %d nodes, %d edges)",
                        title, len(entries), res.get("nodes", 0), res.get("edges", 0),
                    )
                if do_contacts:
                    self.sync_contacts_to_graph(engine)
            finally:
                engine.close()
        return summary

    def on_qr(self, client: NewClient, qr_data: bytes):
        """Custom QR Code event handler with styled terminal display."""
        print("\n" + "=" * 76)
        print("📱 WHATSAPP MULTI-DEVICE AUTHENTICATION")
        print("=" * 76)
        print("1. Open WhatsApp on your primary phone.")
        print("2. Tap Settings (iOS) or Menu (Android) -> Linked Devices -> Link a Device.")
        print("3. Point your camera at the QR code displayed below:")
        print("-" * 76)
        if segno is not None:
            try:
                qr = segno.make_qr(qr_data)
                qr.terminal(compact=True)
            except Exception:
                # Fallback to ascii representation
                print(qr_data.decode("utf-8", errors="replace"))
        else:
            print(qr_data.decode("utf-8", errors="replace"))
        print("-" * 76)
        print("⏳ Waiting for authorization scan from your phone...")
        print("=" * 76 + "\n")

    def on_connected(self, client: NewClient, ev: ConnectedEv):
        self.is_connected = True
        self._reconnect_delay = 5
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
        if self.watch:
            self._schedule_watch_flush(delay=0.5, sync_contacts=True)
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
            self._merge_contact(
                jid,
                name=name,
                phone=format_phone_number(phone) if phone else "",
            )

        # 3. Update pushnames
        for pn in data.pushnames:
            jid = clean_jid(pn.id)
            if jid and pn.pushname:
                self._merge_contact(jid, push_name=pn.pushname)

        # 4. Ingest conversations and messages
        total_msgs = 0
        with self._conv_lock:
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
        if self.watch and (total_msgs > 0 or contacts_count > 0):
            self._schedule_watch_flush(delay=2.0, sync_contacts=True)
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

        resolved_sender = self.lid_to_phone_map.get(sender_jid, sender_jid)
        sender_phone = "" if is_from_me else (jid_to_phone(resolved_sender) or "")

        entry = {
            "timestamp": dt.isoformat(),
            "author": author,
            "text": text,
            "is_system": False,
            "message_id": ev.Info.ID,
            "msg_type": msg_type,
        }
        if sender_phone:
            entry["sender_phone"] = sender_phone
            entry["sender_phone_display"] = format_phone_number(sender_phone)
        with self._conv_lock:
            chat_rec = self.conversations.setdefault(chat_jid, {"title": self._resolve_chat_title(chat_jid), "entries": []})
            chat_rec["entries"].append(entry)
            chat_title = chat_rec["title"]
        print(f"💬 [{chat_title}] {author}: {text[:60]}")
        if self.watch:
            self._schedule_watch_flush(delay=2.0)
        self._reset_idle_timer()

    def _resolve_author_name(self, is_from_me: bool, sender_jid: str, push_name: Optional[str] = None) -> str:
        """Determines author display label, preferring saved contact name over push_name and phone."""
        if is_from_me:
            return "You"

        resolved_jid = self.lid_to_phone_map.get(sender_jid, sender_jid)
        contact = self.contacts_map.get(resolved_jid) or self.contacts_map.get(sender_jid) or {}
        if contact.get("name"):
            return contact["name"]
        if push_name and push_name.strip():
            return push_name.strip()
        if contact.get("push_name"):
            return contact["push_name"]

        phone = jid_to_phone(resolved_jid)
        if phone:
            return format_phone_number(phone)
        return sender_jid.split("@")[0]

    def _resolve_chat_title(self, chat_jid: str) -> str:
        """Determines title for a chat thread."""
        resolved_jid = self.lid_to_phone_map.get(chat_jid, chat_jid)
        contact = self.contacts_map.get(resolved_jid) or self.contacts_map.get(chat_jid) or {}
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
        resolved_sender = self.lid_to_phone_map.get(sender_jid, sender_jid)
        sender_phone = "" if is_from_me else (jid_to_phone(resolved_sender) or "")
        entry = {
            "timestamp": dt.isoformat(),
            "author": author,
            "text": text,
            "is_system": False,
            "message_id": wmi.key.ID,
            "msg_type": msg_type,
        }
        if sender_phone:
            entry["sender_phone"] = sender_phone
            entry["sender_phone_display"] = format_phone_number(sender_phone)
        return entry

    def run(self, register_signals: bool = True):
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

        if register_signals and threading.current_thread() is threading.main_thread():
            def _sig_handler(sig, frame):
                print("\n🛑 Interrupt received. Shutting down cleanly...")
                self._stop_and_finalize()

            signal.signal(signal.SIGINT, _sig_handler)
            signal.signal(signal.SIGTERM, _sig_handler)

        self._reconnect_delay = 5
        while not self.shutdown_flag.is_set():
            neonize_client.stop_event.clear()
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

            try:
                print("Connecting... (Press Ctrl+C at any time to exit)")
                self.client.connect()
            except KeyboardInterrupt:
                self._stop_and_finalize()
                break
            except Exception as e:
                if "close to websocket" not in str(e).lower():
                    print(f"Connection ended: {e}")

            if not self.watch or self.shutdown_flag.is_set():
                break

            delay = self._reconnect_delay
            self._reconnect_delay = min(60, self._reconnect_delay * 2)
            print(f"🔄 Reconnecting to WhatsApp in {delay}s...")
            if self.shutdown_flag.wait(delay):
                break

        # Post-sync processing
        if self.watch:
            self.flush_pending_to_graph(sync_contacts=True)
        else:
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

        if engine and self.import_db:
            contact_stats = self.sync_contacts_to_graph(engine)
            print(
                "   ✓ Synced contacts to graph: "
                f"{contact_stats['persons_created']} persons created, "
                f"{contact_stats['persons_linked']} linked, "
                f"{contact_stats['wa_updated']} WhatsApp addresses updated, "
                f"{contact_stats['chats_updated']} chats titled."
            )

        if engine:
            engine.close()

        print("\n" + "=" * 76)
        print("✨ WhatsApp synchronization finished successfully!")
        if self.import_db:
            print(f"Total Property Graph entities imported: {total_imported_nodes} nodes, {total_imported_edges} edges.")
        print("=" * 76)

    def sync_contacts_to_graph(self, engine: GraphEngine) -> Dict[str, int]:
        """
        Syncs WhatsApp contacts (from session DB and HistorySync) into graph.db,
        creating/updating Person, PhoneNumber, and WhatsAppAddress nodes and linking
        existing message-sender endpoints via reachable_by / part_of edges.
        """
        self._load_session_contacts()
        stats = {
            "persons_created": 0,
            "persons_linked": 0,
            "wa_created": 0,
            "wa_updated": 0,
            "phones_created": 0,
            "chats_updated": 0,
            "edges_linked": 0,
        }

        def _is_raw_phone_or_empty(val: str, local_part: str = "") -> bool:
            v = (val or "").strip()
            if not v or v == local_part:
                return True
            return bool(re.match(r"^[\+\d\s\-()]+$", v))

        def _phone_lookup_keys(digits: str) -> List[str]:
            keys = [digits]
            alt = _br_alt_digits(digits)
            if alt:
                keys.append(alt)
            return keys

        with engine.batch_identity_updates():
            # Ensure WhatsApp domain node exists
            engine.upsert_node(
                node_id="domain_whatsapp_net",
                node_type="DomainName",
                name="whatsapp.net",
                properties={"name": "whatsapp.net", "is_subdomain": False, "stream_id": STREAM_ID},
            )

            # Index existing WhatsAppAddress nodes by phone digits
            wa_by_digits: Dict[str, List[Dict[str, Any]]] = {}
            for row in engine.conn.execute("SELECT id, name, properties FROM nodes WHERE type = 'WhatsAppAddress';").fetchall():
                props = json.loads(row["properties"] or "{}")
                lp = (props.get("local_part") or "").strip()
                pn_digits = re.sub(r"[^\d]", "", props.get("phone_number") or "")
                digits = lp if lp.isdigit() else pn_digits
                if digits:
                    wa_by_digits.setdefault(digits, []).append({"id": row["id"], "name": row["name"] or "", "props": props})

            # Index existing PhoneNumber nodes by digits
            phone_by_digits: Dict[str, str] = {}
            for row in engine.conn.execute("SELECT id, name, properties FROM nodes WHERE type = 'PhoneNumber';").fetchall():
                props = json.loads(row["properties"] or "{}")
                e164 = props.get("e164") or row["name"] or ""
                digits = re.sub(r"[^\d]", "", e164)
                if digits:
                    phone_by_digits.setdefault(digits, row["id"])

            # Index existing Person links and names
            person_by_phone: Dict[str, str] = {}
            for row in engine.conn.execute(
                """
                SELECT e.source_id AS pid, e.target_id AS tid
                FROM edges e
                JOIN nodes n ON n.id = e.source_id
                WHERE e.relation = 'reachable_by' AND n.type = 'Person';
                """
            ).fetchall():
                person_by_phone.setdefault(row["tid"], row["pid"])

            persons_by_name: Dict[str, List[Dict[str, Any]]] = {}
            existing_person_ids: Set[str] = set()
            for row in engine.conn.execute("SELECT id, name, properties FROM nodes WHERE type = 'Person';").fetchall():
                existing_person_ids.add(row["id"])
                nm = (row["name"] or "").strip().lower()
                if nm:
                    persons_by_name.setdefault(nm, []).append(
                        {"id": row["id"], "props": json.loads(row["properties"] or "{}")}
                    )

            chats_by_id: Dict[str, Dict[str, Any]] = {}
            for row in engine.conn.execute("SELECT id, name, properties FROM nodes WHERE type = 'ChatSession';").fetchall():
                chats_by_id[row["id"]] = {"name": row["name"] or "", "props": json.loads(row["properties"] or "{}")}

            for jid, info in self.contacts_map.items():
                if not jid or "@g.us" in jid or "@broadcast" in jid or "@bot" in jid:
                    continue

                resolved_jid = self.lid_to_phone_map.get(jid, jid)
                phone_digits = jid_to_phone(resolved_jid)
                if not phone_digits:
                    continue

                contact_name = (
                    info.get("name") or info.get("business_name") or info.get("push_name") or ""
                ).strip()
                if not contact_name or _is_raw_phone_or_empty(contact_name, phone_digits):
                    continue

                e164_display = info.get("phone") or format_phone_number(phone_digits)
                lookup_keys = _phone_lookup_keys(phone_digits)

                # 1. Resolve or create PhoneNumber node
                phone_id = next((phone_by_digits[k] for k in lookup_keys if k in phone_by_digits), None)
                if not phone_id:
                    phone_id = f"phone_{phone_digits}"
                    engine.upsert_node(
                        node_id=phone_id,
                        node_type="PhoneNumber",
                        name=e164_display,
                        properties={
                            "e164": e164_display,
                            "line_number": phone_digits[-4:] if len(phone_digits) >= 4 else phone_digits,
                            "stream_id": STREAM_ID,
                        },
                    )
                    phone_by_digits[phone_digits] = phone_id
                    stats["phones_created"] += 1

                # 2. Update existing WhatsAppAddress nodes or create one
                matched_was = wa_by_digits.get(phone_digits, [])
                wa_ids: List[str] = []
                if matched_was:
                    for wa_rec in matched_was:
                        wa_id = wa_rec["id"]
                        wa_ids.append(wa_id)
                        wa_props = dict(wa_rec["props"])
                        cur_dn = wa_props.get("display_name") or wa_rec["name"]
                        should_upgrade_dn = _is_raw_phone_or_empty(cur_dn, phone_digits) or (
                            bool(info.get("name"))
                            and cur_dn in (info.get("business_name"), info.get("push_name"))
                            and cur_dn != contact_name
                        )
                        needs_update = should_upgrade_dn or not wa_props.get("phone_number")
                        if needs_update:
                            if should_upgrade_dn:
                                wa_props["display_name"] = contact_name
                                new_name = contact_name
                            else:
                                new_name = wa_rec["name"] or contact_name
                            if not wa_props.get("phone_number"):
                                wa_props["phone_number"] = e164_display
                            engine.upsert_node(
                                node_id=wa_id,
                                node_type="WhatsAppAddress",
                                name=new_name,
                                properties=wa_props,
                            )
                            stats["wa_updated"] += 1
                else:
                    wa_id = f"wa_{phone_digits}"
                    wa_props = {
                        "address": f"{phone_digits}@whatsapp.net",
                        "phone_number": e164_display,
                        "local_part": phone_digits,
                        "display_name": contact_name,
                        "stream_id": STREAM_ID,
                    }
                    engine.upsert_node(
                        node_id=wa_id,
                        node_type="WhatsAppAddress",
                        name=contact_name,
                        properties=wa_props,
                    )
                    wa_by_digits.setdefault(phone_digits, []).append(
                        {"id": wa_id, "name": contact_name, "props": wa_props}
                    )
                    wa_ids.append(wa_id)
                    stats["wa_created"] += 1

                for wa_id in wa_ids:
                    engine.upsert_edge(wa_id, "domain_whatsapp_net", "part_of", {"stream_id": STREAM_ID})
                    engine.upsert_edge(wa_id, phone_id, "part_of", {"stream_id": STREAM_ID})
                    stats["edges_linked"] += 2

                # 3. Resolve or create Person node
                person_id = person_by_phone.get(phone_id) or next(
                    (person_by_phone[wid] for wid in wa_ids if wid in person_by_phone), None
                )
                if not person_id:
                    name_matches = persons_by_name.get(contact_name.lower(), [])
                    if len(name_matches) == 1:
                        cand = name_matches[0]
                        cand_phone = re.sub(r"[^\d]", "", cand["props"].get("phone") or "")
                        if not cand_phone or cand_phone in lookup_keys:
                            person_id = cand["id"]

                if not person_id:
                    base_slug = slugify(contact_name)[:40].strip("_") or phone_digits
                    person_id = f"person_{base_slug}"
                    if person_id in existing_person_ids:
                        person_id = f"person_{base_slug}_{phone_digits[-4:]}"
                    if person_id in existing_person_ids:
                        person_id = f"person_wa_{phone_digits}"

                    parts = contact_name.split(None, 1)
                    person_props: Dict[str, Any] = {
                        "name": contact_name,
                        "first_name": parts[0],
                        "phone": e164_display,
                        "stream_id": "stream_data_contacts_v1",
                    }
                    if len(parts) > 1:
                        person_props["last_name"] = parts[1]

                    engine.upsert_node(
                        node_id=person_id,
                        node_type="Person",
                        name=contact_name,
                        properties=person_props,
                    )
                    existing_person_ids.add(person_id)
                    persons_by_name.setdefault(contact_name.lower(), []).append(
                        {"id": person_id, "props": person_props}
                    )
                    stats["persons_created"] += 1
                else:
                    stats["persons_linked"] += 1

                engine.upsert_edge(person_id, phone_id, "reachable_by", {"stream_id": STREAM_ID})
                person_by_phone[phone_id] = person_id
                stats["edges_linked"] += 1
                for wa_id in wa_ids:
                    engine.upsert_edge(person_id, wa_id, "reachable_by", {"stream_id": STREAM_ID})
                    person_by_phone[wa_id] = person_id
                    stats["edges_linked"] += 1

                # 4. Update raw phone-number ChatSession titles
                for cid in (f"chat_wa_{phone_digits}", f"chat_{phone_digits}"):
                    chat_rec = chats_by_id.get(cid)
                    if chat_rec and _is_raw_phone_or_empty(chat_rec["name"], phone_digits):
                        c_props = dict(chat_rec["props"])
                        c_props["title"] = contact_name
                        engine.upsert_node(
                            node_id=cid,
                            node_type="ChatSession",
                            name=contact_name,
                            properties=c_props,
                        )
                        stats["chats_updated"] += 1

        engine.conn.commit()
        return stats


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
    parser.add_argument("--sync-contacts", action="store_true", help="Sync WhatsApp contacts from session DB into graph.db and exit")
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

    if args.sync_contacts:
        if not os.path.exists(args.db):
            print(f"❌ Graph database not found: {args.db}")
            sys.exit(1)
        engine = GraphEngine(args.db)
        try:
            stats = syncer.sync_contacts_to_graph(engine)
            print(
                "✓ Synced WhatsApp contacts to graph: "
                f"{stats['persons_created']} persons created, "
                f"{stats['persons_linked']} linked, "
                f"{stats['wa_created']} WhatsApp addresses created, "
                f"{stats['wa_updated']} updated, "
                f"{stats['phones_created']} phone numbers created, "
                f"{stats['chats_updated']} chats titled."
            )
        finally:
            engine.close()
        return

    syncer.run()


if __name__ == "__main__":
    main()
