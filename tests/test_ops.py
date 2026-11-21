"""Operations: the start as the unit runs it, the heartbeat a monitor outside
the box listens for, the daily backup of the database, and the checkout the
deploy pulls into.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import collections.abc
import contextlib
import fnmatch
import importlib.util
import io
import logging
import os
import pathlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import time
import types
import typing
from collections import Counter
from datetime import UTC, datetime

import aiohttp
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.methods import GetMe
from aiogram.types import User

from src.tgparser import __main__ as entry
from src.tgparser.core import config, notify, pipeline, registry, store
from src.tgparser.core.config import cfg
from src.tgparser.delivery import billing, heartbeat
from src.tgparser.delivery import telegram as bot
from src.tgparser.sources.mail import adapter as mail
from src.tgparser.sources.telegram import adapter as reader
from tests.helpers import other_database, patched
from tests.test_eval import _eval_module
from tests.test_outbox import _environ

ROOT = pathlib.Path(__file__).parent.parent
# Every platform there is: production reads several at once, and some take a
# branch of _wire of their own — the mailbox's /mail, Telegram's and Reddit's
# /add and /remove.
EVERY_SOURCE = sorted(p.parent.name for p in (ROOT / "src/tgparser/sources").glob("*/adapter.py"))


def _hooks(module: types.ModuleType) -> dict[str, object]:
    """The hooks a module leaves for main() to fill in, as they are now: its
    module-level names declared as a Callable. A hook added the same way is
    held to being wired without this file naming it."""
    return {name: getattr(module, name) for name, kind in module.__annotations__.items()
            if typing.get_origin(kind) is collections.abc.Callable}


@contextlib.contextmanager
def _put_back(*modules: types.ModuleType):
    """Whatever main() wires, unwired again after: every other check wires
    the fakes it needs by hand, over the defaults."""
    saved = [(module, dict(vars(module))) for module in modules]
    try:
        yield
    finally:
        for module, names in saved:
            for name, value in names.items():
                if getattr(module, name) is not value:
                    setattr(module, name, value)


def _start(sources: list[str]) -> list[collections.abc.Coroutine]:
    """main() as the unit runs it, as far as the event loop: the settings
    checked, the sources loaded and checked, the hooks wired, and the jobs it
    hands serve() — unstarted, nothing is opened or sent. The database is the
    self-check's own (a second connect() would start an empty one in memory),
    the secrets the sources check for are made up, and the clock LinkedIn's
    silence is measured from is test_linkedin's."""
    jobs: list[collections.abc.Coroutine] = []

    async def serve(*started: collections.abc.Coroutine) -> None:
        jobs.extend(started)

    with patched(cfg, "sources", sources), patched(store, "connect", store.conn), \
            patched(entry, "serve", serve), patched(reader, "SESSION", "session"), \
            patched(mail, "USER", "reader@example.com"), patched(mail, "PASSWORD", "x"), \
            patched(mail, "_li_arm", lambda: None):
        asyncio.run(entry.main())
    return jobs


