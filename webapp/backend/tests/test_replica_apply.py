"""The mirror's job: replica.run() applying the main library to a mirror.

Two scratch libraries side by side, each a tree, a vault and a database made
from lib_schema.sql (the models' schema lacks the real constraints), and the
main one put behind the four requests a mirror makes, with no HTTP between:
`DirSource` answers them from its directory. The wire itself (the secret,
gzip, a download resumed) is tried against a small server at the end.

Each test changes the main library as the app would, runs the job, and holds
the mirror to it: its rows by replica's own digests, its links, vault and
covers by listing them.
"""
from __future__ import annotations

import ast
import gzip
import hashlib
import http.server
import json
import os
import re
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest

import replica

BACKEND = Path(__file__).resolve().parent.parent
SCHEMA = (BACKEND / "lib_schema.sql").read_text()


class Host:
    """A library on disk: /Books of a host."""

    def __init__(self, root: Path):
        self.root = root
        for d in ("db", "covers", "avatars"):
            (root / ".data" / d).mkdir(parents=True)
        self.mirror = replica.Mirror(str(root))
        conn = sqlite3.connect(self.mirror.db)
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()

    def db(self):
        conn = sqlite3.connect(self.mirror.db, isolation_level=None)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def sql(self, statement, *args):
        conn = self.db()
        try:
            return conn.execute(statement, args).fetchall()
        finally:
            conn.close()

    def add_user(self, uid, email, *, password="hash", active=1, avatar=None, name=None):
        url = None
        if avatar is not None:
            fname = f"{uid}_{'0' * 32}.jpg"
            (self.root / ".data" / "avatars" / fname).write_bytes(avatar)
            url = "/api/avatars/" + fname
        self.sql("INSERT INTO users(id, email, hashed_password, is_active, avatar_url, real_name)"
                 " VALUES (?, ?, ?, ?, ?, ?)", uid, email, password, active, url, name)

    def link(self, path, hash_id, *, row=True):
        full = self.root / path
        full.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(os.path.relpath(self.root / ".data" / hash_id, full.parent), full)
        if row:
            self.sql("INSERT INTO book_locations(symlink_path, hash_id) VALUES (?, ?)", path, hash_id)

    def add_book(self, content: bytes, path: str, *, clearance=0, cover=None, title="T"):
        h = hashlib.blake2b(content).hexdigest()
        (self.root / ".data" / h).write_bytes(content)
        self.sql("INSERT INTO books(id, title, original_filename, clearance, import_date, size)"
                 " VALUES (?, ?, ?, ?, '2026-01-01T00:00:00Z', ?)",
                 h, title, os.path.basename(path), clearance, len(content))
        self.link(path, h)
        if cover is not None:
            (self.root / ".data" / "covers" / (h + ".jpg")).write_bytes(cover)
        return h

    def delete_book(self, h):
        for (path,) in self.sql("SELECT symlink_path FROM book_locations WHERE hash_id = ?", h):
            os.unlink(self.root / path)
        self.sql("DELETE FROM books WHERE id = ?", h)
        (self.root / ".data" / h).unlink()
        (self.root / ".data" / "covers" / (h + ".jpg")).unlink(missing_ok=True)

    def links(self):
        return self.mirror.tree_links()

    def vault(self):
        return self.mirror.vault_ids()

    def digests(self):
        conn = self.db()
        try:
            return replica.digests(conn)
        finally:
            conn.close()

    def covers(self):
        return {p.name: (p.read_bytes(), int(p.stat().st_mtime))
                for p in (self.root / ".data" / "covers").iterdir()}


class DirSource:
    """The main library's four answers, from its directory."""

    def __init__(self, host: Host):
        self.host = host
        self.fail = set()        # vault files whose transfer breaks
        self.corrupt = set()     # vault files that arrive as something else
        self.exports = []        # what each export was asked to omit
        self.before_export = None

    def _dirs(self):
        return str(self.host.root / ".data" / "covers"), str(self.host.root / ".data" / "avatars")

    def state(self):
        conn = sqlite3.connect(self.host.mirror.db)
        try:
            return replica.state(conn, *self._dirs())
        finally:
            conn.close()

    def export(self, omit, dest):
        if self.before_export:
            hook, self.before_export = self.before_export, None
            hook()
        self.exports.append(set(omit))
        conn = sqlite3.connect(self.host.mirror.db)
        try:
            replica.build_export(conn, dest, *self._dirs(), omit)
        finally:
            conn.close()

    def blob(self, hash_id, dest):
        if hash_id in self.fail:
            raise OSError("connection lost")
        data = (self.host.root / ".data" / hash_id).read_bytes()
        Path(dest).write_bytes(b"something else" if hash_id in self.corrupt else data)

    def file(self, kind, name, dest):
        shutil.copyfile(self.host.root / ".data" / kind / name, dest)


def sync(source, mirror: Host, **kw):
    return replica.run(source, mirror.mirror, apply=True, say=lambda *_: None, **kw)


def assert_mirrors(mirror: Host, main: Host):
    assert mirror.digests() == main.digests()
    assert mirror.links() == main.links()
    assert mirror.vault() == main.vault()
    assert mirror.covers() == main.covers()
    for h in main.vault():
        assert (mirror.root / ".data" / h).read_bytes() == (main.root / ".data" / h).read_bytes()
    for path in main.links():
        assert (mirror.root / path).read_bytes() == (main.root / path).read_bytes()
    assert mirror.sql("PRAGMA foreign_key_check") == []


