"""Operations: the start as the unit runs it, the heartbeat a monitor outside
the box listens for, the daily backup of the database, and the checkout the
deploy pulls into.

Run through test_pipeline.py at the repo root.
"""

import ast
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
from src.tgparser.sources.reddit import monid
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
            patched(mail, "_li_arm", lambda: None), patched(monid, "KEY", "x"):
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


def test_the_backup_command_sees_none_of_the_bot_s_keys():
    """The backup unit loads the bot's whole .env, and BACKUP_COMMAND, a
    third-party uploader run as root, got all of it: the bot token,
    TG_SESSION, the mail and payment keys, which its debug output, crash
    report or a plugin could carry off (R13-005). It sees where programs and
    their configuration are, the copy, the bot's SERVICE, and the names meant
    for it, BACKUP_*, RCLONE_* and AWS_*: nothing else of the environment."""
    keys = {"BOT_TOKEN": "123456:bot-key-5f1c", "TG_SESSION": "session-key-5f1c",
            "MAIL_PASS": "mail-key-5f1c", "HELEKET_KEY": "heleket-key-5f1c",
            "LLM_API_KEY": "llm-key-5f1c", "HEARTBEAT_URL": "https://hc-ping.example/key-5f1c"}
    meant = {"BACKUP_REMOTE": "offsite:tgparser", "RCLONE_CONFIG_OFFSITE_TYPE": "s3",
             "AWS_PROFILE": "backups"}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp).resolve()
        db, seen = str(tmp / "tgparser.db"), tmp / "seen"
        _database(db)
        with _environ(**keys, **meant, LANG="C.UTF-8"):
            code, said = _backup(DB_PATH=db, BACKUP_DIR=str(tmp / "kept"), HOME=str(tmp),
                                 SERVICE="tgparser",
                                 BACKUP_COMMAND=f'env > {shlex.quote(str(seen))}')
        assert code == 0, said
        [made] = (tmp / "kept").iterdir()
        text = seen.read_text()
        env = dict(line.split("=", 1) for line in text.splitlines()
                   if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", line))
    assert not [value for value in keys.values() if value in text], text
    assert {name: env.get(name) for name in meant} == meant, env
    assert (env.get("BACKUP_FILE"), env.get("HOME"), env.get("SERVICE"), env.get("LANG")) == \
        (str(made), str(tmp), "tgparser", "C.UTF-8"), env
    # What sh sets for itself aside.
    others = {name for name in env if not name.startswith(("BACKUP_", "RCLONE_", "AWS_"))}
    assert others <= {"PATH", "HOME", "LANG", "SERVICE", "PWD", "OLDPWD", "SHLVL", "_"}, others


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
    they are that user's, as they always were.

    The check plays root, with a checkout of somebody else's, whoever runs
    it: neither CI nor the deploy runs the gate as root, and a check that
    bit only as root guarded nothing (R15-005)."""
    deployer = (4_100_001, 4_100_002)

    class Theirs(type(pathlib.Path())):
        """The checkout, as the deploying user's."""

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            real = super().stat(follow_symlinks=follow_symlinks)
            return os.stat_result((*real[:4], *deployer, *real[6:10]))

    given: dict[pathlib.Path, tuple[int, int]] = {}

    def chown(path, uid: int, gid: int, *, dir_fd=None, follow_symlinks: bool = True) -> None:
        # Under the name the copy has until it checks out.
        path = pathlib.Path(path)
        given[path.with_name(path.name.removesuffix(".partial"))] = (uid, gid)

    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp).resolve()
        checkout, home = Theirs(tmp, "checkout"), tmp / "home"
        checkout.mkdir()
        home.mkdir()
        db = str(tmp / "tgparser.db")
        _database(db)

        with patched(os, "geteuid", lambda: 0), patched(os, "chown", chown):
            code, said = _backup(checkout=checkout, DB_PATH=db, HOME=str(home))
        assert code == 0, said
        folder = home / "tgparser-backups"
        [made] = folder.iterdir()
        assert given == dict.fromkeys((folder, made), deployer), given
        for path, mode in ((folder, 0o700), (made, 0o600)):
            assert path.stat().st_mode & 0o777 == mode, path

        # Every folder it makes on the way, and none it did not make.
        given.clear()
        there = tmp / "there"
        there.mkdir()
        with patched(os, "geteuid", lambda: 0), patched(os, "chown", chown):
            code, said = _backup(checkout=checkout, DB_PATH=db,
                                 BACKUP_DIR=str(there / "a" / "b"))
        assert code == 0, said
        [made] = (there / "a" / "b").iterdir()
        assert given == dict.fromkeys((there / "a", there / "a" / "b", made), deployer), given

        # Run as anyone else, nothing is handed over.
        given.clear()
        with patched(os, "geteuid", lambda: 4_100_003), patched(os, "chown", chown):
            code, said = _backup(checkout=checkout, DB_PATH=db, BACKUP_DIR=str(tmp / "mine"))
        assert code == 0 and not given, (said, given)


