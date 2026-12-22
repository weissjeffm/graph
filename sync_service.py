#!/usr/bin/env python3
"""
Unified Continuous Graph Sync Service (Email + WhatsApp -> graph.db)

Runs:
1. WhatsApp real-time streamer (Neonize Multi-Device --watch mode with live DB flushing & auto-reconnect)
2. Email periodic incremental syncer (Maildir -> graph.db with persistent state tracking)

Usage:
    python3 sync_service.py                 # Run in foreground
    python3 sync_service.py start           # Start detached background daemon
    python3 sync_service.py stop            # Stop background daemon
    python3 sync_service.py status          # Check daemon, WhatsApp session, and email state
"""

import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from import_email import sync_maildir_incremental
from sync_whatsapp import DEFAULT_SESSION_DB, WhatsAppSynchronizer

DEFAULT_DB = os.path.join(SCRIPT_DIR, "graph.db")
DEFAULT_MAILDIR = os.path.expanduser("~/Maildir")
DEFAULT_PID_FILE = os.path.join(SCRIPT_DIR, "sync_service.pid")
DEFAULT_LOG_FILE = os.path.join(SCRIPT_DIR, "sync_service.log")
DEFAULT_EMAIL_STATE = os.path.join(SCRIPT_DIR, "email_sync_state.json")


def setup_logging(log_file: str, foreground: bool = True) -> logging.Logger:
    logger = logging.getLogger("graph_sync_service")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    fh = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    if foreground:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    return logger


def _read_pid(pid_file: str) -> Optional[int]:
    if not os.path.exists(pid_file):
        return None
    try:
        with open(pid_file, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return None


def _is_pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class SyncService:
    """Coordinates continuous WhatsApp streaming and periodic Email Maildir syncing."""

    def __init__(
        self,
        db_path: str = DEFAULT_DB,
        mail_dir: str = DEFAULT_MAILDIR,
        session_db: str = DEFAULT_SESSION_DB,
        email_state_file: str = DEFAULT_EMAIL_STATE,
        email_interval: int = 60,
        email_initial_limit: Optional[int] = 200,
        since: Optional[str] = None,
        enable_email: bool = True,
        enable_whatsapp: bool = True,
        logger: Optional[logging.Logger] = None,
    ):
        self.db_path = db_path
        self.mail_dir = os.path.expanduser(mail_dir)
        self.session_db = session_db
        self.email_state_file = email_state_file
        self.email_interval = max(5, email_interval)
        self.email_initial_limit = email_initial_limit
        self.since = since
        self.enable_email = enable_email
        self.enable_whatsapp = enable_whatsapp
        self.logger = logger or logging.getLogger("graph_sync_service")

        self.stop_event = threading.Event()
        self.wa_syncer: Optional[WhatsAppSynchronizer] = None

    def _email_loop(self):
        self.logger.info(
            "Email sync loop started (maildir=%s, interval=%ds, initial_limit=%s)",
            self.mail_dir,
            self.email_interval,
            self.email_initial_limit,
        )
        while not self.stop_event.is_set():
            try:
                stats = sync_maildir_incremental(
                    mail_dir=self.mail_dir,
                    db_path=self.db_path,
                    state_file=self.email_state_file,
                    batch_size=100,
                    initial_limit=self.email_initial_limit,
                )
                if stats["discovered"] > 0 or stats["errors"]:
                    self.logger.info(
                        "Email sync tick: discovered=%d, parsed=%d, nodes=%d, edges=%d, errors=%d",
                        stats["discovered"],
                        stats["parsed"],
                        stats["nodes"],
                        stats["edges"],
                        len(stats["errors"]),
                    )
                    if stats["errors"]:
                        self.logger.warning("Email sync errors: %s", stats["errors"][:3])
            except Exception as e:
                self.logger.exception("Email sync tick failed: %s", e)

            self.stop_event.wait(self.email_interval)
        self.logger.info("Email sync loop stopped.")

    def _whatsapp_loop(self):
        self.logger.info("WhatsApp streaming loop started (session_db=%s)", self.session_db)
        self.wa_syncer = WhatsAppSynchronizer(
            session_db=self.session_db,
            graph_db=self.db_path,
            since=self.since,
            import_db=True,
            save_txt=False,
            save_json=False,
            watch=True,
        )
        st = self.wa_syncer.check_session_status()
        if not st["paired"]:
            self.logger.warning(
                "WhatsApp session is NOT paired yet. Run `python3 sync_whatsapp.py` interactively once to scan QR code."
            )
            return

        try:
            self.wa_syncer.run(register_signals=False)
        except Exception as e:
            self.logger.exception("WhatsApp streaming loop exited with error: %s", e)
        self.logger.info("WhatsApp streaming loop stopped.")

    def stop(self):
        self.logger.info("Stopping sync service...")
        self.stop_event.set()
        if self.wa_syncer is not None:
            self.wa_syncer._stop_and_finalize()

    def run_forever(self):
        if not os.path.exists(self.db_path):
            raise FileNotFoundError(f"Graph database not found: {self.db_path}")

        def _handle_sig(sig, _frame):
            self.logger.info("Received signal %s; shutting down...", sig)
            self.stop()

        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)

        threads = []
        if self.enable_email:
            t_email = threading.Thread(target=self._email_loop, name="email-sync", daemon=True)
            t_email.start()
            threads.append(t_email)

        if self.enable_whatsapp:
            t_wa = threading.Thread(target=self._whatsapp_loop, name="whatsapp-sync", daemon=True)
            t_wa.start()
            threads.append(t_wa)

        if not threads:
            self.logger.warning("Both email and whatsapp sync are disabled; exiting.")
            return

        while not self.stop_event.is_set():
            alive = any(t.is_alive() for t in threads)
            if not alive:
                break
            self.stop_event.wait(1.0)

        for t in threads:
            t.join(timeout=10.0)
        self.logger.info("Sync service exited cleanly.")