@pytest.fixture
def pair(tmp_path):
    """A main library with something of everything, a mirror already in step
    with it, and the source between them."""
    main = Host(tmp_path / "main")
    mirror = Host(tmp_path / "mirror")
    main.add_user(1, "ann@example.com", avatar=b"ann's face", name="Ann")
    main.add_user(2, "bob@example.com")
    a = main.add_book(b"book A", "History/a.pdf", cover=b"cover A")
    b = main.add_book(b"book B", "History/Rome/b.epub", clearance=50)
    c = main.add_book(b"book C", "Science/c.djvu", cover=b"cover C")
    main.link("Recommended/Book A.pdf", a)
    main.sql("INSERT INTO book_recommendations VALUES (?, 1, '2026-01-02T00:00:00Z')", a)
    main.sql("INSERT INTO book_ratings(user_id, hash_id, rating, created_at, updated_at)"
             " VALUES (2, ?, 5, 'x', 'x')", b)
    main.sql("INSERT INTO reading_progress(user_id, hash_id, location, percent) VALUES (1, ?, '3', 0.5)", c)
    main.sql("INSERT INTO playlists(id, owner_id, name, kind, created_at, updated_at)"
             " VALUES (7, 1, 'Bookshelf', 'bookshelf', 'x', 'x')")
    main.sql("INSERT INTO playlist_items(playlist_id, item_type, book_hash_id, added_at)"
             " VALUES (7, 'book', ?, 'x')", a)
    main.sql("INSERT INTO book_comments(id, user_id, hash_id, body, created_at, updated_at)"
             " VALUES (1, 1, ?, 'top', 'x', 'x')", a)
    main.sql("INSERT INTO book_comments(id, user_id, hash_id, parent_id, body, created_at, updated_at)"
             " VALUES (2, 2, ?, 1, 'reply', 'x', 'x')", a)
    source = DirSource(main)
    report = sync(source, mirror)
    assert report["changed"] and "failed" not in report
    return {"main": main, "mirror": mirror, "source": source, "a": a, "b": b, "c": c}


# --- the whole ---------------------------------------------------------------

def test_a_first_run_makes_an_empty_mirror_the_main_library(pair):
    assert_mirrors(pair["mirror"], pair["main"])
    mirror = pair["mirror"]
    assert os.readlink(mirror.root / "History/Rome/b.epub") == "../../.data/" + pair["b"]
    assert (mirror.root / "Recommended").is_dir()
    assert (mirror.root / ".data/avatars" / f"1_{'0' * 32}.jpg").read_bytes() == b"ann's face"
    assert replica.last_ok(mirror.db()) is not None
    assert not (mirror.root / ".data" / replica.FETCH_DIRNAME).exists() or not any(
        (mirror.root / ".data" / replica.FETCH_DIRNAME).iterdir())


def test_a_second_run_asks_one_question_and_changes_nothing(pair):
    asked = len(pair["source"].exports)
    report = sync(pair["source"], pair["mirror"])
    assert report["changed"] is False
    assert len(pair["source"].exports) == asked, "nothing differs, so no export is fetched"


def test_plan_says_what_a_run_would_do_and_does_none_of_it(pair):
    main, mirror = pair["main"], pair["mirror"]
    main.add_book(b"book D", "Science/d.pdf", cover=b"cover D")
    main.delete_book(pair["c"])
    before = (mirror.digests(), mirror.links(), mirror.vault(), mirror.covers())
    report = replica.run(pair["source"], mirror.mirror, apply=False, say=lambda *_: None)
    assert (mirror.digests(), mirror.links(), mirror.vault(), mirror.covers()) == before
    assert report["changed"] and "done" not in report
    assert report["books to add"] == 1 and report["books going"] == 1
    assert report["vault files to fetch"] == 1 and report["links to make"] == 1
    assert report["examples"]["links to remove"] == ["Science/c.djvu"]


def test_only_what_changed_is_asked_for(pair):
    """What a reader does on the main site is small and changes all day; the
    books' tables are nearly all of an export."""
    pair["main"].sql("UPDATE reading_progress SET location = '4'")
    sync(pair["source"], pair["mirror"])
    omitted = pair["source"].exports[-1]
    assert "reading_progress" not in omitted
    assert {"users", "books", "book_locations", "_covers", "_avatars"} <= omitted
    assert_mirrors(pair["mirror"], pair["main"])


def test_a_table_that_moved_between_the_question_and_the_answer_is_asked_again_whole(pair):
    """The export omits `books` because it had not changed when asked; a book
    added before the export is built is stated in it and not sent. The job
    sees that, and asks for everything."""
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    main.sql("UPDATE reading_progress SET location = '5'")
    source.before_export = lambda: main.add_book(b"book late", "Science/late.pdf")
    n = len(source.exports)
    sync(source, mirror)
    assert len(source.exports) == n + 2 and source.exports[-1] == set()
    assert_mirrors(mirror, main)


# --- each change the app can make ---------------------------------------------

def test_a_book_added(pair):
    main, mirror = pair["main"], pair["mirror"]
    d = main.add_book(b"book D", "Law/New/d.pdf", clearance=100, cover=b"cover D")
    report = sync(pair["source"], mirror)
    assert report["done"]["vault files fetched"] == 1
    assert_mirrors(mirror, main)
    assert mirror.sql("SELECT clearance FROM books WHERE id = ?", d) == [(100,)]


