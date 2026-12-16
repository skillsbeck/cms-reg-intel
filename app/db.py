"""SQLite schema and connection helper."""
import os
import sqlite3
from datetime import datetime, timezone

DATA_DIR = os.environ.get("CRIA_DATA", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data"))
DB_PATH = os.path.join(DATA_DIR, "cria.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id              INTEGER PRIMARY KEY,
    series          TEXT NOT NULL,          -- groups versions of the same publication line
    family          TEXT NOT NULL,          -- rate_notice | model_software | hpms_memo | manual_radv
    payment_year    INTEGER,
    title           TEXT NOT NULL,
    version_label   TEXT NOT NULL,          -- e.g. 'Advance Notice', 'Rate Announcement', 'Initial'
    version_no      INTEGER NOT NULL DEFAULT 1,  -- bumps when the same version_label is re-issued with new content
    issued_status   TEXT NOT NULL,          -- as published: advance | final | memo | draft
    superseded_by   INTEGER REFERENCES documents(id),
    source_url      TEXT NOT NULL,
    member_path     TEXT,                   -- path inside a zip ('a.zip!b.docx'), if any
    published_date  TEXT,
    sha256          TEXT NOT NULL,
    local_path      TEXT NOT NULL,
    file_type       TEXT NOT NULL,          -- pdf | docx
    page_count      INTEGER,
    ingested_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS passages (
    id      INTEGER PRIMARY KEY,
    doc_id  INTEGER NOT NULL REFERENCES documents(id),
    page    INTEGER,                        -- PDF page (1-based); NULL for docx
    loc     TEXT NOT NULL,                  -- display location: 'p. 37' or 'para 12-18'
    text    TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(
    text, content='passages', content_rowid='id', tokenize='porter unicode61'
);
CREATE TABLE IF NOT EXISTS findings (
    id                INTEGER PRIMARY KEY,
    title             TEXT NOT NULL,
    question          TEXT,
    status            TEXT NOT NULL,        -- draft | submitted | rejected | approved
    effective_date    TEXT,
    applicability     TEXT,
    impact_area       TEXT,
    severity          TEXT,
    requirement_text  TEXT,                 -- analyst interpretation (labelled as such, never mixed with quotes)
    analyst           TEXT NOT NULL,
    reviewer          TEXT,
    created_at        TEXT NOT NULL,
    submitted_at      TEXT,
    decided_at        TEXT,
    approved_at       TEXT,
    reject_reason     TEXT,
    rework_count      INTEGER NOT NULL DEFAULT 0,
    omission_flag     INTEGER,              -- reviewer: material omission found? (latest decision)
    omission_note     TEXT,
    ai_assisted       INTEGER NOT NULL DEFAULT 0  -- requirement text started from an AI chat answer
);
CREATE TABLE IF NOT EXISTS citations (
    id          INTEGER PRIMARY KEY,
    finding_id  INTEGER NOT NULL REFERENCES findings(id),
    passage_id  INTEGER NOT NULL REFERENCES passages(id),
    quote       TEXT NOT NULL,              -- must be a verbatim substring of passages.text
    position    INTEGER NOT NULL,
    correct     INTEGER                     -- reviewer mark: 1 correct, 0 incorrect, NULL unreviewed
);
CREATE TABLE IF NOT EXISTS decisions (     -- one row per reviewer decision, for metrics history
    id               INTEGER PRIMARY KEY,
    finding_id       INTEGER NOT NULL REFERENCES findings(id),
    decision         TEXT NOT NULL,         -- approved | rejected
    reviewer         TEXT NOT NULL,
    at               TEXT NOT NULL,
    citations_total  INTEGER NOT NULL,
    citations_correct INTEGER NOT NULL,
    omission_flag    INTEGER NOT NULL,
    reason           TEXT
);
CREATE TABLE IF NOT EXISTS chats (
    id                 INTEGER PRIMARY KEY,
    user               TEXT NOT NULL,
    title              TEXT NOT NULL,
    payment_year       INTEGER,
    family             TEXT,
    include_superseded INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_turns (     -- AI-written answers; never part of a finding's evidence summary
    id            INTEGER PRIMARY KEY,
    chat_id       INTEGER NOT NULL REFERENCES chats(id),
    question      TEXT NOT NULL,
    answer_json   TEXT NOT NULL,            -- [{text, cites: [{n, pid, quote}]}]
    sources_json  TEXT NOT NULL,            -- passages sent to the model, numbered as cited
    model         TEXT,
    stop_reason   TEXT,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id          INTEGER PRIMARY KEY,
    finding_id  INTEGER,
    at          TEXT NOT NULL,
    user        TEXT NOT NULL,
    role        TEXT NOT NULL,
    action      TEXT NOT NULL,
    from_status TEXT,
    to_status   TEXT,
    detail      TEXT
);
"""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path=None):
    path = path or DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(findings)")}
    if "ai_assisted" not in cols:  # databases built before chat answers
        con.execute("ALTER TABLE findings ADD COLUMN ai_assisted INTEGER NOT NULL DEFAULT 0")
        con.commit()
    return con


def effective_status(row):
    """Status shown to users: superseded wins over the as-issued status."""
    return "superseded" if row["superseded_by"] else row["issued_status"]


def audit(con, finding_id, user, role, action, from_status=None, to_status=None, detail=None):
    con.execute(
        "INSERT INTO audit(finding_id, at, user, role, action, from_status, to_status, detail) VALUES (?,?,?,?,?,?,?,?)",
        (finding_id, now(), user, role, action, from_status, to_status, detail),
    )