def test_the_start_wires_every_hook_and_runs_every_loop():
    """__main__.main, which nothing else runs: every check wires the hooks it
    needs by hand, so a hook main() forgot or wired to the wrong function, or
    a loop it no longer starts, passed the deploy gate, and the bot that the
    deploy restarted onto it broke — a command that stops working, or a start
    that dies with the old bot already stopped (R10-003). Here it runs as the
    unit runs it, with every platform there is, up to the event loop."""
    defaults = {(module, name): hook for module in (notify, bot)
                for name, hook in _hooks(module).items()}
    assert {"deliver", "alert", "reposted", "add_source", "source_names"} <= \
        {name for _, name in defaults}, "the hooks are found where they are declared"

    with _put_back(notify, bot):
        jobs = _start(EVERY_SOURCE)
        try:
            for (module, name), default in defaults.items():
                hook = getattr(module, name)
                assert hook is not default and callable(hook), \
                    f"{module.__name__}.{name} is left as it was declared: _wire skips it"
            for name in _hooks(notify):
                assert getattr(notify, name) is getattr(bot, name), \
                    f"the core's {name} is the bot's own {name}"

            # Each answers, and about these sources.
            assert bot.source_names() == EVERY_SOURCE
            assert set(EVERY_SOURCE) <= set(bot.source_reads())
            for report in (bot.describe_sources, bot.sources_legend, bot.source_vitals):
                assert set(report()) <= set(EVERY_SOURCE), report
            assert isinstance(bot.source_titles(), dict)
            assert isinstance(bot.recent_letters(3), list)
            # /add and /remove each reach the source the argument is for, with
            # their own verb. A name no subreddit can have is answered by
            # either verb without asking Reddit, however they are wired.
            assert "не имя сабреддита" in asyncio.run(bot.add_source("r/!"))
            assert "нет в списке" in asyncio.run(bot.drop_source("r/!"))

            # And it runs every loop, and one supervised reader per source,
            # each handing its posts to the pipeline.
            supervised = [job for job in jobs if job.cr_code is registry.supervise.__code__]
            assert [job.cr_frame.f_locals["source"].name for job in supervised] == EVERY_SOURCE
            assert all(job.cr_frame.f_locals["sink"] is pipeline.sink for job in supervised)
            loops = (bot.recap_loop, bot.outbox_loop, billing.loop, pipeline.run,
                     store.prune_loop)
            assert Counter(job.cr_code for job in jobs if job not in supervised) == \
                Counter(loop.__code__ for loop in loops), [job.__qualname__ for job in jobs]
        finally:
            for job in jobs:
                job.close()


# --- the heartbeat -----------------------------------------------------------

# A monitor's ping address, as healthchecks.io hands one out: the uuid in it is
# the secret, and must never reach a log line.
MONITOR = "https://hc-ping.example/5f1c0b9e-heartbeat-secret"


class _Telegram(BaseSession):
    """The Bot API as getMe meets it: the bot, or a token revoked."""

    def __init__(self) -> None:
        super().__init__()
        self.revoked = False

    async def close(self) -> None:
        pass

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError

    async def make_request(self, bot_, method, timeout=None):
        assert isinstance(method, GetMe), f"the heartbeat only asks who the bot is: {method}"
        if self.revoked:
            raise TelegramUnauthorizedError(method, "Unauthorized")
        return User(id=bot_.id, is_bot=True, first_name="Бот", username="test_bot")


