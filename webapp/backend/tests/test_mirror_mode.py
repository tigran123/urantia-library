"""Mirror mode: the app on a host whose database is the main library's, applied
by replica.py (MIRROR_OF set).

Held here: nothing of the main library's is written there, whatever is asked
(every route of the app is walked); what is the mirror's own still works; a
page turn brings no complaint; no row is made on first sight; no mail goes
out; the page is told where it is; and a session ends with the password it was
made under, which is what signs a reader out of the mirror when the password
is changed on the main library.
"""
from __future__ import annotations

import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import text as sa_text

import email_utils

# The real senders, taken before conftest's `app_ctx` puts its capturing ones
# in their place for the length of a test.
REAL_SEND = email_utils._send_email
REAL_SEND_MULTIPART = email_utils._send_email_multipart

MAIN = "https://main.example"
CODE = "mirror_read_only"
H1 = "a" * 128


@pytest.fixture
def mirror(app_ctx, monkeypatch):
    monkeypatch.setenv("MIRROR_OF", MAIN + "/")       # a trailing slash is forgiven
    return app_ctx


def _refused(r) -> bool:
    return r.status_code == 403 and r.json().get("code") == CODE


def _book(TestSession, models, hash_id=H1, clearance=0):
    db = TestSession()
    try:
        db.add(models.Book(id=hash_id, title="T", original_filename="t.pdf",
                           clearance=clearance, import_date="2026-01-01T00:00:00Z"))
        db.commit()
    finally:
        db.close()


def _count(TestSession, table) -> int:
    db = TestSession()
    try:
        return db.execute(sa_text(f"SELECT count(*) FROM {table}")).scalar()
    finally:
        db.close()


# --- nothing of the main library's is written --------------------------------

# What touches only the mirror's own, by method and by address with every
# parameter written 1. Everything else that is not a read is refused.
ITS_OWN = {
    ("POST", "/api/login"),
    ("POST", "/api/logout"),
    ("POST", "/api/progress"),
    ("POST", "/api/playlists/1/share-link-copied"),
    ("DELETE", "/api/me/activity"),
    ("DELETE", "/api/admin/sessions/1"),
    ("PUT", "/api/admin/usage/settings"),
    ("POST", "/api/admin/integrity/verify/1"),
    ("POST", "/api/admin/integrity/jobs"),
    ("DELETE", "/api/admin/integrity/jobs/1"),
}


def test_every_route_that_is_not_a_read_is_refused_but_the_mirrors_own(mirror):
    """Walked, not listed: a route added to the app tomorrow is refused on a
    mirror until someone decides it is the mirror's own and names it here and
    in main._MIRROR_ALLOWS."""
    helpers, _captured, _S = mirror
    main = helpers["main"]
    helpers["make_user"]("admin@example.com", admin=True)
    refused, let_through = set(), set()
    for route in main.app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = re.sub(r"\{[^}]+\}", "1", route.path)
        for method in sorted(route.methods - {"GET", "HEAD", "OPTIONS"}):
            # An admin, signed in afresh each time: the refusal is not for want
            # of rights. (One of the calls let through is the sign-out.)
            r = helpers["client_for"]("admin@example.com").request(method, path)
            (refused if _refused(r) else let_through).add((method, path))
            if _refused(r):
                assert r.json()["main"] == MAIN
    assert let_through == ITS_OWN
    assert len(refused) > 50, "the walk met the app's routes"
    for must in (("POST", "/api/register"), ("POST", "/api/forgot-password"),
                 ("POST", "/api/reset-password"), ("POST", "/api/set-password"),
                 ("POST", "/api/legal/accept"), ("POST", "/api/admin/books/commit"),
                 ("POST", "/api/users/me/avatar"), ("PUT", "/api/users/me/settings"),
                 ("POST", "/api/feedback"), ("POST", "/api/books/1/rating"),
                 ("PUT", "/api/admin/users/1/clearance"), ("DELETE", "/api/admin/books/1")):
        assert must in refused, must


def test_the_two_mailed_links_that_write_are_refused_though_they_are_reads(mirror):
    helpers, _c, TestSession = mirror
    models = helpers["models"]
    db = TestSession()
    try:
        db.add(models.RegistrationRequest(email="new@example.com", status="pending", token="tok"))
        db.commit()
    finally:
        db.close()
    c = TestClient(helpers["main"].app)
    assert _refused(c.get("/api/admin/approve?token=tok"))
    assert _refused(c.get("/api/admin/reject?token=tok"))
    assert _count(TestSession, "registration_requests") == 1
    assert _count(TestSession, "users") == 0
    assert c.get("/api/library-stats").status_code == 200, "a read is a read"


