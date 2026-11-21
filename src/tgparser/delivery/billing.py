"""Paying for a plan: the invoice a /tariff button opens, the provider that
takes the money (Heleket), and the loop that settles what was paid, reminds a
user the day before their plan ends and moves them back to the default plan
once it has (docs/billing.md). A group's plan — Team — the same way: bought
by the group's owner, for the group or for a new one, and its end stops the
group's feed and is told to the owner and to the group.

**The provider.** Heleket (doc.heleket.com), a crypto gateway: an invoice is
asked for with POST /v1/payment and read back with POST /v1/payment/info,
each signed md5(base64(body) + key). With HELEKET_MERCHANT and HELEKET_KEY
empty, billing is a stub: a user is told payment comes soon, and an admin
gets a test invoice whose button settles it down the very path a real
payment takes.

**Nothing paid is lost.** An invoice is a row in `payments` before the
provider is asked, and it is read back every POLL seconds until the provider
says it is paid — then `store.pay` extends the plan and queues the message
that says so in one transaction, once — or that it never will be. One that
ran out unpaid is read again every LATE_POLL seconds until GIVE_UP after it
was made — after the open ones, and a few a pass — since a payment the
network confirms after its invoice expired turns it paid at the provider,
and it is settled then. An invoice the provider
settles neither way within GIVE_UP — or whose status cannot be read that
long — and one where money moved and no plan came of it (an underpayment, a
refund, a hold), is told to the admins by its number; reads that keep
failing (a revoked key, a broken endpoint) are told to them once, after
UNREAD. Each of these, and every payment, is said once — the pass that
closes or settles an invoice never reads it again — so one that reached no
admin is kept and said again by a later pass until one got it (notify.Owed).

Polled, not a webhook: the bot polls Telegram, and there is no public address
for the provider to call back. An open invoice is a call every half minute,
and there are few.
"""

import asyncio
import base64
import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable

import aiohttp
from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from ..core import notify, store, users
from ..core.config import cfg
from . import account, texts

log = logging.getLogger(__name__)

router = Router(name="billing")

API = "https://api.heleket.com/v1"
# Seconds an invoice can be paid in: Heleket takes 300 to 43200.
LIFETIME = 3600
# Percent an invoice may be underpaid by and still be paid: a wallet that sends
# the network fee short bought the plan, and is not a `wrong_amount` for the
# admins to sort out by hand. Heleket takes 0 to 5.
ACCURACY = 1
# Seconds between two reads of the open invoices and the plans ending.
POLL = 30.0
# Invoices one user may have open at once, made within the last LIFETIME —
# the ones still payable; past them a new one is refused and the user told
# why. Each open invoice is a call to the provider every POLL, one after
# another, and one user tapping every term of every plan held nine or more:
# a few accounts doing it would hold a real payment's settling up behind
# theirs. A tap on a term already open shows that invoice again whatever
# the number, and nobody choosing a plan needs more than a few.
OPEN_MOST = 3
# An invoice still open this long after it was made is given up on, and told.
GIVE_UP = 2 * users.DAY
# Seconds between two reads of the invoices closed unpaid, until GIVE_UP after
# each was made. Heleket's FAQ: an invoice that expires while its payment waits
# for the network's confirmations turns `paid` once they come, and its staff
# may mark one paid by hand. Rarer than POLL: most of them were never paid.
LATE_POLL = 600.0
# Invoices closed unpaid read again in one pass at most, the longest unread
# first, after the open ones. OPEN_MOST caps the invoices open at once, not
# the ones made: one account tapping terms leaves a hundred and more within
# GIVE_UP, and read all at once, before the open ones, they held every real
# payment's settling up behind them. Ten a pass, every POLL, still read two
# hundred within LATE_POLL.
LATE_MOST = 10
# Seconds the open invoices' reads may fail, pass after pass, before the
# admins are told: a revoked key or a broken endpoint fails every read, and
# no single invoice would say so before GIVE_UP.
UNREAD = 600.0
# How long before a plan ends its user is reminded.
REMIND = users.DAY
# Heleket's payment_status values, by what they mean here.
PAID = frozenset({"paid", "paid_over"})
UNPAID = frozenset({"fail", "cancel", "system_fail"})
# Of those, a payment's error rather than nothing paid: money may have left
# the payer all the same, so the payer and the admins hear of it (_ran_out).
FAILED = frozenset({"fail", "system_fail"})
# Money moved and no plan comes of it by itself: the admins sort it out.
TROUBLE = frozenset({"wrong_amount", "refund_paid", "refund_fail", "locked"})
# A test invoice's id: `stub-<payment id>`, settled by an admin's button.
STUB = "stub-"
TEST_PAID = "pay:ok:"


