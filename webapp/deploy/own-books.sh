#!/bin/bash
# Give the library's books on this host to `ulib`: run once, as root, on a
# mirror that is to refresh itself (README.md here, The mirror's refresh).
#
#     sudo webapp/deploy/own-books.sh
#
# The job that refreshes a mirror (urantia-library-replica.service) runs as
# `ulib` and is the one process that writes the library there, so the library
# must be its to write: /Books and /Books/.data themselves, the vault files,
# the covers, and the tree of links. NOT the code (urantia-library/), nor the
# other names at the top that are no part of the library: those stay the
# deploying user's. What `ulib` owned already (db, avatars, staging, …) is not
# touched. Links are given as links (chown -h), never followed.
#
# Safe to run again: it says what it did each time.
set -eu
BOOKS="${BOOKS_DIR:-/Books}"
# config._TOPDIR_SKIPLIST, replica.SKIP_TOPLEVEL
SKIP=" .claude .antigravitycli .vscode .data CLAUDE.md GEMINI.md urantia-library "

[ "$(id -u)" = 0 ] || { echo "own-books.sh: run it as root" >&2; exit 1; }
id ulib > /dev/null 2>&1 || { echo "own-books.sh: there is no user ulib here" >&2; exit 1; }
[ -d "$BOOKS/.data" ] || { echo "own-books.sh: $BOOKS/.data is not there" >&2; exit 1; }

chown ulib:ulib "$BOOKS" "$BOOKS/.data"
echo "$BOOKS and $BOOKS/.data"

# the vault: the regular files directly in .data whose name is a BLAKE2b
n=$(find "$BOOKS/.data" -maxdepth 1 -type f -regextype posix-extended \
        -regex '.*/[0-9a-f]{128}' -print -exec chown ulib:ulib {} + | wc -l)
echo "$n vault files"

mkdir -p "$BOOKS/.data/covers"
chown -R -h ulib:ulib "$BOOKS/.data/covers"
echo "the covers"

for path in "$BOOKS"/*; do
    name=$(basename "$path")
    case "$SKIP" in *" $name "*) continue ;; esac
    [ -d "$path" ] && [ ! -L "$path" ] || continue
    chown -R -h ulib:ulib "$path"
    echo "the tree under $name"
done
echo "done: the code and the rest of $BOOKS are whose they were"