def test_off_a_mirror_the_same_requests_go_through(app_ctx, monkeypatch):
    monkeypatch.delenv("MIRROR_OF", raising=False)
    helpers, _c, TestSession = app_ctx
    helpers["make_user"]("reader@example.com")
    _book(TestSession, helpers["models"])
    c = helpers["client_for"]("reader@example.com")
    r = c.post("/api/progress", json={"hash_id": H1, "location": "3", "percent": 0.5})
    assert r.status_code == 200 and r.json()["id"] > 0
    assert _count(TestSession, "reading_progress") == 1
    assert not _refused(c.put("/api/users/me/settings", json={"real_name": "R", "search_per_page": 50}))


# --- what a reader does there ------------------------------------------------

def test_a_reader_signs_in_reads_and_signs_out(mirror):
    helpers, _c, TestSession = mirror
    helpers["make_user"]("reader@example.com")           # its password is "x"
    # https, as a reader has it: the cookie is Secure and is not sent otherwise
    c = TestClient(helpers["main"].app, base_url="https://testserver")
    assert c.post("/api/login", json={"email": "reader@example.com", "password": "x"}).status_code == 200
    assert _count(TestSession, "auth_sessions") == 1, "the session is this host's own"
    assert c.get("/api/me").json()["email"] == "reader@example.com"
    assert c.post("/api/logout").status_code == 200
    assert c.get("/api/me").status_code == 401
    assert _count(TestSession, "auth_sessions") == 0


def test_a_place_in_a_book_is_accepted_and_not_kept(mirror):
    """Every viewer sends its place at each page turn. A refusal would be a
    complaint per page; the place is answered as a guest's is."""
    helpers, _c, TestSession = mirror
    helpers["make_user"]("reader@example.com")
    _book(TestSession, helpers["models"])
    c = helpers["client_for"]("reader@example.com")
    r = c.post("/api/progress", json={"hash_id": H1, "location": "3", "percent": 0.5})
    assert r.status_code == 200
    assert r.json() == {"id": 0, "user_id": 0, "hash_id": H1, "location": "3", "percent": 0.5}
    assert _count(TestSession, "reading_progress") == 0


def test_the_main_librarys_place_is_shown(mirror):
    helpers, _c, TestSession = mirror
    models = helpers["models"]
    uid = helpers["make_user"]("reader@example.com")
    _book(TestSession, models)
    db = TestSession()
    try:
        db.add(models.ReadingProgress(user_id=uid, hash_id=H1, location="41", percent=0.25))
        db.commit()
    finally:
        db.close()
    c = helpers["client_for"]("reader@example.com")
    assert c.get("/api/progress/" + H1).json()["location"] == "41"


def test_no_row_is_made_on_first_sight(mirror):
    """Off a mirror a reader's first look at their playlists makes a Bookshelf,
    and at their notification settings a row of them. Here both tables are the
    main library's: a row made here would take an id that arrives from there."""
    helpers, _c, TestSession = mirror
    helpers["make_user"]("reader@example.com")
    c = helpers["client_for"]("reader@example.com")
    r = c.get("/api/playlists")
    assert r.status_code == 200
    assert _count(TestSession, "playlists") == 0
    r = c.get("/api/users/me/notification-prefs")
    assert r.json() == {"email_on_reply": True, "email_on_status": True,
                        "email_weekly_summary": False}
    assert _count(TestSession, "user_notification_prefs") == 0


def test_off_a_mirror_the_bookshelf_is_made_as_before(app_ctx, monkeypatch):
    monkeypatch.delenv("MIRROR_OF", raising=False)
    helpers, _c, TestSession = app_ctx
    helpers["make_user"]("reader@example.com")
    helpers["client_for"]("reader@example.com").get("/api/playlists")
    assert _count(TestSession, "playlists") == 1


# --- no mail -----------------------------------------------------------------

class _NoSmtp:
    reached = 0

    def __init__(self, *a, **k):
        type(self).reached += 1
        raise OSError("no SMTP in a test")


def test_a_mirror_sends_no_mail(monkeypatch):
    monkeypatch.setattr(email_utils.smtplib, "SMTP_SSL", _NoSmtp)
    _NoSmtp.reached = 0
    monkeypatch.setenv("MIRROR_OF", MAIN)
    assert REAL_SEND("reader@example.com", "s", "<p>b</p>") == (False, "a mirror sends no mail")
    assert REAL_SEND_MULTIPART("reader@example.com", "s", "<p>b</p>", "b") is None
    assert _NoSmtp.reached == 0, "no connection is even tried"

    monkeypatch.delenv("MIRROR_OF")
    ok, _err = REAL_SEND("reader@example.com", "s", "<p>b</p>")
    REAL_SEND_MULTIPART("reader@example.com", "s", "<p>b</p>", "b")
    assert ok is False and _NoSmtp.reached == 2, "off a mirror both senders send"


