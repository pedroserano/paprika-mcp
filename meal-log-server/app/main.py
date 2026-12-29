import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import gardening, paprika
from .store import Store, seed_if_empty
from .web import make_server

SYNC_TZ = ZoneInfo("America/New_York")
SYNC_AT = (23, 37)
BACKUP_AT = (3, 17)
DIGEST_AT = (7, 0)
FROST_AT = (15, 0)


def next_run(now: datetime, at=SYNC_AT) -> datetime:
    now = now.astimezone(SYNC_TZ)
    t = now.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
    return t if t > now else (now + timedelta(days=1)).replace(
        hour=at[0], minute=at[1], second=0, microsecond=0)


def scheduler(fn, at=SYNC_AT, label="sync"):
    while True:
        target = next_run(datetime.now(SYNC_TZ), at)
        logging.info("next nightly %s at %s", label, target.isoformat())
        while (left := (target - datetime.now(SYNC_TZ)).total_seconds()) > 0:
            time.sleep(min(left, 60))
        try:
            fn()
        except Exception:
            logging.exception("%s crashed", label)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("API_TOKEN", "")
    if len(token) < 16:
        sys.exit("API_TOKEN must be set (16+ chars). Generate one with: openssl rand -hex 24")
    data = Path(os.environ.get("DATA_DIR", "/data"))
    data.mkdir(parents=True, exist_ok=True)
    store = Store(data / "meals.db")
    logging.info("seed: %s", seed_if_empty(store, os.environ.get("SEED_DIR", "/seed")))
    email, pw = os.environ.get("PAPRIKA_EMAIL", ""), os.environ.get("PAPRIKA_PASSWORD", "")
    if not (email and pw):
        logging.warning("PAPRIKA_EMAIL/PAPRIKA_PASSWORD not set: syncs will fail loudly")
    sync_fn = lambda force=False: paprika.run_sync(store, email, pw, force=force)
    threading.Thread(target=scheduler, args=(sync_fn,), daemon=True).start()
    backup = None
    backup_dir = os.environ.get("BACKUP_DIR", str(data / "backup"))
    if os.environ.get("BACKUP_ENABLED", "1") != "0":
        from .backup import Backup
        backup = Backup(backup_dir, email, pw,
                        pause=float(os.environ.get("BACKUP_PAUSE", "1.0")),
                        keep=int(os.environ.get("BACKUP_KEEP", "30")),
                        db_snapshot=store.snapshot_bytes, db_restore=store.restore_bytes)
        threading.Thread(target=scheduler, args=(backup.run, BACKUP_AT, "backup"), daemon=True).start()
    garden = gardening.from_env(store, backup_dir, email, pw, os.environ.get("TZ", "America/New_York"))
    if garden.ntfy_url:
        threading.Thread(target=scheduler, args=(garden.ping, DIGEST_AT, "garden digest"), daemon=True).start()
        threading.Thread(target=scheduler, args=(lambda: garden.ping(only_alerts=True), FROST_AT, "frost check"),
                         daemon=True).start()
    srv = make_server("0.0.0.0", int(os.environ.get("PORT", "8080")), store, token, sync_fn,
                      os.environ.get("TZ", "America/New_York"), backup, garden)
    logging.info("listening on :%s", srv.server_port)
    srv.serve_forever()


if __name__ == "__main__":
    main()