def test_a_backup_follows_no_link_planted_at_its_copy_s_name():
    """A copy is written under a name known in advance, the timer's second
    with `.partial` after it, and whoever can write in BACKUP_DIR could put
    a link there: the backup, as root, opened what it pointed at with SQLite,
    creating it if it was not there, set it 0600 and gave it to the
    checkout's owner (R13-003). The copy is made only as a new file of its
    own and nothing is handed over through a link: the run fails saying
    why, and what the link points at is as it was, or still not there."""
    at = datetime(2026, 11, 21, 1, 17, 0, tzinfo=UTC)
    through: list[str] = []

    def chown(path, uid: int, gid: int, *, dir_fd=None, follow_symlinks: bool = True) -> None:
        if follow_symlinks and os.path.islink(path):
            through.append(str(path))

    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp).resolve()
        db = str(tmp / "tgparser.db")
        _database(db)
        kept = tmp / "backups"
        kept.mkdir()
        roots, nothing = tmp / "root-s", tmp / "nothing"
        roots.write_text("root's\n")
        roots.chmod(0o644)
        for target in (roots, nothing):
            planted = kept / "tgparser-20261121T011700Z.db.partial"
            planted.unlink(missing_ok=True)
            planted.symlink_to(target)
            with patched(os, "geteuid", lambda: 0), patched(os, "chown", chown):
                code, said = _backup(now=at, DB_PATH=db, BACKUP_DIR=str(kept))
            assert code == 1 and planted.name in said, (target.name, said)
            assert not through, f"handed over through the link: {through}"
            assert not [name for name in os.listdir(kept) if COPY.fullmatch(name)], said
        assert (roots.read_text(), roots.stat().st_mode & 0o777) == ("root's\n", 0o644)
        assert not nothing.exists(), "the link made the file it pointed at"

        # A day later the link, pointing nowhere, is a stale partial like
        # any other: removed itself, and the day's copy made.
        old = at.timestamp() - 86400
        os.utime(planted, (old, old), follow_symlinks=False)
        later = datetime(2026, 11, 22, 1, 17, 0, tzinfo=UTC)
        with patched(os, "geteuid", lambda: 0), patched(os, "chown", chown):
            code, said = _backup(now=later, DB_PATH=db, BACKUP_DIR=str(kept))
        assert code == 0 and not planted.is_symlink() and not through, said
        assert os.listdir(kept) == ["tgparser-20261122T011700Z.db"], os.listdir(kept)

        # A link swapped in after the file was made is given over itself.
        spec = importlib.util.spec_from_file_location("backup_script", ROOT / "scripts" / "backup.py")
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        swapped = kept / "swapped"
        swapped.symlink_to(roots)
        with patched(os, "geteuid", lambda: 0), patched(os, "chown", chown):
            script._hand_over(swapped)
        assert not through, f"handed over through the link: {through}"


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


# --- the deploy --------------------------------------------------------------

