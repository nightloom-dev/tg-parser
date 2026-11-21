"""A copy of the bot's database, made while the bot runs on it, checked, and
kept beside the last few: what a lost disk, a migration gone wrong or a
`git clean` in the checkout is restored from (docs/operations.md, Backups).

The unit scripts/deploy.sh installs beside the bot's runs it daily
(deploy/tgparser-backup.timer); by hand, from the checkout, with its .env:

    set -a && . ./.env && set +a
    uv run --frozen --no-sync python scripts/backup.py

It reads:

  SERVICE         the bot's unit, as scripts/deploy.sh was given it and the
                  backup unit passes it on: tgparser by default. It names the
                  copies and their default folder, so that a second bot
                  deployed beside the first (SERVICE=<other>) keeps its own;
                  by hand, give it the same
  DB_PATH         the database, as the bot reads it: tgparser.db in the
                  checkout, unless the path is absolute
  BACKUP_DIR      where the copies go, outside the checkout:
                  ~/<SERVICE>-backups by default
  BACKUP_KEEP     how many copies are kept, the newest: 14 by default
  BACKUP_COMMAND  run after each copy, through sh, with the copy's path as $1
                  (and in BACKUP_FILE): the step that takes it off the box.
                  It sees PATH, HOME, LANG, SERVICE and the names beginning
                  with BACKUP_, RCLONE_ or AWS_, none of the bot's keys.
                  Empty: none

A copy is one file, `<SERVICE>-<UTC date and time>.db` —
tgparser-20261121T011700Z.db — made with SQLite's backup API from a read-only
connection: what is committed, the -wal included, and nothing of a write in
progress, without stopping the bot or ever writing to its database. Made as
root, it is the checkout's owner's, as are the folders made for it. It is
checked with `PRAGMA integrity_check` before it takes its name, and only then
are this bot's copies beyond BACKUP_KEEP removed. It exits non-zero, saying
why, when the copy cannot be made, does not check out, or BACKUP_COMMAND
fails: the unit is then `failed` in `systemctl --failed`.
"""

import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime

# The checkout this script is in, which the unit runs out of: where a
# relative DB_PATH is, as for the bot, and where no copy may go.
ROOT = pathlib.Path(__file__).resolve().parent.parent
# A copy's name after its bot's: the time it was made, which sorts as the
# copies were made.
STAMP = "%Y%m%dT%H%M%SZ"
# A copy being written, until it checks out.
PARTIAL = ".partial"
# Seconds BACKUP_COMMAND may take: an upload that hangs must not hold the next
# day's copy back.
COMMAND_TIMEOUT = 3600
# All BACKUP_COMMAND sees of the environment: where programs and their
# configuration are, the bot's SERVICE, and the names meant for it. The unit
# loads the bot's whole .env, and an uploader run as root with the bot token,
# TG_SESSION and the mail and payment keys, which it needs none of, could
# carry them off in its debug output, a crash report or a plugin.
COMMAND_ENV = ("PATH", "HOME", "LANG", "SERVICE")
COMMAND_PREFIXES = ("BACKUP_", "RCLONE_", "AWS_")


class Failed(Exception):
    """No backup was made, or it did not leave the box: why."""


def _copies(service: str) -> re.Pattern[str]:
    """The name of each copy of this bot's, and of no other bot's."""
    return re.compile(rf"{re.escape(service)}-\d{{8}}T\d{{6}}Z\.db")