class _Monitor:
    """aiohttp's session as the heartbeat uses it, with the monitor behind
    it: every address asked, and an answer, a failure, or a fault of the
    heartbeat's own (`broken`)."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.status = 200
        self.down = False
        self.broken = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def get(self, url: str):
        self.asked.append(url)
        if self.broken:
            raise RuntimeError("a bug")
        if self.down:
            raise aiohttp.ClientConnectionError("cannot connect to host hc-ping.example")
        return _Answer(self.status)


class _Answer:
    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@contextlib.contextmanager
def _heartbeat_log():
    """What the heartbeat logs, line by line, meanwhile."""
    lines, logger = _Lines(), logging.getLogger(heartbeat.__name__)
    logger.addHandler(lines)
    try:
        yield lines.lines
    finally:
        logger.removeHandler(lines)


def test_the_heartbeat_is_heard_only_while_the_bot_is_well():
    """Every alert goes out through the bot itself, so a dead process, a
    wedged loop, a revoked token or a Telegram out of reach was heard of only
    when somebody noticed the silence (R08-004). With HEARTBEAT_URL set, the
    bot requests it every HEARTBEAT_EVERY while it is well, and the monitor
    behind it alerts when the requests stop: not while the outbox has
    messages due and sends nothing, a source crash-loops, or Telegram does
    not answer the bot. The address is never logged, and the log has a line
    when something changes, not one a beat."""
    api, monitor = _Telegram(), _Monitor()
    heart = heartbeat.Heartbeat(since=time.time() - 2 * heartbeat.OUTBOX_LATE)

    def heard() -> bool:
        """One beat: whether the monitor took it. Withheld, it is not asked."""
        before = len(monitor.asked)
        ok = asyncio.run(heart.beat(monitor))
        assert (len(monitor.asked) > before) == (heart.withheld is None), \
            "the monitor is asked exactly while the bot is well"
        return ok

    with tempfile.TemporaryDirectory() as tmp, other_database(os.path.join(tmp, "t.db")), \
            patched(cfg, "heartbeat_url", MONITOR), patched(bot.bot, "session", api), \
            patched(bot, "sender", None), patched(registry, "health", {}), \
            _heartbeat_log() as lines:
        # Nothing to send since the start is a quiet night, not a stuck outbox.
        assert heard() and monitor.asked == [MONITOR]

        # A message due and nothing sent since the start, for longer than
        # anything the bot waits out on purpose: the outbox is stuck.
        store.outbox_add([720_300], batch="heartbeat", body={"text": "x"})
        assert not heard()
        assert not heard(), "and stays unheard while it lasts"
        with patched(bot, "sender", types.SimpleNamespace(sent_at=[time.time() - 5])):
            assert heard(), "a sender that let a message go just now is well"
        store.conn().execute("DELETE FROM outbox WHERE chat_id = 720300")
        store.conn().commit()
        assert heard()

        # A source the supervisor alerts about: a run of crashes, no clean
        # cycle since. Switched off with /off, or back on its feet, it is not.
        crashing = {"fails": registry.ALERT_AFTER, "error": "ConnectionError: refused",
                    "started_at": 0.0, "last_ok": 0.0, "restarts": 3, "alerted_at": None}
        with patched(registry, "health", {"reddit": crashing}):
            assert not heard()
            store.switch_source("reddit", {"by": 7, "by_name": None, "at": store.now()})
            assert heard(), "a source switched off is nobody's trouble"
            store.switch_source("reddit", None)
            crashing["error"] = None  # registry.beat: a clean cycle came back
            assert heard()

        # A revoked token, or Telegram out of reach: the bot can neither
        # deliver nor alert, and only the silence tells.
        api.revoked = True
        assert not heard()
        api.revoked = False
        assert heard()

        # The monitor down: said once, and again when it is back.
        monitor.down = True
        assert not heard() and not heard()
        monitor.down = False
        monitor.status = 404  # a check deleted at the monitor's end
        assert not heard()
        monitor.status = 200
        assert heard()

    said = "\n".join(lines)
    assert MONITOR not in said and "secret" not in said, said
    withheld = [line for line in lines if "withheld" in line]
    assert len(withheld) == 3, withheld
    assert "outbox" in withheld[0], withheld
    assert "reddit" in withheld[1] and "ConnectionError" in withheld[1], withheld
    assert "TelegramUnauthorizedError" in withheld[2], withheld
    assert sum("did not take it" in line for line in lines) == 2, lines  # down, then 404


def test_the_heartbeat_runs_only_when_asked_and_never_ends_the_bot():
    """No HEARTBEAT_URL, no heartbeat: the start hands over no such loop and
    nothing is requested. With one, the start runs it, it beats at once and
    then every HEARTBEAT_EVERY, and a beat that fails for a reason of its own
    is logged rather than raised into until_stopped, which would end the bot
    over its pulse. A malformed address or a pulse faster than any monitor
    reads stops the start, without repeating the address."""
    def handed() -> int:
        with _put_back(notify, bot):
            jobs = _start(EVERY_SOURCE)
        for job in jobs:
            job.close()
        return sum(job.cr_code is heartbeat.loop.__code__ for job in jobs)

    assert not cfg.heartbeat_url and handed() == 0, "off unless asked for"
    with patched(cfg, "heartbeat_url", MONITOR):
        assert handed() == 1

    monitor = _Monitor()
    monitor.broken = True

    async def well(since: float) -> None:
        return None

    async def a_while() -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(heartbeat.loop(), 0.2)

    with patched(cfg, "heartbeat_url", MONITOR), patched(cfg, "heartbeat_every", 0.05), \
            patched(heartbeat, "trouble", well), \
            patched(heartbeat.aiohttp, "ClientSession", lambda **_: monitor), \
            _heartbeat_log() as lines:
        asyncio.run(a_while())
    assert len(monitor.asked) >= 3, "at once, then every HEARTBEAT_EVERY"
    assert any("a beat failed: RuntimeError" in line for line in lines), lines

    for setting, value in (("heartbeat_url", "hc-ping.example/5f1c-secret"),
                           ("heartbeat_every", 5.0)):
        with patched(cfg, setting, value):
            try:
                config.validate()
            except SystemExit as exc:
                assert "secret" not in str(exc), exc
            else:
                raise AssertionError(f"{setting}={value!r} starts the bot")


def test_the_heartbeat_is_withheld_when_the_bot_cannot_even_be_checked():
    """A database that cannot be read fails the check itself, before it can
    say what is wrong: that is not a bot that is well, and the monitor is not
    asked, or it stays green over a bot that sends nothing (R15-007)."""
    monitor = _Monitor()

    def unreadable(*_):
        raise sqlite3.OperationalError("disk I/O error")

    with patched(cfg, "heartbeat_url", MONITOR), patched(registry, "health", {}), \
            patched(store, "outbox_due", unreadable), _heartbeat_log() as lines:
        heart = heartbeat.Heartbeat()
        assert not asyncio.run(heart.beat(monitor)) and monitor.asked == [], \
            "withheld, the monitor not asked"
    assert any("withheld" in line and "OperationalError" in line for line in lines), lines


# --- the backup --------------------------------------------------------------

# A copy's name: the UTC date and time it was made, which sorts as it was made.
COPY = re.compile(r"tgparser-\d{8}T\d{6}Z\.db")


def _backup(now: datetime | None = None, checkout: pathlib.Path | None = None,
            **settings: str | None) -> tuple[int, str]:
    """scripts/backup.py run as the timer runs it, under these settings, the
    rest of BACKUP_* and SERVICE unset, at `now` and out of `checkout` if
    given: its exit code, and what it said. The umask it sets for its copies
    is put back, for the checks after this one."""
    spec = importlib.util.spec_from_file_location("backup_script", ROOT / "scripts" / "backup.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    if now is not None:
        script.datetime = types.SimpleNamespace(now=lambda tz: now)
    if checkout is not None:
        script.ROOT = checkout
    # SERVICE too: a deploy run as SERVICE=<other> runs this check with it set.
    unset = dict.fromkeys(("DB_PATH", "BACKUP_DIR", "BACKUP_KEEP", "BACKUP_COMMAND", "SERVICE"))
    said = io.StringIO()
    umask = os.umask(0o022)
    os.umask(umask)
    try:
        with _environ(**(unset | settings)), contextlib.redirect_stdout(said), \
                contextlib.redirect_stderr(said):
            code = script.main()
    finally:
        os.umask(umask)
    return code, said.getvalue()


def _database(path: str, rows: int = 10) -> None:
    """A database of `rows` rows, closed."""
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE t (n INTEGER PRIMARY KEY, words TEXT)")
    db.executemany("INSERT INTO t (words) VALUES (?)", [("слово " * 40,)] * rows)
    db.commit()
    db.close()


def test_a_backup_is_a_checked_copy_of_the_live_database_that_restores():
    """The database — users, their paid plans, payments, Team groups — was
    copied nowhere (R08-002). scripts/backup.py copies it while the bot runs
    on it, with SQLite's backup API: what is committed, the -wal included,
    and nothing of a write still in progress. It checks the copy, keeps it
    outside the checkout under the UTC time it was made, readable by its
    owner alone and in one file, and keeps the newest BACKUP_KEEP. Put back
    in the database's place, the copy is the bot's database again."""
    until = int(time.time()) + 30 * 86400
    with tempfile.TemporaryDirectory() as tmp:
        live, kept = os.path.join(tmp, "tgparser.db"), pathlib.Path(tmp, "backups")
        kept.mkdir()
        older = ["tgparser-20260101T011700Z.db", "tgparser-20260102T011700Z.db",
                 "tgparser-20260103T011700Z.db"]
        for name in older:
            (kept / name).write_bytes(b"older")
        (kept / "notes.txt").write_text("not a copy")

        with other_database(live):
            store.join(5_100_001, "Платит")
            store.set_plan(5_100_001, "pro", until)
            assert os.path.getsize(live + "-wal"), "the plan is in the -wal, not yet in the file"
            # The bot in the middle of a write, holding the lock: the copy
            # is made all the same, and has none of it.
            db = store.conn()
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO users (user_id, name, joined, active) VALUES (5100002, 'x', 0, 0)")
            try:
                code, said = _backup(DB_PATH=live, BACKUP_DIR=str(kept), BACKUP_KEEP="3")
            finally:
                db.rollback()
        assert code == 0, said

        copies = sorted(p.name for p in kept.iterdir() if COPY.fullmatch(p.name))
        assert len(copies) == 3 and copies[:2] == older[1:], f"the newest three: {copies}"
        made = kept / copies[-1]
        assert sorted(os.listdir(kept)) == sorted([*copies, "notes.txt"]), \
            "a copy is one file, with no -wal beside it, and nothing else is touched"
        assert made.name in said, said
        stamp = datetime.strptime(made.name, "tgparser-%Y%m%dT%H%M%SZ.db").replace(tzinfo=UTC)
        assert abs(stamp.timestamp() - time.time()) < 60, "named by the UTC time it was made"
        assert made.stat().st_mode & 0o777 == 0o600, "users' data: its owner's alone"

        # The restore: the bot stopped, the copy in the database's place, the
        # bot started — its migrations and all.
        restored = os.path.join(tmp, "restored.db")
        shutil.copy(made, restored)
        with other_database(restored):
            user = store.user(5_100_001)
            assert user is not None and user.plan == "pro" and user.paid_until == until
            assert store.user(5_100_002) is None, "a write not committed is not in the copy"


def test_a_backup_that_fails_says_so_and_keeps_the_copies_it_had():
    """A backup that cannot be made exits non-zero, saying why, and removes
    no copy made before: no database where DB_PATH says (and none is made
    there), an empty one, a copy that does not check out, or a folder in the
    checkout, which a `git clean` would take with the database. BACKUP_COMMAND,
    the step off the box, is run with the copy's path as $1; when it fails,
    the run fails and the copy is kept here, and the command itself, which
    may carry a key, is never repeated."""
    with tempfile.TemporaryDirectory() as tmp:
        kept = pathlib.Path(tmp, "backups")
        kept.mkdir()
        (kept / "tgparser-20260101T011700Z.db").write_bytes(b"older")
        good, empty, damaged = (os.path.join(tmp, name) for name in ("good.db", "empty.db",
                                                                     "damaged.db"))
        _database(good)
        pathlib.Path(empty).touch()
        # A page in the middle of the table written over: the file still
        # opens, and only a check of every page finds it.
        _database(damaged, rows=400)
        with open(damaged, "r+b") as file:
            file.seek(4096 * 3)
            file.write(b"\xff" * 512)

        missing = os.path.join(tmp, "missing.db")
        for db, why in ((missing, "missing.db"), (empty, "empty"), (damaged, "check")):
            code, said = _backup(DB_PATH=db, BACKUP_DIR=str(kept), BACKUP_KEEP="1")
            assert code == 1 and why in said, said
            assert os.listdir(kept) == ["tgparser-20260101T011700Z.db"], \
                f"nothing made, nothing removed: {os.listdir(kept)}"
        assert not os.path.exists(missing), "and no empty database is made where it was not"

        # A name of the check's own: this runs as the deploy gate, in the
        # production checkout, where a `backups/` somebody made by hand once
        # failed every deploy with what read like a bad .env (I2-003).
        inside = ROOT / f"backups-check-{os.getpid()}-{time.monotonic_ns()}"
        code, said = _backup(DB_PATH=good, BACKUP_DIR=str(inside))
        assert code == 1 and "checkout" in said and not inside.exists(), said

        offsite = pathlib.Path(tmp, "offsite")
        offsite.mkdir()
        first = pathlib.Path(tmp, "first")
        code, said = _backup(DB_PATH=good, BACKUP_DIR=str(first),
                             BACKUP_COMMAND=f'cp "$1" {shlex.quote(str(offsite))}/')
        assert code == 0, said
        assert os.listdir(offsite) == os.listdir(first) and COPY.fullmatch(os.listdir(first)[0])

        second = pathlib.Path(tmp, "second")
        code, said = _backup(DB_PATH=good, BACKUP_DIR=str(second),
                             BACKUP_COMMAND="exit 3  # token-5f1c")
        assert code == 1 and "BACKUP_COMMAND" in said and "3" in said, said
        assert "token-5f1c" not in said, said
        assert [name for name in os.listdir(second) if COPY.fullmatch(name)], "kept here"


def test_two_bots_on_one_box_keep_their_own_copies():
    """A second bot beside the first, from a checkout of its own deployed
    with SERVICE=<other>, gets a backup timer of its own that fires in the
    same second. The copies were named by the time alone, in one default
    folder: the second run in a second failed, each bot's pruning took the
    other's copies, and the restore's newest copy could be the other bot's
    database (I2-001). A copy is named after its bot's SERVICE, which the
    unit passes on, in a folder named after it by default, and a bot prunes
    its own copies only."""
    with tempfile.TemporaryDirectory() as tmp:
        first, second = os.path.join(tmp, "first.db"), os.path.join(tmp, "second.db")
        _database(first, rows=1)
        _database(second, rows=2)
        shared = pathlib.Path(tmp, "backups")
        for day in (21, 22, 23):
            at = datetime(2026, 11, day, 1, 17, 0, tzinfo=UTC)
            for db, service in ((first, None), (second, "other")):
                code, said = _backup(now=at, DB_PATH=db, BACKUP_DIR=str(shared),
                                     BACKUP_KEEP="2", SERVICE=service)
                assert code == 0, said
        assert sorted(os.listdir(shared)) == [
            "other-20261122T011700Z.db", "other-20261123T011700Z.db",
            "tgparser-20261122T011700Z.db", "tgparser-20261123T011700Z.db"]
        for name in os.listdir(shared):
            with contextlib.closing(sqlite3.connect(shared / name)) as copy:
                rows = copy.execute("SELECT COUNT(*) FROM t").fetchone()[0]
            assert rows == (2 if name.startswith("other-") else 1), f"{name} is the other bot's"

        # BACKUP_DIR left empty: each bot's own folder in the deploying
        # user's home, the units' HOME.
        at = datetime(2026, 11, 24, 1, 17, 0, tzinfo=UTC)
        code, said = _backup(now=at, DB_PATH=second, SERVICE="other", HOME=tmp)
        assert code == 0, said
        assert os.listdir(pathlib.Path(tmp, "other-backups")) == ["other-20261124T011700Z.db"]
        assert not os.path.exists(pathlib.Path(tmp, "tgparser-backups"))

    template = (ROOT / "deploy" / "tgparser-backup.service.in").read_text()
    assert re.search(r"^Environment=SERVICE=@SERVICE@$", template, re.M), \
        "the backup unit says whose copies it makes"


def test_a_backup_made_as_root_is_the_deploying_user_s():
    """While the units have no User=, the bot and its backup run as root,
    with HOME the deploying user's: the folder was made in that user's home
    as root's alone, and the restore, done as that user, could not list,
    fetch or put back a copy without sudo (I2-004). Made as root, the folders
    it makes and each copy are the checkout's owner's, the deploying user's;
    a folder that was there already keeps its owner. Run as anyone else,
    they are that user's, as they always were."""
    with tempfile.TemporaryDirectory() as tmp:
        checkout, home = pathlib.Path(tmp, "checkout"), pathlib.Path(tmp, "home")
        checkout.mkdir()
        home.mkdir()
        db = os.path.join(tmp, "tgparser.db")
        _database(db)
        if os.geteuid() == 0:
            # A deploying user who is not root: the checkout and the home
            # are theirs.
            for path in (checkout, home):
                os.chown(path, 4_100_001, 4_100_001)
        deployer = checkout.stat().st_uid

        code, said = _backup(checkout=checkout, DB_PATH=db, HOME=str(home))
        assert code == 0, said
        folder = home / "tgparser-backups"
        [made] = folder.iterdir()
        for path, mode in ((folder, 0o700), (made, 0o600)):
            assert (path.stat().st_uid, path.stat().st_mode & 0o777) == (deployer, mode), path

        # Every folder it makes on the way, and none it did not make.
        there = pathlib.Path(tmp, "there")
        there.mkdir()
        before = there.stat().st_uid
        code, said = _backup(checkout=checkout, DB_PATH=db, BACKUP_DIR=str(there / "a" / "b"))
        assert code == 0, said
        assert there.stat().st_uid == before
        for path in (there / "a", there / "a" / "b", *(there / "a" / "b").iterdir()):
            assert path.stat().st_uid == deployer, path


