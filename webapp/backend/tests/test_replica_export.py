"""What the main library answers a mirror: GET /api/replica/state, /export,
/blob/{hash} and /file/{kind}/{name} (routers/replica.py, replica.py).

Held here: the answers are not there without the secret; what crosses is the
replicated tables' named columns and nothing else of the database; a digest
moves with a replicated value and not with a host's own; a vault file, a cover
or an avatar is sent only where the catalogue names it; and every table and
column of the schema is classified in replica.py.
"""
from __future__ import annotations

import gzip
import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import replica

SECRET = "s" * 40
AUTH = {"Authorization": "Bearer " + SECRET}
H1 = "a" * 128
H2 = "b" * 128
H3 = "c" * 128
BACKEND = Path(__file__).resolve().parent.parent


@pytest.fixture
def src(app_ctx, monkeypatch, tmp_path):
    """A main library: the app, its secret set, its files under tmp_path."""
    helpers, _captured, TestSession = app_ctx
    main = helpers["main"]
    data = tmp_path / ".data"
    covers = data / "covers"
    avatars = data / "avatars"
    covers.mkdir(parents=True)
    avatars.mkdir()
    monkeypatch.setattr(main, "BOOKS_DIR", str(tmp_path))
    monkeypatch.setattr(main, "DATA_DIR", str(data))
    monkeypatch.setattr(main, "COVERS_DIR", str(covers))
    monkeypatch.setattr(main, "AVATAR_DIR", str(avatars))
    monkeypatch.setenv("REPLICA_SECRET", SECRET)
    monkeypatch.delenv("MIRROR_OF", raising=False)
    return {
        "helpers": helpers, "main": main, "models": helpers["models"],
        "Session": TestSession, "client": TestClient(main.app),
        "data": data, "covers": covers, "avatars": avatars,
    }


def _add_book(src, hash_id, *, clearance=0, content=b"book", path=None):
    m = src["models"]
    db = src["Session"]()
    try:
        db.add(m.Book(id=hash_id, title="T", original_filename="t.pdf",
                      clearance=clearance, import_date="2026-01-01T00:00:00Z"))
        if path:
            db.add(m.BookLocation(symlink_path=path, hash_id=hash_id))
        db.commit()
    finally:
        db.close()
    if content is not None:
        (src["data"] / hash_id).write_bytes(content)


def _export(src) -> tuple[sqlite3.Connection, bytes]:
    r = src["client"].get("/api/replica/export", headers=AUTH)
    assert r.status_code == 200
    raw = gzip.decompress(r.content)
    out = Path(src["data"]) / "got-export.db"
    out.write_bytes(raw)
    return sqlite3.connect(out), raw


# --- the secret --------------------------------------------------------------

PATHS = ["/api/replica/state", "/api/replica/export",
         "/api/replica/blob/" + H1, "/api/replica/file/covers/" + H1 + ".jpg"]


def test_without_a_secret_set_nothing_is_there(src, monkeypatch):
    _add_book(src, H1)
    monkeypatch.delenv("REPLICA_SECRET")
    for path in PATHS:
        assert src["client"].get(path, headers=AUTH).status_code == 404, path


def test_a_secret_too_short_is_no_secret(src, monkeypatch):
    monkeypatch.setenv("REPLICA_SECRET", "short")
    r = src["client"].get("/api/replica/state", headers={"Authorization": "Bearer short"})
    assert r.status_code == 404


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer " + "x" * 40}, {"Authorization": SECRET},
    {"Authorization": "Basic " + SECRET}, {"Cookie": "access_token=" + SECRET},
])
def test_a_wrong_or_missing_secret_is_answered_as_no_such_page(src, headers):
    _add_book(src, H1)
    for path in PATHS:
        r = src["client"].get(path, headers=headers)
        assert r.status_code == 404, (path, headers)
        assert r.json() == {"detail": "Not Found"}


def test_a_signed_in_admin_without_the_secret_gets_nothing(src):
    src["helpers"]["make_user"]("admin@example.com", admin=True)
    c = src["helpers"]["client_for"]("admin@example.com")
    assert c.get("/api/replica/state").status_code == 404
    assert c.get("/api/replica/export").status_code == 404


def test_a_mirror_answers_none_of_them(src, monkeypatch):
    """The mirror holds the same secret; it must not be a source in its turn."""
    _add_book(src, H1)
    monkeypatch.setenv("MIRROR_OF", "https://main.example")
    for path in PATHS:
        assert src["client"].get(path, headers=AUTH).status_code == 404, path