def test_a_book_moved_keeps_its_file_and_leaves_no_empty_directory(pair):
    main, mirror, b = pair["main"], pair["mirror"], pair["b"]
    os.unlink(main.root / "History/Rome/b.epub")
    os.rmdir(main.root / "History/Rome")
    main.sql("DELETE FROM book_locations WHERE symlink_path = 'History/Rome/b.epub'")
    main.link("Classics/b.epub", b)
    report = sync(pair["source"], mirror)
    assert report["done"]["vault files fetched"] == 0
    assert_mirrors(mirror, main)
    assert not (mirror.root / "History/Rome").exists()
    assert (mirror.root / "History").is_dir()


def test_a_book_deleted_goes_with_its_links_cover_and_file(pair):
    main, mirror, a = pair["main"], pair["mirror"], pair["a"]
    mirror.sql("INSERT INTO usage_events(ts, ip, kind, hash_id) VALUES ('t', '203.0.113.1', 'book_open', ?)", a)
    main.delete_book(a)
    sync(pair["source"], mirror)
    assert_mirrors(mirror, main)
    assert not (mirror.root / "Recommended/Book A.pdf").is_symlink()
    assert (mirror.root / "Recommended").is_dir(), "Recommended itself stays"
    # the mirror's own record of the opening stays, cut loose from the book
    assert mirror.sql("SELECT hash_id FROM usage_events") == [(None,)]


def test_a_book_replaced_keeps_its_place_and_the_mirrors_own_record_of_it(pair):
    """A replace gives the book a new id there. Here its link leads to the new
    file, the old file is gone, and this host's record of who opened it follows
    the book, as the main library's own does."""
    main, mirror, c = pair["main"], pair["mirror"], pair["c"]
    mirror.sql("INSERT INTO usage_events(ts, ip, kind, hash_id) VALUES ('t', '203.0.113.1', 'book_open', ?)", c)
    mirror.sql("UPDATE books SET last_verified_at = 'checked here' WHERE id = ?", pair["a"])

    new = hashlib.blake2b(b"book C, second edition").hexdigest()
    (main.root / ".data" / new).write_bytes(b"book C, second edition")
    main.sql("INSERT INTO books(id, title, original_filename, clearance, import_date)"
             " SELECT ?, title, original_filename, clearance, import_date FROM books WHERE id = ?", new, c)
    main.sql("UPDATE book_locations SET hash_id = ? WHERE hash_id = ?", new, c)
    main.sql("UPDATE reading_progress SET hash_id = ? WHERE hash_id = ?", new, c)
    main.sql("DELETE FROM books WHERE id = ?", c)
    os.unlink(main.root / "Science/c.djvu")
    os.symlink("../.data/" + new, main.root / "Science/c.djvu")
    os.rename(main.root / ".data/covers" / (c + ".jpg"), main.root / ".data/covers" / (new + ".jpg"))
    (main.root / ".data" / c).unlink()
    main.sql("INSERT INTO admin_audit_log(created_at, action, summary, details_json)"
             " VALUES ('t', 'book.replace', 'Replaced', ?)",
             json.dumps({"old_hash": c, "new_hash": new}))

    sync(pair["source"], mirror)
    assert_mirrors(mirror, main)
    assert (mirror.root / "Science/c.djvu").read_bytes() == b"book C, second edition"
    assert mirror.sql("SELECT hash_id FROM usage_events") == [(new,)]
    assert mirror.sql("SELECT last_verified_at FROM books WHERE id = ?", pair["a"]) == [("checked here",)]


def test_a_recommendation_made_and_taken_back(pair):
    main, mirror, b = pair["main"], pair["mirror"], pair["b"]
    main.link("Recommended/Book B.epub", b)
    main.sql("INSERT INTO book_recommendations VALUES (?, 2, '2026-02-01T00:00:00Z')", b)
    sync(pair["source"], mirror)
    assert_mirrors(mirror, main)
    assert os.readlink(mirror.root / "Recommended/Book B.epub") == "../.data/" + b

    os.unlink(main.root / "Recommended/Book B.epub")
    main.sql("DELETE FROM book_locations WHERE symlink_path = 'Recommended/Book B.epub'")
    main.sql("DELETE FROM book_recommendations WHERE hash_id = ?", b)
    sync(pair["source"], mirror)
    assert_mirrors(mirror, main)


def test_a_cover_changed_without_its_book_changing(pair):
    main, mirror, a = pair["main"], pair["mirror"], pair["a"]
    cover = main.root / ".data/covers" / (a + ".jpg")
    cover.write_bytes(b"another cover A")
    os.utime(cover, (1_800_000_000, 1_800_000_000))
    (main.root / ".data/covers" / (pair["c"] + ".jpg")).unlink()
    before = mirror.digests()
    sync(pair["source"], mirror)
    assert mirror.digests() == before
    assert_mirrors(mirror, main)
    assert pair["source"].exports[-1] >= set(replica.REPLICATED), "only the covers' listing was sent"


# --- the accounts ------------------------------------------------------------

def _session(host, jti, uid):
    host.sql("INSERT INTO auth_sessions VALUES (?, ?, 'e', 'ip', 'ua', 't', 't', 't')", jti, uid)


