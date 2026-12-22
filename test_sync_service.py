#!/usr/bin/env python3
import os
import shutil
import sys
import tempfile
import time
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from graph_engine import GraphEngine
from import_email import sync_maildir_incremental
from sync_whatsapp import WhatsAppSynchronizer


def _create_test_db(tmp_dir: str) -> str:
    db_path = os.path.join(tmp_dir, "test_graph.db")
    engine = GraphEngine(db_path)
    schemas_dir = os.path.join(SCRIPT_DIR, "schemas")
    for name in ("core.json", "internet_and_web.json", "communication.json", "email.json", "whatsapp.json", "people_and_family.json"):
        p = os.path.join(schemas_dir, name)
        if os.path.exists(p):
            engine.load_json(p)
    engine.close()
    return db_path


class TestSyncService(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="test_sync_svc_")
        self.db_path = _create_test_db(self.tmp_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_incremental_maildir_sync(self):
        maildir = os.path.join(self.tmp_dir, "Maildir")
        os.makedirs(os.path.join(maildir, "new"), exist_ok=True)
        os.makedirs(os.path.join(maildir, "cur"), exist_ok=True)
        state_file = os.path.join(self.tmp_dir, "email_state.json")

        msg1 = os.path.join(maildir, "new", "1700000001.msg1")
        with open(msg1, "w", encoding="utf-8") as f:
            f.write(
                "From: Alice <alice@example.com>\n"
                "To: Jeff <jeff@example.com>\n"
                "Subject: Hello One\n"
                "Message-ID: <msg-1@example.com>\n"
                "Date: Mon, 23 Nov 2026 10:00:00 +0000\n\n"
                "First email body.\n"
            )

        s1 = sync_maildir_incremental(maildir, db_path=self.db_path, state_file=state_file)
        self.assertEqual(s1["discovered"], 1)
        self.assertEqual(s1["parsed"], 1)
        self.assertEqual(s1["errors"], [])

        # Second run with no changes -> 0 discovered
        s2 = sync_maildir_incremental(maildir, db_path=self.db_path, state_file=state_file)
        self.assertEqual(s2["discovered"], 0)
        self.assertEqual(s2["parsed"], 0)

        # Move msg1 to cur/:2,S (marked read) and add msg2
        time.sleep(0.02)
        msg1_cur = os.path.join(maildir, "cur", "1700000001.msg1:2,S")
        os.rename(msg1, msg1_cur)
        msg2 = os.path.join(maildir, "new", "1700000002.msg2")
        with open(msg2, "w", encoding="utf-8") as f:
            f.write(
                "From: Bob <bob@example.com>\n"
                "To: Jeff <jeff@example.com>\n"
                "Subject: Re: Hello One\n"
                "Message-ID: <msg-2@example.com>\n"
                "In-Reply-To: <msg-1@example.com>\n"
                "Date: Mon, 23 Nov 2026 10:05:00 +0000\n\n"
                "Second email body.\n"
            )

        s3 = sync_maildir_incremental(maildir, db_path=self.db_path, state_file=state_file)
        self.assertEqual(s3["discovered"], 2)
        self.assertEqual(s3["parsed"], 2)
        self.assertEqual(s3["errors"], [])

        eng = GraphEngine(self.db_path)
        cnt = eng.conn.execute("SELECT COUNT(*) FROM nodes WHERE type='EmailMessage'").fetchone()[0]
        eng.close()
        self.assertEqual(cnt, 2)

    def test_whatsapp_watch_flush(self):
        syncer = WhatsAppSynchronizer(
            session_db=os.path.join(self.tmp_dir, "missing_wa_session.sqlite3"),
            graph_db=self.db_path,
            import_db=True,
            save_txt=False,
            save_json=False,
            watch=True,
        )
        with syncer._conv_lock:
            syncer.conversations["15551234567@s.whatsapp.net"] = {
                "title": "Test Contact",
                "entries": [
                    {
                        "timestamp": "2026-11-23T15:00:00",
                        "author": "Test Contact",
                        "text": "Hey, live message test!",
                        "is_system": False,
                        "message_id": "WA_MSG_TEST_001",
                        "msg_type": "text",
                    }
                ],
            }

        eng0 = GraphEngine(self.db_path)
        cnt_before = eng0.conn.execute("SELECT COUNT(*) FROM nodes WHERE type='Message'").fetchone()[0]
        eng0.close()

        res1 = syncer.flush_pending_to_graph(sync_contacts=False)
        self.assertEqual(res1["chats"], 1)
        self.assertEqual(res1["messages"], 1)
        self.assertGreater(res1["nodes"], 0)

        # Second flush should have nothing pending
        res2 = syncer.flush_pending_to_graph(sync_contacts=False)
        self.assertEqual(res2["chats"], 0)
        self.assertEqual(res2["messages"], 0)

        eng = GraphEngine(self.db_path)
        cnt_after = eng.conn.execute("SELECT COUNT(*) FROM nodes WHERE type='Message'").fetchone()[0]
        eng.close()
        self.assertEqual(cnt_after - cnt_before, 1)


if __name__ == "__main__":
    unittest.main()