def test_the_legal_notice_is_recorded_as_sent_and_sent_to_nobody(mirror, monkeypatch):
    """A mirror's readers are the main library's, which tells them. Recorded
    here all the same, so that this host mails no stale notice if it ever
    stops being a mirror."""
    helpers, _c, TestSession = mirror
    main = helpers["main"]
    from database import LEGAL_VERSION
    with main.database.engine.begin() as conn:
        conn.execute(sa_text("INSERT OR REPLACE INTO app_meta(key, value)"
                             " VALUES ('legal_blast_version', 'an older version')"))
    fired = []
    monkeypatch.setattr(main, "_send_legal_blast_emails", lambda: fired.append(1))
    monkeypatch.setattr(main.threading, "Thread",
                        lambda target, daemon: type("FakeT", (), {"start": lambda self: target()})())
    main._maybe_send_legal_blast()
    assert fired == []
    db = TestSession()
    try:
        assert db.execute(sa_text(
            "SELECT value FROM app_meta WHERE key = 'legal_blast_version'")).scalar() == LEGAL_VERSION
    finally:
        db.close()

    monkeypatch.delenv("MIRROR_OF")
    main._maybe_send_legal_blast()
    assert fired == [], "and it is not sent late, should the host stop being a mirror"


# --- the page is told ----------------------------------------------------------

def test_the_page_is_told_it_is_on_a_mirror_and_when_it_was_refreshed(mirror):
    helpers, _c, TestSession = mirror
    c = TestClient(helpers["main"].app)
    body = c.get("/api/library-stats").json()
    assert body["mirror_of"] == MAIN
    assert body["mirror_refreshed_at"] is None, "never refreshed yet"
    db = TestSession()
    try:
        db.execute(sa_text("INSERT INTO app_meta(key, value)"
                           " VALUES ('replica_last_ok', '2026-11-30T12:00:00Z')"))
        db.commit()
    finally:
        db.close()
    assert c.get("/api/library-stats").json()["mirror_refreshed_at"] == "2026-11-30T12:00:00Z"


def test_the_main_library_says_it_is_no_mirror(app_ctx, monkeypatch):
    monkeypatch.delenv("MIRROR_OF", raising=False)
    helpers, _c, _S = app_ctx
    body = TestClient(helpers["main"].app).get("/api/library-stats").json()
    assert body["mirror_of"] is None and "mirror_refreshed_at" not in body


# --- a session ends with its password ------------------------------------------

def _set(TestSession, models, uid, **values):
    db = TestSession()
    try:
        user = db.get(models.User, uid)
        for k, v in values.items():
            setattr(user, k, v)
        db.commit()
    finally:
        db.close()


def test_a_session_ends_when_the_password_changes_under_it(app_ctx):
    """On a mirror no request brings the change: replica.py applies the main
    library's `users` rows to the database beneath the running server. The
    session notices at its next request, on either host."""
    helpers, _c, TestSession = app_ctx
    models, main = helpers["models"], helpers["main"]
    uid = helpers["make_user"]("reader@example.com")
    other = helpers["make_user"]("other@example.com")
    c = helpers["client_for"]("reader@example.com")
    c2 = helpers["client_for"]("other@example.com")
    assert c.get("/api/me").status_code == 200 and c2.get("/api/me").status_code == 200

    old = TestSession().get(models.User, uid).hashed_password
    _set(TestSession, models, uid, hashed_password="another hash")
    assert c.get("/api/me").status_code == 401
    assert c.get("/api/library-stats").json().get("total_users") is None, "a guest now"
    _set(TestSession, models, uid, hashed_password=old)
    assert c.get("/api/me").status_code == 401, "ended, not suspended"
    assert c2.get("/api/me").status_code == 200, "nobody else's"
    assert all("hash" not in str(v) for s in main._active_sessions.values() for v in s.values()), \
        "what a session remembers of the password is a digest of its hash"
    assert other


def test_a_session_of_a_deactivated_reader_does_not_come_back_with_the_account(app_ctx):
    helpers, _c, TestSession = app_ctx
    models = helpers["models"]
    uid = helpers["make_user"]("reader@example.com")
    c = helpers["client_for"]("reader@example.com")
    assert c.get("/api/me").status_code == 200
    _set(TestSession, models, uid, is_active=False)
    assert c.get("/api/me").status_code == 401
    _set(TestSession, models, uid, is_active=True)
    assert c.get("/api/me").status_code == 401
