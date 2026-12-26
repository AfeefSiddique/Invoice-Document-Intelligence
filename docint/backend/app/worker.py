"""Stand-alone worker process:  python -m app.worker   (run as many as you need, on any host sharing the DB + upload dir)."""
import logging
import signal
import threading

from .config import settings
from .jobs import WorkerPool

logging.basicConfig(level=logging.INFO)

if __name__ == "__main__":
    settings.ensure_dirs()
    pool = WorkerPool(settings.embedded_workers or 1)
    pool.start()
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    signal.signal(signal.SIGINT, lambda *_: done.set())
    done.wait()
    pool.stop()
