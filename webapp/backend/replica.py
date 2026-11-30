"""One-way replication of the library from a main host to a mirror.

The main host answers four read-only requests (routers/replica.py); a mirror
asks them on a timer and applies what differs to its own tree and its own live
database. This module holds what both ends must agree on: which tables and
columns cross, how a table's digest is taken, and how an export is built.

Standard library only, and it imports nothing of the web application: the job
on a mirror runs it without `main`, whose import writes to the database.

What crosses is decided here and nowhere else. A table or column added to the
schema must be put in one of the lists below; tests/test_replica_export.py
fails until it is, so that nothing new travels, or fails to, by accident.
"""
import argparse
import calendar
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# --- what crosses ------------------------------------------------------------
#
# table -> (key columns, replicated columns), parents before children: the
# order an apply inserts in. The key orders a table's rows for its digest.
REPLICATED = {
    "users": (("id",), (
        "id", "email", "hashed_password", "is_active", "is_admin", "clearance",
        "avatar_url", "real_name", "search_per_page", "accepted_legal_at",
        "legal_version_accepted")),
    "books": (("id",), (
        "id", "title", "author", "publisher", "published", "description",
        "tags", "series", "languages", "identifiers", "original_filename",
        "needs_review", "clearance", "import_date", "size", "duration",
        "bitrate")),
    "book_locations": (("symlink_path",), ("symlink_path", "hash_id")),
    "book_recommendations": (("hash_id",), (
        "hash_id", "recommended_by", "recommended_at")),
    "playlists": (("id",), (
        "id", "owner_id", "name", "description", "visibility", "kind",
        "share_token", "created_at", "updated_at")),
    "playlist_items": (("id",), (
        "id", "playlist_id", "item_type", "book_hash_id", "dir_path",
        "position", "added_at")),
    "book_comments": (("id",), (
        "id", "user_id", "hash_id", "parent_id", "body", "status",
        "created_at", "updated_at")),
    "favorites": (("id",), ("id", "user_id", "hash_id", "added_date")),
    "reading_progress": (("id",), (
        "id", "user_id", "hash_id", "location", "percent")),
    "directory_favorites": (("id",), ("id", "user_id", "path", "added_date")),
    "book_ratings": (("id",), (
        "id", "user_id", "hash_id", "rating", "created_at", "updated_at")),
    "annotations": (("id",), (
        "id", "user_id", "hash_id", "anchor", "selected_text", "text_prefix",
        "text_suffix", "body", "is_public", "status", "created_at",
        "updated_at")),
    "user_notification_prefs": (("user_id",), (
        "user_id", "email_on_reply", "email_on_status", "email_weekly_summary",
        "updated_at")),
}

# Columns of a replicated table that each host writes for itself: the time a
# reader was last seen there, the result of that host's own integrity check.
PER_HOST_COLUMNS = {
    "users": ("last_seen_at",),
    "books": ("last_verified_at", "last_verified_ok", "last_verified_mode",
              "last_verified_error"),
}

# Each host's own: never sent, never touched by an apply.
OWN_TABLES = ("auth_sessions", "usage_events", "admin_audit_log", "app_meta",
              "admin_feedback_settings")

# What a mirror does not have at all: requests and tokens that are live links
# (an approval, a password reset), and the messages readers send the admins.
ABSENT_ON_MIRROR = ("registration_requests", "password_reset_tokens",
                    "feedback_threads", "feedback_recipients",
                    "feedback_messages", "feedback_attachments")

# The export's own tables, beside the replicated ones.
EXPORT_EXTRAS = ("_meta", "_rekeys", "_covers", "_avatars")

# What a mirror's catalog for other hosts holds: the books and where they lie,
# and nothing of any reader. A host that copies the books from a mirror (a
# family's storage, say) takes this file and never the live database: every
# other table is in it, empty, so the library's code can open it as it is.
CATALOG_TABLES = ("books", "book_locations", "book_recommendations")

HASH_RE = re.compile(r"^[0-9a-f]{128}$")
COVER_RE = re.compile(r"^[0-9a-f]{128}\.jpg$")
AVATAR_RE = re.compile(r"^[0-9]+_[0-9a-f]{32}\.jpg$")
AVATAR_URL_PREFIX = "/api/avatars/"

# A secret shorter than this is no secret: the answers stay off.
MIN_SECRET_LENGTH = 32   # config.replica_secret holds the running app to it


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def table_columns(conn, table: str, schema: str = "main") -> list[str]:
    """The table's columns as that database has them, in its own order."""
    return [r[1] for r in conn.execute(
        f"PRAGMA {_q(schema)}.table_info({_q(table)})")]


def replicated_columns(conn, table: str, schema: str = "main") -> list[str]:
    """The columns of `table` that cross, as far as this database has them.

    A database made from the models and not from lib_schema.sql lacks two
    columns of the dormant favourites' tables; what is absent is left out. A
    key column absent is another matter: nothing can be ordered or matched."""
    keys, cols = REPLICATED[table]
    have = set(table_columns(conn, table, schema))
    missing = [k for k in keys if k not in have]
    if missing:
        raise RuntimeError(f"{schema}.{table} has no column {missing[0]}")
    return [c for c in cols if c in have]


def _plain(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"b": bytes(value).hex()}
    raise TypeError(type(value).__name__)


