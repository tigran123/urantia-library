# The library as a user of its own

On a host set up from this directory the library runs as `ulib`, a system user with no login, which owns what the service writes and nothing else; the code and the books are the deploying user's, and the service sees `/Books`, the system, and nothing more of the machine. The units one directory up are the arrangement of before: the service as the login user, with the machine in view and all of `/Books` to write in. A host runs one or the other.

| host | serves | runs as |
|---|---|---|
| van, at home | `ulib.ddns.net`, a mirror of the main library, refreshed from it by `replica.py` | `ulib`, from this directory (since 2026-11-30; pi5 served the name until 2026-11-29) |
| the VPS behind sigmaai.au | `ulib.sigmaai.au`, the main library | the login user, `webapp/urantia-library.service` |
| a development machine | `127.0.0.1:8000` | the login user, the same unit with its two nginx lines commented out |

## Who owns what

| path | owner | the service |
|---|---|---|
| `/Books`: the books' tree, the vault `.data/<hash>`, `.data/covers` | the deploying user; `ulib` on a mirror that refreshes itself (below) | reads; on such a mirror the refresh job, another unit, writes |
| `/Books/urantia-library`: the code, `backend/.venv`, `backend/.python`, `frontend/dist` | the deploying user | reads |
| `/Books/urantia-library/webapp/secrets.env`, mode 0600 | the deploying user | cannot read; systemd reads it and hands the service its variables |
| `/Books/.data/db`, `avatars`, `feedback_attachments`, `staging`, `geoip`, each 0750 | `ulib` | writes (`geoip` is the monthly job's; the service reads it) |
| `/home/ulib/root`, an empty directory | root | its root (`RootDirectory=`) |

The deploying user is in the group `ulib` and may run a command as `ulib` (`sudo -u ulib`, by `ulib.sudoers`). Every command on the database needs that: it is WAL, and a reader who cannot write in its directory cannot open it for certain.

## What the deploying user does first

No root. From `/Books/urantia-library`, with the code at the commit to run:

```
chmod 0600 webapp/secrets.env
webapp/deploy/build.sh
```

`secrets.env` is the host's own (`secrets.env.example`): on a public host `APP_ENV=production`, `APP_URL` the site's address, no `COOKIE_SECURE=false`. `build.sh` makes `backend/.venv`, with uv's CPython kept beside it in `backend/.python`, and `frontend/dist`, with the two settings of `secrets.env` that are compiled into it. `start.sh` would make both at a first start, and under this unit cannot: the tree is read-only to it, npm is not in its view, and a venv whose `python` is a link into the deploying user's home is one it cannot run.

## The root steps

Once on a host, after the above. Written for a host where the deploying user has `sudo`; as root, without it.

```
cd /Books/urantia-library
sudo adduser --system --group --home /home/ulib --no-create-home --shell /usr/sbin/nologin ulib
sudo usermod -aG ulib tigran
sudo install -d -o root -g ulib -m 0750 /home/ulib
sudo install -d -o root -g root -m 0755 /home/ulib/root
sudo chown -R ulib:ulib /Books/.data/db
sudo chown -R ulib:ulib /Books/.data/avatars
sudo chown -R ulib:ulib /Books/.data/feedback_attachments
sudo chown -R ulib:ulib /Books/.data/staging
sudo chown -R ulib:ulib /Books/.data/geoip
sudo chmod 0750 /Books/.data/db
sudo chmod 0750 /Books/.data/avatars
sudo chmod 0750 /Books/.data/feedback_attachments
sudo chmod 0750 /Books/.data/staging
sudo chmod 0750 /Books/.data/geoip
sudo install -m0644 -o root -g root webapp/deploy/urantia-library.service /etc/systemd/system/
sudo install -m0644 -o root -g root webapp/deploy/urantia-library-geoip.service /etc/systemd/system/
sudo install -m0644 -o root -g root webapp/deploy/urantia-library-prune.service /etc/systemd/system/
sudo install -m0644 -o root -g root webapp/urantia-library-geoip.timer /etc/systemd/system/
sudo install -m0644 -o root -g root webapp/urantia-library-prune.timer /etc/systemd/system/
sudo visudo -cf webapp/deploy/ulib.sudoers
sudo install -m0440 -o root -g root webapp/deploy/ulib.sudoers /etc/sudoers.d/ulib
sudo systemctl daemon-reload
sudo systemctl enable --now urantia-library
sudo systemctl enable --now urantia-library-geoip.timer
sudo systemctl enable --now urantia-library-prune.timer
sudo systemctl start urantia-library-prune
sudo systemctl start urantia-library-geoip
systemctl status urantia-library --no-pager
```

The two lines before the last run each timer's job once, so that its unit is proved the day it is installed and not on the first of a month: `journalctl -u urantia-library-prune -u urantia-library-geoip -n 12` says what each did. The service reads the GeoLite2 database as it starts, so a refreshed one counts from the next restart.

The nightly backup's unit is not among them: a mirror's database is the main library's, which keeps the backups. The unit that refreshes a mirror is not among them either: it is set up after these, below (The mirror's refresh). The nginx site is installed as before (`CLAUDE.md`, Running the webapp); nginx only passes requests on to `127.0.0.1:8000` and reads nothing of `/Books`.