def test_an_account_changed_and_a_new_one(pair):
    main, mirror = pair["main"], pair["mirror"]
    _session(mirror, "ann-here", 1)
    main.sql("UPDATE users SET real_name = 'Ann B.', clearance = 50 WHERE id = 1")
    main.add_user(3, "cat@example.com", avatar=b"cat's face")
    sync(pair["source"], mirror)
    assert_mirrors(mirror, main)
    assert mirror.sql("SELECT jti FROM auth_sessions") == [("ann-here",)], \
        "a reader signed in here stays signed in when their account changes"
    assert (mirror.root / ".data/avatars" / f"3_{'0' * 32}.jpg").read_bytes() == b"cat's face"


def test_two_accounts_that_exchanged_addresses(pair):
    """`email` is unique and checked row by row: a plain upsert stops half way."""
    main, mirror = pair["main"], pair["mirror"]
    _session(mirror, "ann-here", 1)
    main.sql("UPDATE users SET email = 'tmp@example.com' WHERE id = 1")
    main.sql("UPDATE users SET email = 'ann@example.com' WHERE id = 2")
    main.sql("UPDATE users SET email = 'bob@example.com' WHERE id = 1")
    sync(pair["source"], mirror)
    assert_mirrors(mirror, main)
    assert mirror.sql("SELECT id, email FROM users ORDER BY id") == [
        (1, "bob@example.com"), (2, "ann@example.com")]
    assert mirror.sql("SELECT jti FROM auth_sessions") == [("ann-here",)]


def test_a_changed_password_or_a_deactivation_ends_that_readers_sessions_here(pair):
    main, mirror = pair["main"], pair["mirror"]
    main.add_user(3, "cat@example.com")
    sync(pair["source"], mirror)
    for jti, uid in (("ann", 1), ("bob", 2), ("cat", 3)):
        _session(mirror, jti, uid)
    main.sql("UPDATE users SET hashed_password = 'another hash' WHERE id = 1")
    main.sql("UPDATE users SET is_active = 0 WHERE id = 2")
    main.sql("UPDATE users SET real_name = 'Cat' WHERE id = 3")
    report = sync(pair["source"], mirror)
    assert mirror.sql("SELECT jti FROM auth_sessions") == [("cat",)]
    assert report["done"]["sessions ended"] == 2


def test_an_account_made_on_the_mirror_does_not_stop_the_main_librarys(pair):
    """Mirror mode makes none; one left from before must not block the account
    that has its address on the main library."""
    main, mirror = pair["main"], pair["mirror"]
    mirror.add_user(9, "cat@example.com")
    main.add_user(3, "cat@example.com")
    sync(pair["source"], mirror)
    assert_mirrors(mirror, main)


# --- what is the mirror's own ------------------------------------------------

def test_the_mirrors_own_tables_and_columns_are_left_alone(pair):
    main, mirror = pair["main"], pair["mirror"]
    _session(mirror, "here", 1)
    mirror.sql("INSERT INTO usage_events(ts, user_id, ip, kind) VALUES ('t', 1, '203.0.113.1', 'page')")
    mirror.sql("INSERT INTO admin_audit_log(created_at, action, summary) VALUES ('t', 'x', 'here')")
    mirror.sql("INSERT INTO app_meta VALUES ('usage_events_enabled_kinds', '[\"page\"]')")
    mirror.sql("UPDATE users SET last_seen_at = 'seen here' WHERE id = 1")
    mirror.sql("UPDATE books SET last_verified_ok = 1, last_verified_at = 'checked here'")
    main.sql("INSERT INTO usage_events(ts, ip, kind) VALUES ('t', '198.51.100.1', 'the main librarys')")
    main.sql("UPDATE users SET real_name = 'changed', last_seen_at = 'seen there'")
    main.sql("UPDATE books SET title = 'changed', last_verified_error = 'there'")
    main.sql("INSERT INTO app_meta VALUES ('legal_blast_version', 'there')")

    sync(pair["source"], mirror)
    assert_mirrors(mirror, main)
    assert mirror.sql("SELECT kind FROM usage_events") == [("page",)]
    assert mirror.sql("SELECT summary FROM admin_audit_log") == [("here",)]
    assert mirror.sql("SELECT value FROM app_meta WHERE key = 'usage_events_enabled_kinds'") == [('["page"]',)]
    assert mirror.sql("SELECT value FROM app_meta WHERE key = 'legal_blast_version'") == []
    assert mirror.sql("SELECT last_seen_at FROM users WHERE id = 1") == [("seen here",)]
    assert {r[0] for r in mirror.sql("SELECT last_verified_at FROM books")} == {"checked here"}
    assert mirror.sql("SELECT count(*) FROM books WHERE last_verified_error IS NOT NULL") == [(0,)]
    assert mirror.sql("SELECT jti FROM auth_sessions") == [("here",)]


def test_a_mirror_keeps_no_request_token_or_message(pair):
    """A request waiting for approval and a reset token are live links; a copy
    of the main library's from before would work here."""
    mirror = pair["mirror"]
    mirror.sql("INSERT INTO registration_requests(email, status, token) VALUES ('new@example.com', 'pending', 'tok')")
    mirror.sql("INSERT INTO password_reset_tokens(user_id, token_hash, created_at, expires_at) VALUES (1, 'h', 't', 't')")
    mirror.sql("INSERT INTO feedback_threads(public_id, user_id, category, subject, created_at, updated_at)"
               " VALUES ('UL-1', 1, 'general', 's', 't', 't')")
    mirror.sql("INSERT INTO feedback_messages(thread_id, author_id, kind, body, created_at) VALUES (1, 1, 'message', 'b', 't')")
    report = sync(pair["source"], mirror)
    assert report["rows a mirror does not keep"] == 4
    for table in replica.ABSENT_ON_MIRROR:
        assert mirror.sql(f"SELECT count(*) FROM {table}") == [(0,)], table
    assert sync(pair["source"], mirror)["changed"] is False