def table_digest(conn, table: str, schema: str = "main") -> dict:
    """{"rows": n, "digest": hex}: SHA-256 over the table's replicated columns,
    row by row in key order. Two hosts whose rows are the same get the same
    digest, whatever each wrote in its own columns."""
    keys, _ = REPLICATED[table]
    cols = replicated_columns(conn, table, schema)
    h = hashlib.sha256()
    h.update(json.dumps(cols).encode("utf-8") + b"\n")
    n = 0
    sql = (f"SELECT {', '.join(_q(c) for c in cols)} FROM {_q(schema)}.{_q(table)}"
           f" ORDER BY {', '.join(_q(k) for k in keys)}")
    for row in conn.execute(sql):
        h.update(json.dumps(list(row), ensure_ascii=False, separators=(",", ":"),
                            default=_plain).encode("utf-8") + b"\n")
        n += 1
    return {"rows": n, "digest": h.hexdigest()}


def digests(conn, schema: str = "main") -> dict:
    """Every replicated table's digest. For one consistent answer the caller
    holds a read transaction over the call."""
    return {t: table_digest(conn, t, schema) for t in REPLICATED}


def schema_version(conn, schema: str = "main") -> int:
    row = conn.execute(
        f"SELECT value FROM {_q(schema)}.app_meta WHERE key = 'schema_version'"
    ).fetchone()
    return int(row[0]) if row else 0


# --- the files beside the tables ---------------------------------------------
#
# A cover has no column: a book has one if the file is there, and it can be
# changed without the book's hash changing. So the covers, and the avatars the
# accounts name, are compared as listings of (name, size, mtime).

def book_ids(conn, schema: str = "main") -> set:
    return {r[0] for r in conn.execute(f"SELECT id FROM {_q(schema)}.books")}


def avatar_names(conn, schema: str = "main") -> set:
    """The avatar files the accounts name."""
    out = set()
    for (url,) in conn.execute(
            f"SELECT avatar_url FROM {_q(schema)}.users WHERE avatar_url IS NOT NULL"):
        if isinstance(url, str) and url.startswith(AVATAR_URL_PREFIX):
            name = url[len(AVATAR_URL_PREFIX):]
            if AVATAR_RE.match(name):
                out.add(name)
    return out


def _listing(directory: str, wanted) -> list:
    out = []
    try:
        it = os.scandir(directory)
    except FileNotFoundError:
        return out
    with it:
        for e in it:
            if wanted(e.name) and e.is_file(follow_symlinks=False):
                st = e.stat(follow_symlinks=False)
                out.append((e.name, st.st_size, int(st.st_mtime)))
    out.sort()
    return out


def covers_listing(covers_dir: str, ids: set) -> list:
    """(name, size, mtime) of each cover of a book in `ids`. A cover whose book
    has no row is public to the app, so it is never listed and never sent."""
    return _listing(covers_dir, lambda n: bool(COVER_RE.match(n)) and n[:128] in ids)


def avatars_listing(avatars_dir: str, names: set) -> list:
    return _listing(avatars_dir, lambda n: n in names)


def listing_digest(listing) -> dict:
    h = hashlib.sha256()
    for name, size, mtime in listing:
        h.update(f"{name} {size} {mtime}\n".encode("utf-8"))
    return {"count": len(listing), "digest": h.hexdigest()}


def rekeys(conn, schema: str = "main") -> list:
    """(old hash, new hash, when) of every book whose file was replaced, from
    the audit log. A replace gives a book a new id; a mirror uses the pair to
    keep its own records of that book on it."""
    out = []
    for at, details in conn.execute(
            f"SELECT created_at, details_json FROM {_q(schema)}.admin_audit_log"
            " WHERE action = 'book.replace' ORDER BY id"):
        try:
            d = json.loads(details or "{}")
        except ValueError:
            continue
        old, new = d.get("old_hash"), d.get("new_hash")
        if (isinstance(old, str) and isinstance(new, str)
                and HASH_RE.match(old) and HASH_RE.match(new) and old != new):
            out.append((old, new, at))
    return out


# --- what the main host answers ----------------------------------------------

def state(conn, covers_dir: str, avatars_dir: str) -> dict:
    """What a mirror compares itself with every time it asks: small, and cheap
    to make. `conn` is a DB-API connection to the live database, with no
    transaction open."""
    conn.execute("BEGIN")
    try:
        version = schema_version(conn)
        tables = digests(conn)
        ids = book_ids(conn)
        names = avatar_names(conn)
    finally:
        conn.rollback()
    return {
        "schema_version": version,
        "tables": tables,
        "covers": listing_digest(covers_listing(covers_dir, ids)),
        "avatars": listing_digest(avatars_listing(avatars_dir, names)),
    }


OMITTABLE = tuple(REPLICATED) + ("_covers", "_avatars")


