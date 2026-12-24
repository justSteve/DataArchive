-- Migration: 005_add_scan_gaps
-- Description: Add scan_gaps: every folder or file a scan did not read, by name
-- Created: 2026-12-24
-- Bead: da-rnq (F5, F10)
--
-- The catalog must say what it does not cover. kind is one of:
--   not-walked      OS folder left out on purpose (Windows, System Volume Information, ...)
--   link            junction or directory symlink, not followed
--   unreadable-dir  the folder could not be opened
--   stat-failed     the file could not be read at all; it has no row in files
--   hash-failed     the file is in files but could not be read for its hash

CREATE TABLE IF NOT EXISTS scan_gaps (
    gap_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    detail TEXT,
    FOREIGN KEY (scan_id) REFERENCES scans(scan_id)
);
CREATE INDEX IF NOT EXISTS idx_scan_gaps_scan ON scan_gaps(scan_id, kind);

INSERT OR IGNORE INTO schema_migrations (migration_id, applied_at, description)
VALUES ('005_add_scan_gaps', datetime('now'), 'Add scan_gaps: every folder or file a scan did not read, by name');