def test_what_is_not_the_jobs_is_left_where_it_is(pair):
    main, mirror, a = pair["main"], pair["mirror"], pair["a"]
    root = mirror.root
    mirror.link("History/stray.pdf", a, row=False)          # a vault link no row names: goes
    mirror.link("Old/Deep/stray2.pdf", a, row=False)        # and its directories with it
    (root / "History/notes.txt").write_text("a plain file")
    os.symlink("/etc/hostname", root / "History/elsewhere")
    os.symlink("../.data/db/lib.db", root / "History/into-infra")
    os.symlink(".data/" + a, root / "CLAUDE.md")
    (root / "urantia-library").mkdir()
    os.symlink("../.data/" + a, root / "urantia-library/x")
    (root / "Unsorted").mkdir()
    (root / ".data/staging").mkdir()
    (root / ".data/staging/half").write_text("an upload")
    (root / ".data/geoip").mkdir()
    (root / ".data/notahash").write_text("x")
    (root / ".data/covers/readme.txt").write_text("x")
    (root / ".data" / ("e" * 128)).write_bytes(b"a vault file no row names")   # goes

    report = sync(pair["source"], mirror)
    assert report["done"]["links removed"] == 2 and report["done"]["vault files removed"] == 1
    assert_mirrors_but_extras = mirror.links()
    assert_mirrors_but_extras.pop("CLAUDE.md", None)
    assert mirror.links() == main.links()
    assert mirror.vault() == main.vault()
    assert not (root / "Old").exists()
    for kept in ("History/notes.txt", "History/elsewhere", "History/into-infra", "CLAUDE.md",
                 "urantia-library/x", "Unsorted", ".data/staging/half", ".data/geoip",
                 ".data/notahash", ".data/covers/readme.txt"):
        assert os.path.lexists(root / kept), kept


def test_a_path_taken_by_something_that_is_no_link_is_left_and_said(pair):
    main, mirror = pair["main"], pair["mirror"]
    (mirror.root / "Law").mkdir()
    (mirror.root / "Law/d.pdf").write_text("somebody's own file")
    main.add_book(b"book D", "Law/d.pdf")
    said = []
    replica.run(pair["source"], mirror.mirror, apply=True, say=said.append)
    assert (mirror.root / "Law/d.pdf").read_text() == "somebody's own file"
    assert any("in the way" in line for line in said)
    assert mirror.digests() == main.digests()


# --- what goes wrong ---------------------------------------------------------

def test_a_download_that_fails_does_not_hold_up_the_rest_and_the_next_run_finishes(pair):
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    d = main.add_book(b"book D", "Law/d.pdf")
    e = main.add_book(b"book E", "Law/e.pdf")
    stamp = replica.last_ok(mirror.db())
    mirror.sql("UPDATE app_meta SET value = 'before' WHERE key = ?", replica.META_LAST_OK)
    source.fail.add(d)

    report = sync(source, mirror)
    assert report["failed"] == [d]
    assert mirror.digests() == main.digests(), "the rows do not wait for a file"
    assert (mirror.root / "Law/e.pdf").read_bytes() == b"book E"
    assert (mirror.root / "Law/d.pdf").is_symlink() and not (mirror.root / "Law/d.pdf").exists(), \
        "its link leads nowhere yet, which the app hides"
    assert replica.last_ok(mirror.db()) == "before", "a run with a file missing is not a good one"

    source.fail.clear()
    report = sync(source, mirror)
    assert "failed" not in report and report["done"]["vault files fetched"] == 1
    assert_mirrors(mirror, main)
    assert replica.last_ok(mirror.db()) != "before" and stamp


def test_what_arrives_under_a_name_it_is_not_never_enters_the_vault(pair):
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    d = main.add_book(b"book D", "Law/d.pdf")
    source.corrupt.add(d)
    report = sync(source, mirror)
    assert report["failed"] == [d]
    assert d not in mirror.vault()
    assert not any((mirror.root / ".data" / replica.FETCH_DIRNAME).iterdir())


def test_a_run_that_died_after_the_rows_is_finished_by_the_next(pair, monkeypatch):
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    main.add_book(b"book D", "Law/d.pdf", cover=b"cover D")
    main.delete_book(pair["b"])

    def die(*_a, **_k):
        raise RuntimeError("the machine went down")
    monkeypatch.setattr(replica, "_place_link", die)
    with pytest.raises(RuntimeError):
        sync(source, mirror)
    monkeypatch.undo()
    assert mirror.digests() == main.digests() and mirror.links() != main.links()

    asked = len(source.exports)
    report = sync(source, mirror)
    assert report["changed"] and report["tables"] == []
    assert_mirrors(mirror, main)
    assert len(source.exports) == asked + 1, "only the covers' listing was still owed"