# The bot's hook (telegram.py fills it in): the outbox's sender woken for
# what was queued.
poke: Callable[[], None] = lambda: None
# The admins' alerts about money, through notify.alert, oldest first: one
# that reached no admin — Telegram down, every admin's chat refusing it — is
# kept and said before anything newer, at the next pass once the wait after
# it has passed (check). In memory, as the sources keep theirs: a restart
# forgets them, and the bot logged each one whole that reached nobody.
_owed = notify.Owed()
# When each invoice closed unpaid was last read again (_late), by its id; one
# not read since it was closed counts from its closing.
_late_seen: dict[int, float] = {}
# Since when some open invoice's status has failed to be read in every pass,
# and whether the admins were told (_watch_reads).
_unread: dict = {"since": None, "told": False}


def live() -> bool:
    """Whether a real provider takes the money, or the stub stands in."""
    return bool(cfg.heleket_merchant and cfg.heleket_key)


class ProviderError(Exception):
    """Heleket refused a call or answered something else than a result."""


async def _call(path: str, payload: dict) -> dict:
    """One signed call to Heleket: its `result`. The body is signed as the
    very bytes sent, written the way PHP's json_encode writes them — every
    slash escaped — so the signature holds whether the provider checks the
    bytes or its own re-encoding of them."""
    body = json.dumps(payload, ensure_ascii=False,
                      separators=(",", ":")).replace("/", "\\/").encode()
    sign = hashlib.md5(base64.b64encode(body) + cfg.heleket_key.encode()).hexdigest()
    headers = {"merchant": cfg.heleket_merchant, "sign": sign,
               "Content-Type": "application/json"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        async with session.post(API + path, data=body, headers=headers) as resp:
            status, text = resp.status, await resp.text()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if status != 200 or not isinstance(data, dict) or data.get("state") != 0 \
            or not isinstance(data.get("result"), dict):
        raise ProviderError(f"{path}: HTTP {status}: {text[:200]}")
    return data["result"]


async def _create(row: sqlite3.Row) -> tuple[str, str]:
    """The provider's invoice for a payment: (its id, the page it is paid on).
    The order id carries when the row was made too, so a database started
    afresh never asks for an order id the provider has seen."""
    payload = {"amount": str(row["usd"]), "currency": "USD",
               "order_id": _order_id(row), "lifetime": LIFETIME,
               "accuracy_payment_percent": ACCURACY}
    if account.bot_name:
        # Where the provider's page leads back to, paid or not: the bot.
        payload["url_return"] = payload["url_success"] = f"https://t.me/{account.bot_name}"
    result = await _call("/payment", payload)
    return str(result["uuid"]), str(result["url"])


def _order_id(row: sqlite3.Row) -> str:
    return f"tgparser-{row['id']}-{row['at']}"


async def _status(row: sqlite3.Row) -> str:
    """The provider's word on a payment: by its invoice, or — for one whose
    invoice id never got written down, a restart between the two — by the
    order id it was asked for with, which the provider knows it by too."""
    ref = {"uuid": row["invoice"]} if row["invoice"] else {"order_id": _order_id(row)}
    return str((await _call("/payment/info", ref)).get("payment_status") or "")


# --- messages ----------------------------------------------------------------

def message(text: str, target: str = "plan", group: users.User | None = None,
            switch: users.User | None = None) -> dict:
    """An outbox body: `text`, and the button to `target` — the plans,
    support (`sup`), or the settings; of `group`, when given: its plan, or
    its menu, with the link that adds the bot to it while it is not added.
    Above them, the feed's switch for `switch`, when their feed is off."""
    if group is None:
        label = {"plan": texts.TARIFF, "sup": texts.SUPPORT}.get(target, texts.SETTINGS)
        rows = [[account._button(label, account.EDIT, "go", target)]]
        if switch is not None and (switch.paused or switch.stopped):
            rows.insert(0, [account._switch(switch)])
    else:
        label = texts.GROUP_RENEW if target == "plan" else texts.GROUP_OPEN
        rows = [[account._button(label, account._edit(group), "go", target)]]
        if not group.set_up and (token := store.group_token(group.group)):
            # The link needs the bot's name, which Telegram is asked for at
            # startup: a notice drawn before it answered — a payment settled
            # in the first pass after a restart — still has the button the
            # text names, to the group's menu, which draws the link when tapped.
            rows.insert(0, [InlineKeyboardButton(
                text=texts.GROUP_ADD,
                url=f"https://t.me/{account.bot_name}?startgroup={token}")
                if account.bot_name else
                account._button(texts.GROUP_ADD, account._edit(group), "go", "menu")])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    return {"text": text, "markup": markup.model_dump(mode="json", exclude_none=True)}


def _paid(reader: users.User) -> dict:
    # In the language of whoever paid, whatever loop or tap settles it — as
    # every notice below is in its reader's.
    with texts.use(reader.lang):
        if reader.group:
            return message(texts.team_paid_notice(reader), "menu", reader)
        # Paused from before a /stop the payment lifted: one tap away.
        return message(texts.paid_notice(reader), "menu", switch=reader)


def invoice_screen(row: sqlite3.Row) -> tuple[str, InlineKeyboardMarkup]:
    """An invoice as its screen: what it is for, and the button that pays
    it — the provider's page, or for a test invoice the button that settles
    it."""
    test = str(row["invoice"] or "").startswith(STUB)
    pay = (InlineKeyboardButton(text=texts.TEST_PAY, callback_data=f"{TEST_PAID}{row['id']}")
           if test else InlineKeyboardButton(text=texts.pay_button(row["usd"]), url=row["url"]))
    # Back to where it was bought: the plan's terms, a group's plan, or Team's.
    back = account._button(texts.BACK, account.EDIT, "go", f"plan.{row['plan']}")
    if users.allows(row["plan"]).group:
        back = (account._button(texts.TO_PLANS, f"g{row['group_id']}", "go", "plan")
                if row["group_id"] else account._button(texts.TO_PLANS, account.EDIT, "go", "addgroup"))
    rows = [[pay], [back]]
    # Until when it can be paid: shown again within its life, it may have
    # minutes left. The row is written before the provider is asked, so its
    # end is never later than the provider's.
    return (texts.invoice_text(row["plan"], row["months"], row["usd"], row["id"],
                               row["at"] + LIFETIME, test),
            InlineKeyboardMarkup(inline_keyboard=rows))


# --- an invoice, opened and settled --------------------------------------------

class TooMany(Exception):
    """The user has OPEN_MOST invoices they can still pay: no other is made."""


async def open_invoice(user: users.User, plan: str, months: int, group: int | None = None
                       ) -> sqlite3.Row | None:
    """A payment for `months` of `plan`, written down and then asked of the
    provider — a test invoice under the stub. A group's plan is for the
    group `group`, or with None a new one. None when the provider would not
    make one: closed `failed`, and the admins told. TooMany when the user
    has OPEN_MOST open already."""
    # A second tap within an invoice's life shows the same one again.
    if (waiting := store.payment_waiting(user.id, plan, months,
                                         int(time.time()) - LIFETIME + 300, group)) is not None:
        return waiting
    if store.payments_open(user.id, int(time.time()) - LIFETIME) >= OPEN_MOST:
        raise TooMany
    payment_id = store.payment_open(user.id, plan, months, users.PRICES[(plan, months)], group)
    if not live():
        store.payment_invoice(payment_id, f"{STUB}{payment_id}", None)
        return store.payment(payment_id)
    row = store.payment(payment_id)
    try:
        invoice, url = await _create(row)
    except Exception as exc:
        log.warning("invoice #%s for %s not made: %s", payment_id, user.id, exc)
        store.payment_close(payment_id, "failed", str(exc))
        await _owed.tell(texts.invoice_not_made(payment_id, str(exc)))
        return None
    store.payment_invoice(payment_id, invoice, url)
    log.info("invoice #%s for %s: %s for %s month(s), $%s", payment_id, user.id, plan,
             months, row["usd"])
    return store.payment(payment_id)


async def settle(row: sqlite3.Row, detail: str, late: bool = False) -> users.User | None:
    """A payment the provider says is paid: the plan extended and the user
    told (store.pay), the admins told — that it came after its invoice was
    closed unpaid, when `late` — and whether its payer can be told: not one
    who blocked the bot, whose notice the outbox drops. The user, or the
    group it was for; None when it was settled already, or refused (a payer
    gone or banned, a group someone else's)."""
    user = store.pay(row["id"], _paid, detail, late=late)
    if user is None:
        return None
    poke()
    log.info("payment #%s of %s settled (%s%s): %s until %s%s", row["id"], row["user_id"], detail,
             ", late" if late else "", user.plan, user.paid_until,
             f", group {user.group}" if user.group else "")
    payer = store.user(row["user_id"])
    await _owed.tell(texts.payment_alert(user, row["plan"], row["months"], row["usd"],
                                         row["id"], late,
                                         payer is not None and payer.takes_messages))
    return user


async def _trouble(row: sqlite3.Row, status: str, late: bool = False) -> None:
    """Money moved on an invoice and no plan came of it, or it was never
    settled: closed `failed`, once, and the admins told its number. Whoever
    paid is told too when money moved — that the plan did not come, and to
    write to support with the number — rather than left to wonder; an
    invoice the provider never settled may never have been paid, and is
    the admins' alone. Nor is a payer told who would never get it: one who
    blocked the bot, or one banned, to whom the bot is closed — whose money
    the admins return, or lift the ban and give the plan, and are told so."""
    moved = status in TROUBLE | PAID
    payer = store.user(row["user_id"]) if moved else None
    notice = None
    if payer is not None and payer.reachable and not payer.banned:
        with texts.use(payer.lang):
            notice = message(texts.payment_trouble_notice(row["id"], row["usd"], status), "sup")
    if store.payment_close(row["id"], "failed", status, late=late, notice=notice):
        log.warning("invoice #%s of %s closed as %s", row["id"], row["user_id"], status)
        if notice is not None:
            poke()
        await _owed.tell(
            texts.payment_banned(row["id"], row["user_id"], status)
            if payer is not None and payer.banned else
            texts.payment_trouble(row["id"], row["user_id"], status, notice is not None))


async def _ran_out(row: sqlite3.Row, status: str) -> None:
    """An invoice the provider says will not be paid: closed `expired`. One
    that ran out with nothing paid (`cancel`) is told to its payer, once, in
    the transaction that closes it — not when they moved on from it (opened
    another since, or paid one), and not to a payer who stopped the bot or
    blocked it, whom a stop or a block keeps out of it: logged, never the
    admins'. One closed on a payment's error (FAILED) may follow money sent,
    as `cancel` does not: its payer is told so with the number for support,
    as money that bought nothing is (_trouble) — moved on or not, and not
    one banned or who blocked the bot — and the admins are told its number.
    Neither is told to a payer who never saw the invoice: one whose id never
    got written down, a restart between the provider making it and the bot
    writing it, left the tap that asked for it unanswered, and nobody had
    its page to pay on. A payment the network confirms after either is
    still settled (_check_late), and says so."""
    notice = None
    failed = status in FAILED
    if not row["invoice"]:
        log.info("invoice #%s of %s closed as %s: not told, its page was never shown",
                 row["id"], row["user_id"], status)
    elif failed:
        payer = store.user(row["user_id"])
        if payer is not None and payer.reachable and not payer.banned:
            with texts.use(payer.lang):
                notice = message(texts.payment_failed_notice(row["id"]), "sup")
    elif status == "cancel" and not store.payment_moved_on(row["id"]):
        payer = store.user(row["user_id"])
        if payer is not None and payer.takes_messages:
            with texts.use(payer.lang):
                notice = message(texts.invoice_expired_notice(row["id"]))
        else:
            log.info("invoice #%s of %s ran out unpaid: not told, they take no messages",
                     row["id"], row["user_id"])
    if not store.payment_close(row["id"], "expired", status, notice=notice):
        return
    if notice is not None:
        poke()
    if failed:
        log.warning("invoice #%s of %s closed as %s", row["id"], row["user_id"], status)
        await _owed.tell(texts.payment_failed(row["id"], row["user_id"], status,
                                              notice is not None))


async def check(at: float | None = None) -> None:
    """One pass: every open invoice read back and settled, closed or given
    up on; the plans that ended moved back to the default, and the ones
    ending within REMIND reminded of it once; then a few of the invoices
    closed unpaid lately read again (_late) - last, so that however many
    there are, nothing else waits for them. What the admins are owed from
    an earlier pass is said first, once the wait after it has passed."""
    at = time.time() if at is None else at
    await _owed.tell()
    # One payment or user that fails is logged and left for the next pass;
    # it never stops the rest of this one.
    reads: list[str | None] = []
    for row in store.open_payments():
        try:
            await _check_payment(row, at, reads)
        except Exception:
            log.exception("invoice #%s not checked", row["id"])
    queued = 0
    for user in store.plans_ended(int(at)):
        try:
            with texts.use(user.lang):
                notice = message(texts.ended_notice(user.plan))
            if user.paid_until is not None and store.end_plan(
                    user.id, user.paid_until, notice, int(at)):
                log.info("user %s: %s ended, back to %s", user.id, user.plan,
                         users.DEFAULT_PLAN)
                queued += 1
        except Exception:
            log.exception("user %s: plan not ended", user.id)
    for group in store.plans_ended(int(at), group=True):
        try:
            with texts.use(group.lang):
                notice = message(texts.group_ended_notice(group), "plan", group)
                said = {"text": texts.GROUP_ENDED}
            if group.paid_until is not None and store.end_plan(
                    group.group, group.paid_until, notice, int(at),
                    group=True, group_body=said):
                log.info("group %s (%s): %s ended, its feed stops", group.group, group.id,
                         group.plan)
                queued += 1
        except Exception:
            log.exception("group %s: plan not ended", group.group)
    for user in store.plans_ending(int(at + REMIND)):
        try:
            with texts.use(user.lang):
                notice = message(texts.ending_notice(user))
            if user.paid_until is not None and user.paid_until > at and store.remind(
                    user.id, user.paid_until, notice):
                queued += 1
        except Exception:
            log.exception("user %s: not reminded", user.id)
    for group in store.plans_ending(int(at + REMIND), group=True):
        try:
            with texts.use(group.lang):
                notice = message(texts.group_ending_notice(group), "plan", group)
            if group.paid_until is not None and group.paid_until > at and store.remind(
                    group.group, group.paid_until, notice, group=True):
                queued += 1
        except Exception:
            log.exception("group %s: not reminded", group.group)
    if queued:
        poke()
    if live():
        await _late(at, reads)
    await _watch_reads(at, reads)


async def _late(at: float, reads: list[str | None]) -> None:
    """The invoices closed unpaid within GIVE_UP read again: those not read
    for LATE_POLL, the longest unread first, LATE_MOST a pass. However many
    one account left to run out, each still comes round, and no open
    invoice waits for them: they are read after it, a few at a time. Each
    read is put in `reads` as the open ones' are: None, or why it failed."""
    rows = [row for row in store.late_payments(int(at - GIVE_UP))
            if not str(row["invoice"]).startswith(STUB)]
    for gone in set(_late_seen) - {row["id"] for row in rows}:
        del _late_seen[gone]
    last = {row["id"]: _late_seen.get(row["id"], row["done"] or row["at"]) for row in rows}
    due = sorted((row for row in rows if at - last[row["id"]] >= LATE_POLL),
                 key=lambda row: last[row["id"]])
    for row in due[:LATE_MOST]:
        # Tried, read or not: one the provider will not answer for goes to
        # the back, and holds no other up.
        _late_seen[row["id"]] = at
        try:
            status = await _status(row)
        except Exception as exc:
            log.warning("invoice #%s not read again: %s", row["id"], exc)
            reads.append(str(exc))
            continue
        reads.append(None)
        try:
            await _check_late(row, status)
        except Exception:
            log.exception("invoice #%s read again, and not settled", row["id"])


async def _check_payment(row: sqlite3.Row, at: float, reads: list[str | None]) -> None:
    """One open payment read back from the provider and settled, closed or
    given up on; the read put in `reads`: None, or why the status of an
    invoice the provider made could not be read. One whose id never got
    written down may be unknown to it, and its failure says nothing of the
    key or the endpoint: it is left out."""
    if str(row["invoice"] or "").startswith(STUB) or not live():
        # A test invoice nobody pressed, or a payment of a provider since
        # switched off: nothing to ask.
        if at - row["at"] > GIVE_UP:
            store.payment_close(row["id"], "expired", "never paid")
        return
    try:
        status = await _status(row)
    except Exception as exc:
        log.warning("invoice #%s not read: %s", row["id"], exc)
        if at - row["at"] > GIVE_UP:
            if row["invoice"]:
                # Unread for two days: whether it was paid is for the admins
                # to find in the provider's cabinet, not to be read for ever.
                await _trouble(row, f"unread: {exc}")
            else:
                # Never made, as far as the provider can say: an order id it
                # does not know, two days on.
                store.payment_close(row["id"], "expired", "never made")
        if row["invoice"]:
            reads.append(str(exc))
        return
    reads.append(None)
    if status in PAID:
        if await settle(row, status) is None:
            # Paid, and the store would not settle it: its payer is gone, or
            # the group it renews is someone else's now. Read again, it would
            # be refused again, every pass for ever.
            await _trouble(row, status)
    elif status in UNPAID:
        await _ran_out(row, status)
    elif status in TROUBLE or at - row["at"] > GIVE_UP:
        await _trouble(row, status)


async def _watch_reads(at: float, reads: list[str | None]) -> None:
    """The admins told once when the provider's statuses have failed to be
    read for UNREAD seconds — a revoked key, a broken endpoint: nothing
    settles meanwhile — with how many failed in the last pass and why: some
    read failed in every pass that read any, an open invoice's or one read
    again after it ran out (_late). A pass that read and failed none ends
    it, and the next one is told again; a pass with nothing to read leaves
    it as it was: with no invoice open, as at night, only the late reads
    ask, one every LATE_POLL, and the provider down until a payment
    confirmed late is past GIVE_UP would be told to nobody. Told means
    handed to the keeper (_owed), which says it again until an admin got
    it."""
    unread = [error for error in reads if error is not None]
    if not unread:
        if reads:
            _unread.update(since=None, told=False)
        return
    if _unread["since"] is None:
        _unread["since"] = at
    if not _unread["told"] and at - _unread["since"] >= UNREAD:
        _unread["told"] = True
        log.warning("billing: %s invoice(s) unread for %ss: %s", len(unread),
                    int(at - _unread["since"]), unread[-1])
        await _owed.tell(texts.payments_unread(len(unread), int(at - _unread["since"]) // 60,
                                               unread[-1]))


async def _check_late(row: sqlite3.Row, status: str) -> None:
    """An invoice closed unpaid when it ran out, read again (_late) and
    found `status`: paid since, it is settled as any other, and the admins
    told it came late; money that moved on it and bought nothing is theirs,
    as an open invoice's is."""
    if status in PAID:
        if await settle(row, status, late=True) is None:
            await _trouble(row, status, late=True)
    elif status in TROUBLE:
        await _trouble(row, status, late=True)


async def loop() -> None:
    """`check`, every POLL seconds for as long as the bot runs."""
    log.info("billing: %s", "Heleket" if live() else "stub (HELEKET_MERCHANT, HELEKET_KEY unset)")
    while True:
        try:
            await check()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("billing: a pass failed")
        await asyncio.sleep(POLL)


# --- the buttons -------------------------------------------------------------

@router.callback_query(F.data.startswith(account.BUY))
async def on_buy(q: CallbackQuery) -> None:
    """A term's button on a plan's screen: its invoice, in place of the terms. Only
    what `account.offered` offers this user now is sold; with no provider,
    a user is told payment comes soon and an admin gets a test invoice."""
    user = store.user(q.from_user.id)
    plan, _, months = (q.data or "").removeprefix(account.BUY).partition(":")
    if user is None or not user.set_up or not (months.isascii() and months.isdigit()) \
            or (plan, int(months)) not in account.offered(user):
        await account.answer_tap(q, texts.NO_OFFER, alert=True)
        return
    if not live() and user.id not in account.ADMINS:
        await account.answer_tap(q, texts.pay_soon(account.support_team()), alert=True)
        return
    await _invoice(q, user, plan, int(months))


@router.callback_query(F.data.startswith(account.TEAM_BUY))
async def on_team(q: CallbackQuery) -> None:
    """A term of Team: its invoice, for the group the button names — its
    owner's to pay — or for a new group (0), which the payment makes."""
    user = store.user(q.from_user.id)
    ref, _, rest = (q.data or "").removeprefix(account.TEAM_BUY).partition(":")
    plan, _, months = rest.partition(":")
    group = (store.group(int(ref)) if ref.isascii() and ref.isdigit() and ref != "0"
             and len(ref) <= 18 else None)
    if user is None or not user.set_up or not (months.isascii() and months.isdigit()) \
            or (plan, int(months)) not in account.group_offers() or (ref != "0" and group is None):
        await account.answer_tap(q, texts.NO_OFFER, alert=True)
        return
    if group is not None and group.owner != user.id:
        await account.answer_tap(q, texts.GROUP_PAY_OWNER, alert=True)
        return
    if group is not None and (plan, int(months)) not in account.group_offered(group):
        await account.answer_tap(q, texts.NO_OFFER, alert=True)
        return
    if not live() and user.id not in account.ADMINS:
        await account.answer_tap(q, texts.pay_soon(account.support_team()), alert=True)
        return
    await _invoice(q, user, plan, int(months), group.group if group else None)


async def _invoice(q: CallbackQuery, user: users.User, plan: str, months: int,
                   group: int | None = None) -> None:
    """A term's tap, checked: its invoice in place of the terms, or why
    there is none."""
    try:
        row = await open_invoice(user, plan, months, group)
    except TooMany:
        await account.answer_tap(q, texts.INVOICES_OPEN, alert=True)
        return
    if row is None:
        await account.answer_tap(q, texts.INVOICE_FAILED, alert=True)
        return
    await account.answer_tap(q)
    await account._show(q, *invoice_screen(row))


@router.callback_query(F.data.startswith(TEST_PAID))
async def on_test_paid(q: CallbackQuery) -> None:
    """A test invoice's button: an admin's own, under the stub — settled as
    a real payment is, and the plans shown as they stand after it."""
    ref = (q.data or "").removeprefix(TEST_PAID)
    row = store.payment(int(ref)) if ref.isascii() and ref.isdigit() and len(ref) <= 18 else None
    if row is None or row["user_id"] != q.from_user.id or q.from_user.id not in account.ADMINS \
            or not str(row["invoice"] or "").startswith(STUB):
        await account.answer_tap(q, texts.INVOICE_GONE, alert=True)
        return
    paid = await settle(row, "test")
    await account.answer_tap(q, "" if paid else texts.INVOICE_GONE)
    if paid is not None and paid.group:
        await account._show(q, *account.render(paid, account.EDIT, "menu"))
    elif user := store.user(q.from_user.id):
        await account._show(q, *account.render(user, account.EDIT, "plan"))
