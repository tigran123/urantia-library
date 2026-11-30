"""Router module: what the main library answers a mirror of it.

Four read-only requests, each needing `Authorization: Bearer <REPLICA_SECRET>`.
Where the secret is unset, too short or wrong, or where this host is itself a
mirror (MIRROR_OF), each answers 404 as if it were not there: a host that is
not a source exposes nothing, and a wrong guess learns nothing. The secret
travels in a header only, never in an address, so no log line holds it.

    GET /api/replica/state          digests of what is replicated; the check
    GET /api/replica/export         the replicated tables, one SQLite file
                                    (?omit=… leaves out what the asker has)
    GET /api/replica/blob/{hash}    one vault file, by ranges if asked
    GET /api/replica/file/{kind}/{name}   one cover or one avatar

What crosses, and how it is digested and exported, is in replica.py, which the
job on a mirror shares.
"""
import glob
import hmac
import os
import shutil
import tempfile
import time

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

import database
import models
import replica
from config import mirror_of, replica_secret
from database import get_db

router = APIRouter()

# nginx would otherwise keep a large answer in a temporary file of its own.
_NO_BUFFER = {"X-Accel-Buffering": "no"}

_TMP_PREFIX = "ulib-replica-"
_TMP_STALE_S = 3600


def _m():
    """Lazy handle to `main`, whose DATA_DIR, COVERS_DIR and AVATAR_DIR the
    tests redirect (see routers/content._m)."""
    import main
    return main


def _not_found():
    return HTTPException(status_code=404, detail="Not Found")


def require_replica(authorization: str | None = Header(None)) -> None:
    secret = replica_secret()
    ok = False
    if secret and not mirror_of() and authorization:
        scheme, _, token = authorization.partition(" ")
        ok = scheme.lower() == "bearer" and hmac.compare_digest(
            token.strip().encode("utf-8"), secret.encode("utf-8"))
    if not ok:
        raise _not_found()


class _Raw:
    """The live database's own DB-API connection, for the two answers that read
    many tables as one instant. Given back to the pool afterwards; thrown away
    if anything was left attached or open on it."""

    def __enter__(self):
        self._pooled = database.engine.raw_connection()
        return self._pooled.driver_connection

    def __exit__(self, exc_type, exc, tb):
        conn = self._pooled.driver_connection
        dirty = conn.in_transaction or any(
            row[1] == "exp" for row in conn.execute("PRAGMA database_list"))
        if dirty:
            self._pooled.invalidate()
        self._pooled.close()
        return False


def _sweep_stale_exports() -> None:
    """An export abandoned by a restart holds readers' addresses and password
    hashes: none is left lying for more than an hour."""
    now = time.time()
    for d in glob.glob(os.path.join(tempfile.gettempdir(), _TMP_PREFIX + "*")):
        try:
            if now - os.path.getmtime(d) > _TMP_STALE_S:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


@router.get("/api/replica/state", dependencies=[Depends(require_replica)])
def replica_state():
    m = _m()
    with _Raw() as conn:
        return replica.state(conn, m.COVERS_DIR, m.AVATAR_DIR)


@router.get("/api/replica/export", dependencies=[Depends(require_replica)])
def replica_export(omit: str = ""):
    """`?omit=books,book_locations,_covers`: what the asker has already, left
    out of the file and still stated in it (replica.build_export)."""
    m = _m()
    omitted = [name for name in omit.split(",") if name]
    if set(omitted) - set(replica.OMITTABLE):
        raise HTTPException(status_code=400, detail="omit names something that is no part of an export")
    _sweep_stale_exports()
    tmp = tempfile.mkdtemp(prefix=_TMP_PREFIX)   # 0700, this process's alone
    try:
        plain = os.path.join(tmp, "export.db")
        packed = os.path.join(tmp, "export.db.gz")
        with _Raw() as conn:
            replica.build_export(conn, plain, m.COVERS_DIR, m.AVATAR_DIR, omitted)
        replica.compress(plain, packed)
        os.remove(plain)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return FileResponse(
        packed, media_type="application/gzip", headers=_NO_BUFFER,
        background=BackgroundTask(shutil.rmtree, tmp, True))


@router.get("/api/replica/blob/{hash_id}", dependencies=[Depends(require_replica)])
def replica_blob(hash_id: str, db: Session = Depends(get_db)):
    """One vault file, and only the file of a book the catalogue has: nothing
    else under .data is reachable by any name."""
    if not replica.HASH_RE.match(hash_id) or db.get(models.Book, hash_id) is None:
        raise _not_found()
    path = os.path.join(_m().DATA_DIR, hash_id)
    if os.path.islink(path) or not os.path.isfile(path):
        raise _not_found()
    return FileResponse(path, media_type="application/octet-stream", headers=_NO_BUFFER)


@router.get("/api/replica/file/{kind}/{name}", dependencies=[Depends(require_replica)])
def replica_file(kind: str, name: str, db: Session = Depends(get_db)):
    m = _m()
    if kind == "covers":
        if not replica.COVER_RE.match(name) or db.get(models.Book, name[:128]) is None:
            raise _not_found()
        directory = m.COVERS_DIR
    elif kind == "avatars":
        if not replica.AVATAR_RE.match(name) or db.query(models.User.id).filter(
                models.User.avatar_url == replica.AVATAR_URL_PREFIX + name).first() is None:
            raise _not_found()
        directory = m.AVATAR_DIR
    else:
        raise _not_found()
    path = os.path.join(directory, name)
    if os.path.islink(path) or not os.path.isfile(path):
        raise _not_found()
    return FileResponse(path, media_type="image/jpeg", headers=_NO_BUFFER)