def test_rows_that_would_not_hold_together_are_not_applied(pair):
    """An export that names a book its rows do not have: nothing of it lands,
    and no link or cover was touched for it."""
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    conn = sqlite3.connect(main.mirror.db)          # foreign keys off: a broken source
    conn.execute("INSERT INTO book_ratings(user_id, hash_id, rating, created_at, updated_at)"
                 " VALUES (1, ?, 3, 'x', 'x')", ("f" * 128,))
    conn.commit()
    conn.close()
    main.delete_book(pair["c"])
    before = (mirror.digests(), mirror.links(), mirror.covers())
    with pytest.raises(replica.Refused, match="would not hold together"):
        sync(source, mirror)
    assert (mirror.digests(), mirror.links(), mirror.covers()) == before


def test_a_source_that_lost_its_books_does_not_empty_the_mirror(pair):
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    before = (mirror.digests(), mirror.links(), mirror.vault())
    main.delete_book(pair["a"])
    main.delete_book(pair["b"])
    with pytest.raises(replica.Refused, match="REPLICA_MAX_DELETE"):
        sync(source, mirror, max_delete=1)
    main.delete_book(pair["c"])
    with pytest.raises(replica.Refused, match="no books at all"):
        sync(source, mirror)
    assert (mirror.digests(), mirror.links(), mirror.vault()) == before


def test_a_source_that_lost_its_accounts_does_not_sign_everyone_out(pair):
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    _session(mirror, "here", 2)
    main.sql("DELETE FROM users WHERE id = 2")
    with pytest.raises(replica.Refused, match="accounts would go"):
        sync(source, mirror, max_users_gone=0)
    assert mirror.sql("SELECT jti FROM auth_sessions") == [("here",)]
    sync(source, mirror)                                     # within the limit, it goes
    assert_mirrors(mirror, main)
    assert mirror.sql("SELECT jti FROM auth_sessions") == []


def test_a_schema_that_differs_is_refused_before_anything_is_fetched(pair):
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    main.add_book(b"book D", "Law/d.pdf")
    main.sql("UPDATE app_meta SET value = '17' WHERE key = 'schema_version'")
    asked = len(source.exports)
    with pytest.raises(replica.Refused, match="deploy the code here first"):
        sync(source, mirror)
    assert len(source.exports) == asked


# --- the order ---------------------------------------------------------------

def test_no_link_or_cover_is_there_without_its_books_row(pair, monkeypatch):
    """The app serves a link whose book has no row to any signed-in reader, and
    a cover whose book has no row to anyone. So a link or cover is put in place
    only once another connection can see the row, and one that is going is
    removed while another connection can still see it."""
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    d = main.add_book(b"book D", "Law/d.pdf", clearance=100, cover=b"cover D")
    main.delete_book(pair["b"])
    seen = []

    def row_visible(h):
        return bool(mirror.sql("SELECT 1 FROM books WHERE id = ?", h))

    place, fetch_file, unlink = replica._place_link, replica._fetch_file, replica._unlink_quiet

    def placing(m, rel, hash_id, warn):
        seen.append(("link placed", hash_id, row_visible(hash_id)))
        return place(m, rel, hash_id, warn)

    def fetching(src, kind, name, *rest):
        if kind == "covers":
            seen.append(("cover placed", name[:128], row_visible(name[:128])))
        return fetch_file(src, kind, name, *rest)

    def unlinking(path):
        h = mirror.mirror.vault_link(path)
        if h == pair["b"]:
            seen.append(("link of a going book removed", h, row_visible(h)))
        return unlink(path)

    monkeypatch.setattr(replica, "_place_link", placing)
    monkeypatch.setattr(replica, "_fetch_file", fetching)
    monkeypatch.setattr(replica, "_unlink_quiet", unlinking)
    sync(source, mirror)

    assert ("link placed", d, True) in seen and ("cover placed", d, True) in seen
    assert ("link of a going book removed", pair["b"], True) in seen
    assert all(visible for _what, _h, visible in seen), seen
    assert_mirrors(mirror, main)


# --- the catalog the mirror keeps for other hosts ---------------------------

def _catalog(host):
    return sqlite3.connect(f"file:{host.mirror.catalog}?mode=ro", uri=True)


def _schema(conn):
    return sorted(conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite%'"
        " AND type IN ('table', 'index')").fetchall())


def test_the_catalogs_tables_are_replicated_ones():
    assert set(replica.CATALOG_TABLES) <= set(replica.REPLICATED)