# What scripts/deploy.sh drives on the VPS, stood in for first on its PATH:
# each writes what it was asked, and the commit the checkout was on, into
# $FAKE/calls, and none of them touches the machine. systemctl keeps one
# service in $FAKE/state: its process, its restarts, whether it runs. Time
# passes only in sleep, and by then a process started on a commit listed in
# $FAKE/crash_on has died and been started again by systemd on a new pid
# (Restart=always), the way a bad .env kills the bot seconds after its start.
_DEPLOY_STUBS = {
    "uv": """
echo "uv $* @$(git rev-parse HEAD)" >> "$FAKE/calls"
case "$1" in
    sync) ! grep -qx "$(git rev-parse HEAD)" "$FAKE/sync_fails_on" ;;
    run) ! grep -qx "$(git rev-parse HEAD)" "$FAKE/check_fails_on" ;;
esac
""",
    "sudo": """
echo "sudo $* @$(git rev-parse HEAD)" >> "$FAKE/calls"
exec "$@"
""",
    "install": """
echo "install $* @$(git rev-parse HEAD)" >> "$FAKE/calls"
mkdir -p "$FAKE/etc"
cp "${@: -2:1}" "$FAKE/etc/$(basename "${@: -1}")"
""",
    "journalctl": """
echo "journalctl $* @$(git rev-parse HEAD)" >> "$FAKE/calls"
echo "(the journal)"
""",
    "sleep": """
echo "sleep $* @$(git rev-parse HEAD)" >> "$FAKE/calls"
touch "$FAKE/state/later"
""",
    "systemctl": """
head="$(git rev-parse HEAD)"
echo "systemctl $* @$head" >> "$FAKE/calls"
cd "$FAKE/state"
pid=$(cat pid) restarts=$(cat restarts)
if [ -e crashing ] && [ -e later ]; then pid=$((pid + 1)) restarts=$((restarts + 1)); fi
case "$1" in
    show) case "$3" in MainPID) echo "$pid" ;; NRestarts) echo "$restarts" ;; esac ;;
    is-active) [ "$(cat active)" = 1 ] ;;
    restart)
        # A start by hand: a new process, and NRestarts back to nought.
        echo $((pid + 10)) > pid
        echo 0 > restarts
        echo 1 > active
        rm -f later crashing
        if grep -qx "$head" "$FAKE/crash_on"; then touch crashing; fi ;;
esac
""",
}