def build_export(conn, dest: str, covers_dir: str, avatars_dir: str,
                 omit=()) -> dict:
    """Write to `dest`, a file that does not exist yet, a SQLite database
    holding the replicated tables as one read transaction saw them, with their
    digests, the books replaced, and the listings of covers and avatars.

    Made by copying the named columns into a fresh file, never by copying the
    database and deleting from the copy: deleted rows stay in a file's free
    pages, and those would be sessions, reset tokens and readers' addresses.

    `omit` names what the asker already has (tables, `_covers`, `_avatars`):
    left out of the file, but still stated in it, from the same instant. The
    books' tables are nearly all of an export (8 MB of 8.1, compressed, on
    2026-11-30) and change when an admin changes the library; what readers do
    changes all day and is kilobytes. An asker that omitted a table checks the
    digest stated for it against its own: equal, and what it holds together
    with what it was sent is the main library at that instant.

    Returns what `state` returns, for the same instant."""
    omit = set(omit)
    unknown = omit - set(OMITTABLE)
    if unknown:
        raise ValueError("not a part of an export: " + ", ".join(sorted(unknown)))
    conn.execute("ATTACH DATABASE ? AS exp", (dest,))
    try:
        conn.execute("BEGIN")
        try:
            tables = {}
            for table in REPLICATED:
                if table in omit:
                    tables[table] = table_digest(conn, table, "main")
                    continue
                cols = ", ".join(_q(c) for c in replicated_columns(conn, table))
                conn.execute(f"CREATE TABLE exp.{_q(table)} AS"
                             f" SELECT {cols} FROM main.{_q(table)}")
                tables[table] = table_digest(conn, table, "exp")
            version = schema_version(conn)
            covers = covers_listing(covers_dir, book_ids(conn, "main"))
            avatars = avatars_listing(avatars_dir, avatar_names(conn, "main"))
            answer = {
                "schema_version": version,
                "tables": tables,
                "covers": listing_digest(covers),
                "avatars": listing_digest(avatars),
            }
            conn.execute("CREATE TABLE exp._meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO exp._meta VALUES ('state', ?)",
                         (json.dumps(answer, sort_keys=True),))
            conn.execute("CREATE TABLE exp._rekeys (old_hash TEXT, new_hash TEXT, at TEXT)")
            conn.executemany("INSERT INTO exp._rekeys VALUES (?, ?, ?)", rekeys(conn))
            for name, listing in (("_covers", covers), ("_avatars", avatars)):
                if name in omit:
                    continue
                conn.execute(f"CREATE TABLE exp.{name}"
                             " (name TEXT PRIMARY KEY, size INTEGER, mtime INTEGER)")
                conn.executemany(f"INSERT INTO exp.{name} VALUES (?, ?, ?)", listing)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute("DETACH DATABASE exp")
    return answer


def compress(src: str, dest: str) -> int:
    """gzip `src` into `dest`; returns the compressed size."""
    with open(src, "rb") as f, gzip.open(dest, "wb", compresslevel=6) as g:
        shutil.copyfileobj(f, g, 1024 * 1024)
    return os.path.getsize(dest)


# =============================================================================
# The mirror's job:  python replica.py plan | sync
# =============================================================================
#
# One run asks the main library its state, compares it with this host's own
# tables and files, fetches what differs and applies it. `plan` stops before
# anything is changed and says what a run would do.
#
# The order is what keeps a book from ever being readable beyond its clearance
# (the app serves a link whose book has no row to any signed-in reader, and a
# cover whose book has no row to anyone):
#
#   the accounts, in a transaction of their own;
#   the missing vault files, each renamed into place only if its BLAKE2b is
#     its name (a bare vault file is reachable by nobody);
#   the rows, in ONE transaction, and inside it, before its commit, the links
#     and covers of books that are going;
#   then the new links, the links no row names, the covers, the vault files no
#     row names, and the directories a removal left empty;
#   and last, after a run with nothing missing, the catalog for other hosts,
#     if the books' tables have moved since it was made (below).
#
# A run that dies anywhere is finished by the next: every step compares what
# is there with what should be, and none remembers what an earlier run did.

FETCH_DIRNAME = ".replica"      # beside the vault: a rename into it stays on one file system
LOCK_NAME = "replica.lock"
META_LAST_OK = "replica_last_ok"
CATALOG_NAME = "catalog.db"     # beside lib.db
META_CATALOG_OF = "catalog_of"  # in the catalog: what it was made of
# Top-level names of /Books that are not the library (config._TOPDIR_SKIPLIST;
# tests/test_replica_apply.py holds the two equal).
SKIP_TOPLEVEL = frozenset({".claude", ".antigravitycli", ".vscode", ".data",
                           "CLAUDE.md", "GEMINI.md", "urantia-library"})
RECOMMENDED = "Recommended"
_CHUNK = 8 * 1024 * 1024


class Refused(Exception):
    """This run changes nothing; the text says why."""


class Unreachable(Exception):
    """The main library did not answer; the mirror goes on with what it has."""


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def blake2b_of(path: str) -> str:
    h = hashlib.blake2b()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


class Mirror:
    """Where this host keeps the library."""

    def __init__(self, books_dir: str):
        self.books = os.path.abspath(books_dir)
        self.data = os.path.join(self.books, ".data")
        self.covers = os.path.join(self.data, "covers")
        self.avatars = os.path.join(self.data, "avatars")
        self.db = os.path.join(self.data, "db", "lib.db")
        self.fetch = os.path.join(self.data, FETCH_DIRNAME)
        self.catalog = os.path.join(self.data, "db", CATALOG_NAME)

    def connect(self):
        # uri=True so that an export can be attached by a read-only address.
        conn = sqlite3.connect("file:" + urllib.parse.quote(self.db), uri=True,
                               isolation_level=None, timeout=30)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def vault_ids(self) -> set:
        out = set()
        with os.scandir(self.data) as it:
            for e in it:
                if HASH_RE.match(e.name) and e.is_file(follow_symlinks=False):
                    out.add(e.name)
        return out

    def vault_link(self, path: str):
        """The hash a symlink leads to if it leads into the vault, else None.
        Read from the link's own words, so a link whose file is missing counts."""
        try:
            target = os.readlink(path)
        except OSError:
            return None
        resolved = os.path.normpath(os.path.join(os.path.dirname(path), target))
        name = os.path.basename(resolved)
        if os.path.dirname(resolved) == self.data and HASH_RE.match(name):
            return name
        return None

    def tree_links(self) -> dict:
        """{path relative to the library: hash} of every link in the tree that
        leads into the vault. Nothing else in the tree is this job's."""
        out = {}

        def note(path):
            h = self.vault_link(path)
            if h:
                out[os.path.relpath(path, self.books)] = h

        for name in os.listdir(self.books):
            if name in SKIP_TOPLEVEL:
                continue
            top = os.path.join(self.books, name)
            if os.path.islink(top):
                note(top)
            elif os.path.isdir(top):
                for root, dirs, files in os.walk(top, followlinks=False):
                    for n in dirs + files:
                        p = os.path.join(root, n)
                        if os.path.islink(p):
                            note(p)
        return out