def test_a_mirror_keeps_a_catalog_of_the_books_and_of_no_reader(pair):
    main, mirror = pair["main"], pair["mirror"]
    main.add_user(3, "zelda.unique@example.com", password="$argon2id$zelda-secret-hash",
                  avatar=b"zelda's face", name="Zelda Uniquename")
    main.sql("INSERT INTO book_comments(id, user_id, hash_id, body, created_at, updated_at)"
             " VALUES (3, 3, ?, 'zelda-said-this', 'x', 'x')", pair["a"])
    main.sql("INSERT INTO book_recommendations VALUES (?, 3, '2026-01-03T00:00:00Z')", pair["c"])
    mirror.sql("INSERT INTO usage_events(ts, ip, kind, user_agent) VALUES"
               " ('x', '203.0.113.77', 'page', 'ylva-agent')")
    _session(mirror, "ylva-session-jti", 1)
    report = sync(pair["source"], mirror)
    assert report["catalog"] == "made"

    path = Path(mirror.mirror.catalog)
    assert path.name == "catalog.db" and path.parent == mirror.root / ".data" / "db"
    assert path.stat().st_mode & 0o777 == 0o640
    assert not Path(str(path) + ".tmp").exists()
    cat, live = _catalog(mirror), mirror.db()
    assert cat.execute("PRAGMA quick_check").fetchone() == ("ok",)
    assert cat.execute("PRAGMA journal_mode").fetchone() == ("delete",), "one file, whole"
    assert _schema(cat) == _schema(live), "the library's code can open it as it is"

    for table in ("books", "book_locations"):
        assert replica.table_digest(cat, table) == replica.table_digest(live, table)
    assert sorted(cat.execute("SELECT * FROM book_recommendations")) == sorted(
        (h, None, at) for h, _by, at in live.execute("SELECT * FROM book_recommendations")), \
        "who recommended a book is an account"
    tables = {r[0] for r in cat.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                        " AND name NOT LIKE 'sqlite%'")}
    for table in tables - set(replica.CATALOG_TABLES) - {"app_meta"}:
        assert cat.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone() == (0,), table
    assert dict(cat.execute("SELECT key, value FROM app_meta")).keys() == {
        "schema_version", replica.META_CATALOG_OF}
    assert replica.schema_version(cat) == replica.schema_version(live)

    data = path.read_bytes()
    for secret in (b"zelda.unique@example.com", b"zelda-secret-hash", b"Zelda Uniquename",
                   b"zelda-said-this", b"ylva-agent", b"ylva-session-jti",
                   b"203.0.113.77", b"ann@example.com", b"bob@example.com"):
        assert secret not in data, secret


def test_the_catalog_is_made_again_when_the_books_move_and_only_then(pair):
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    path = Path(mirror.mirror.catalog)
    first = path.stat().st_ino

    main.sql("UPDATE reading_progress SET location = '9'")
    main.add_user(4, "dan@example.com")
    report = sync(source, mirror)
    assert report["changed"] and report["catalog"] == "kept"
    assert sync(source, mirror)["catalog"] == "kept"
    assert path.stat().st_ino == first

    changes = (
        lambda: main.add_book(b"book D", "Law/d.pdf"),
        lambda: main.sql("UPDATE books SET title = 'Another' WHERE id = ?", pair["b"]),
        lambda: main.link("Science/again/c.djvu", pair["c"]),
        lambda: main.sql("DELETE FROM book_recommendations"),
    )
    for change in changes:
        before = path.stat().st_ino
        change()
        assert sync(source, mirror)["catalog"] == "made"
        assert path.stat().st_ino != before
        cat = _catalog(mirror)
        for table in ("books", "book_locations"):
            assert replica.table_digest(cat, table) == replica.table_digest(main.db(), table)

    for host in (main, mirror):
        host.sql("UPDATE app_meta SET value = '17' WHERE key = 'schema_version'")
    assert sync(source, mirror)["catalog"] == "made"
    assert replica.schema_version(_catalog(mirror)) == 17

    path.write_bytes(b"not a database")
    assert sync(source, mirror)["catalog"] == "made"
    assert _catalog(mirror).execute("PRAGMA quick_check").fetchone() == ("ok",)
    path.unlink()
    assert sync(source, mirror)["catalog"] == "made" and path.exists()


def test_a_run_that_is_refused_or_misses_a_file_leaves_the_catalog_as_it_was(pair):
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    path = Path(mirror.mirror.catalog)
    before = path.read_bytes()
    d = main.add_book(b"book D", "Law/d.pdf")
    source.fail.add(d)
    report = sync(source, mirror)
    assert report["failed"] == [d] and "catalog" not in report
    assert path.read_bytes() == before

    main.sql("UPDATE app_meta SET value = '17' WHERE key = 'schema_version'")
    with pytest.raises(replica.Refused):
        sync(source, mirror)
    assert path.read_bytes() == before


def test_a_catalog_that_cannot_be_made_is_said_and_the_old_one_kept(pair, monkeypatch):
    main, mirror, source = pair["main"], pair["mirror"], pair["source"]
    path = Path(mirror.mirror.catalog)
    before = path.read_bytes()

    def broken(conn, dest):
        Path(dest).write_bytes(b"half")
        raise OSError("No space left on device")

    monkeypatch.setattr(replica, "build_catalog", broken)
    main.add_book(b"book D", "Law/d.pdf")
    report = sync(source, mirror)
    assert report["catalog"] == "failed"
    assert any("catalog" in w and "No space" in w for w in report["warnings"])
    assert path.read_bytes() == before and not Path(str(path) + ".tmp").exists()
    assert "catalog" not in replica._summary(report, True)
    assert replica.last_ok(mirror.db()) is not None, "the mirror itself is in step"


def test_a_schema_with_what_a_catalog_does_not_copy_is_refused(tmp_path):
    host = Host(tmp_path / "h")
    host.sql("CREATE TRIGGER t AFTER INSERT ON books BEGIN SELECT 1; END")
    with pytest.raises(RuntimeError, match="does not copy: t"):
        replica.build_catalog(host.db(), str(tmp_path / "c.db"))
    with pytest.raises(FileExistsError):
        replica.build_catalog(host.db(), str(host.mirror.db))


# --- the settings and the wire -----------------------------------------------

def test_the_names_the_job_never_enters_are_the_apps():
    text = (BACKEND / "config.py").read_text()
    literal = re.search(r"^_TOPDIR_SKIPLIST = (\{.*?\})$", text, re.M).group(1)
    assert replica.SKIP_TOPLEVEL == ast.literal_eval(literal)