def cmd_status(args):
    pid = _read_pid(args.pid_file)
    running = pid is not None and _is_pid_running(pid)
    print("=" * 60)
    print("Graph Sync Service Status")
    print("=" * 60)
    print(f"Daemon:       {'RUNNING (pid ' + str(pid) + ')' if running else 'STOPPED'}")
    print(f"Database:     {args.db}")
    print(f"Maildir:      {os.path.expanduser(args.maildir)}")

    if os.path.exists(args.email_state):
        try:
            with open(args.email_state, "r", encoding="utf-8") as f:
                st = json.load(f)
            print(f"Email state:  {len(st.get('seen', {}))} tracked files, last_sync={st.get('last_sync')}")
        except Exception as e:
            print(f"Email state:  error reading ({e})")
    else:
        print("Email state:  not initialized yet")

    wa_syncer = WhatsAppSynchronizer(session_db=args.session_db, graph_db=args.db)
    wa_st = wa_syncer.check_session_status()
    if wa_st["paired"]:
        print(f"WhatsApp:     PAIRED ({wa_st.get('jid')})")
    elif wa_st["exists"]:
        print("WhatsApp:     UNPAIRED (QR scan required)")
    else:
        print("WhatsApp:     NO SESSION")

    if os.path.exists(args.db):
        conn = sqlite3.connect(args.db, timeout=5.0)
        try:
            em = conn.execute("SELECT COUNT(*) FROM nodes WHERE type='EmailMessage'").fetchone()[0]
            msg = conn.execute("SELECT COUNT(*) FROM nodes WHERE type='Message'").fetchone()[0]
            print(f"Graph counts: EmailMessage={em}, Message={msg}")
        finally:
            conn.close()
    print("=" * 60)


