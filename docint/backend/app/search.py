"""Keyword + semantic + hybrid search over invoices and page text.

Embeddings
  * default  `hashing`: dependency-free subword/word feature hashing with a small finance synonym map. It is NOT a neural
             model: it matches on shared words, word stems, character n-grams and mapped synonyms (bill~invoice, vendor~supplier).
  * optional `st`: sentence-transformers (set EMBEDDING_BACKEND=st) for true semantic similarity.
Vectors are stored per chunk (float32 bytes) and searched with an in-memory numpy matrix. For > ~100k chunks swap the
matrix for pgvector / a vector DB; the `search_semantic` function is the only place that would change.
"""
from __future__ import annotations

import math
import re
import threading
import zlib
from collections import Counter

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import settings

STOP = set("the a an of and or to in on for with by at from is are was be as it this that".split())
SYN = {
    "bill": "invoice", "bills": "invoice", "billing": "invoice", "invoices": "invoice", "receipt": "invoice",
    "vendor": "supplier", "seller": "supplier", "supplier": "supplier", "payee": "supplier",
    "client": "customer", "buyer": "customer", "customers": "customer",
    "vat": "tax", "gst": "tax", "taxes": "tax", "levy": "tax",
    "price": "cost", "amount": "cost", "charge": "cost", "fee": "cost",
    "usd": "dollar", "dollars": "dollar", "$": "dollar", "eur": "euro", "euros": "euro", "gbp": "pound", "pounds": "pound",
}
_lock = threading.Lock()


def _stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def _tokens(text: str) -> list[str]:
    toks = re.findall(r"[a-z0-9$]+", text.lower())
    out = []
    for t in toks:
        if t in STOP:
            continue
        t = SYN.get(t, t)
        out.append(SYN.get(_stem(t), _stem(t)))
    return out


def _h(s: str, dim: int) -> tuple[int, float]:
    x = zlib.crc32(s.encode())
    return x % dim, 1.0 if (x >> 20) & 1 else -1.0


def hashing_embed(text: str, dim: int | None = None) -> np.ndarray:
    dim = dim or settings.embedding_dim
    v = np.zeros(dim, dtype=np.float32)
    toks = _tokens(text)[:4000]
    feats: Counter = Counter()
    for i, t in enumerate(toks):
        feats["w:" + t] += 1.0
        if i + 1 < len(toks):
            feats[f"b:{t}_{toks[i + 1]}"] += 0.5
        if len(t) >= 4:
            p = f"^{t}$"
            for k in range(len(p) - 2):
                feats["c:" + p[k:k + 3]] += 0.25
    for f, c in feats.items():
        idx, sign = _h(f, dim)
        v[idx] += sign * (1.0 + math.log(c) if c >= 1 else c)
    n = np.linalg.norm(v)
    return v / n if n else v


_st_model = None


def embed(text: str) -> np.ndarray:
    global _st_model
    if settings.embedding_backend == "st":
        if _st_model is None:
            from sentence_transformers import SentenceTransformer
            _st_model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
        v = _st_model.encode(text[:4000], normalize_embeddings=True)
        return np.asarray(v, dtype=np.float32)
    return hashing_embed(text)


def embed_to_bytes(text: str) -> bytes:
    return embed(text).astype(np.float32).tobytes()


def build_invoice_text(inv) -> str:
    parts = [f"Invoice {inv.invoice_number or ''}", f"supplier {inv.supplier_name or ''}", f"customer {inv.customer_name or ''}",
             f"date {inv.invoice_date or ''}", f"total {inv.total if inv.total is not None else ''} {inv.currency or ''}"]
    for it in (inv.line_items or [])[:60]:
        parts.append(str(it.get("description") or ""))
    return " | ".join(p for p in parts if p.strip())


def chunk_page_text(text: str, size: int = 1000) -> list[str]:
    out, cur = [], ""
    for line in text.splitlines():
        if len(cur) + len(line) + 1 > size and cur:
            out.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        out.append(cur)
    return out


