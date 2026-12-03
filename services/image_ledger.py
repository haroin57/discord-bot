"""Channel-partitioned, content-addressed image history ledger (ADR-0058, #107).

Images the bot has seen are kept under
``STATE_DIR/image_store/<channel_id>/<sha256>.<ext>`` with a SQLite index
(``STATE_DIR/image_ledger.sqlite``) so a later turn — or a later session —
can reopen "さっきの写真" instead of only seeing a filename.

Invariants:

- **Partitioned by channel.** Rows and files live under one ``channel_id``;
  DM and guild ledgers never share a directory or a lookup.
- **No row without a file.** Files are written (atomically) before their row
  is inserted, rows are deleted before their file is unlinked, and readers
  prune any dangling row they encounter instead of handing out a dead path.
  Readers do not take the ingest lock (SQLite WAL plus that ordering is
  enough), so a lookup never waits behind an in-flight ingest's fsync.
- **Sanitized at rest.** Every stored image is decoded and re-encoded from
  raw pixels, so EXIF (incl. GPS), XMP, ICC and text chunks never reach disk.
- **Never deletes by default.** ``IMAGE_LEDGER_RETENTION_DAYS=0`` keeps
  everything; the disk guard (``IMAGE_LEDGER_MIN_FREE_BYTES``) stops new
  writes instead of evicting old ones.

All functions here are synchronous and filesystem/SQLite bound; async callers
wrap them in ``asyncio.to_thread``.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

import config

log = logging.getLogger(__name__)

STORE_DIRNAME = "image_store"
DB_FILENAME = "image_ledger.sqlite"
TRUST_ADMIN = "admin"
TRUST_UNTRUSTED = "untrusted"
SHORT_ID_LEN = 8

_lock = threading.RLock()
_last_disk_warning = 0.0
_last_size_log = 0.0
_DISK_WARNING_INTERVAL_S = 3600.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS image_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    attachment_id TEXT NOT NULL,
    author_id INTEGER,
    author_name TEXT,
    trust TEXT NOT NULL CHECK (trust IN ('admin', 'untrusted')),
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    path TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_read_at TEXT,
    caption TEXT,
    caption_model TEXT,
    UNIQUE (channel_id, message_id, attachment_id)
);
CREATE INDEX IF NOT EXISTS idx_image_ledger_channel_created
    ON image_ledger(channel_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_image_ledger_channel_sha
    ON image_ledger(channel_id, sha256);
CREATE INDEX IF NOT EXISTS idx_image_ledger_channel_message
    ON image_ledger(channel_id, message_id);
"""

# Output format per decoded source format. Static GIFs become PNG (lossless,
# no palette metadata); everything else keeps its family.
_OUTPUT_FORMAT = {"JPEG": "JPEG", "MPO": "JPEG", "PNG": "PNG", "WEBP": "WEBP", "GIF": "PNG"}
_EXTENSION = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}
_SHA_RE = re.compile(r"^[0-9a-f]{6,64}$")


@dataclass(frozen=True)
class LedgerImage:
    channel_id: int
    message_id: int
    attachment_id: str
    author_id: int | None
    author_name: str
    trust: str
    filename: str
    sha256: str
    path: str
    width: int | None
    height: int | None
    bytes: int
    created_at: str
    last_read_at: str | None
    caption: str | None
    caption_model: str | None

    @property
    def short_id(self) -> str:
        return self.sha256[:SHORT_ID_LEN]

    @property
    def trusted(self) -> bool:
        return self.trust == TRUST_ADMIN


# ---------------------------------------------------------------------------
# Configuration accessors (read lazily so tests can monkeypatch ``config``)
# ---------------------------------------------------------------------------
def enabled() -> bool:
    return bool(getattr(config, "IMAGE_LEDGER_ENABLED", True))


def store_root() -> Path:
    return Path(config.STATE_DIR) / STORE_DIRNAME


def db_path() -> Path:
    return Path(config.STATE_DIR) / DB_FILENAME


def trust_for(author_id: int | None) -> str:
    return TRUST_ADMIN if author_id in config.ADMIN_USER_IDS else TRUST_UNTRUSTED


def should_ingest(author_id: int | None) -> bool:
    """Ingest-scope rule shared by triggering and mention-less images."""
    if not enabled():
        return False
    scope = str(getattr(config, "IMAGE_LEDGER_INGEST_SCOPE", "admin"))
    if scope == "all":
        return True
    return author_id in config.ADMIN_USER_IDS


