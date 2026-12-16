"""Headless LAN-to-Cloud background sync agent for the ZKTeco VF300.

Examples:
    python sync_agent.py                     # continuous scheduled sync daemon
    python sync_agent.py --once              # single pull + push (for cron / Task Scheduler)
    python sync_agent.py --test-webhook      # verify webapp URL & Bearer token
    python sync_agent.py --status            # show local SQLite queue statistics
    python sync_agent.py --reset             # mark all tracked records unsynced to re-push
    python sync_agent.py --mock --once       # test end-to-end without hardware
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Optional

from cloud_sync import CloudSyncEngine, SyncError, SyncStore, post_json
from config import AppSettings, default_config_path, default_sync_db_path, load_settings
from zk_client import DeviceError, make_client


def configure_logger(log_path: Path) -> logging.Logger:
    logger = logging.getLogger("vf300.sync_agent")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass
    return logger


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="VF300 Headless LAN-to-Webapp Sync Agent")
    p.add_argument("--config", type=Path, help="path to config.json")
    p.add_argument("--db", type=Path, help="path to sync_state.db")
    p.add_argument("--url", help="override webhook URL (https://...)")
    p.add_argument("--token", help="override Bearer API token")
    p.add_argument("--ip", help="override VF300 device IP")
    p.add_argument("--label", help="override device label")
    p.add_argument("--interval", type=int, help="override sync interval in minutes (1-1440)")
    p.add_argument("--mock", action="store_true", help="use simulated VF300 device")
    p.add_argument("--once", action="store_true", help="run a single sync cycle and exit")
    p.add_argument("--test-webhook", action="store_true", help="send test ping to webhook and exit")
    p.add_argument("--status", action="store_true", help="print local sync queue status and exit")
    p.add_argument("--reset", action="store_true", help="re-queue all stored records for re-push")
    return p


def resolve_settings(args: argparse.Namespace, config_path: Path) -> AppSettings:
    s = load_settings(config_path)
    if args.url is not None:
        s.webhook_url = args.url
    if args.token is not None:
        s.api_token = args.token
    if args.ip is not None:
        s.ip = args.ip
    if args.label is not None:
        s.device_label = args.label
    if args.interval is not None:
        s.sync_interval_minutes = args.interval
    if args.mock:
        s.mock_mode = True
    return s.validate()


def run_agent(argv: Optional[list[str]] = None,
              client_factory: Callable = make_client,
              http_post: Callable = post_json,
              max_cycles: Optional[int] = None) -> int:
    args = build_parser().parse_args(argv)
    config_path = Path(args.config) if args.config else default_config_path()
    db_path = Path(args.db) if args.db else default_sync_db_path(config_path)
    store = SyncStore(db_path)

    if args.status:
        settings = load_settings(config_path)
        print(f"Config:   {config_path}")
        print(f"Sync DB:  {db_path}")
        print(f"Webhook:  {settings.webhook_url or '(not set)'}")
        print(store.get_stats().summary_lines(settings))
        return 0

    if args.reset:
        count = store.reset_all_to_pending()
        print(f"Reset {count:,} record(s) in {db_path} back to pending.")
        return 0

    log_path = config_path.resolve().parent / "sync_agent.log"
    log = configure_logger(log_path)

    try:
        settings = resolve_settings(args, config_path)
    except ValueError as exc:
        log.error("Invalid configuration: %s", exc)
        return 1

    if not settings.webhook_url:
        log.error("No webhook URL configured. Set it in the GUI, config.json, or pass --url https://...")
        return 1

    if args.test_webhook:
        try:
            engine = CloudSyncEngine(settings, store=store, client_factory=client_factory,
                                     http_post=http_post)
            engine.test_webhook(progress=log.info)
            return 0
        except (SyncError, DeviceError) as exc:
            log.error("Webhook test failed: %s", exc)
            return 1

    if args.once:
        try:
            engine = CloudSyncEngine(settings, store=store, client_factory=client_factory,
                                     http_post=http_post)
            res = engine.sync_once(progress=log.info)
            log.info("Sync complete: fetched=%d, newly_queued=%d, pushed=%d",
                     res.fetched_from_device, res.newly_queued, res.pushed)
            return 0
        except (SyncError, DeviceError) as exc:
            log.error("Sync failed: %s", exc)
            return 1

    # Continuous daemon mode
    stop_event = threading.Event()

    def _handle_stop(signum, _frame):
        log.info("Received signal %s — stopping after current step...", signum)
        stop_event.set()

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_stop)
            except (ValueError, OSError):
                pass

    log.info(
        "Starting VF300 Sync Agent | Device=%s:%d (%s) | Webhook=%s | Interval=%dm | DB=%s",
        settings.ip, settings.port, "MOCK" if settings.mock_mode else "LAN",
        settings.webhook_url, settings.sync_interval_minutes, db_path,
    )

    cycles = 0
    while not stop_event.is_set():
        cycles += 1
        try:
            current = resolve_settings(args, config_path)
            engine = CloudSyncEngine(current, store=store, client_factory=client_factory,
                                     http_post=http_post)
            res = engine.sync_once(progress=log.info)
            log.info("Cycle #%d OK: pushed=%d, pending=%d",
                     cycles, res.pushed, res.pending_remaining)
        except (SyncError, DeviceError, ValueError) as exc:
            log.error("Cycle #%d error: %s", cycles, exc)
        except Exception as exc:
            log.exception("Cycle #%d unexpected error: %s", cycles, exc)

        if max_cycles is not None and cycles >= max_cycles:
            break

        wait_seconds = max(1, settings.sync_interval_minutes * 60)
        log.info("Next sync in %d minute(s)...", settings.sync_interval_minutes)
        stop_event.wait(wait_seconds)

    log.info("VF300 Sync Agent stopped.")
    return 0


def main() -> None:
    sys.exit(run_agent())


if __name__ == "__main__":
    main()
