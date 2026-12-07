"""Writable state-directory resolution, SQLite WAL helpers, and atomic JSON I/O."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any


def resolve_writable_state_dir(preferred_dir: str | Path | None = None) -> Path:
    """Return a writable directory, falling back to temp space on read-only mounts."""
    candidates: list[Path] = []
    env_dir = os.environ.get("SIGNAL_RAG_STATE_DIR", "").strip()
    if preferred_dir is not None:
        candidates.append(Path(preferred_dir))
    elif env_dir:
        candidates.append(Path(env_dir))
    else:
        candidates.append(Path.cwd() / ".signal_rag_state")
    candidates.append(Path(tempfile.gettempdir()) / "railway_signal_rag_state")

    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / f".write_probe_{os.getpid()}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return candidate
        except OSError:
            continue

    fallback = Path(tempfile.mkdtemp(prefix="railway_signal_rag_"))
    return fallback


def open_wal_sqlite(db_path: str | Path) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode and busy timeout."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
    except sqlite3.DatabaseError:
        conn.execute("PRAGMA journal_mode = DELETE;")
    return conn


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Write JSON atomically via sibling temp file, fsync, and os.replace."""
    path = Path(target_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def read_json_file(path: str | Path) -> Any:
    """Read UTF-8 (with optional BOM) JSON file."""
    raw = Path(path).read_text(encoding="utf-8-sig")
    return json.loads(raw)


def stable_sha256(payload: Any) -> str:
    """Compute canonical SHA-256 hex digest over deterministic JSON serialization."""
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