A group joined counts from the next login: where ssh keeps a connection open and uses it again (`ControlMaster`), `ssh -O exit HOST` closes it.

## Deploying to such a host

As `CLAUDE.md` has it, Deploying to prod, with three differences: the code comes from the workstation, the service builds nothing, and the database is `ulib`'s.

van does not pull from GitHub: its key is not one GitHub knows (`Permission denied (publickey)`), and it is given none. The workstation pushes the commit into van's copy of `origin/master`, which is not the branch checked out there, and van moves to it only if that is a fast-forward:

```
git push van:/Books/urantia-library master:refs/remotes/origin/master    # on the workstation, from its clone
```

Then on van:

```
cd /Books/urantia-library
git merge --ff-only origin/master
git log --oneline -1                                       # the commit pushed, before anything is built
webapp/deploy/build.sh frontend                            # ONLY if the merge touched webapp/frontend/ (or APP_ROOT_PATH/VITE_API_URL changed)
webapp/deploy/build.sh venv                                # ONLY if the merge touched requirements.txt
cd webapp/backend
sudo -u ulib .venv/bin/python migrate.py                   # snapshot + apply any pending migrations
sudo systemctl restart urantia-library
systemctl status urantia-library --no-pager
```

A unit changed by the merge is installed again by its line of the root steps, then `sudo systemctl daemon-reload` and the restart.

The tools that read the database are run the same way: `sudo -u ulib .venv/bin/python verify_integrity.py`. Those that change the books' tree (`reimport_orphans.py --apply`) have nothing to do on a mirror, whose tree is the refresh job's.

## What the service sees

Its root is `/home/ulib/root`, a bare directory, and the unit puts there, by name and read-only, what the service needs: `/usr` and the four names that lead into it, `/etc`, the resolver's file under `/run`, and `/Books`; and, to write in, the four directories above and a `/tmp` of its own. `/usr/local` is emptied. Nothing else of the machine is hidden, because nothing else is there: not a home, not another disk. systemd makes the mount points in the directory itself the first time the unit starts, as empty directories of root's, so `ls /home/ulib/root` says what the top of the service's world is, and nothing is ever stored there.

On the network the service answers nginx on loopback and sends mail; no packet of its goes to a private range or comes from one (`IPAddressDeny=`), and it listens on its own port alone.

A running service is read from inside so, `P` its main process (`systemctl show -p MainPID --value urantia-library`):

```
sudo -u ulib ls /proc/$P/root/
awk '{print $5, $6}' /proc/$P/mountinfo
```

**It is a mirror here.** The books' tree, the vault and the covers are read-only to the service, and with `MIRROR_OF` set (below) the app itself refuses every change before it reaches a file or a row: 403, with a notice saying where changes are made. What a reader does on a mirror is not saved, the place in a book included (Tigran, 2026-11-30); what the page shows of a reader's is the main library's.

A host that takes uploads binds `/Books` whole and writable in place of the read-only bind and the four writable ones, as ONE mount, with the books' tree `ulib`'s: a commit renames a file from `staging` into the vault, and across two binds that is refused (`Invalid cross-device link`), though both are one file system. No host is set up so.

## The mirror's refresh

One library runs on two hosts: the main one, where everything is written, and a mirror of it. Every 20 minutes the mirror asks the main library over HTTPS whether anything changed, and fetches and applies what did: the books (rows, vault files, covers, the tree of links), the accounts with their avatars, and what readers made (places, ratings, comments, annotations, playlists). Nothing ever goes the other way, and no login or shell exists between the two hosts: the mirror shows a secret both hold. `webapp/backend/replica.py` is both ends (what crosses, the four answers' content, the job); its head says the order of a run and why.

| setting, in `secrets.env` | main library | mirror |
|---|---|---|
| `REPLICA_SECRET`, 32 characters or more, the same on both | turns the four answers on (`/api/replica/…`; 404 without it) | what the job shows |
| `MIRROR_OF=https://…`, the main library's address | never | makes the host a mirror: nothing of the main library's written, no mail, the notice on the page, and the job's source |

On the main library that is all: no unit, no root, no nginx change. On the mirror:

- `urantia-library-replica.service` and its `.timer` run `replica.py sync` as `ulib`, in the service's sandbox but with `/Books` bound whole and writable as one mount, and the code read-only. It is the one process that writes the library there.
- So the library is `ulib`'s there: `own-books.sh` gives it the tree, the vault and the covers, once.
- The public web process is unchanged: `/Books` read-only, as above.

What the job does not touch is the mirror's own: its sessions, its usage records, its audit log, each reader's last-seen time, each book's last integrity check. What a mirror does not have at all (requests waiting for approval, reset tokens, messages to the admins) it empties at its first run.

**The catalog for other hosts.** After every good run the job keeps `/Books/.data/db/catalog.db` beside the database, for a host of the family's that copies the books from the mirror (LibNodes' pull, which takes it as that host's `lib.db`): the library's whole schema with only `books`, `book_locations` and `book_recommendations` filled (who recommended a book left out), and every other table empty, so no account, session, address or anything a reader did is in it. It is a fresh file, never the database with rows deleted (their bytes would stay in its free pages), made again only when those three tables or the schema have moved, under a temporary name and renamed into place, 0640 `ulib`: the deploying user, in `ulib`'s group, reads it, and nothing else of the database. 25.7 MB and 0.44 s for the main library of 2026-11-30. `replica: … the catalog for other hosts made` in the journal when it was; a catalog that cannot be made is said with a WARNING, the old one is kept, and the run exits 1.

**Setting a mirror up**, after the root steps above. No root, as the deploying user: put `REPLICA_SECRET` and `MIRROR_OF` in the mirror's `secrets.env` (and `REPLICA_SECRET` in the main library's, restarting it), then see what a first run would change, changing nothing:

```
cd /Books/urantia-library/webapp/backend
sudo -u ulib .venv/bin/python replica.py plan --env-file - < ../secrets.env
```

(`ulib` cannot read `secrets.env`, and the database is `ulib`'s: hence the two halves. `-`, not `/dev/stdin`: that name would be opened again, as `ulib`, and refused.) Then, as root, once:

```
cd /Books/urantia-library
sudo webapp/deploy/own-books.sh
sudo install -m0644 -o root -g root webapp/deploy/urantia-library-replica.service /etc/systemd/system/
sudo install -m0644 -o root -g root webapp/deploy/urantia-library-replica.timer /etc/systemd/system/
sudo visudo -cf webapp/deploy/ulib.sudoers
sudo install -m0440 -o root -g root webapp/deploy/ulib.sudoers /etc/sudoers.d/ulib
sudo systemctl daemon-reload
sudo systemctl restart urantia-library
sudo systemctl start urantia-library-replica
journalctl -u urantia-library-replica -n 20 --no-pager
sudo systemctl enable --now urantia-library-replica.timer
```

The restart is what makes the running app a mirror (it reads `MIRROR_OF` from the unit's environment). The `start` is the first refresh, by hand, so that its journal is read before the timer takes over; a second `start` should say `nothing changed`.

**What its journal says.** `replica: nothing changed`, or `replica: applied: …` with what it brought. `replica: … nothing changed` after a reason (the main library does not answer, the secret is not the one it has, the main library is at another schema: "deploy the code here first") is no failure by itself: the mirror serves what it has, and the unit fails only once no run has succeeded for `REPLICA_STALE_HOURS` (24). A run that would remove more than `REPLICA_MAX_DELETE` books (200), or that finds the main library with no books or no accounts, is refused whole. `sudo systemctl start urantia-library-replica` runs one now.

**A deploy with a migration.** Each host migrates its own database, in either order; between the two deploys the job refuses to apply anything (the schemas differ) and the mirror serves what it had.

**By hand, should the job ever be out of use:** the database is replaced by a copy so, the service stopped (never under a running one):

```
sudo systemctl stop urantia-library
sudo -u ulib cp /path/to/the/copy/lib.db /Books/.data/db/lib.db
sudo -u ulib rm -f /Books/.data/db/lib.db-wal /Books/.data/db/lib.db-shm
sudo systemctl start urantia-library
```

## Trying a change to the unit without root

The user's own systemd manager builds a unit's root in a user namespace, so the unit's file itself can be run as the deploying user before root installs anything, with scratch copies bound where the service writes and another port: this is how the unit was tried on van, 2026-11-30, every kind of book read and everything a reader writes written, under the unit's own mounts and system-call filter. `User=`, `Group=` and the two nginx lines are taken out, `RootDirectory=` and `EnvironmentFile=` point at scratch, each of `BindPaths=` is written `SCRATCH:PATH`, and `ReadWritePaths=` names the scratch directory:

```
systemctl --user daemon-reload
systemctl --user start ulib-rehearsal
ls /proc/$(systemctl --user show -p MainPID --value ulib-rehearsal)/root/
```

A path the service lacks is a page that fails for a reader, and systemd says nothing: ask the rehearsed service for one book of each kind before adding to what the unit hides. What the user manager cannot apply, and so does not prove: the user itself, and the network's two rules.

A timer's job is tried the same way and whole, its own script run, with only what it fetches stood in for. The GeoIP job was first tried with a stand-in that asked whether `tar` was there and extracted nothing, and failed on van at its first real run, the archive downloaded: `tar: … Cannot open: Function not implemented`. `RestrictSUIDSGID=yes` answers `openat2()` so, whatever is asked of it, since a filter cannot read the mode inside that call's structure and a program is expected to fall back on `openat()`; Ubuntu's tar 1.35, which opens the directory it extracts into by that call, takes the answer for final. So `update_geoip.sh` has tar write the one file to standard output, and creates it itself. A program that fails so under these units and nowhere else is to be looked at the same way: `systemd-run --user --wait --pipe -p RestrictSUIDSGID=yes strace -e trace=openat2 PROGRAM …`.