# ---------------------------------------------------------------- query side
def _snippet(text: str, terms: list[str], width: int = 90) -> str:
    low = text.lower()
    pos = min((p for t in terms if (p := low.find(t)) >= 0), default=0)
    s = max(0, pos - width // 2)
    return ("…" if s else "") + re.sub(r"\s+", " ", text[s: s + width * 2]).strip() + ("…" if s + width * 2 < len(text) else "")


def _row(chunk, doc, inv, score, terms):
    return {"chunk_id": chunk.id, "document_id": chunk.document_id, "invoice_id": chunk.invoice_id, "kind": chunk.kind,
            "page_no": chunk.page_no, "score": round(float(score), 4), "filename": doc.filename if doc else None,
            "snippet": _snippet(chunk.text, terms), "invoice_number": inv.invoice_number if inv else None,
            "supplier_name": inv.supplier_name if inv else None, "total": float(inv.total) if inv and inv.total is not None else None,
            "currency": inv.currency if inv else None, "invoice_status": inv.status if inv else None}


def _base_query(filters: dict):
    from .models import Chunk, Document, Invoice
    q = select(Chunk, Document, Invoice).join(Document, Document.id == Chunk.document_id).outerjoin(Invoice, Invoice.id == Chunk.invoice_id)
    if filters.get("status"):
        q = q.where(Invoice.status == filters["status"])
    if filters.get("supplier"):
        q = q.where(func.lower(Invoice.supplier_name).like(f"%{filters['supplier'].lower()}%"))
    if filters.get("currency"):
        q = q.where(Invoice.currency == filters["currency"].upper())
    if filters.get("date_from"):
        q = q.where(Invoice.invoice_date >= filters["date_from"])
    if filters.get("date_to"):
        q = q.where(Invoice.invoice_date <= filters["date_to"])
    if filters.get("min_total") is not None:
        q = q.where(Invoice.total >= filters["min_total"])
    if filters.get("max_total") is not None:
        q = q.where(Invoice.total <= filters["max_total"])
    return q


def search_keyword(db: Session, query: str, filters: dict | None = None, limit: int = 20) -> list[dict]:
    from .models import Chunk
    filters = filters or {}
    terms = [t for t in re.findall(r"[\w\-\./]+", query.lower()) if len(t) >= 2]
    if not terms:
        return []
    q = _base_query(filters)
    for t in terms:
        esc = t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        q = q.where(func.lower(Chunk.text).like(f"%{esc}%", escape="\\"))
    rows = db.execute(q.limit(600)).all()
    scored = []
    for c, d, i in rows:
        low = c.text.lower()
        s = sum(low.count(t) for t in terms) / (1 + math.log(1 + len(c.text) / 500))
        if c.kind == "invoice":
            s *= 1.5                              # structured invoice hit outranks a raw page hit
        if i and i.invoice_number and any(t == i.invoice_number.lower() for t in terms):
            s += 5                                # exact invoice-number match
        scored.append(_row(c, d, i, s, terms))
    scored.sort(key=lambda r: -r["score"])
    return scored[:limit]


class _Index:
    """In-memory matrix of chunk embeddings, rebuilt when the table changes."""
    def __init__(self):
        self.key = None
        self.ids: np.ndarray = np.zeros(0, dtype=np.int64)
        self.mat: np.ndarray = np.zeros((0, 1), dtype=np.float32)

    def get(self, db: Session):
        from .models import Chunk
        key = tuple(db.execute(select(func.count(Chunk.id), func.max(Chunk.id), func.sum(Chunk.id))).one())
        with _lock:
            if key != self.key:
                ids, vecs = [], []
                dim = settings.embedding_dim if settings.embedding_backend != "st" else 384
                for cid, blob in db.execute(select(Chunk.id, Chunk.embedding).where(Chunk.embedding.is_not(None))).yield_per(2000):
                    v = np.frombuffer(blob, dtype=np.float32)
                    if v.shape[0] == dim:
                        ids.append(cid); vecs.append(v)
                self.ids = np.array(ids, dtype=np.int64)
                self.mat = np.vstack(vecs) if vecs else np.zeros((0, dim), dtype=np.float32)
                self.key = key
            return self.ids, self.mat


_index = _Index()


def search_semantic(db: Session, query: str, filters: dict | None = None, limit: int = 20, min_score: float = 0.12) -> list[dict]:
    from .models import Chunk
    filters = filters or {}
    ids, mat = _index.get(db)
    if len(ids) == 0:
        return []
    qv = embed(query)
    if qv.shape[0] != mat.shape[1]:
        return []
    sims = mat @ qv
    k = min(len(ids), max(limit * 5, 50))
    top = np.argpartition(-sims, k - 1)[:k]
    top = top[np.argsort(-sims[top])]
    cand = {int(ids[i]): float(sims[i]) for i in top if sims[i] >= min_score}
    if not cand:
        return []
    q = _base_query(filters).where(Chunk.id.in_(list(cand)))
    terms = [t for t in re.findall(r"\w+", query.lower()) if len(t) > 2]
    rows = [_row(c, d, i, cand[c.id], terms) for c, d, i in db.execute(q).all()]
    rows.sort(key=lambda r: -r["score"])
    return rows[:limit]


def search_hybrid(db: Session, query: str, filters: dict | None = None, limit: int = 20) -> list[dict]:
    """Reciprocal-rank fusion of keyword and semantic rankings."""
    kw = search_keyword(db, query, filters, limit * 3)
    sm = search_semantic(db, query, filters, limit * 3)
    fused: dict[int, dict] = {}
    for rank_list in (kw, sm):
        for rank, r in enumerate(rank_list):
            e = fused.setdefault(r["chunk_id"], dict(r, score=0.0))
            e["score"] += 1.0 / (60 + rank)
    out = sorted(fused.values(), key=lambda r: -r["score"])[:limit]
    for r in out:
        r["score"] = round(r["score"], 5)
    return out