def _deploy(crash_on: str = "", sync_fails_on: str = "", check_fails_on: str = "",
            running: bool = True, service: str = "tgparser-deploy-check",
            folder: str = "checkout", home: str = "home") -> types.SimpleNamespace | None:
    """scripts/deploy.sh run in a throwaway checkout of commit A whose remote
    is one commit ahead, B, against the stand-ins above, as the deploy key
    runs it: nobody at the terminal. The commits named by letter crash within
    the watch, fail `uv sync`, or fail the self-check; the bot runs on A
    before it, or was stopped. `folder` and `home` name the checkout's folder
    and HOME. None where there is no bash or no git to run it with.

    What it said and did: its exit code, the commit it left the checkout on
    ("A" or "B"), the commit of each restart and each `uv sync` in turn, every
    call to a stand-in, what is uncommitted in the checkout, and the units it
    installed, by name."""
    if not (shutil.which("bash") and shutil.which("git")):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        stubs, fake = pathlib.Path(tmp, "bin"), pathlib.Path(tmp, "fake")
        seed, remote = pathlib.Path(tmp, "seed"), pathlib.Path(tmp, "remote.git")
        checkout = pathlib.Path(tmp, folder)
        for path in (stubs, fake / "state", seed / "scripts", seed / "deploy",
                     pathlib.Path(tmp, home)):
            path.mkdir(parents=True)
        for name, body in _DEPLOY_STUBS.items():
            (stubs / name).write_text("#!/usr/bin/env bash\n" + body)
            (stubs / name).chmod(0o755)
        # A temporary folder mounted noexec, as on some hardened boxes, runs
        # no stand-in: that is this box, not the deploy, and must not block it.
        probe = pathlib.Path(tmp, "probe")
        probe.write_text("#!/usr/bin/env bash\n")
        probe.chmod(0o755)
        try:
            subprocess.run([str(probe)], timeout=30, check=True)
        except (OSError, subprocess.SubprocessError):
            return None
        # Nothing of this process's environment but PATH: no GIT_DIR, no
        # global git config, and a SERVICE no real unit has, should a stand-in
        # ever be missed.
        env = {"PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
               "HOME": str(pathlib.Path(tmp, home)), "FAKE": str(fake), "LANG": "C",
               "SERVICE": service, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "check", "GIT_AUTHOR_EMAIL": "check@example.invalid",
               "GIT_COMMITTER_NAME": "check", "GIT_COMMITTER_EMAIL": "check@example.invalid"}

        def git(*args: str, cwd: pathlib.Path = seed) -> str:
            return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                                  text=True, timeout=60, check=True).stdout.strip()

        shutil.copy(ROOT / "scripts" / "deploy.sh", seed / "scripts")
        for template in (ROOT / "deploy").glob("*.in"):
            shutil.copy(template, seed / "deploy")
        (seed / ".gitignore").write_text(".env\n")
        (seed / "version").write_text("A\n")
        # main named by symbolic-ref rather than `init -b`, which a git
        # older than 2.28 on the box would refuse.
        git("init", "-q")
        git("symbolic-ref", "HEAD", "refs/heads/main")
        git("add", "-A")
        git("commit", "-qm", "A")
        git("init", "-q", "--bare", str(remote))
        git("symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)
        git("push", "-q", str(remote), "main")
        git("clone", "-q", str(remote), str(checkout))
        (checkout / ".env").write_text("BOT_TOKEN=x\n")
        (seed / "version").write_text("B\n")
        git("commit", "-qam", "B")
        git("push", "-q", str(remote), "main")
        sha = {"A": git("rev-parse", "HEAD", cwd=checkout), "B": git("rev-parse", "HEAD")}
        letter = {full: name for name, full in sha.items()}

        for name, letters in (("crash_on", crash_on), ("sync_fails_on", sync_fails_on),
                              ("check_fails_on", check_fails_on)):
            (fake / name).write_text("".join(f"{sha[one]}\n" for one in letters))
        (fake / "calls").touch()
        for name, value in (("pid", 100), ("restarts", 0), ("active", int(running))):
            (fake / "state" / name).write_text(f"{value}\n")

        done = subprocess.run(["bash", "scripts/deploy.sh"], cwd=checkout, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=120, check=False)
        calls = [line.rsplit(" @", 1) for line in (fake / "calls").read_text().splitlines()]
        return types.SimpleNamespace(
            code=done.returncode, said=done.stdout + done.stderr,
            on=letter.get(git("rev-parse", "HEAD", cwd=checkout), "?"),
            restarts=[letter[at] for call, at in calls if call.startswith("systemctl restart ")],
            syncs=[letter[at] for call, at in calls if call.startswith("uv sync")],
            calls=[call for call, _ in calls],
            dirty=git("status", "--porcelain", cwd=checkout),
            units={unit.name: unit.read_text() for unit in (fake / "etc").glob("*")},
            root=os.path.realpath(checkout))


def test_a_deploy_starts_only_what_it_installed_and_tested_and_watches_it_stay_up():
    """The deploy enforces the gate, and its own rules had no check: each of
    them could be undone with the self-check green, and found only by a bad
    deploy to production (R15-001). Run against stand-ins of uv and systemd,
    a deploy of a good commit installs it from the lock as committed, runs
    the self-check on exactly that install, restarts the bot onto it once,
    and then waits out a whole restart cycle before it says the bot is up:
    a bot that dies of a bad .env seconds after the start (R08-003) is
    caught by the check below. The unit it installs runs that install as it
    is and backs off a crash loop (R08-008, R08-010); CI runs the same."""
    run = _deploy()
    if run is None:
        return  # no bash or git here to run the deploy with
    assert run.code == 0 and run.on == "B" and not run.dirty, run.said
    assert run.restarts == ["B"] and run.syncs == ["B"], run.calls

    # From the lock as committed, and the check and the bot on that install
    # as it is: a plain `uv run` re-resolves a lock that disagrees with
    # pyproject.toml, from PyPI, at every start of the service.
    synced = [call.split() for call in run.calls if call.startswith("uv sync")]
    ran = [call.split() for call in run.calls if call.startswith("uv run")]
    assert synced and all("--frozen" in call for call in synced), synced
    assert ran and all({"--frozen", "--no-sync"} <= set(call) for call in ran), ran

    # In this order: installed, tested, restarted, watched, and only then the
    # backup's timer, for a script the commit it may go back to may not have.
    def first(prefix: str) -> int:
        return next(i for i, call in enumerate(run.calls) if call.startswith(prefix))
    order = ["uv sync", "uv run", "systemctl restart", "sleep",
             "systemctl enable --now --quiet tgparser-deploy-check-backup.timer"]
    assert sorted(order, key=first) == order, run.calls
    # The watch outlasts a restart cycle: a bot that dies after its imports is
    # restarted RestartSec later, and only a wait longer than that sees it.
    template = (ROOT / "deploy" / "tgparser.service.in").read_text()
    cycle = int(re.search(r"^RestartSec=(\d+)$", template, re.M)[1])
    [watched] = [call.split() for call in run.calls if call.startswith("sleep")]
    assert float(watched[1]) > cycle, f"the watch waits {watched[1]} s, a restart takes {cycle}"

    unit = run.units["tgparser-deploy-check.service"]
    for line in (f"WorkingDirectory={run.root}", f"EnvironmentFile={run.root}/.env",
                 "Restart=always"):
        assert re.search(rf"^{re.escape(line)}$", unit, re.M), (line, unit)
    assert re.search(r"^ExecStart=/\S+/uv run --frozen --no-sync python -m src\.tgparser$",
                     unit, re.M), unit
    # A start that keeps failing waits longer each time, and is never the
    # last: thousands of logins a day otherwise.
    assert re.search(r"^RestartSteps=[1-9]\d*$", unit, re.M), unit
    assert re.search(r"^RestartMaxDelaySec=[1-9]\d*$", unit, re.M), unit
    backup = run.units["tgparser-deploy-check-backup.service"]
    assert re.search(r"^ExecStart=/\S+/uv run --frozen --no-sync python scripts/backup\.py$",
                     backup, re.M), backup
    assert "tgparser-deploy-check-backup.timer" in run.units
    for name, text in run.units.items():
        assert not re.search(r"^[^#].*@[A-Z]+@", text, re.M), f"{name} has a placeholder left"

    workflow = (ROOT / ".github" / "workflows" / "test.yml").read_text()
    assert re.search(r"^\s*run: uv run --frozen --no-sync python test_pipeline\.py$",
                     workflow, re.M), "CI checks what it installed, as the deploy does"


def test_a_deploy_that_fails_puts_the_bot_back_on_the_commit_it_found():
    """A deploy that failed after the pull left the rejected commit on disk,
    under a venv uv sync had replaced, for the next restart of any kind to
    start (R08-005). Whatever fails — uv sync, the self-check, or a bot that
    did not stay up — the checkout, its venv and the bot go back to the
    commit the deploy found, and it exits non-zero. A bot somebody stopped
    stays stopped; one that crashes on the old commit too is said to."""
    # What fails; the commit of each restart; how many of them the watch
    # caught dying; and whether the bot was seen back up on A.
    for case, settings, restarts, died, back in (
            ("uv sync fails", {"sync_fails_on": "B"}, ["A"], 0, True),
            ("the self-check fails", {"check_fails_on": "B"}, ["A"], 0, True),
            ("the bot dies within the watch", {"crash_on": "B"}, ["B", "A"], 1, True),
            ("it dies on both commits", {"crash_on": "AB"}, ["B", "A"], 2, False),
            ("the self-check fails, the bot stopped", {"check_fails_on": "B", "running": False},
             [], 0, False)):
        run = _deploy(**settings)
        if run is None:
            return  # no bash or git here to run the deploy with
        assert run.code != 0 and run.on == "A" and not run.dirty, (case, run.on, run.said)
        assert run.syncs == ["B", "A"], f"{case}: the venv is synced to A again: {run.calls}"
        assert run.restarts == restarts, (case, run.calls)
        assert run.said.count("did not stay up") == died, (case, run.said)
        assert ("back up on" in run.said) == back, (case, run.said)
        assert "rolling back to" in run.said, (case, run.said)


def test_the_deploy_refuses_a_path_or_service_it_cannot_write_into_a_unit():
    """The checkout's path, uv's and HOME go into the units through sed's
    s|…|…|, and SERVICE names the files installed as root under
    /etc/systemd/system (R13-004). A `|` failed sed after the self-check,
    leaving the new commit on disk with no rollback; an `&` rendered a unit
    whose WorkingDirectory held the placeholder, which crash-looped; a
    SERVICE with a slash installed a unit elsewhere. Each is refused before
    the pull, with nothing run and nothing changed."""
    for case, settings in (("& in the checkout's path", {"folder": "a&b"}),
                           ("| in HOME", {"home": "x|y"}),
                           ("\\ in the checkout's path", {"folder": "a\\b"}),
                           ("a line break in HOME", {"home": "x\ny"}),
                           ("a SERVICE with a slash", {"service": "../tgparser"}),
                           ("a SERVICE with a space", {"service": "tg parser"})):
        run = _deploy(**settings)
        if run is None:
            return  # no bash or git here to run the deploy with
        assert run.code != 0 and run.on == "A", (case, run.on, run.said)
        assert not run.calls and not run.units, (case, run.calls)
        assert not run.dirty and "unit" in run.said, (case, run.said)


# --- the self-check's own settings -------------------------------------------


def _preamble(script: pathlib.Path) -> types.CodeType:
    """The statements of `script` up to its os.environ.update(...): what it
    does to the environment before it imports anything of the project."""
    tree = ast.parse(script.read_text(), str(script))
    for at, statement in enumerate(tree.body):
        if (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
                and ast.unparse(statement.value.func) == "os.environ.update"):
            return compile(ast.Module(body=tree.body[:at + 1], type_ignores=[]), str(script),
                           "exec")
    raise AssertionError(f"{script.name} sets no settings of its own")


def test_the_self_check_and_the_screens_drop_what_a_sourced_env_carries():
    """A deploy by hand runs from a shell that may have sourced the
    production .env: Heleket's keys had the UX walk open a real invoice, and
    DRY_RUN or SOURCES failed good commits (R08-016). test_pipeline.py and
    scripts/screens.py drop every setting .env.example names, any provider
    or model chain, and the dump's second session, before they set their own.
    The check of it read the shell the gate runs in, so in CI and any clean
    shell it could not fail, and the screens' copy had none (R15-006): here
    each file's own preamble runs with a sourced .env's settings set, and
    none of them is left."""
    sourced = {"HELEKET_MERCHANT": "merchant-5f1c", "HELEKET_KEY": "heleket-key-5f1c",
               "DRY_RUN": "0", "SOURCES": "telegram,mail,reddit", "MAIL_PASS": "mail-key-5f1c",
               "WEB3CAREER_TOKEN": "web3-key-5f1c", "MODEL_CHEAP": "gpt-5f1c",
               "BOT_TOKEN": "654321:production-5f1c", "DB_PATH": "/srv/tgparser.db",
               "TG_SESSION": "session-5f1c", "TG_DUMP_SESSION": "dump-session-5f1c",
               # Named nowhere in .env.example: a chain, a provider's key,
               # endpoint and timeout of the operator's own.
               "MODEL_NIGHT": "acme:big-5f1c", "ACME_API_KEY": "acme-key-5f1c",
               "ACME_BASE_URL": "https://acme.example/v1", "ACME_TIMEOUT": "5"}
    saved = dict(os.environ)
    for script in (ROOT / "test_pipeline.py", ROOT / "scripts" / "screens.py"):
        code = _preamble(script)
        try:
            os.environ.update(sourced)
            exec(code, {"__file__": str(script), "__name__": "preamble"})
            left = sorted(name for name, value in sourced.items() if os.environ.get(name) == value)
        finally:
            for name in set(os.environ) - set(saved):
                del os.environ[name]
            for name, value in saved.items():
                if os.environ.get(name) != value:
                    os.environ[name] = value
        assert not left, f"{script.name} runs on the shell's {left}"
        assert os.environ.get("DB_PATH") == ":memory:", "the runner's own settings are back"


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
