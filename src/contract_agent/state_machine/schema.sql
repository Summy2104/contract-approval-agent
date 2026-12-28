-- Contract Approval Agent v2 - SQLite (WAL) ACID State Machine Schema (v0.1)
-- Enforced PRAGMAs on every connection:
--   PRAGMA journal_mode = WAL;
--   PRAGMA synchronous = FULL;
--   PRAGMA foreign_keys = ON;
--   PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    state TEXT NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 1 CHECK (epoch >= 1),
    doc_revision INTEGER NOT NULL DEFAULT 0 CHECK (doc_revision >= 0),
    doc_bundle_hash TEXT,
    paused_from_state TEXT,
    needs_reingest INTEGER NOT NULL DEFAULT 0 CHECK (needs_reingest IN (0, 1)),
    cancel_reason TEXT,
    approved_by TEXT,
    approved_at TEXT,
    approval_comment TEXT,
    rejection_reason TEXT,
    signing_external_ref TEXT,
    archive_ref TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(case_id) ON DELETE CASCADE,
    doc_role TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
    version INTEGER NOT NULL CHECK (version >= 1),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    registered_by TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    UNIQUE(case_id, doc_role, version)
);

-- Guarantees at most one active document per (case_id, doc_role) at the DB layer.
CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_one_active_per_role
    ON documents(case_id, doc_role)
    WHERE is_active = 1;

CREATE INDEX IF NOT EXISTS idx_documents_case_active
    ON documents(case_id, is_active, doc_role);

CREATE TABLE IF NOT EXISTS subtasks (
    subtask_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(case_id) ON DELETE CASCADE,
    task_type TEXT NOT NULL,
    status TEXT NOT NULL,
    epoch INTEGER NOT NULL CHECK (epoch >= 1),
    doc_bundle_hash TEXT NOT NULL,
    required INTEGER NOT NULL DEFAULT 1 CHECK (required IN (0, 1)),
    is_valid INTEGER NOT NULL DEFAULT 1 CHECK (is_valid IN (0, 1)),
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    invalidation_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_subtasks_case_status
    ON subtasks(case_id, status);

CREATE INDEX IF NOT EXISTS idx_subtasks_case_bundle
    ON subtasks(case_id, doc_bundle_hash, is_valid);

CREATE TABLE IF NOT EXISTS audit_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(case_id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    from_state TEXT,
    to_state TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_events_case_id
    ON audit_events(case_id, event_id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    case_id TEXT,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_idempotency_case_id
    ON idempotency_keys(case_id);
