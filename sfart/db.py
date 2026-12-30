"""SQLite transactional state store and content-addressed blob storage."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Any, Iterator

from sfart.errors import IntegrityError, ValidationError

DB_FILENAME = "sfart.db"
BLOBS_DIRNAME = "blobs"

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    goal TEXT NOT NULL,
    status TEXT NOT NULL,
    max_reworks INTEGER NOT NULL CHECK (max_reworks >= 0),
    max_generations INTEGER NOT NULL CHECK (max_generations >= 0),
    baseline_relpath TEXT,
    baseline_file_sha256 TEXT,
    baseline_rgba_sha256 TEXT,
    baseline_width INTEGER,
    baseline_height INTEGER,
    edit_rect_json TEXT,
    references_json TEXT NOT NULL,
    requirements_json TEXT NOT NULL,
    neutral_questions_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    round_no INTEGER NOT NULL CHECK (round_no >= 1),
    is_active INTEGER NOT NULL CHECK (is_active IN (0, 1)),
    status TEXT NOT NULL,
    blob_relpath TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    rgba_sha256 TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    protected_checked INTEGER NOT NULL DEFAULT 0 CHECK (protected_checked IN (0, 1)),
    protected_total_pixels INTEGER,
    protected_changed_pixels INTEGER,
    inside_changed_pixels INTEGER,
    max_outside_delta INTEGER,
    outside_diff_bbox_json TEXT,
    adjudication_json TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(task_id, round_no)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_candidate_per_task
    ON candidates(task_id)
    WHERE is_active = 1;

CREATE TABLE IF NOT EXISTS review_packets (
    packet_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('2d', '3d_render')),
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    target_id TEXT NOT NULL,
    target_file_sha256 TEXT NOT NULL,
    target_rgba_sha256 TEXT NOT NULL,
    seat TEXT NOT NULL CHECK (seat IN ('A', 'B')),
    receipt_code TEXT NOT NULL UNIQUE,
    packet_sha256 TEXT NOT NULL,
    export_batch INTEGER NOT NULL CHECK (export_batch >= 1),
    status TEXT NOT NULL CHECK (status IN ('active', 'submitted', 'expired')),
    exported_seat_dir TEXT,
    exported_manifest_json TEXT,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_packet_per_seat
    ON review_packets(scope, target_id, seat)
    WHERE status IN ('active', 'submitted');

CREATE TABLE IF NOT EXISTS review_submissions (
    submission_id TEXT PRIMARY KEY,
    packet_id TEXT NOT NULL UNIQUE REFERENCES review_packets(packet_id),
    scope TEXT NOT NULL CHECK (scope IN ('2d', '3d_render')),
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    target_id TEXT NOT NULL,
    seat TEXT NOT NULL CHECK (seat IN ('A', 'B')),
    receipt_code TEXT NOT NULL UNIQUE,
    packet_sha256 TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('approve', 'reject', 'uncertain')),
    evidence_json TEXT NOT NULL,
    evidence_sufficient INTEGER NOT NULL CHECK (evidence_sufficient IN (0, 1)),
    evidence_issue TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    issues_json TEXT NOT NULL,
    reviewer_label TEXT NOT NULL DEFAULT '',
    submission_sha256 TEXT NOT NULL,
    is_demo_simulated INTEGER NOT NULL DEFAULT 0 CHECK (is_demo_simulated IN (0, 1)),
    submitted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signoffs (
    signoff_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    candidate_id TEXT NOT NULL UNIQUE REFERENCES candidates(candidate_id),
    candidate_file_sha256 TEXT NOT NULL,
    candidate_rgba_sha256 TEXT NOT NULL,
    signer TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    is_demo_simulated INTEGER NOT NULL DEFAULT 0 CHECK (is_demo_simulated IN (0, 1)),
    signed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
    delivered_file_sha256 TEXT NOT NULL,
    delivered_rgba_sha256 TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    delivered_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS generation_requests (
    request_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    idempotency_key TEXT NOT NULL,
    input_fingerprint TEXT NOT NULL,
    prompt TEXT NOT NULL,
    params_json TEXT NOT NULL,
    input_files_json TEXT NOT NULL,
    tool_hint TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('authorized', 'awaiting_artifact', 'received_verified', 'failed')),
    receipt_status TEXT,
    external_ref TEXT NOT NULL DEFAULT '',
    artifact_relpath TEXT,
    artifact_file_sha256 TEXT,
    artifact_rgba_sha256 TEXT,
    receipt_note TEXT NOT NULL DEFAULT '',
    receipt_sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(task_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS model_assets (
    model_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    blob_relpath TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    byte_length INTEGER NOT NULL CHECK (byte_length > 0),
    structure_status TEXT NOT NULL CHECK (structure_status IN ('valid_structure')),
    approval_status TEXT NOT NULL CHECK (approval_status IN (
        'awaiting_renders',
        'in_review',
        'needs_human_check',
        'needs_revision',
        'ready_for_signoff',
        'signed_off'
    )),
    summary_json TEXT NOT NULL,
    unverified_items_json TEXT NOT NULL,
    signoff_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_renders (
    render_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL REFERENCES model_assets(model_id),
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    view_name TEXT NOT NULL,
    round_no INTEGER NOT NULL CHECK (round_no >= 1),
    is_active INTEGER NOT NULL CHECK (is_active IN (0, 1)),
    status TEXT NOT NULL CHECK (status IN (
        'registered',
        'in_review',
        'needs_human_check',
        'rejected',
        'approved_for_signoff',
        'superseded'
    )),
    blob_relpath TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    rgba_sha256 TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    adjudication_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(model_id, view_name, round_no)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_render_per_view
    ON model_renders(model_id, view_name)
    WHERE is_active = 1;
"""