def copy(db: pathlib.Path, into: pathlib.Path, now: datetime, service: str) -> pathlib.Path:
    """A checked copy of `db` in `into`, named for `service` and `now`: its
    path."""
    # A read-only connection to a file that is not there would fail anyway;
    # a writable one would make an empty database where the bot's should be.
    if not db.is_file():
        raise Failed(f"no database at {db}: DB_PATH is wrong, or the bot never started there")
    missing = [path for path in (into, *into.parents) if not path.exists()]
    into.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in missing:
        _hand_over(path)
    final = into / f"{service}-{now.strftime(STAMP)}.db"
    if final.exists():
        raise Failed(f"{final} is there already: one copy a second")
    partial = final.with_name(final.name + PARTIAL)
    # Made new, as a file of its own, before SQLite opens it: the name is
    # known in advance (the timer fires at 01:17:00), and a link put there by
    # whoever can write in the folder had root open, chmod and chown whatever
    # it pointed at. O_EXCL refuses anything already at the name, a link
    # included, and leaves it as it is.
    try:
        os.close(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    except FileExistsError:
        raise Failed(f"{partial} is there already: a copy of this second's still being"
                     " written, or something else put at its name; nothing was copied") from None
    try:
        _hand_over(partial)
        # Read-only: the bot's database is never written to, not even by the
        # checkpoint a last connection would make on closing.
        source = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(partial)
            try:
                # One step: a consistent snapshot of what is committed, while
                # the bot goes on writing beside it (WAL lets it).
                source.backup(target)
                # One file to keep and move about: no -wal of its own.
                target.execute("PRAGMA journal_mode=DELETE")
                tables = target.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
                try:
                    verdict = [row[0] for row in target.execute("PRAGMA integrity_check")]
                except sqlite3.DatabaseError as exc:
                    # Damage bad enough stops the check itself.
                    verdict = [str(exc)]
            finally:
                target.close()
        finally:
            source.close()
        if not tables:
            raise Failed(f"{db} is empty: no database of the bot's")
        if verdict != ["ok"]:
            raise Failed(f"the copy of {db} does not check out: {'; '.join(verdict[:5])}")
        _sync(partial)
        os.replace(partial, final)
        _sync(into)
    except sqlite3.Error as exc:
        raise Failed(f"{db} could not be copied: {exc}") from exc
    finally:
        partial.unlink(missing_ok=True)
    return final


def _hand_over(path: pathlib.Path) -> None:
    """`path` given to the owner of the checkout, when this runs as root.

    The bot runs as root while its unit has no User=, and so does its
    backup, with HOME the deploying user's: the folder in that user's home,
    and the copies in it, would be root's alone, and the restore, done as
    that user, could not list, fetch or put back a copy without sudo. The
    deploying user owns the checkout and deploys what runs as root: a copy
    is no more than they can read already. Run as anyone else, what it
    makes is that user's, as it should be. A link put at `path` is given
    over itself, never what it points at."""
    if os.geteuid() == 0:
        owner = ROOT.stat()
        os.chown(path, owner.st_uid, owner.st_gid, follow_symlinks=False)


def _sync(path: pathlib.Path) -> None:
    """On the disk, not only in the page cache: a copy is for the day the box
    goes down."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prune(into: pathlib.Path, keep: int, service: str) -> list[pathlib.Path]:
    """This bot's copies beyond the newest `keep` removed, and what a copy of
    its killed half-way left an hour ago: what was removed. Nothing else in
    the folder is touched, another bot's copies included."""
    named = _copies(service)
    copies = sorted(p for p in into.iterdir() if named.fullmatch(p.name))
    # lstat: a link at a partial's name is aged and removed itself, and one
    # that points nowhere fails nothing.
    stale = [p for p in into.iterdir() if p.name.endswith(PARTIAL)
             and named.fullmatch(p.name.removesuffix(PARTIAL))
             and p.lstat().st_mtime < time.time() - 3600]
    gone = copies[:-keep] + stale
    for path in gone:
        path.unlink(missing_ok=True)
    return gone


def offsite(command: str, path: pathlib.Path) -> None:
    """BACKUP_COMMAND, with the copy's path as $1 and in BACKUP_FILE, and
    none of the bot's settings but its own. Its words are never repeated:
    they may carry a key."""
    env = {name: value for name, value in os.environ.items()
           if name in COMMAND_ENV or name.startswith(COMMAND_PREFIXES)}
    try:
        done = subprocess.run(["sh", "-c", command, "backup", str(path)],
                              env={**env, "BACKUP_FILE": str(path)},
                              timeout=COMMAND_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise Failed(f"BACKUP_COMMAND took over {COMMAND_TIMEOUT}s and was stopped:"
                     f" the copy is at {path}, and not off the box") from None
    if done.returncode:
        raise Failed(f"BACKUP_COMMAND exited {done.returncode}: the copy is at {path},"
                     " and not off the box")


def settings() -> tuple[str, pathlib.Path, pathlib.Path, int, str]:
    """SERVICE, DB_PATH, BACKUP_DIR, BACKUP_KEEP and BACKUP_COMMAND, checked."""
    # Two bots on one box, deployed by one user, fire their timers in the same
    # second: named by the time alone, in one folder, the second copy failed,
    # each bot's pruning took the other's copies, and the newest copy a
    # restore picks could be the other bot's database.
    service = os.environ.get("SERVICE") or "tgparser"
    if not re.fullmatch(r"[A-Za-z0-9_.@:-]+", service):
        raise Failed(f"SERVICE is the bot's unit, as deploy.sh was given it; got {service!r}")
    db = pathlib.Path(os.environ.get("DB_PATH") or "tgparser.db")
    if not db.is_absolute():
        db = ROOT / db
    into = pathlib.Path(os.environ.get("BACKUP_DIR") or f"~/{service}-backups").expanduser()
    into = into.resolve() if into.is_absolute() else (ROOT / into).resolve()
    # The database lives in the checkout, and a `git clean -fdx` there, or a
    # checkout deleted to be made again, would take the copies with it.
    if into == ROOT or ROOT in into.parents:
        raise Failed(f"BACKUP_DIR {into} is in the checkout, where whatever takes the"
                     " database takes the copies too: put it outside")
    keep = os.environ.get("BACKUP_KEEP") or "14"
    if not keep.isdigit() or int(keep) < 1:
        raise Failed(f"BACKUP_KEEP is how many copies are kept, 1 or more; got {keep!r}")
    return service, db, into, int(keep), os.environ.get("BACKUP_COMMAND", "").strip()


def main() -> int:
    # The copies hold every user and payment: their owner's alone.
    os.umask(0o077)
    try:
        service, db, into, keep, command = settings()
        made = copy(db, into, datetime.now(UTC), service)
        gone = prune(into, keep, service)
        print(f"backed up {db} to {made}: {made.stat().st_size} bytes, integrity ok;"
              f" {len(gone)} older removed, the newest {keep} kept")
        if command:
            offsite(command, made)
            print("BACKUP_COMMAND done")
    except (Failed, OSError) as exc:
        # OSError: a folder that cannot be made, a disk that is full.
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