# --- the state ---------------------------------------------------------------

def test_state_names_every_replicated_table(src):
    r = src["client"].get("/api/replica/state", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert set(body["tables"]) == set(replica.REPLICATED)
    assert body["schema_version"] == src["main"].database.EXPECTED_SCHEMA_VERSION
    assert body["covers"]["count"] == 0 and body["avatars"]["count"] == 0


def test_a_digest_moves_with_a_replicated_value_and_not_with_a_hosts_own(src):
    m = src["models"]
    uid = src["helpers"]["make_user"]("reader@example.com")
    _add_book(src, H1)
    get = lambda: src["client"].get("/api/replica/state", headers=AUTH).json()["tables"]
    before = get()

    db = src["Session"]()
    try:
        db.get(m.User, uid).last_seen_at = "2026-11-30T12:00:00Z"
        b = db.get(m.Book, H1)
        b.last_verified_at, b.last_verified_ok = "2026-11-30T12:00:00Z", True
        db.commit()
    finally:
        db.close()
    assert get() == before, "a host's own columns are no part of a digest"

    db = src["Session"]()
    try:
        db.get(m.User, uid).real_name = "Another Name"
        db.commit()
    finally:
        db.close()
    after = get()
    assert after["users"]["digest"] != before["users"]["digest"]
    assert after["books"] == before["books"]


def test_a_digest_does_not_depend_on_the_order_rows_were_written():
    def make(order):
        conn = sqlite3.connect(":memory:")
        conn.executescript((BACKEND / "lib_schema.sql").read_text())
        for i in order:
            conn.execute("INSERT INTO users(id, email, hashed_password) VALUES (?, ?, 'h')",
                         (i, f"u{i}@example.com"))
        conn.commit()
        return replica.table_digest(conn, "users")
    assert make([1, 2, 3]) == make([3, 1, 2])
    assert make([1, 2, 3])["rows"] == 3


def test_state_counts_the_covers_of_books_and_the_avatars_accounts_name(src):
    m = src["models"]
    _add_book(src, H1)
    (src["covers"] / (H1 + ".jpg")).write_bytes(b"cover")
    (src["covers"] / (H2 + ".jpg")).write_bytes(b"a cover whose book has no row")
    uid = src["helpers"]["make_user"]("reader@example.com")
    name = f"{uid}_{'0' * 32}.jpg"
    (src["avatars"] / name).write_bytes(b"face")
    (src["avatars"] / f"{uid}_{'1' * 32}.jpg").write_bytes(b"an avatar no account names")
    db = src["Session"]()
    try:
        db.get(m.User, uid).avatar_url = "/api/avatars/" + name
        db.commit()
    finally:
        db.close()

    body = src["client"].get("/api/replica/state", headers=AUTH).json()
    assert body["covers"]["count"] == 1
    assert body["avatars"]["count"] == 1

    before = body["covers"]["digest"]
    (src["covers"] / (H1 + ".jpg")).write_bytes(b"another cover")
    assert src["client"].get("/api/replica/state", headers=AUTH).json()["covers"]["digest"] != before


# --- the export --------------------------------------------------------------

def test_the_export_holds_the_replicated_tables_and_nothing_else(src):
    """Sessions, reset tokens, usage and the audit log stay on their host: no
    table of them in the export, and no trace of their values in its bytes."""
    m = src["models"]
    helpers = src["helpers"]
    uid = helpers["make_user"]("reader@example.com")
    helpers["client_for"]("reader@example.com")          # a row of auth_sessions
    _add_book(src, H1, path="Topic/t.pdf")
    db = src["Session"]()
    try:
        db.add(m.PasswordResetToken(
            user_id=uid, token_hash="RESET-TOKEN-HASH-MARKER",
            created_at="2026-11-30T00:00:00Z", expires_at="2026-11-30T01:00:00Z"))
        db.add(m.UsageEvent(ts="2026-11-30T00:00:00Z", user_id=uid,
                            ip="203.0.113.77", kind="page", path="/IP-PATH-MARKER"))
        db.add(m.RegistrationRequest(email="asking@example.com", status="pending",
                                     token="APPROVAL-TOKEN-MARKER"))
        db.get(m.User, uid).last_seen_at = "LAST-SEEN-MARKER"
        db.commit()
    finally:
        db.close()

    conn, raw = _export(src)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == set(replica.REPLICATED) | set(replica.EXPORT_EXTRAS)

    users = replica.table_columns(conn, "users")
    assert "hashed_password" in users, "an account signs in on the mirror with it"
    assert "last_seen_at" not in users
    assert not set(replica.table_columns(conn, "books")) & set(replica.PER_HOST_COLUMNS["books"])

    for marker in (b"RESET-TOKEN-HASH-MARKER", b"203.0.113.77", b"IP-PATH-MARKER",
                   b"APPROVAL-TOKEN-MARKER", b"asking@example.com", b"LAST-SEEN-MARKER",
                   b"pytest"):                              # the session's user agent
        assert marker not in raw, marker

    assert conn.execute("SELECT email FROM users").fetchall() == [("reader@example.com",)]
    assert conn.execute("SELECT symlink_path, hash_id FROM book_locations").fetchall() == [
        ("Topic/t.pdf", H1)]


def test_the_exports_digests_are_the_states_and_are_its_own_rows(src):
    src["helpers"]["make_user"]("reader@example.com")
    _add_book(src, H1, path="Topic/t.pdf")
    (src["covers"] / (H1 + ".jpg")).write_bytes(b"cover")

    state = src["client"].get("/api/replica/state", headers=AUTH).json()
    conn, _ = _export(src)
    inside = json.loads(conn.execute("SELECT value FROM _meta WHERE key='state'").fetchone()[0])
    assert inside == state
    # and they are what anyone computes from the export's own tables
    assert replica.digests(conn) == state["tables"]
    listing = [tuple(r) for r in conn.execute("SELECT name, size, mtime FROM _covers ORDER BY name")]
    assert replica.listing_digest(listing) == state["covers"]
    assert conn.execute("PRAGMA quick_check").fetchone() == ("ok",)


def test_an_export_leaves_out_what_the_asker_has_and_still_states_it(src):
    """What readers do changes all day and is small; the books' tables are
    nearly all of an export and change seldom. The mirror omits what it has,
    and checks the digests stated for the omitted against its own."""
    src["helpers"]["make_user"]("reader@example.com")
    _add_book(src, H1, path="Topic/t.pdf")
    (src["covers"] / (H1 + ".jpg")).write_bytes(b"cover")
    state = src["client"].get("/api/replica/state", headers=AUTH).json()

    r = src["client"].get("/api/replica/export?omit=books,book_locations,_covers", headers=AUTH)
    assert r.status_code == 200
    out = Path(src["data"]) / "partial.db"
    out.write_bytes(gzip.decompress(r.content))
    conn = sqlite3.connect(out)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == (set(replica.REPLICATED) | set(replica.EXPORT_EXTRAS)) - {
        "books", "book_locations", "_covers"}
    inside = json.loads(conn.execute("SELECT value FROM _meta WHERE key='state'").fetchone()[0])
    assert inside == state, "every table is stated, sent or not"
    assert conn.execute("SELECT count(*) FROM users").fetchone() == (1,)

    r = src["client"].get("/api/replica/export?omit=auth_sessions", headers=AUTH)
    assert r.status_code == 400


def test_the_export_names_the_books_that_were_replaced(src):
    main = src["main"]
    db = src["Session"]()
    try:
        main._audit(db, None, "book.replace", target_kind="book", target_id=H2,
                    summary="Replaced", details={"old_hash": H1, "new_hash": H2})
        main._audit(db, None, "book.edit", target_kind="book", target_id=H2,
                    summary="Edited", details={"old_hash": H2, "new_hash": H3})
        main._audit(db, None, "book.replace", target_kind="book", target_id=H3,
                    summary="Not hashes", details={"old_hash": "x", "new_hash": "y"})
        db.commit()
    finally:
        db.close()
    conn, _ = _export(src)
    assert [r[:2] for r in conn.execute("SELECT * FROM _rekeys")] == [(H1, H2)]


def test_the_export_is_left_nowhere_on_the_host(src, monkeypatch, tmp_path):
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    _export(src)
    assert list(scratch.iterdir()) == [], "the temporary export is removed once sent"
    # and the live database has nothing attached after it
    with src["main"].database.engine.connect() as c:
        names = [r[1] for r in c.exec_driver_sql("PRAGMA database_list")]
    assert "exp" not in names


# --- the files ---------------------------------------------------------------

def test_a_vault_file_is_sent_for_a_book_of_the_catalogue_and_by_ranges(src):
    _add_book(src, H1, clearance=100, content=b"0123456789")
    r = src["client"].get("/api/replica/blob/" + H1, headers=AUTH)
    assert r.status_code == 200 and r.content == b"0123456789"
    assert r.headers["x-accel-buffering"] == "no"
    r = src["client"].get("/api/replica/blob/" + H1, headers={**AUTH, "Range": "bytes=4-"})
    assert r.status_code == 206 and r.content == b"456789"


def test_nothing_else_under_the_vault_is_reachable(src):
    _add_book(src, H1)
    (src["data"] / H2).write_bytes(b"a vault file with no row")
    (src["data"] / "db").mkdir()
    (src["data"] / "db" / "lib.db").write_bytes(b"the database")
    _add_book(src, H3, content=None)                       # a row whose file is missing
    os.symlink(src["data"] / "db" / "lib.db", src["data"] / ("d" * 128))
    db = src["Session"]()
    try:
        db.add(src["models"].Book(id="d" * 128, original_filename="x",
                                  import_date="2026-01-01T00:00:00Z"))
        db.commit()
    finally:
        db.close()
    for name in (H2, H3, "d" * 128, "db", "covers", "..%2F" + H1, H1.upper(), H1[:64]):
        r = src["client"].get("/api/replica/blob/" + name, headers=AUTH)
        assert r.status_code == 404, name
    assert src["client"].get("/api/replica/blob/db/lib.db", headers=AUTH).status_code == 404


def test_a_cover_is_sent_only_for_a_book_and_an_avatar_only_where_an_account_names_it(src):
    m = src["models"]
    _add_book(src, H1)
    (src["covers"] / (H1 + ".jpg")).write_bytes(b"cover")
    (src["covers"] / (H2 + ".jpg")).write_bytes(b"orphan")
    uid = src["helpers"]["make_user"]("reader@example.com")
    named = f"{uid}_{'0' * 32}.jpg"
    loose = f"{uid}_{'1' * 32}.jpg"
    (src["avatars"] / named).write_bytes(b"face")
    (src["avatars"] / loose).write_bytes(b"loose")
    db = src["Session"]()
    try:
        db.get(m.User, uid).avatar_url = "/api/avatars/" + named
        db.commit()
    finally:
        db.close()

    get = lambda p: src["client"].get("/api/replica/file/" + p, headers=AUTH)
    assert get(f"covers/{H1}.jpg").content == b"cover"
    assert get(f"avatars/{named}").content == b"face"
    for path in (f"covers/{H2}.jpg", f"avatars/{loose}", f"covers/{H1}", f"covers/{named}",
                 f"avatars/{H1}.jpg", f"staging/{H1}.jpg", f"db/lib.db", "covers/..%2Fdb"):
        assert get(path).status_code == 404, path


# --- nothing unclassified ----------------------------------------------------

def test_every_table_and_column_of_the_schema_is_classified():
    """A table or column added to lib_schema.sql must be given its place in
    replica.py: it crosses, or it is a host's own, or a mirror has none of it."""
    conn = sqlite3.connect(":memory:")
    conn.executescript((BACKEND / "lib_schema.sql").read_text())
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    groups = [set(replica.REPLICATED), set(replica.OWN_TABLES), set(replica.ABSENT_ON_MIRROR)]
    assert set().union(*groups) == tables
    assert sum(len(g) for g in groups) == len(tables), "a table is in one group only"

    for table, (keys, cols) in replica.REPLICATED.items():
        have = set(replica.table_columns(conn, table))
        own = set(replica.PER_HOST_COLUMNS.get(table, ()))
        assert set(cols) | own == have, table
        assert not set(cols) & own, table
        assert set(keys) <= set(cols), table
    assert set(replica.PER_HOST_COLUMNS) <= set(replica.REPLICATED)


def test_every_reference_into_a_replicated_table_is_from_a_known_table():
    """An apply upserts `users` and `books` in place because hosts' own tables
    hang on them; a new table that referenced another replicated table would
    need the same care, and must not arrive unnoticed."""
    conn = sqlite3.connect(":memory:")
    conn.executescript((BACKEND / "lib_schema.sql").read_text())
    for table in replica.OWN_TABLES:
        for fk in conn.execute(f"PRAGMA foreign_key_list({table})"):
            assert fk[2] in ("users", "books"), (table, fk[2])