# --- where the main library is asked ----------------------------------------

class HttpSource:
    """The main library over HTTPS, the secret in a header."""

    def __init__(self, base: str, secret: str, timeout: float = 60):
        self.base = base.rstrip("/")
        url = urllib.parse.urlsplit(self.base)
        loopback = url.hostname in ("127.0.0.1", "localhost", "::1")
        if url.scheme != "https" and not (url.scheme == "http" and loopback):
            raise Refused(f"MIRROR_OF must be an https address, not {base!r}:"
                          " the secret is not sent in the clear")
        self.headers = {"Authorization": "Bearer " + secret, "User-Agent": "ulib-replica"}
        self.timeout = timeout
        self.context = ssl.create_default_context()

    def _open(self, path: str, headers=None):
        req = urllib.request.Request(self.base + path, headers={**self.headers, **(headers or {})})
        kwargs = {"context": self.context} if self.base.startswith("https") else {}
        return urllib.request.urlopen(req, timeout=self.timeout, **kwargs)

    def state(self) -> dict:
        try:
            with self._open("/api/replica/state") as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise Unreachable(
                    "the main library answers 404: the secret is not the one it has,"
                    " or it has none set") from None
            raise Unreachable(f"the main library answers {e.code}") from None
        except (OSError, ValueError) as e:
            raise Unreachable(f"the main library does not answer ({e})") from None

    def export(self, omit, dest: str) -> None:
        query = "?omit=" + ",".join(sorted(omit)) if omit else ""
        packed = dest + ".gz"
        with self._open("/api/replica/export" + query) as r, open(packed, "wb") as f:
            shutil.copyfileobj(r, f, 1024 * 1024)
        with gzip.open(packed, "rb") as g, open(dest, "wb") as f:
            shutil.copyfileobj(g, f, 1024 * 1024)
        os.remove(packed)

    def blob(self, hash_id: str, dest: str) -> None:
        """Into `dest`, going on from what a broken transfer left there. Returns
        only with the whole file; a transfer cut short raises and leaves what
        came, for the next run to go on from (a response that ends early is
        not an error to urllib when it is read in pieces)."""
        have = os.path.getsize(dest) if os.path.exists(dest) else 0
        try:
            r = self._open("/api/replica/blob/" + hash_id,
                           {"Range": f"bytes={have}-"} if have else None)
        except urllib.error.HTTPError as e:
            if e.code == 416 and have:        # what is there is not a beginning of it
                os.remove(dest)
                return self.blob(hash_id, dest)
            raise
        with r:
            resumed = bool(have) and r.status == 206
            length = int(r.headers.get("Content-Length") or 0)
            total = length + have if resumed else length
            with open(dest, "ab" if resumed else "wb") as f:
                shutil.copyfileobj(r, f, 1024 * 1024)
        got = os.path.getsize(dest)
        if got < total:
            raise OSError(f"the transfer broke at {got} of {total} bytes")

    def file(self, kind: str, name: str, dest: str) -> None:
        with self._open(f"/api/replica/file/{kind}/{name}") as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 1024 * 1024)


# --- one run -------------------------------------------------------------------

def _local_state(conn, mirror: Mirror) -> dict:
    conn.execute("BEGIN")
    try:
        return {
            "schema_version": schema_version(conn),
            "tables": digests(conn),
            "covers": listing_digest(covers_listing(mirror.covers, book_ids(conn))),
            "avatars": listing_digest(avatars_listing(mirror.avatars, avatar_names(conn))),
        }
    finally:
        conn.execute("ROLLBACK")


