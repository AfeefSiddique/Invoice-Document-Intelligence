"""Central configuration, read from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", "sqlite:///./data/docint.db"))
    upload_dir: Path = field(default_factory=lambda: Path(os.getenv("UPLOAD_DIR", "./data/uploads")))
    api_key: str | None = field(default_factory=lambda: os.getenv("API_KEY") or None)
    cors_origins: list[str] = field(
        default_factory=lambda: [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:5173,http://localhost:3000").split(",") if o.strip()]
    )
    # limits (security / resource protection)
    max_upload_mb: int = field(default_factory=lambda: _int("MAX_UPLOAD_MB", 100))
    max_pdf_pages: int = field(default_factory=lambda: _int("MAX_PDF_PAGES", 3000))
    max_image_pixels: int = field(default_factory=lambda: _int("MAX_IMAGE_PIXELS", 120_000_000))
    max_sheet_rows: int = field(default_factory=lambda: _int("MAX_SHEET_ROWS", 200_000))
    # processing
    embedded_workers: int = field(default_factory=lambda: _int("EMBEDDED_WORKERS", 2))
    ocr_threads: int = field(default_factory=lambda: _int("OCR_THREADS", max(1, min(4, (os.cpu_count() or 2)))))
    ocr_dpi: int = field(default_factory=lambda: _int("OCR_DPI", 250))
    ocr_lang: str = field(default_factory=lambda: os.getenv("OCR_LANG", "eng"))
    max_attempts: int = field(default_factory=lambda: _int("MAX_ATTEMPTS", 3))
    stale_job_seconds: int = field(default_factory=lambda: _int("STALE_JOB_SECONDS", 600))
    # LLM (optional). Without a key the rule-based extractor is used on its own.
    anthropic_api_key: str | None = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY") or None)
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "claude-haiku-5-5"))
    llm_max_chars: int = field(default_factory=lambda: _int("LLM_MAX_CHARS", 12000))
    # search
    embedding_backend: str = field(default_factory=lambda: os.getenv("EMBEDDING_BACKEND", "hashing"))  # hashing | st
    embedding_dim: int = 768
    # validation
    amount_tolerance: float = 0.02      # absolute tolerance in currency units for arithmetic checks
    low_confidence: float = 0.60

    def ensure_dirs(self) -> None:
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        if self.database_url.startswith("sqlite:///"):
            p = Path(self.database_url.replace("sqlite:///", "", 1))
            if p.parent and str(p.parent) not in ("", "."):
                p.parent.mkdir(parents=True, exist_ok=True)


settings = Settings()
