"""Scalability benchmark: one very large digital PDF and one scanned PDF, with N parallel embedded workers."""
import json, os, random, sys, tempfile, time
from pathlib import Path

def main(pages_digital=1000, pages_scan=40, workers=2):
    tmp = Path(tempfile.mkdtemp(prefix="docint_bench_"))
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp}/b.db"; os.environ["UPLOAD_DIR"] = str(tmp / "up")
    from app.config import settings
    settings.database_url, settings.upload_dir = os.environ["DATABASE_URL"], Path(os.environ["UPLOAD_DIR"]); settings.ensure_dirs()
    from app import db as dbm; dbm.init_engine(settings.database_url)
    from evaluation.dataset import make_invoice, pdf_bytes, pdf_to_images, degrade, _opts
    from app.intake import register_path
    from app.jobs import WorkerPool
    from app.models import Document
    from sqlalchemy import select
    rng = random.Random(3)
    invs = [make_invoice(rng, i, n_items=rng.randint(2, 6)) for i in range(pages_digital)]
    o = _opts(rng, invs[0], False); o["sym"] = "prefix"
    big = tmp / "big_digital.pdf"; big.write_bytes(pdf_bytes(invs, "T1", rng, o))
    sc = [make_invoice(rng, 5000 + i, n_items=3) for i in range(pages_scan)]
    data = pdf_bytes(sc, "T2", rng, o)
    imgs = [degrade(im, rng, "mild").convert("RGB") for im in pdf_to_images(data)]
    scan = tmp / "big_scan.pdf"; imgs[0].save(scan, "PDF", save_all=True, append_images=imgs[1:], resolution=150)
    with dbm.session_scope() as db:
        ids = [register_path(db, big).id, register_path(db, scan).id]
    pool = WorkerPool(workers); t0 = time.monotonic(); pool.start()
    res = {}
    while len(res) < 2:
        time.sleep(0.5)
        with dbm.session_scope() as db:
            for d in db.scalars(select(Document)):
                if d.status in ("completed", "needs_review", "failed") and d.id not in res:
                    res[d.id] = {"file": d.filename, "status": d.status, "pages": d.page_count, "seconds": round(d.processing_ms / 1000, 1), "invoices": len(d.invoices),
                                 "sec_per_page": round(d.processing_ms / 1000 / max(1, d.page_count), 3)}
    pool.stop()
    out = {"workers": workers, "wall_seconds": round(time.monotonic() - t0, 1), "results": list(res.values())}
    print(json.dumps(out, indent=1)); Path("reports/bench_scale.json").write_text(json.dumps(out, indent=1))

if __name__ == "__main__":
    main(*(int(x) for x in sys.argv[1:]))