def _open_export(path: str):
    exp = sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro&immutable=1", uri=True)
    if exp.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise Refused("the export is not a sound database")
    row = exp.execute("SELECT value FROM _meta WHERE key = 'state'").fetchone()
    stated = json.loads(row[0])
    have = {r[0] for r in exp.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for table in REPLICATED:
        if table in have and table_digest(exp, table) != stated["tables"][table]:
            raise Refused(f"the export's {table} is not what it states")
    return exp, stated, have


def _fetch_export(source, mirror: Mirror, local: dict, remote: dict, tmp: str):
    """The export of what differs, checked: what it leaves out is stated in it
    with the digest this host has, so the two together are the main library at
    one instant. Where a table moved between the question and the answer, the
    whole is asked once more."""
    omit = {t for t in REPLICATED if local["tables"][t] == remote["tables"][t]}
    for part in ("covers", "avatars"):
        if local[part] == remote[part]:
            omit.add("_" + part)
    for attempt in (1, 2):
        path = os.path.join(tmp, f"export-{attempt}.db")
        source.export(omit, path)
        exp, stated, have = _open_export(path)
        if stated["schema_version"] != local["schema_version"]:
            raise Refused(
                f"the main library is at schema {stated['schema_version']}, this host at"
                f" {local['schema_version']}: deploy the code here first")
        stale = [t for t in REPLICATED
                 if t not in have and stated["tables"][t] != local["tables"][t]]
        stale += [p for p in ("covers", "avatars")
                  if "_" + p not in have and stated[p] != local[p]]
        if not stale:
            return exp, stated, have, path
        exp.close()
        omit = set()
    raise Refused("the main library changed twice while it was being asked; the next run will do")


def _cols(conn, table: str) -> list:
    """The columns an apply copies: what the export has of the table and this
    database has too, in the order replica.py names them."""
    here = set(table_columns(conn, table, "main"))
    return [c for c in replicated_columns(conn, table, "exp") if c in here]


def _delete_missing(conn, table: str) -> int:
    keys = REPLICATED[table][0]
    k = ", ".join(_q(c) for c in keys)
    return conn.execute(
        f"DELETE FROM main.{_q(table)} WHERE ({k}) NOT IN (SELECT {k} FROM exp.{_q(table)})"
    ).rowcount


def _upsert(conn, table: str) -> int:
    """Change in place what differs and add what is new; never delete and
    insert: a host's own tables hang on `users` and `books`, and a deleted row
    takes them with it (a reader's sessions here) or cuts them loose."""
    keys = REPLICATED[table][0]
    cols = _cols(conn, table)
    rest = [c for c in cols if c not in keys]
    collist = ", ".join(_q(c) for c in cols)
    sql = (f"INSERT INTO main.{_q(table)} AS t ({collist})"
           f" SELECT {collist} FROM exp.{_q(table)} WHERE true"
           f" ON CONFLICT ({', '.join(_q(k) for k in keys)}) DO ")
    if rest:
        sql += ("UPDATE SET " + ", ".join(f"{_q(c)} = excluded.{_q(c)}" for c in rest)
                + " WHERE " + " OR ".join(f"t.{_q(c)} IS NOT excluded.{_q(c)}" for c in rest))
    else:
        sql += "NOTHING"
    return conn.execute(sql).rowcount


def _refill(conn, table: str) -> int:
    """Empty and fill again: for the tables nothing of a host's own refers to."""
    collist = ", ".join(_q(c) for c in _cols(conn, table))
    conn.execute(f"DELETE FROM main.{_q(table)}")
    return conn.execute(f"INSERT INTO main.{_q(table)} ({collist})"
                        f" SELECT {collist} FROM exp.{_q(table)}").rowcount


def _apply_users(conn) -> dict:
    """Inside a transaction, the export attached as `exp`."""
    # A reader whose password changed there, or who was deactivated there, is
    # signed out here: these are this host's own sessions, and no later step
    # would end them.
    ended = conn.execute(
        "DELETE FROM main.auth_sessions WHERE user_id IN ("
        " SELECT m.id FROM main.users m JOIN exp.users e ON e.id = m.id"
        " WHERE m.hashed_password IS NOT e.hashed_password"
        "    OR (m.is_active AND NOT e.is_active))").rowcount
    gone = _delete_missing(conn, "users")
    # `email` is unique and SQLite checks it row by row: two accounts that
    # exchanged addresses would stop the upsert half way. Each account whose
    # address changes is parked on a value no address can be.
    conn.execute(
        "UPDATE main.users SET email = char(0) || id WHERE id IN ("
        " SELECT m.id FROM main.users m JOIN exp.users e ON e.id = m.id"
        " WHERE m.email IS NOT e.email)")
    return {"users": _upsert(conn, "users"), "users gone": gone, "sessions ended": ended}


# Children before parents, though the cascade would do it: plain is better here.
_ABSENT_ORDER = ("feedback_attachments", "feedback_messages", "feedback_recipients",
                 "feedback_threads", "password_reset_tokens", "registration_requests")


def _absent_rows(conn) -> int:
    return sum(conn.execute(f"SELECT count(*) FROM main.{_q(t)}").fetchone()[0]
               for t in _ABSENT_ORDER)


def _empty_absent(conn) -> None:
    """What a mirror does not have: a request waiting for approval and a reset
    token are live links, and a copy of the main library's would work here."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in _ABSENT_ORDER:
            conn.execute(f"DELETE FROM main.{_q(table)}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _unlink_quiet(path: str) -> bool:
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False


def _place_link(mirror: Mirror, rel: str, hash_id: str, warn) -> bool:
    """The link at `rel` made to lead to the vault file, by a relative target
    as the app writes them, and swapped in whole. True if anything changed."""
    link = os.path.join(mirror.books, rel)
    parent = os.path.dirname(link)
    target = os.path.relpath(os.path.join(mirror.data, hash_id), parent)
    if os.path.islink(link):
        if os.readlink(link) == target:
            return False
    elif os.path.lexists(link):
        warn(f"{rel} is in the way and is no link; left as it is")
        return False
    try:
        os.makedirs(parent, exist_ok=True)
        tmp = link + ".replica-tmp"
        _unlink_quiet(tmp)
        os.symlink(target, tmp)
        os.replace(tmp, link)
    except OSError as e:
        warn(f"{rel}: {e}")
        return False
    return True


def _prune_dirs(mirror: Mirror, rels) -> None:
    """Remove the directories that removing these links left empty, upward,
    never the library's root and never Recommended itself."""
    keep = {mirror.books, os.path.join(mirror.books, RECOMMENDED)}
    for d in sorted({os.path.dirname(os.path.join(mirror.books, r)) for r in rels},
                    key=len, reverse=True):
        while d not in keep and d.startswith(mirror.books + os.sep):
            try:
                os.rmdir(d)
            except OSError:
                break
            d = os.path.dirname(d)


def run(source, mirror: Mirror, *, apply: bool, max_delete: int = 200,
        max_users_gone: int = 5, say=print) -> dict:
    """One run. Returns what it did (or, with apply=False, would do).
    Raises Unreachable or Refused, having changed nothing, or nothing more."""
    warnings = []

    def warn(text):
        warnings.append(text)
        say("replica: WARNING " + text)

    remote = source.state()
    conn = mirror.connect()
    tmp = tempfile.mkdtemp(prefix="ulib-replica-job-")
    exp = None
    try:
        local = _local_state(conn, mirror)
        if remote["schema_version"] != local["schema_version"]:
            raise Refused(
                f"the main library is at schema {remote['schema_version']}, this host at"
                f" {local['schema_version']}: deploy the code here first")

        same = all(local[k] == remote[k] for k in ("tables", "covers", "avatars"))
        exp = have = exp_path = None
        if not same:
            exp, stated, have, exp_path = _fetch_export(source, mirror, local, remote, tmp)

        def target(table, sql_exp, sql_main):
            if have is not None and table in have:
                return exp.execute(sql_exp).fetchall()
            return conn.execute(sql_main).fetchall()

        want_books = {r[0] for r in target(
            "books", "SELECT id FROM books", "SELECT id FROM main.books")}
        want_links = dict(target(
            "book_locations", "SELECT symlink_path, hash_id FROM book_locations",
            "SELECT symlink_path, hash_id FROM main.book_locations"))
        want_users = {r[0] for r in target(
            "users", "SELECT id FROM users", "SELECT id FROM main.users")}
        have_books = book_ids(conn)
        have_users = {r[0] for r in conn.execute("SELECT id FROM main.users")}
        vault = mirror.vault_ids()
        links = mirror.tree_links()

        going = have_books - want_books
        fetch = sorted(want_books - vault)
        surplus = sorted(vault - want_books)
        make = {p: h for p, h in want_links.items() if links.get(p) != h}
        stray = sorted(p for p in links if p not in want_links)

        if have is not None and "_covers" in have:
            want_covers = {n: (s, m) for n, s, m in exp.execute("SELECT name, size, mtime FROM _covers")}
            got_covers = {n: (s, m) for n, s, m in _listing(
                mirror.covers, lambda n: bool(COVER_RE.match(n)))}
            cover_fetch = sorted(n for n, v in want_covers.items() if got_covers.get(n) != v)
            cover_drop = sorted(n for n in got_covers if n not in want_covers)
        else:
            want_covers, cover_fetch = {}, []
            # nothing to fetch; still no cover may outlive its book
            cover_drop = sorted(n for n, _, _ in _listing(
                mirror.covers, lambda n: bool(COVER_RE.match(n)) and n[:128] in going))
        if have is not None and "_avatars" in have:
            want_avatars = {n: (s, m) for n, s, m in exp.execute("SELECT name, size, mtime FROM _avatars")}
            got_avatars = {n: (s, m) for n, s, m in _listing(
                mirror.avatars, lambda n: bool(AVATAR_RE.match(n)))}
            avatar_fetch = sorted(n for n, v in want_avatars.items() if got_avatars.get(n) != v)
            avatar_drop = sorted(n for n in got_avatars if n not in want_avatars)
        else:
            want_avatars, avatar_fetch, avatar_drop = {}, [], []

        tables = [] if have is None else [t for t in REPLICATED if t in have]
        absent = _absent_rows(conn)
        report = {
            "tables": tables,
            "books to add": len(want_books - have_books), "books going": len(going),
            "vault files to fetch": len(fetch), "vault files to remove": len(surplus),
            "links to make": len(make), "links to remove": len(stray),
            "covers to fetch": len(cover_fetch), "covers to remove": len(cover_drop),
            "avatars to fetch": len(avatar_fetch), "avatars to remove": len(avatar_drop),
            "accounts to add": len(want_users - have_users),
            "accounts going": len(have_users - want_users),
            "rows a mirror does not keep": absent,
            "examples": {"links to remove": stray[:5], "links to make": sorted(make)[:5],
                         "vault files to remove": [h[:16] for h in surplus[:5]]},
            "warnings": warnings,
        }
        work = bool(tables or fetch or surplus or make or stray or cover_fetch
                    or cover_drop or avatar_fetch or avatar_drop or absent)
        report["changed"] = work

        # A broken source must not empty the mirror.
        if not want_books:
            raise Refused("the main library states no books at all")
        if not want_users:
            raise Refused("the main library states no accounts at all")
        if len(going) > max_delete or len(surplus) > max_delete:
            raise Refused(
                f"{len(going)} books would go and {len(surplus)} vault files be removed,"
                f" more than REPLICA_MAX_DELETE={max_delete}")
        if len(have_users - want_users) > max_users_gone:
            raise Refused(f"{len(have_users - want_users)} accounts would go,"
                          f" more than {max_users_gone}")

        if not apply or not work:
            if apply:
                report["catalog"] = _keep_catalog(conn, mirror, warn)
                _note_ok(conn)
            return report

        if exp is not None:
            exp.close()
            conn.execute("ATTACH DATABASE ? AS exp",
                         (f"file:{urllib.parse.quote(exp_path)}?mode=ro&immutable=1",))

        done = {}
        if absent:
            _empty_absent(conn)
        # 1. The accounts, so that a new reader does not wait for a download.
        if "users" in tables:
            conn.execute("BEGIN IMMEDIATE")
            try:
                done.update(_apply_users(conn))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            os.makedirs(mirror.avatars, exist_ok=True)
        for name in avatar_fetch:
            _fetch_file(source, "avatars", name, mirror.avatars, want_avatars[name], tmp, warn)
        for name in avatar_drop:
            _unlink_quiet(os.path.join(mirror.avatars, name))

        # 2. The vault files that are missing.
        failed = []
        if fetch:
            os.makedirs(mirror.fetch, exist_ok=True)
        for h in fetch:
            part = os.path.join(mirror.fetch, h + ".part")
            try:
                source.blob(h, part)        # whole, or it raises and the part stays
                if blake2b_of(part) != h:
                    os.remove(part)         # whole and wrong: nothing to build on
                    raise ValueError("what arrived is not the file of that name")
                os.chmod(part, 0o644)
                os.replace(part, os.path.join(mirror.data, h))
            except Exception as e:  # noqa: BLE001 - one file must not stop the rest
                failed.append(h)
                warn(f"vault file {h[:16]}… not fetched: {e}")
        done["vault files fetched"] = len(fetch) - len(failed)

        # 3. The rows, and inside their transaction what must go before a book's
        #    row does.
        if [t for t in tables if t != "users"]:
            going_links = [p for p, h in links.items() if h in going]
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("PRAGMA defer_foreign_keys = ON")
                if "books" in tables:
                    done["books"] = _upsert(conn, "books")
                    # A replaced file is a new book id there; this host's own
                    # record of what was opened follows the book.
                    for old, new, _at in conn.execute("SELECT * FROM exp._rekeys").fetchall():
                        if old in going and new in want_books:
                            conn.execute("UPDATE main.usage_events SET hash_id = ?"
                                         " WHERE hash_id = ?", (new, old))
                    done["books gone"] = _delete_missing(conn, "books")
                if "book_locations" in tables:
                    _delete_missing(conn, "book_locations")
                    done["locations"] = _upsert(conn, "book_locations")
                for table in tables:
                    if table not in ("users", "books", "book_locations"):
                        done[table] = _refill(conn, table)
                broken = conn.execute("PRAGMA main.foreign_key_check").fetchall()
                if broken:
                    raise Refused(f"the rows would not hold together ({len(broken)}"
                                  f" references, first in {broken[0][0]}); nothing applied")
                for p in going_links:
                    _unlink_quiet(os.path.join(mirror.books, p))
                for name in cover_drop:
                    if name[:128] in going:
                        _unlink_quiet(os.path.join(mirror.covers, name))
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        if exp is not None:
            conn.execute("DETACH DATABASE exp")

        # 4. The files, now that every row is as it should be.
        os.makedirs(os.path.join(mirror.books, RECOMMENDED), exist_ok=True)
        done["links made"] = sum(_place_link(mirror, p, h, warn) for p, h in sorted(make.items()))
        removed = [p for p in stray if _unlink_quiet(os.path.join(mirror.books, p))]
        done["links removed"] = len(removed)
        os.makedirs(mirror.covers, exist_ok=True)
        for name in cover_fetch:
            _fetch_file(source, "covers", name, mirror.covers, want_covers[name], tmp, warn)
        for name in cover_drop:
            _unlink_quiet(os.path.join(mirror.covers, name))
        for h in surplus:
            _unlink_quiet(os.path.join(mirror.data, h))
        done["vault files removed"] = len(surplus)
        _prune_dirs(mirror, removed + [p for p, h in links.items() if h in going])

        report["done"] = done
        if failed:
            report["failed"] = failed
        else:
            report["catalog"] = _keep_catalog(conn, mirror, warn)
            _note_ok(conn)
        return report
    finally:
        if exp is not None:
            exp.close()
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _fetch_file(source, kind: str, name: str, directory: str, size_mtime, tmp: str, warn) -> None:
    """A cover or an avatar, put in place whole and given the main library's
    time, so that the two listings agree."""
    part = os.path.join(tmp, name)
    try:
        source.file(kind, name, part)
        os.chmod(part, 0o644)
        os.utime(part, (size_mtime[1], size_mtime[1]))
        dest = os.path.join(directory, name)
        try:
            os.replace(part, dest)
        except OSError:               # the scratch directory is another file system
            shutil.copy2(part, dest + ".replica-tmp")
            os.replace(dest + ".replica-tmp", dest)
            os.remove(part)
    except Exception as e:  # noqa: BLE001
        warn(f"{kind} {name[:16]}… not fetched: {e}")


def _note_ok(conn) -> None:
    conn.execute("INSERT INTO main.app_meta(key, value) VALUES (?, ?)"
                 " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (META_LAST_OK, now_iso()))


def last_ok(conn):
    row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (META_LAST_OK,)).fetchone()
    return row[0] if row else None


# --- the catalog a mirror keeps for other hosts -------------------------------
#
# Another host of the family's copies the books from the mirror, and with them
# a catalog of what they are. It must not have the readers: the accounts, what
# they did, the sessions and addresses. So the job, which alone holds the live
# database here, writes `catalog.db` beside it: a fresh file, never a copy with
# rows deleted (their bytes would stay in its free pages), made again when the
# books' tables have moved since, and renamed into place whole.

def catalog_stamp(conn, schema: str = "main") -> dict:
    """What a catalog of this database would be made of: the schema version
    and the digests of the catalog's tables. The caller holds a read
    transaction over the call for one consistent answer."""
    return {"schema_version": schema_version(conn, schema),
            "tables": {t: table_digest(conn, t, schema) for t in CATALOG_TABLES}}


def catalog_stamp_of(path: str):
    """The stamp a catalog file was made with, or None if it is missing,
    unreadable or carries none."""
    if not os.path.exists(path):
        return None
    try:
        cat = sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro", uri=True)
        try:
            row = cat.execute("SELECT value FROM app_meta WHERE key = ?",
                              (META_CATALOG_OF,)).fetchone()
        finally:
            cat.close()
        return json.loads(row[0]) if row else None
    except (sqlite3.Error, ValueError):
        return None


def build_catalog(conn, dest: str) -> dict:
    """Write to `dest`, a file that does not exist yet, the catalog of the
    database `conn` holds: every table and index of its schema, empty, and in
    them the rows of CATALOG_TABLES, an account named by none of them, and in
    `app_meta` the schema version and the stamp. Returns the stamp.

    The schema is the live database's own, read from sqlite_master, so the
    file is what the library's code expects of its version. A view, a trigger
    or a virtual table refuses: the schema has none, and copying one is a
    thing to think about first."""
    if os.path.lexists(dest):
        raise FileExistsError(dest)
    entries = conn.execute(
        "SELECT type, name, sql FROM main.sqlite_master"
        " WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
        " ORDER BY rowid").fetchall()
    odd = [name for kind, name, sql in entries
           if kind not in ("table", "index") or sql.lstrip().upper().startswith("CREATE VIRTUAL")]
    if odd:
        raise RuntimeError("the schema has what a catalog does not copy: " + ", ".join(odd))
    out = sqlite3.connect(dest)
    try:
        for kind in ("table", "index"):
            for k, _name, sql in entries:
                if k == kind:
                    out.execute(sql)
        out.commit()
    finally:
        out.close()
    conn.execute("ATTACH DATABASE ? AS cat", (dest,))
    try:
        conn.execute("BEGIN")
        try:
            stamp = catalog_stamp(conn)
            for table in CATALOG_TABLES:
                cols = replicated_columns(conn, table)
                if table == "book_recommendations":
                    cols = [c for c in cols if c != "recommended_by"]
                names = ", ".join(_q(c) for c in cols)
                conn.execute(f"INSERT INTO cat.{_q(table)} ({names})"
                             f" SELECT {names} FROM main.{_q(table)}")
            conn.executemany("INSERT INTO cat.app_meta(key, value) VALUES (?, ?)", (
                ("schema_version", str(stamp["schema_version"])),
                (META_CATALOG_OF, json.dumps(stamp, sort_keys=True))))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("DETACH DATABASE cat")
    return stamp


def _keep_catalog(conn, mirror: Mirror, warn) -> str:
    """Make the catalog again if the books' tables have moved since it was
    made, or it is not there. "made", "kept", or "failed" (said, and the old
    catalog left as it was)."""
    tmp = mirror.catalog + ".tmp"
    try:
        conn.execute("BEGIN")
        try:
            now = catalog_stamp(conn)
        finally:
            conn.execute("ROLLBACK")
        if catalog_stamp_of(mirror.catalog) == json.loads(json.dumps(now)):
            return "kept"
        _unlink_quiet(tmp)
        build_catalog(conn, tmp)
        os.chmod(tmp, 0o640)
        os.replace(tmp, mirror.catalog)
        return "made"
    except Exception as e:  # noqa: BLE001 - the mirror itself is in step; say so and go on
        _unlink_quiet(tmp)
        warn(f"the catalog for other hosts was not made: {e}")
        return "failed"


# --- the command -------------------------------------------------------------

def _read_env_file(f) -> None:
    """KEY=value lines, as systemd's EnvironmentFile reads them; what the
    environment has already is left as it is."""
    for line in f:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def _summary(report: dict, applied: bool) -> str:
    made = "; the catalog for other hosts made" if report.get("catalog") == "made" else ""
    if not report["changed"]:
        return "nothing changed" + made
    keys = ("books to add", "books going", "vault files to fetch", "vault files to remove",
            "links to make", "links to remove", "covers to fetch", "covers to remove",
            "avatars to fetch", "avatars to remove", "accounts to add", "accounts going",
            "rows a mirror does not keep")
    parts = [f"{report[k]} {k}" for k in keys if report[k]]
    if report["tables"]:
        parts.append("rows of " + ", ".join(report["tables"]))
    return ("applied: " if applied else "a run would change: ") + "; ".join(parts) + made


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Refresh this mirror of the library from the main one (MIRROR_OF).")
    ap.add_argument("command", choices=("plan", "sync"),
                    help="plan: say what a run would do; sync: do it")
    ap.add_argument("--env-file", type=argparse.FileType("r"),
                    help="read MIRROR_OF, REPLICA_SECRET and the rest from this file")
    args = ap.parse_args(argv)
    if args.env_file:
        _read_env_file(args.env_file)

    base = os.environ.get("MIRROR_OF", "").strip()
    secret = os.environ.get("REPLICA_SECRET", "").strip()
    if not base or len(secret) < MIN_SECRET_LENGTH:
        print("replica: MIRROR_OF and a REPLICA_SECRET of at least"
              f" {MIN_SECRET_LENGTH} characters are needed", file=sys.stderr)
        return 2
    mirror = Mirror(os.environ.get("BOOKS_DIR", "/Books"))
    apply = args.command == "sync"
    stale_hours = float(os.environ.get("REPLICA_STALE_HOURS", "24"))

    lock = None
    if apply:
        lock = open(os.path.join(os.path.dirname(mirror.db), LOCK_NAME), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("replica: another run is at work; this one leaves it to it")
            return 0
    try:
        report = run(HttpSource(base, secret), mirror, apply=apply,
                     max_delete=int(os.environ.get("REPLICA_MAX_DELETE", "200")))
    except (Unreachable, Refused) as e:
        print(f"replica: {e}; nothing changed")
        return _stale(mirror, stale_hours)
    finally:
        if lock:
            lock.close()

    print("replica: " + _summary(report, apply))
    if not apply and report["changed"]:
        for what, examples in report["examples"].items():
            for x in examples:
                print(f"replica:   {what}: {x}")
    if report.get("failed"):
        print(f"replica: {len(report['failed'])} vault files are still to come")
        return 1
    if report.get("catalog") == "failed":
        return 1
    return 0


def _stale(mirror: Mirror, hours: float) -> int:
    """A run that could not be made is no failure by itself: the mirror serves
    what it has. It is one when no run has succeeded for `hours`."""
    try:
        conn = sqlite3.connect(f"file:{urllib.parse.quote(mirror.db)}?mode=ro", uri=True)
        when = last_ok(conn)
        conn.close()
    except sqlite3.Error:
        when = None
    if when:
        age = time.time() - calendar.timegm(time.strptime(when, "%Y-%m-%dT%H:%M:%SZ"))
        if age < hours * 3600:
            return 0
    print(f"replica: no run has succeeded since {when or 'ever'}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