def _valid_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# ---------------------------------------------------------------------------
# Path predicates
# ---------------------------------------------------------------------------
def _is_under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def is_ledger_path(path: str) -> bool:
    """True when ``path`` resolves inside the image store."""
    try:
        return _is_under(os.path.realpath(path), os.path.realpath(store_root()))
    except (OSError, ValueError):
        return False


def channel_dir(channel_id: int) -> Path:
    if not _valid_id(channel_id):
        raise ValueError(f"invalid channel_id: {channel_id!r}")
    return store_root() / str(channel_id)


def path_in_channel(path: str, channel_id: int) -> bool:
    """True when ``path`` resolves inside ``image_store/<channel_id>/``."""
    if not _valid_id(channel_id):
        return False
    try:
        return _is_under(
            os.path.realpath(path), os.path.realpath(channel_dir(channel_id))
        )
    except (OSError, ValueError):
        return False


def restricted_path_allowed(path: str, channel_id: int) -> bool:
    """Visibility gate for non-admin sessions.

    A restricted caller may open a ledger file only if it belongs to the
    current channel's partition AND at least one non-admin author posted
    those exact bytes there (admin-authored images stay hidden from
    non-admins, mirroring ``_should_include_msg``).
    """
    if not path_in_channel(path, channel_id):
        return False
    real = os.path.realpath(path)
    if not os.path.isfile(real) or not db_path().exists():
        return False
    with _db() as conn:
        row = conn.execute(
            "SELECT 1 FROM image_ledger WHERE channel_id=? AND path=? AND trust=? LIMIT 1",
            (channel_id, real, TRUST_UNTRUSTED),
        ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------
_initialized_dbs: set[str] = set()


def _connect() -> sqlite3.Connection:
    path = db_path()
    first_use = str(path) not in _initialized_dbs or not path.exists()
    if first_use:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    if first_use:
        # Schema/WAL/permissions once per process and path: the lookup runs
        # per history image while formatting context.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        for name in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
            try:
                os.chmod(name, 0o600)
            except FileNotFoundError:
                pass
        _initialized_dbs.add(str(path))
    return conn


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    """Connection scope that commits on success and always closes."""
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _row_to_image(row: sqlite3.Row) -> LedgerImage:
    return LedgerImage(
        channel_id=int(row["channel_id"]),
        message_id=int(row["message_id"]),
        attachment_id=str(row["attachment_id"]),
        author_id=row["author_id"],
        author_name=row["author_name"] or "",
        trust=row["trust"],
        filename=row["filename"],
        sha256=row["sha256"],
        path=row["path"],
        width=row["width"],
        height=row["height"],
        bytes=int(row["bytes"]),
        created_at=row["created_at"],
        last_read_at=row["last_read_at"],
        caption=row["caption"],
        caption_model=row["caption_model"],
    )


def _prune_missing(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[LedgerImage]:
    """Drop rows whose file vanished (manual rm, disk restore) and log it."""
    images: list[LedgerImage] = []
    dangling: list[int] = []
    for row in rows:
        if os.path.isfile(row["path"]):
            images.append(_row_to_image(row))
        else:
            dangling.append(int(row["id"]))
    if dangling:
        log.warning(
            "image_ledger: pruning %d row(s) whose file is missing", len(dangling)
        )
        conn.executemany("DELETE FROM image_ledger WHERE id=?", [(i,) for i in dangling])
        conn.commit()
    return images


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Sanitize (EXIF/GPS strip + re-encode)
# ---------------------------------------------------------------------------
def sanitize_image(data: bytes) -> tuple[bytes, str, int, int]:
    """Decode ``data`` and re-encode it from raw pixels.

    Returns ``(clean_bytes, extension, width, height)``. The output image is
    rebuilt with ``Image.frombytes`` so no metadata block (EXIF/GPS, XMP,
    ICC, PNG text, JPEG comments) can survive. Orientation is applied to the
    pixels first so dropping EXIF does not rotate the picture.
    """
    from PIL import Image, ImageOps, ImageSequence

    from utils.render_store import image_validation_lock

    with image_validation_lock, warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as source:
            source_format = (source.format or "").upper()
            if source_format not in _OUTPUT_FORMAT:
                raise ValueError(f"unsupported image format: {source_format!r}")
            frames = int(getattr(source, "n_frames", 1) or 1)
            out = io.BytesIO()
            if source_format == "GIF" and frames > 1:
                clean_frames = []
                durations = []
                for frame in ImageSequence.Iterator(source):
                    rgba = frame.convert("RGBA")
                    clean_frames.append(Image.frombytes("RGBA", rgba.size, rgba.tobytes()))
                    durations.append(int(frame.info.get("duration", 100) or 100))
                width, height = clean_frames[0].size
                clean_frames[0].save(
                    out,
                    format="GIF",
                    save_all=True,
                    append_images=clean_frames[1:],
                    duration=durations,
                    loop=0,
                    disposal=2,
                )
                return out.getvalue(), ".gif", width, height

            oriented = ImageOps.exif_transpose(source) or source
            has_alpha = oriented.mode in ("RGBA", "LA", "PA") or (
                oriented.mode == "P" and "transparency" in oriented.info
            )
            output_format = _OUTPUT_FORMAT[source_format]
            if output_format == "JPEG" or not has_alpha:
                mode = "RGB"
            else:
                mode = "RGBA"
            converted = oriented.convert(mode)
            clean = Image.frombytes(mode, converted.size, converted.tobytes())
            width, height = clean.size
            if output_format == "JPEG":
                clean.save(out, format="JPEG", quality=90, optimize=True)
            elif output_format == "WEBP":
                clean.save(out, format="WEBP", quality=90)
            else:
                clean.save(out, format="PNG", optimize=True)
            return out.getvalue(), _EXTENSION[output_format], width, height


# ---------------------------------------------------------------------------
# Disk guard + size observability
# ---------------------------------------------------------------------------
def _free_bytes() -> int:
    probe = store_root()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def disk_guard_allows() -> bool:
    """False (and a WARNING at most once per hour) when free space is low."""
    global _last_disk_warning
    minimum = int(getattr(config, "IMAGE_LEDGER_MIN_FREE_BYTES", 0) or 0)
    if minimum <= 0:
        return True
    try:
        free = _free_bytes()
    except OSError as exc:
        log.warning("image_ledger: disk_usage failed (%s); skipping store", exc)
        return False
    if free >= minimum:
        return True
    now = time.monotonic()
    if not _last_disk_warning or now - _last_disk_warning >= _DISK_WARNING_INTERVAL_S:
        _last_disk_warning = now
        log.warning(
            "image_ledger: skipped-for-disk free=%d bytes < min=%d bytes; "
            "new images are not stored (replies continue)",
            free,
            minimum,
        )
    return False


def store_stats() -> dict[str, int]:
    """Total distinct files / bytes in the store (from the index)."""
    if not db_path().exists():
        return {"files": 0, "bytes": 0, "rows": 0}
    with _db() as conn:
        files, total = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM "
            "(SELECT DISTINCT channel_id, sha256, bytes FROM image_ledger)"
        ).fetchone()
        rows = conn.execute("SELECT COUNT(*) FROM image_ledger").fetchone()[0]
    return {"files": int(files), "bytes": int(total), "rows": int(rows)}


def maybe_log_store_size(*, force: bool = False) -> None:
    global _last_size_log
    interval = float(getattr(config, "IMAGE_LEDGER_SIZE_LOG_INTERVAL_S", 3600) or 0)
    now = time.monotonic()
    if not force and _last_size_log and now - _last_size_log < interval:
        return
    _last_size_log = now
    try:
        stats = store_stats()
    except (OSError, sqlite3.Error) as exc:
        log.warning("image_ledger: store size probe failed: %s", exc)
        return
    log.info(
        "image_ledger: store size files=%d bytes=%d rows=%d",
        stats["files"],
        stats["bytes"],
        stats["rows"],
    )


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------
def _write_atomic(destination: Path, data: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=".ingest.", suffix=".part", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, destination)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def lookup_attachment(
    channel_id: int, message_id: int, attachment_id: object
) -> LedgerImage | None:
    """Ledger row for one Discord attachment, or None (also when disabled)."""
    if not enabled() or not _valid_id(channel_id) or not _valid_id(message_id):
        return None
    if not db_path().exists():
        return None
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM image_ledger WHERE channel_id=? AND message_id=? "
            "AND attachment_id=?",
            (channel_id, message_id, str(attachment_id)),
        ).fetchall()
        images = _prune_missing(conn, rows)
    return images[0] if images else None