def utc_now() -> str:
    """Return an ISO-8601 UTC timestamp with second precision."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(data: Any) -> str:
    """Serialize data to deterministic compact UTF-8 JSON."""
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hexadecimal SHA-256 of bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_json(data: Any) -> str:
    """Return SHA-256 hex digest of canonical JSON representation."""
    return sha256_bytes(canonical_json(data).encode("utf-8"))


def sha256_file(path: Path) -> str:
    """Compute SHA-256 of a file using streaming reads."""
    if not path.is_file():
        raise IntegrityError("file_missing", f"Expected file does not exist: {path.name}")
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        raise IntegrityError(
            "file_unreadable",
            f"Unable to read file {path.name}: {exc.strerror or type(exc).__name__}",
        ) from exc
    return digest.hexdigest()


def validate_identifier(value: str, label: str) -> str:
    """Validate a safe identifier (no path separators or whitespace)."""
    cleaned = value.strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise ValidationError(
            "invalid_identifier",
            f"Invalid {label}: must be 1-64 characters of [A-Za-z0-9._-] starting with alphanumeric.",
            {"field": label},
        )
    return cleaned


def new_id(prefix: str) -> str:
    """Generate a short random identifier with a readable prefix."""
    return f"{prefix}-{secrets.token_hex(6)}"


class WorkspaceStore:
    """Manages SQLite transactions and content-addressed blobs inside a workspace."""

    def __init__(self, workspace: Path, *, workspace_arg: str | None = None) -> None:
        self.workspace_arg = workspace_arg if workspace_arg is not None else str(workspace)
        self.root = Path(workspace).resolve()
        self.db_path = self.root / DB_FILENAME
        self.blobs_dir = self.root / BLOBS_DIRNAME
        self._initialized = False

    def ensure_initialized(self) -> None:
        """Create workspace directories and initialize/migrate SQLite schema."""
        if self._initialized and self.db_path.is_file():
            self.blobs_dir.mkdir(parents=True, exist_ok=True)
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        conn = self._open_connection()
        try:
            conn.executescript(SCHEMA_SQL)
            packet_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(review_packets)").fetchall()
            }
            if "exported_seat_dir" not in packet_cols:
                conn.execute("ALTER TABLE review_packets ADD COLUMN exported_seat_dir TEXT")
            if "exported_manifest_json" not in packet_cols:
                conn.execute("ALTER TABLE review_packets ADD COLUMN exported_manifest_json TEXT")
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', '2')"
            )
            conn.execute(
                "UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'"
            )
            conn.commit()
            self._initialized = True
        finally:
            conn.close()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute a write operation inside an atomic BEGIN IMMEDIATE transaction."""
        self.ensure_initialized()
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only query context (initializes empty schema if needed)."""
        self.ensure_initialized()
        conn = self._open_connection()
        try:
            yield conn
        finally:
            conn.close()

    def store_verified_bytes(
        self,
        raw_bytes: bytes,
        ext: str,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[str, str]:
        """Write already-verified raw bytes into content-addressed blobs/ and verify disk copy.

        Returns `(relative_posix_path, file_sha256)`.
        """
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        clean_ext = ext.lstrip(".").lower()
        if not clean_ext.isalnum():
            raise ValidationError("invalid_extension", f"Unsupported blob extension: {ext}")

        source_sha = sha256_bytes(raw_bytes)
        if expected_sha256 is not None and source_sha != expected_sha256:
            raise IntegrityError(
                "source_file_changed",
                "Source artifact digest changed between verification and storage; aborting.",
                {"expected_sha256": expected_sha256, "actual_sha256": source_sha},
            )

        rel_posix = f"{BLOBS_DIRNAME}/{source_sha[:2]}/{source_sha}.{clean_ext}"
        dest_path = self.resolve_blob_path(rel_posix)
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        if dest_path.exists():
            existing_sha = sha256_file(dest_path)
            if existing_sha != source_sha:
                raise IntegrityError(
                    "blob_corruption_detected",
                    f"Stored blob hash mismatch at {rel_posix}; refusing to overwrite corrupted blob.",
                    {"expected_sha256": source_sha, "actual_sha256": existing_sha},
                )
            return rel_posix, source_sha

        tmp_name = f".tmp-{source_sha[:12]}-{secrets.token_hex(4)}.{clean_ext}"
        tmp_path = dest_path.parent / tmp_name
        try:
            tmp_path.write_bytes(raw_bytes)
            copied_sha = sha256_file(tmp_path)
            if copied_sha != source_sha:
                raise IntegrityError(
                    "input_copy_verification_failed",
                    "Written blob checksum did not match verified input bytes.",
                    {"expected_sha256": source_sha, "copied_sha256": copied_sha},
                )
            os.replace(tmp_path, dest_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        final_sha = sha256_file(dest_path)
        if final_sha != source_sha:
            raise IntegrityError(
                "blob_verification_failed",
                f"Post-commit blob checksum verification failed for {rel_posix}.",
                {"expected_sha256": source_sha, "actual_sha256": final_sha},
            )
        return rel_posix, source_sha

    def store_verified_blob(
        self,
        source_path: Path,
        ext: str,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[str, str]:
        """Read source_path into memory, verify expected_sha256 if given, and store in blobs/.

        Returns `(relative_posix_path, file_sha256)`.
        """
        if not source_path.is_file():
            raise ValidationError("input_file_missing", f"Input file not found: {source_path.name}")
        try:
            raw_bytes = source_path.read_bytes()
        except OSError as exc:
            raise ValidationError(
                "input_file_unreadable",
                f"Unable to read input file {source_path.name}: {exc.strerror or type(exc).__name__}",
            ) from exc
        return self.store_verified_bytes(raw_bytes, ext, expected_sha256=expected_sha256)

    def resolve_blob_path(self, rel_posix: str) -> Path:
        """Safely resolve a workspace-relative blob path and guard against traversal."""
        if not rel_posix or rel_posix.startswith("/") or ".." in Path(rel_posix).parts:
            raise IntegrityError("invalid_blob_path", "Refusing unsafe relative blob path.")
        candidate = (self.root / rel_posix).resolve()
        blobs_root = self.blobs_dir.resolve()
        try:
            candidate.relative_to(blobs_root)
        except ValueError as exc:
            raise IntegrityError(
                "blob_path_escape",
                "Blob path escaped workspace blobs directory.",
            ) from exc
        return candidate

    def verify_blob(self, rel_posix: str, expected_sha256: str) -> Path:
        """Verify that a stored blob exists and matches expected_sha256."""
        blob_path = self.resolve_blob_path(rel_posix)
        if not blob_path.is_file():
            raise IntegrityError(
                "stored_blob_missing",
                f"Stored verified artifact is missing: {rel_posix}",
                {"relpath": rel_posix},
            )
        actual_sha = sha256_file(blob_path)
        if actual_sha != expected_sha256:
            raise IntegrityError(
                "stored_blob_tampered",
                f"Stored artifact checksum mismatch for {rel_posix}.",
                {
                    "relpath": rel_posix,
                    "expected_sha256": expected_sha256,
                    "actual_sha256": actual_sha,
                },
            )
        return blob_path