def test_the_deploy_renders_every_unit_it_installs():
    """deploy.sh renders the templates under deploy/ against the checkout and
    installs them: a placeholder it does not fill would be installed as
    written, and systemd would quietly run nothing, or the wrong thing. Each
    template is one it installs, and each script a unit runs is there."""
    deploy = (ROOT / "scripts" / "deploy.sh").read_text()
    filled = set(re.findall(r"s\|(@[A-Z]+@)\|", deploy))
    assert {"@WORKDIR@", "@UV@", "@HOME@"} <= filled, filled
    templates = sorted((ROOT / "deploy").glob("*.in"))
    assert {t.name for t in templates} >= {"tgparser.service.in", "tgparser-backup.service.in",
                                            "tgparser-backup.timer.in"}
    for template in templates:
        text = template.read_text()
        settings = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
        assert not set(re.findall(r"@[A-Z]+@", settings)) - filled, template.name
        assert template.name.removesuffix(".in") in deploy, f"{template.name} is installed by nobody"
        for script in re.findall(r"^ExecStart=.* (scripts/\S+\.py)$", text, re.M):
            assert (ROOT / script).is_file(), script


# --- the checkout ------------------------------------------------------------


def test_a_replay_leaves_the_checkout_as_the_deploy_pulled_it():
    """scripts/replay.py writes its scratch database into the folder it is run
    from, the checkout, and by default that was replay.db, a file git tracks
    (a replay's leftovers, committed in September and ignored since, but
    tracked all the same). A replay on the box, which the docs call safe
    there, left the checkout modified, and the deploy's pull and its
    rollback refuse to overwrite a modified tracked file (I2-005). By
    default it writes a file git ignores, -wal and all, and tracks not."""
    with _environ(REPLAY_DB=None), _eval_module("replay"):
        scratch = os.environ["DB_PATH"]
    ignored = [line for line in (ROOT / ".gitignore").read_text().splitlines()
               if line and not line.startswith(("#", "!"))]
    for name in (scratch, f"{scratch}-wal", f"{scratch}-shm"):
        assert any(fnmatch.fnmatch(name, pattern) for pattern in ignored), name
    try:
        listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--", scratch],
                                capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return  # no git to ask: a checkout that is not one, or no git on PATH
    if listed.returncode == 0:
        assert not listed.stdout.strip(), f"{scratch} is tracked: a replay modifies the checkout"