def lookup_many(
    channel_id: int, keys: Iterable[tuple[int, object]]
) -> dict[tuple[int, str], LedgerImage]:
    """Batch ``lookup_attachment`` for one channel: ``{(msg_id, att_id): row}``."""
    wanted = {(int(m), str(a)) for m, a in keys if _valid_id(m)}
    if not enabled() or not wanted or not _valid_id(channel_id):
        return {}
    if not db_path().exists():
        return {}
    message_ids = sorted({m for m, _ in wanted})
    found: dict[tuple[int, str], LedgerImage] = {}
    with _db() as conn:
        for start in range(0, len(message_ids), 500):
            chunk = message_ids[start : start + 500]
            rows = conn.execute(
                "SELECT * FROM image_ledger WHERE channel_id=? AND message_id IN ("
                + ",".join("?" * len(chunk))
                + ")",
                (channel_id, *chunk),
            ).fetchall()
            for image in _prune_missing(conn, rows):
                key = (image.message_id, image.attachment_id)
                if key in wanted:
                    found[key] = image
    return found


def ingest_bytes(
    data: bytes,
    *,
    channel_id: int,
    message_id: int,
    attachment_id: object,
    author_id: int | None,
    author_name: str = "",
    filename: str = "",
    created_at: str | None = None,
) -> LedgerImage | None:
    """Sanitize and store one image; return its ledger row.

    Returns None when the ledger is disabled, the author is out of scope, the
    disk guard trips, or the payload cannot be decoded. Never raises for
    those expected cases — callers fall back to the plain temp file.
    """
    if not should_ingest(author_id):
        return None
    if not _valid_id(channel_id) or not _valid_id(message_id):
        return None
    existing = lookup_attachment(channel_id, message_id, attachment_id)
    if existing is not None:
        log.info(
            "image_ledger: hit ch=%s msg=%s img#%s",
            channel_id,
            message_id,
            existing.short_id,
        )
        return existing
    if not disk_guard_allows():
        return None
    try:
        clean, extension, width, height = sanitize_image(data)
    except Exception as exc:
        log.warning(
            "image_ledger: rejected undecodable image ch=%s msg=%s (%s)",
            channel_id,
            message_id,
            exc,
        )
        return None
    sha = hashlib.sha256(clean).hexdigest()
    destination = channel_dir(channel_id) / f"{sha}{extension}"
    trust = trust_for(author_id)
    safe_name = os.path.basename(filename or "")[:200] or f"{attachment_id}{extension}"
    with _lock:
        wrote = False
        if not destination.is_file():
            _write_atomic(destination, clean)
            wrote = True
        try:
            with _db() as conn:
                prior = conn.execute(
                    "SELECT caption, caption_model FROM image_ledger "
                    "WHERE channel_id=? AND sha256=? AND caption IS NOT NULL LIMIT 1",
                    (channel_id, sha),
                ).fetchone()
                conn.execute(
                    "INSERT OR IGNORE INTO image_ledger (channel_id, message_id, "
                    "attachment_id, author_id, author_name, trust, filename, sha256, "
                    "path, width, height, bytes, created_at, caption, caption_model) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        channel_id,
                        message_id,
                        str(attachment_id),
                        author_id,
                        (author_name or "")[:100],
                        trust,
                        safe_name,
                        sha,
                        str(destination),
                        width,
                        height,
                        len(clean),
                        created_at or _now_iso(),
                        prior["caption"] if prior else None,
                        prior["caption_model"] if prior else None,
                    ),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM image_ledger WHERE channel_id=? AND message_id=? "
                    "AND attachment_id=?",
                    (channel_id, message_id, str(attachment_id)),
                ).fetchone()
        except BaseException:
            # Keep "no file without a reason": drop a file we just created if
            # the row never landed and nothing else references it.
            if wrote:
                _unlink_if_unreferenced(channel_id, sha, str(destination))
            raise
    log.info(
        "image_ledger: stored ch=%s msg=%s img#%s bytes=%d trust=%s dedup=%s",
        channel_id,
        message_id,
        sha[:SHORT_ID_LEN],
        len(clean),
        trust,
        not wrote,
    )
    maybe_log_store_size()
    return _row_to_image(row) if row is not None else None


