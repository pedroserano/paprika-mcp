import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import paprika
from .store import Store, seed_if_empty
from .web import make_server

SYNC_TZ = ZoneInfo("America/New_York")
SYNC_AT = (23, 37)


def next_run(now: datetime) -> datetime:
    now = now.astimezone(SYNC_TZ)
    t = now.replace(hour=SYNC_AT[0], minute=SYNC_AT[1], second=0, microsecond=0)
    return t if t > now else (now + timedelta(days=1)).replace(
        hour=SYNC_AT[0], minute=SYNC_AT[1], second=0, microsecond=0)


def scheduler(sync_fn):
    while True:
        target = next_run(datetime.now(SYNC_TZ))
        logging.info("next nightly sync at %s", target.isoformat())
        while (left := (target - datetime.now(SYNC_TZ)).total_seconds()) > 0:
            time.sleep(min(left, 60))
        sync_fn()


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
    sync_fn = lambda: paprika.run_sync(store, email, pw)
    threading.Thread(target=scheduler, args=(sync_fn,), daemon=True).start()
    srv = make_server("0.0.0.0", int(os.environ.get("PORT", "8080")), store, token, sync_fn,
                      os.environ.get("TZ", "America/New_York"))
    logging.info("listening on :%s", srv.server_port)
    srv.serve_forever()


if __name__ == "__main__":
    main()