def main():
    parser = argparse.ArgumentParser(description="Unified Email & WhatsApp Graph Sync Service")
    parser.add_argument("action", nargs="?", default="run", choices=["run", "start", "stop", "status"])
    parser.add_argument("--db", default=DEFAULT_DB, help="Path to graph.db")
    parser.add_argument("--maildir", default=DEFAULT_MAILDIR, help="Path to Maildir directory")
    parser.add_argument("--session-db", default=DEFAULT_SESSION_DB, help="Path to WhatsApp session DB")
    parser.add_argument("--email-state", default=DEFAULT_EMAIL_STATE, help="Path to email sync state JSON")
    parser.add_argument("--email-interval", type=int, default=60, help="Seconds between Maildir polls (default: 60)")
    parser.add_argument("--email-initial-limit", type=int, default=200, help="Max emails on first run (0 for unlimited)")
    parser.add_argument("--since", default=None, help="WhatsApp --since ISO date filter")
    parser.add_argument("--only-email", action="store_true", help="Run only email sync")
    parser.add_argument("--only-whatsapp", action="store_true", help="Run only WhatsApp sync")
    parser.add_argument("--pid-file", default=DEFAULT_PID_FILE, help="PID file path for start/stop/status")
    parser.add_argument("--no-pid-file", action="store_true", help="Disable PID file locking (recommended under systemd)")
    parser.add_argument("--log-file", default=DEFAULT_LOG_FILE, help="Log file path")

    args = parser.parse_args()

    if args.action == "status":
        cmd_status(args)
        return

    if args.action == "stop":
        pid = _read_pid(args.pid_file)
        if not pid or not _is_pid_running(pid):
            print("Sync service is not running.")
            if os.path.exists(args.pid_file):
                os.remove(args.pid_file)
            return
        print(f"Stopping sync service (pid {pid})...")
        os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            if not _is_pid_running(pid):
                break
            time.sleep(0.5)
        if os.path.exists(args.pid_file):
            os.remove(args.pid_file)
        print("Stopped.")
        return

    if args.action == "start":
        pid = _read_pid(args.pid_file)
        if pid and _is_pid_running(pid):
            print(f"Sync service is already running (pid {pid}).")
            return
        cmd = [
            sys.executable,
            os.path.abspath(__file__),
            "run",
            "--db", args.db,
            "--maildir", args.maildir,
            "--session-db", args.session_db,
            "--email-state", args.email_state,
            "--email-interval", str(args.email_interval),
            "--email-initial-limit", str(args.email_initial_limit),
            "--pid-file", args.pid_file,
            "--log-file", args.log_file,
        ]
        if args.since:
            cmd.extend(["--since", args.since])
        if args.only_email:
            cmd.append("--only-email")
        if args.only_whatsapp:
            cmd.append("--only-whatsapp")

        log_fp = open(args.log_file, "a", encoding="utf-8")
        proc = subprocess.Popen(
            cmd,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        with open(args.pid_file, "w", encoding="utf-8") as f:
            f.write(str(proc.pid))
        print(f"Started sync service in background (pid {proc.pid}). Log: {args.log_file}")
        return

    # Foreground "run"
    if not args.no_pid_file:
        existing_pid = _read_pid(args.pid_file)
        if existing_pid and existing_pid != os.getpid() and _is_pid_running(existing_pid):
            print(f"Another sync service instance is already running (pid {existing_pid}).", file=sys.stderr)
            sys.exit(1)

        with open(args.pid_file, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))

    logger = setup_logging(args.log_file, foreground=True)
    svc = SyncService(
        db_path=args.db,
        mail_dir=args.maildir,
        session_db=args.session_db,
        email_state_file=args.email_state,
        email_interval=args.email_interval,
        email_initial_limit=args.email_initial_limit if args.email_initial_limit > 0 else None,
        since=args.since,
        enable_email=not args.only_whatsapp,
        enable_whatsapp=not args.only_email,
        logger=logger,
    )
    try:
        svc.run_forever()
    finally:
        if not args.no_pid_file and _read_pid(args.pid_file) == os.getpid() and os.path.exists(args.pid_file):
            os.remove(args.pid_file)


if __name__ == "__main__":
    main()