def ingest_file(src_path: str, **kwargs) -> LedgerImage | None:
    """``ingest_bytes`` for a validated local download (e.g. ATTACHMENT_DIR)."""
    if not should_ingest(kwargs.get("author_id")):
        return None
    try:
        with open(src_path, "rb") as handle:
            data = handle.read(int(config.MAX_ATTACHMENT_BYTES) + 1)
    except OSError as exc:
        log.warning("image_ledger: cannot read %s (%s)", src_path, exc)
        return None
    if len(data) > int(config.MAX_ATTACHMENT_BYTES):
        return None
    return ingest_bytes(data, **kwargs)


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------
def recent_images(
    channel_id: int,
    *,
    limit: int,
    include_admin: bool,
) -> list[LedgerImage]:
    """Newest-first visible images of one channel (one row per file)."""
    if not enabled() or limit <= 0 or not _valid_id(channel_id):
        return []
    if not db_path().exists():
        return []
    trust_clause = "" if include_admin else " AND trust='untrusted'"
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM image_ledger WHERE channel_id=?"
            + trust_clause
            + " ORDER BY created_at DESC, id DESC LIMIT ?",
            (channel_id, max(limit * 4, limit)),
        ).fetchall()
        images = _prune_missing(conn, rows)
    seen: set[str] = set()
    unique: list[LedgerImage] = []
    for image in images:
        if image.sha256 in seen:
            continue
        seen.add(image.sha256)
        unique.append(image)
        if len(unique) >= limit:
            break
    return unique


