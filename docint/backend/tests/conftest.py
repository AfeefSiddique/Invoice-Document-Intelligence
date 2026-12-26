import os
import random
import tempfile
from pathlib import Path

import pytest

_tmp = Path(tempfile.mkdtemp(prefix="docint_test_"))
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
os.environ["UPLOAD_DIR"] = str(_tmp / "uploads")
os.environ["EMBEDDED_WORKERS"] = "0"        # tests drive the queue synchronously with jobs.drain()
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ.pop("API_KEY", None)

from app.config import settings  # noqa: E402

settings.database_url, settings.upload_dir, settings.embedded_workers = os.environ["DATABASE_URL"], Path(os.environ["UPLOAD_DIR"]), 0


@pytest.fixture(autouse=True)
def fresh_db():
    settings.api_key = None
    settings.ensure_dirs()
    from app import db as dbm
    from app.db import Base
    eng = dbm.init_engine(f"sqlite:///{_tmp}/t_{random.randrange(1 << 30)}.db")
    yield
    eng.dispose()


@pytest.fixture(scope="session")
def dataset(tmp_path_factory):
    from evaluation.dataset import build_dataset
    d = tmp_path_factory.mktemp("ds")
    labels = build_dataset(d, seed=11, per_template=8, scans=4)
    return d, labels


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c
