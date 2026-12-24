"""SQLite storage for the dispatch service. One connection per actor."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

MIGRATIONS = Path(__file__).with_name("migrations")


def _authorize(action, table, column, database, source):
    # Only the two audit triggers may append to the event stream.
    if action == sqlite3.SQLITE_INSERT and table == "notification_events":
        if source not in {"audit_creation", "audit_transition"}:
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@contextmanager
def connect(path, actor):
    """Use a trusted application or worker identity, never a request field."""
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("an actor is required")
    db = sqlite3.connect(path, timeout=5, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        db.create_function("audit_actor", 0, lambda: actor.strip())
        db.set_authorizer(_authorize)
        yield db
    finally:
        db.close()


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def migrate(db, directory=MIGRATIONS):
    """Apply ordered SQL files atomically and reject modified migration history."""
    files = sorted(directory.glob("[0-9]*.sql"))
    if not files:
        raise RuntimeError("missing migrations")
    applied = []
    with transaction(db):
        db.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            name TEXT PRIMARY KEY, checksum TEXT NOT NULL,
            applied_at INTEGER NOT NULL DEFAULT (unixepoch())
        ) STRICT""")
        history = [tuple(r) for r in db.execute(
            "SELECT name, checksum FROM schema_migrations ORDER BY name"
        )]
        scripts = [(f.name, f.read_text(encoding="utf-8")) for f in files]
        manifest = [(name, hashlib.sha256(sql.encode()).hexdigest()) for name, sql in scripts]
        if history != manifest[:len(history)]:
            raise RuntimeError("migration history differs from disk")
        for index in range(len(history), len(files)):
            name, sql = scripts[index]
            # executescript() may implicitly commit. Preserve the transaction,
            # including trigger bodies with multiple internal semicolons.
            statement = ""
            for char in sql:
                statement += char
                if char == ";" and sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            if statement.strip():
                raise ValueError(f"incomplete SQL in {name}")
            db.execute("INSERT INTO schema_migrations(name,checksum) VALUES (?,?)",
                       manifest[index])
            applied.append(name)
    return applied


def publish(db, name, channel, version, body):
    return db.execute(
        "INSERT INTO templates(name,channel,version,body) VALUES (?,?,?,?)",
        (name, channel, version, body)
    ).lastrowid


def enqueue(db, template_id, channel, recipient, variables, max_attempts=5):
    job_id = str(uuid4())
    db.execute("""INSERT INTO notifications
        (id,template_id,channel,recipient,variables,max_attempts)
        VALUES (?,?,?,?,?,?)""", (job_id, template_id, channel, recipient,
                                  json.dumps(variables, allow_nan=False), max_attempts))
    return job_id


def history(db, job_id):
    rows = db.execute("""SELECT occurred_at,actor,previous_state,new_state
        FROM notification_events WHERE notification_id=? ORDER BY sequence""", (job_id,))
    return [
        dict(time=r["occurred_at"], actor=r["actor"],
             previous=json.loads(r["previous_state"]) if r["previous_state"] else None,
             current=json.loads(r["new_state"]))
        for r in rows
    ]


def template_version(db, name, channel, version):
    return db.execute(
        "SELECT * FROM templates WHERE name=? AND channel=? AND version=?",
        (name, channel, version),
    ).fetchone()


def template_page(db, *, name, channel, page, page_size):
    filters = []
    params = []
    if name is not None:
        filters.append("name=?")
        params.append(name)
    if channel is not None:
        filters.append("channel=?")
        params.append(channel)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    # Read both queries from one snapshot. Published template IDs only grow.
    db.execute("BEGIN")
    with db:
        total = db.execute("SELECT count(*) FROM templates" + where, params).fetchone()[0]
        rows = db.execute(
            "SELECT * FROM templates" + where + " ORDER BY id ASC LIMIT ? OFFSET ?",
            (*params, page_size, (page - 1) * page_size),
        ).fetchall()
    return rows, total


# Public status queries deliberately omit recipient addresses and template values.
_STATUS_COLUMNS = """id AS job_id, template_id, channel, status, attempts,
                     max_attempts, created_at, available_at, error_code"""


def notification_status(db, job_id):
    return db.execute(
        f"SELECT {_STATUS_COLUMNS} FROM notifications WHERE id=?", (job_id,)
    ).fetchone()


def notification_page(db, *, channel, status, page, page_size):
    filters = []
    params = []
    if channel is not None:
        filters.append("channel=?")
        params.append(channel)
    if status is not None:
        filters.append("status=?")
        params.append(status)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    # Count and page must describe the same snapshot even while a worker is active.
    db.execute("BEGIN")
    with db:
        total = db.execute("SELECT count(*) FROM notifications" + where, params).fetchone()[0]
        rows = db.execute(
            f"SELECT {_STATUS_COLUMNS} FROM notifications" + where
            + " ORDER BY created_at DESC, id ASC LIMIT ? OFFSET ?",
            (*params, page_size, (page - 1) * page_size),
        ).fetchall()
    return rows, total