def mark_read(channel_id: int, sha256: str) -> None:
    if not db_path().exists():
        return
    with _lock, _db() as conn:
        conn.execute(
            "UPDATE image_ledger SET last_read_at=? WHERE channel_id=? AND sha256=?",
            (_now_iso(), channel_id, sha256),
        )
        conn.commit()


def set_caption(channel_id: int, sha256: str, caption: str, model: str) -> int:
    """Cache a caption for every row sharing these bytes in this channel."""
    if not db_path().exists():
        return 0
    with _lock, _db() as conn:
        cursor = conn.execute(
            "UPDATE image_ledger SET caption=?, caption_model=? "
            "WHERE channel_id=? AND sha256=?",
            (caption, model, channel_id, sha256),
        )
        conn.commit()
        return int(cursor.rowcount or 0)


# ---------------------------------------------------------------------------
# Delete / GC
# ---------------------------------------------------------------------------
def _unlink_if_unreferenced(channel_id: int, sha256: str, path: str) -> bool:
    with _lock, _db() as conn:
        remaining = conn.execute(
            "SELECT 1 FROM image_ledger WHERE channel_id=? AND sha256=? LIMIT 1",
            (channel_id, sha256),
        ).fetchone()
    if remaining is not None:
        return False
    if not path_in_channel(path, channel_id):
        log.warning("image_ledger: refusing to unlink outside partition: %s", path)
        return False
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False


def _delete_rows(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[tuple[int, str, str]]:
    targets = [(int(r["channel_id"]), r["sha256"], r["path"]) for r in rows]
    ids = [(int(r["id"]),) for r in rows]
    conn.executemany("DELETE FROM image_ledger WHERE id=?", ids)
    conn.commit()
    return targets


def _finish_delete(targets: list[tuple[int, str, str]]) -> int:
    unlinked = 0
    for channel_id, sha, path in dict.fromkeys(targets):
        if _unlink_if_unreferenced(channel_id, sha, path):
            unlinked += 1
    return unlinked


def delete_images(
    channel_id: int,
    *,
    sha: str | None = None,
    message_id: int | None = None,
) -> int:
    """Admin delete by sha (full or ≥6-char prefix, ``img#`` ok) or message id.

    Scoped to one channel. Rows go first, then any file no longer referenced.
    Returns the number of rows removed.
    """
    if not _valid_id(channel_id) or not db_path().exists():
        return 0
    if sha is not None:
        needle = sha.strip().lower().removeprefix("img#")
        if not _SHA_RE.match(needle):
            raise ValueError("sha must be 6-64 hex characters")
        query = "SELECT * FROM image_ledger WHERE channel_id=? AND sha256 LIKE ?"
        params: tuple = (channel_id, needle + "%")
    elif message_id is not None:
        query = "SELECT * FROM image_ledger WHERE channel_id=? AND message_id=?"
        params = (channel_id, int(message_id))
    else:
        raise ValueError("sha or message_id is required")
    with _lock:
        with _db() as conn:
            rows = conn.execute(query, params).fetchall()
            if sha is not None and len({r["sha256"] for r in rows}) > 1:
                raise ValueError("sha prefix is ambiguous; use more characters")
            targets = _delete_rows(conn, rows)
        unlinked = _finish_delete(targets)
    log.info(
        "image_ledger: admin delete ch=%s rows=%d files=%d", channel_id, len(targets), unlinked
    )
    return len(targets)


def gc(*, retention_days: int | None = None, now: datetime | None = None) -> int:
    """Delete rows (and unreferenced files) older than the retention window.

    ``retention_days <= 0`` — the default — keeps everything forever and
    returns 0 without touching the store.
    """
    days = (
        int(getattr(config, "IMAGE_LEDGER_RETENTION_DAYS", 0) or 0)
        if retention_days is None
        else int(retention_days)
    )
    if days <= 0 or not db_path().exists():
        return 0
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat(
        timespec="seconds"
    )
    with _lock:
        with _db() as conn:
            rows = conn.execute(
                "SELECT * FROM image_ledger WHERE created_at < ?", (cutoff,)
            ).fetchall()
            targets = _delete_rows(conn, rows)
        unlinked = _finish_delete(targets)
    if targets:
        log.info("image_ledger: gc removed rows=%d files=%d", len(targets), unlinked)
    return len(targets)