def test_the_secret_is_not_sent_in_the_clear():
    with pytest.raises(replica.Refused, match="https"):
        replica.HttpSource("http://library.example", "s" * 40)
    replica.HttpSource("https://library.example/", "s" * 40)
    replica.HttpSource("http://127.0.0.1:8000", "s" * 40)


def test_the_command_needs_its_two_settings(monkeypatch, capsys, tmp_path):
    # Set and then unset through monkeypatch, so that what --env-file puts in
    # the environment below is taken out again when the test ends: a MIRROR_OF
    # left behind would turn every later test's app into a mirror.
    for name in ("MIRROR_OF", "REPLICA_SECRET"):
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    assert replica.main(["plan"]) == 2
    env = tmp_path / "secrets.env"
    env.write_text('# settings\nMIRROR_OF="http://127.0.0.1:9"\nREPLICA_SECRET=' + "s" * 40 + "\n")
    monkeypatch.setenv("BOOKS_DIR", str(Host(tmp_path / "books").root))
    monkeypatch.setenv("REPLICA_STALE_HOURS", "24")
    # nothing answers on that port, and no run has ever succeeded here
    assert replica.main(["plan", "--env-file", str(env)]) == 1
    out = capsys.readouterr()
    assert "does not answer" in out.out and "nothing changed" in out.out
    assert "no run has succeeded" in out.err


class _Wire(http.server.BaseHTTPRequestHandler):
    """The main library's four answers over HTTP, as routers/replica.py gives
    them, from a DirSource: enough to try HttpSource itself."""
    source = None
    secret = "s" * 40
    cut_after = None            # bytes after which a blob's transfer breaks, once
    ranges = []                 # every Range a blob was asked by

    def log_message(self, *_a):
        pass

    def do_GET(self):
        cls = type(self)
        if self.headers.get("Authorization") != "Bearer " + cls.secret:
            return self.send_error(404)
        host = cls.source.host
        path, _, query = self.path.partition("?")
        if path == "/api/replica/state":
            body = json.dumps(cls.source.state()).encode()
        elif path == "/api/replica/export":
            omit = [n for n in query.removeprefix("omit=").split(",") if n]
            tmp = host.root / "wire-export.db"
            tmp.unlink(missing_ok=True)
            cls.source.export(omit, str(tmp))
            body = gzip.compress(tmp.read_bytes())
        elif path.startswith("/api/replica/blob/"):
            body = (host.root / ".data" / path.rsplit("/", 1)[1]).read_bytes()
        elif path.startswith("/api/replica/file/"):
            body = (host.root / ".data" / path.removeprefix("/api/replica/file/")).read_bytes()
        else:
            return self.send_error(404)
        status, start = 200, 0
        rng = self.headers.get("Range")
        if rng:
            cls.ranges.append(rng)
            start = int(rng.removeprefix("bytes=").rstrip("-"))
            if start >= len(body):
                return self.send_error(416)
            status = 206
        self.send_response(status)
        self.send_header("Content-Length", str(len(body) - start))
        self.end_headers()
        if cls.cut_after is not None and path.startswith("/api/replica/blob/") and not rng:
            self.wfile.write(body[:cls.cut_after])
            self.wfile.flush()
            cls.cut_after = None
            self.connection.close()            # the transfer breaks here
            return
        self.wfile.write(body[start:])


@pytest.fixture
def wire(pair):
    _Wire.source, _Wire.cut_after, _Wire.ranges = pair["source"], None, []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Wire)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_over_the_wire_with_the_secret_and_a_download_that_resumes(pair, wire):
    main, mirror = pair["main"], pair["mirror"]
    big = os.urandom(300_000)
    d = main.add_book(big, "Law/d.pdf", cover=b"cover D")
    main.add_user(3, "cat@example.com", avatar=b"cat's face")

    with pytest.raises(replica.Unreachable, match="404"):
        replica.run(replica.HttpSource(wire, "w" * 40), mirror.mirror, apply=True, say=lambda *_: None)

    _Wire.cut_after = 100_000
    source = replica.HttpSource(wire, "s" * 40, timeout=10)
    report = replica.run(source, mirror.mirror, apply=True, say=lambda *_: None)
    assert report["failed"] == [d], "the transfer broke"
    part = mirror.root / ".data" / replica.FETCH_DIRNAME / (d + ".part")
    assert part.stat().st_size == 100_000, "what came is kept"
    assert d not in mirror.vault(), "and is no vault file yet"
    assert _Wire.ranges == []

    report = replica.run(source, mirror.mirror, apply=True, say=lambda *_: None)
    assert "failed" not in report
    assert _Wire.ranges == ["bytes=100000-"], "the next run goes on from where it broke"
    assert not part.exists()
    assert (mirror.root / ".data" / d).read_bytes() == big
    assert_mirrors(mirror, main)

    # a part that is no beginning of the file is found out by its hash, and dropped
    e = main.add_book(os.urandom(200_000), "Law/e.pdf")
    part = mirror.root / ".data" / replica.FETCH_DIRNAME / (e + ".part")
    part.write_bytes(b"x" * 50_000)
    report = replica.run(source, mirror.mirror, apply=True, say=lambda *_: None)
    assert report["failed"] == [e] and not part.exists() and e not in mirror.vault()
    report = replica.run(source, mirror.mirror, apply=True, say=lambda *_: None)
    assert "failed" not in report
    assert_mirrors(mirror, main)
