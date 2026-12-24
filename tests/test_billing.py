"""Plans and paying for them: what a payment extends, an invoice paid once,
the provider's answers, the trial, the default plan's delay and daily cap,
a plan's end, profiles past what a plan allows, the stub's test invoice, and
paying in Telegram Stars.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import json
import time

from src.tgparser.core import match, notify, store, users
from src.tgparser.core.config import cfg
from src.tgparser.delivery import account, billing, texts
from src.tgparser.delivery import telegram as bot
from tests.helpers import MATCHED, Phone, everything, flush, nobody, patched, set_up

DAY = users.DAY
ADMIN = 7


def _owed(user_id: int) -> list:
    return store.conn().execute(
        "SELECT * FROM outbox WHERE chat_id = ? ORDER BY id", (user_id,)).fetchall()


def _said(user_id: int) -> list[str]:
    """The texts of the messages (not cards) owed to a user."""
    return [json.loads(r["body"])["text"] for r in _owed(user_id) if r["body"]]


@contextlib.contextmanager
def _admins(told):
    """The admins' alerts through `told`, each got unless it says False, and
    billing's keeper of the ones that reached nobody as a fresh start has it."""
    async def alert(text: str) -> bool:
        return await told(text) is not False

    with patched(notify, "alert", alert), patched(billing, "_owed", notify.Owed()):
        yield


def test_a_paid_term_carries_over_what_is_left():
    at = 1_800_000_000
    assert users.extend("free", None, "plus", 30 * DAY, at) == ("plus", at + 30 * DAY)
    assert users.extend("plus", at + 10 * DAY, "plus", 90 * DAY, at) == ("plus", at + 100 * DAY), \
        "the same plan's days are added on"
    assert users.extend("plus", at + 10 * DAY, "pro", 30 * DAY, at) == ("pro", at + 35 * DAY), \
        "another's at the ratio of the monthly prices: ten days of $10 are five of $20"
    assert users.extend("pro", at + 10 * DAY, "plus", 30 * DAY, at) == ("pro", at + 25 * DAY), \
        "a cheaper plan paid while a dearer one runs lengthens it, never steps down"
    assert users.extend("pro", None, "plus", 30 * DAY, at) == ("pro", None)
    assert users.extend("plus", at - 5, "plus", 30 * DAY, at) == ("plus", at + 30 * DAY), \
        "an end gone by carries nothing"
    assert users.extend("pro", None, "pro", 365 * DAY, at) == ("pro", at + 365 * DAY), \
        "a plan with no end has nothing to carry"
    assert users.extend("free", at + 10 * DAY, "pro", 30 * DAY, at) == ("pro", at + 30 * DAY), \
        "nor has the default plan"
    assert users.ends("plus") and users.ends("pro") and not users.ends("free") \
        and not users.ends(None)
    for (plan, months), usd in users.PRICES.items():
        assert plan in users.PLANS and months in users.TERMS and usd > 0
        # A week is a week and a half of the month, to a whole or a half dollar.
        assert months or abs(usd - users.PRICES[(plan, 1)] * 10.5 / 30) < 0.5, (plan, usd)


def test_a_dearer_plan_bought_on_the_trial_waits_for_it():
    """Pro paid on the trial starts when the trial ends, for its whole term;
    more of it waits too, more Plus lengthens the trial's Plus and Pro moves
    along with it. Nothing is said to end meanwhile. «⚡ сейчас» starts it at
    once, the trial's days left carried over by price, as an upgrade's."""
    at = 1_800_000_000
    assert users.waits("plus", at + DAY, None, "pro", at, trial=True)
    assert not users.waits("plus", at + DAY, None, "pro", at, trial=False), "a paid Plus: upgrade"
    assert not users.waits("plus", at + DAY, None, "plus", at, trial=True), "Plus lengthens Plus"
    assert not users.waits("plus", at - 1, None, "pro", at, trial=True), "a trial gone by"
    assert users.waits("plus", at + DAY, "pro", "pro", at, trial=False), "more of what waits"
    assert not users.waits("plus", at + DAY, "pro", "plus", at, trial=False)

    def paid(uid: int, plan: str, months: int) -> users.User:
        found = store.pay(store.payment_open(uid, plan, months, users.PRICES[(plan, months)]),
                          billing._paid, "paid")
        assert found is not None
        return found

    with nobody(8101, 8102):
        for uid in (8101, 8102):
            store.join(uid, "Анна")
            store.save_settings(uid, everything())
            assert store.finish_setup(uid, users.TRIAL_PLAN, users.TRIAL_DAYS)
        trial_end = store.user(8101).paid_until

        me = paid(8101, "pro", 1)
        assert (me.plan, me.paid_until, me.next_plan, me.next_term) == \
            ("plus", trial_end, "pro", 30 * DAY), "the trial runs on, Pro waits"
        body = json.loads(_owed(8101)[-1]["body"])
        assert "начнётся сам" in body["text"] and "потом <b>Pro</b>" in body["text"], body["text"]
        assert body["markup"]["inline_keyboard"][0][0]["text"] == texts.start_now_button("pro")
        me = paid(8101, "pro", 1)
        assert me.next_term == 60 * DAY, "more Pro waits too"
        me = paid(8101, "plus", 1)
        assert (me.plan, me.paid_until, me.next_plan, me.next_term) == \
            ("plus", trial_end + 30 * DAY, "pro", 60 * DAY), "Plus lengthens Plus, Pro after it"

        # «⚡ сейчас»: from the plans, Pro at once.
        paid(8102, "pro", 1)
        left = store.user(8102).paid_until - store.now()
        phone = Phone(8102)
        phone.send("/tariff")
        toast = phone.tap(texts.start_now_button("pro"))
        them = store.user(8102)
        assert them.plan == "pro" and them.next_plan is None, them
        assert toast == texts.started_now(them), toast
        assert abs(them.paid_until - store.now() - 30 * DAY - left // 2) < 60, \
            "the trial's days left are half as many of Pro's"
        assert texts.start_now_button("pro") not in phone.labels()
        assert phone.press(account._data(account.EDIT, "now", "pro")) == texts.NOTHING_WAITS
        assert store.user(8102).paid_until == them.paid_until, "tapped twice, nothing twice"

        said = len(_said(8101))
        asyncio.run(billing.check(me.paid_until - 3600))
        assert len(_said(8101)) == said, "nothing ends, nothing is reminded"
        asyncio.run(billing.check(me.paid_until + 1))
        now = store.user(8101)
        assert (now.plan, now.paid_until, now.next_plan, now.next_term) == \
            ("pro", me.paid_until + 60 * DAY, None, 0), "Pro from the trial's end, whole"
        assert "включён <b>Pro</b>" in _said(8101)[-1], _said(8101)[-1]
        asyncio.run(billing.check(me.paid_until + 2))
        assert store.user(8101).plan == "pro" and len(_said(8101)) == said + 1, "once"


def test_cyber_week_prices_hold_until_their_end():
    """Until users.SALE_UNTIL a term is sold and shown at users.SALE's price,
    the old one struck out on the plans; after it, at PRICES' again. An
    invoice keeps the sum it was opened with."""
    for key, usd in users.SALE.items():
        assert key in users.PRICES and 0 < usd < users.PRICES[key], key
    with nobody(8111):
        set_up(8111)
        with patched(users, "SALE_UNTIL", time.time() + 3600):
            assert users.price("plus", 1) == 2 and users.price("pro", 3) == 17.5
            assert users.stars("team", 1, 50) == 750
            assert texts.buy_button("pro", 3) == "3 месяца - 875 ⭐ ($17.50)" or \
                texts.buy_button("pro", 3) == "3 месяца - $17.50", texts.buy_button("pro", 3)
            screen = texts.plans_screen(store.user(8111), True)
            assert texts.SALE_LINE in screen and "$2 (было $10)" in screen, screen
            with texts.use("en"):
                assert "$2 (was $10)" in texts.plans_screen(store.user(8111), True)
            row = asyncio.run(billing.open_invoice(store.user(8111), "plus", 1))
            assert row is not None and row["usd"] == 2
        with patched(users, "SALE_UNTIL", time.time() - 1):
            assert users.price("plus", 1) == users.PRICES[("plus", 1)]
            screen = texts.plans_screen(store.user(8111), True)
            assert texts.SALE_LINE not in screen and "было" not in screen
            assert store.payment(row["id"])["usd"] == 2, "the invoice keeps its sum"


@contextlib.contextmanager
def _code(word: str, percent: int = 50, uses: int = 100, left: int = 3600):
    """A promo code that runs for `left` seconds, and none after."""
    store.promo_set(word, percent, uses, store.now() + left)
    try:
        yield
    finally:
        with store.conn() as db:
            db.execute("DELETE FROM promo_codes WHERE code = ?", (word,))


def test_a_promo_code_takes_its_percent_off_one_purchase():
    """Sent to the bot in any case, a code shows every plan at its price, the
    old one beside it, and the invoice is for it, in dollars and in Stars; paid
    once, it is spent, and the plans are at PRICES again."""
    with nobody(8121), _code("XMAS50"):
        set_up(8121)
        store.set_plan(8121, "free")
        phone = Phone(8121)
        phone.send("/tariff")
        assert texts.CODE_BUTTON in phone.labels(), phone.labels()
        phone.send(" xmas50 ")
        screen, code = phone.text(), store.promo_of(8121)
        assert texts.code_line(code) in screen and texts.CODE_BUTTON not in phone.labels(), screen
        assert "$10 (было $20)" in screen and "$24.50 (было $49)" in screen, screen
        with texts.use("en"):
            assert "$10 (was $20)" in texts.plans_screen(store.user(8121), True, code)
        assert users.price("plus", 1, code) == 5 and users.stars("pro", 1, 50, code) == 500
        for tap in (texts.plan_button("pro", code), texts.buy_button("pro", 1, code)):
            assert phone.tap(tap) == "" or not cfg.stars_per_usd
        row = asyncio.run(billing.open_invoice(store.user(8121), "pro", 1))
        assert (row["usd"], row["promo"]) == (10, "XMAS50"), dict(row)
        assert asyncio.run(billing.open_invoice(store.user(8121), "pro", 1))["id"] == row["id"], \
            "a second tap shows the same invoice"
        told: list[str] = []
        with _admins(lambda text: _keep(told, text)):
            asyncio.run(billing.settle(row, "paid"))
        assert "промокод XMAS50" in told[-1] and "$10" in told[-1], told
        assert store.user(8121).plan == "pro"
        phone.send("/tariff")
        assert "было" not in phone.text() and store.promo_of(8121) is None
        assert phone.send("XMAS50") == [texts.code_spent("XMAS50")], "one purchase each"
        after = asyncio.run(billing.open_invoice(store.user(8121), "pro", 3))
        assert (after["usd"], after["promo"]) == (50, None), dict(after)


def test_a_button_on_every_screen_that_sells_asks_for_a_promo_code():
    """While a code runs that the user has not used: tapped, Telegram's own
    field for the answer opens; a word that is no code is said to be none and
    asked for again, in the language it was asked in, or in the other."""
    with nobody(8126):
        set_up(8126)
        store.set_plan(8126, "free")
        phone = Phone(8126)
        phone.send("/tariff")
        assert texts.CODE_BUTTON not in phone.labels(), "no code runs"
        with _code("GIFT"):
            phone.send("/tariff")
            first = phone.last
            for tap in (None, texts.plan_button("pro"), texts.TO_PLANS, texts.TEAM_BUTTON):
                assert tap is None or phone.tap(tap) == ""
                assert phone.labels().count(texts.CODE_BUTTON) == 1, (tap, phone.labels())
            assert phone.tap(texts.CODE_BUTTON) == "" and phone.last != first
            asked, field = phone.screens[phone.last]
            assert asked == texts.CODE_ASK and field.force_reply
            assert field.input_field_placeholder == texts.CODE_FIELD
            assert phone.send("GIFFT", reply_to=asked) == [texts.CODE_UNKNOWN]
            assert phone.screens[phone.last][1].force_reply, "and asked again"
            with texts.use("en"):
                english = texts.CODE_ASK
            assert phone.send("что?", reply_to=english) == [texts.CODE_UNKNOWN]
            assert phone.send("что?", reply_to="другое") != [texts.CODE_UNKNOWN]
            assert "$10 (было $20)" in phone.send("gift", reply_to=texts.CODE_UNKNOWN)[0]
            assert texts.CODE_BUTTON not in phone.labels(), "applied"
            store.pay(asyncio.run(billing.open_invoice(store.user(8126), "plus", 0))["id"],
                      billing._paid, "test")
            phone.send("/tariff")
            assert texts.CODE_BUTTON not in phone.labels(), "spent"


def test_a_week_is_sold_to_try_a_plan():
    with nobody(8127), _code("WEEK"):
        set_up(8127)
        store.set_plan(8127, "free")
        phone = Phone(8127)
        phone.send("/tariff")
        phone.tap(texts.plan_button("pro"))
        assert phone.labels()[0] == texts.buy_button("pro", 0) and "1 неделя" in phone.labels()[0]
        assert "$7" in phone.labels()[0], phone.labels()
        with patched(cfg, "stars_per_usd", 50):
            row = asyncio.run(billing.open_invoice(store.user(8127), "pro", 0, bot=phone.bot))
            assert (row["months"], row["usd"], row["stars"]) == (0, 7, 350), dict(row)
            assert "Pro на 1 неделю" in billing.invoice_screen(row)[0]
        told: list[str] = []
        with _admins(lambda text: _keep(told, text)):
            asyncio.run(billing.settle(row, "paid"))
        assert "Pro на 1 неделю, " in told[-1], told
        user = store.user(8127)
        assert user.plan == "pro" and abs(user.paid_until - store.now() - 7 * DAY) < 60
        with texts.use("en"):
            assert texts.buy_button("plus", 0).startswith("1 week - ")
        phone.send("week")
        assert users.price("team", 0, store.promo_of(8127)) == 8.5
        group = asyncio.run(billing.open_invoice(user, "team", 0))
        assert store.pay(group["id"], billing._paid, "test").allows.group


async def _keep(told: list[str], text: str) -> None:
    told.append(text)


def test_a_promo_code_sells_to_no_more_people_than_it_is_for():
    """An open invoice holds a place until it is closed; the one who holds it
    still has the code, and the next is told it is over."""
    with nobody(8122, 8123), _code("ONE", uses=1):
        for who in (8122, 8123):
            set_up(who)
            store.set_plan(who, "free")
            Phone(who).send("one")
            assert store.promo_of(who), "typing it takes no place"
        first = asyncio.run(billing.open_invoice(store.user(8122), "plus", 1))
        assert first["usd"] == 5 and store.promo_of(8122), "its own place"
        assert store.promo_of(8123) is None and store.promo_code("ONE").taken == 1
        late = asyncio.run(billing.open_invoice(store.user(8123), "plus", 1))
        assert (late["usd"], late["promo"]) == (10, None)
        store.payment_close(first["id"], "expired", "never paid")
        assert store.promo_code("ONE").taken == 0, "an invoice not paid gives its place back"


def test_a_promo_code_that_ended_is_said_before_an_invoice_is_opened():
    with nobody(ADMIN, 8124), _code("SHORT"):
        set_up(ADMIN)
        store.set_plan(ADMIN, "free")
        phone = Phone(ADMIN)
        phone.send("short")
        code = store.promo_of(ADMIN)
        phone.tap(texts.plan_button("plus", code))
        store.promo_set("SHORT", 50, 100, store.now() - 1)
        assert phone.tap(texts.buy_button("plus", 1, code)) == texts.code_ended("SHORT")
        assert phone.alerts[-1] and not _open(ADMIN), "no invoice for twice the button's sum"
        assert texts.buy_button("plus", 1) in phone.labels(), phone.labels()
        assert store.promo_lapsed(ADMIN) is None, "said once"
        # Someone not set up yet keeps it for later, and the setup goes on.
        store.promo_set("SHORT", 50, 100, store.now() + 60)
        new = Phone(8124)
        said = new.send("SHORT")
        assert said[0] == texts.code_line(store.promo_of(8124)) and len(said) == 2, said
        store.promo_set("SHORT", 50, 100, store.now() - 1)
        assert Phone(ADMIN).send("SHORT") == [texts.code_ended("SHORT")]


def test_stars_are_refused_for_a_code_already_spent():
    """Two invoices opened with one code: once one is paid, Telegram is told
    no for the other."""
    with nobody(8125), _code("TWICE"), patched(cfg, "stars_per_usd", 50):
        set_up(8125)
        store.set_plan(8125, "free")
        phone = Phone(8125)
        phone.send("twice")
        rows = [asyncio.run(billing.open_invoice(store.user(8125), "plus", m, bot=phone.bot))
                for m in (1, 3)]
        assert [(r["stars"], r["promo"]) for r in rows] == [(250, "TWICE"), (625, "TWICE")]
        assert phone.checkout(rows[0]["invoice"], 250)[0]
        store.pay(rows[0]["id"], billing._paid, "test")
        assert phone.checkout(rows[1]["invoice"], 625) == (False, texts.STARS_GONE)


def test_promo_makes_shows_and_stops_a_code():
    admin = Phone(ADMIN)
    try:
        (none,) = admin.send("/promo")
        assert "пока нет" in none and texts.promo_usage() in none, none
        for bad in ("XMAS50", "XMAS50 50", "XMAS50 0 10 31.12.2099 23:59", "XMAS50 100 10 31.12.2099 23:59",
                    "XMAS50 50 0 31.12.2099 23:59", "XMAS50 50 10 31.12.2099", "x 50 10 31.12.2099 23:59",
                    "XMAS50 50 10 завтра"):
            assert admin.send(f"/promo {bad}") == [texts.promo_usage()], bad
        assert "уже прошло" in admin.send("/promo XMAS50 50 10 31.12.2020 23:59")[0]
        assert store.promo_codes() == []
        (made,) = admin.send("/promo xmas50 50% 10 31.12.2099 23:47")
        assert made.startswith("🎁 <b>XMAS50</b>: -50%, занято 0 из 10, до 31.12.2099 23:47 МСК"), made
        assert store.promo_code("XMAS50").live
        # The end is to the minute, by the bot's own clock: Moscow's.
        assert store.promo_code("XMAS50").until == 4102433220
        assert "занято 0 из 20" in admin.send("/promo XMAS50 30 20 31.12.2099 10:00")[0]
        assert store.promo_code("XMAS50").percent == 30 and len(store.promo_codes()) == 1
        (stopped,) = admin.send("/promo XMAS50 стоп")
        assert stopped.startswith("⏹") and "закончился" in stopped, stopped
        assert not store.promo_code("XMAS50").live
        assert admin.send("/promo NOPE стоп") == [texts.promo_unknown("NOPE")]
    finally:
        with store.conn() as db:
            db.execute("DELETE FROM promo_codes")


def test_an_invoice_is_paid_once_and_releases_what_waited():
    with nobody(8001):
        set_up(8001)
        store.set_plan(8001, "free")
        # A card the default plan held back, and the line that the day's ran out.
        store.outbox_add([8001], batch="order:1", order_id=9_800_001,
                         not_before=store.now() + 7200)
        assert store.capped(8001, billing.message("кончились"), store.now() + 7200)
        payment = store.payment_open(8001, "plus", 3, 25)
        store.payment_invoice(payment, "inv-1", "https://pay.example/1")
        assert [r["id"] for r in _open(8001)] == [payment]

        user = store.pay(payment, billing._paid, "paid")
        assert user is not None and user.plan == "plus"
        assert abs(user.paid_until - store.now() - 90 * DAY) < 60
        assert store.payment(payment)["status"] == "paid" and not _open(8001)
        rows = _owed(8001)
        card = [r for r in rows if r["order_id"]]
        assert card and card[0]["not_before"] <= store.now(), "the held card goes now"
        assert not any("кончились" in t for t in _said(8001)), "and the cap's line is gone"
        assert [t for t in _said(8001) if "Оплата получена" in t], "the user is told"

        assert store.pay(payment, billing._paid, "paid") is None, "a status read twice"
        assert store.user(8001).paid_until == user.paid_until and \
            len(_said(8001)) == 1, "extends and says nothing twice"
        assert not store.payment_close(payment, "failed"), "a paid invoice stays paid"


def test_the_provider_s_answers_settle_close_or_tell_the_admins():
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    statuses = {"a": "paid", "b": "cancel", "c": "wrong_amount", "d": "check", "e": "check"}

    async def status(row) -> str:
        if row["invoice"] is None:
            return "paid_over"
        if row["invoice"] == "x":
            raise billing.ProviderError("HTTP 500")
        return statuses[row["invoice"]]

    with nobody(8002), patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            patched(billing, "_status", status), _admins(told):
        set_up(8002)
        store.set_plan(8002, "free")
        ids = {}
        for invoice in ("a", "b", "c", "d", "e", "x"):
            ids[invoice] = store.payment_open(8002, "plus", 1, 10)
            store.payment_invoice(ids[invoice], invoice, "https://pay.example")
        # Asked for, and the restart came before its invoice was written down.
        ids["lost"] = store.payment_open(8002, "plus", 1, 10)
        old = store.now() - billing.GIVE_UP - 1
        store.conn().execute("UPDATE payments SET at = ? WHERE id = ?", (old, ids["e"]))
        store.conn().commit()

        asyncio.run(billing.check())
        state = {k: store.payment(v)["status"] for k, v in ids.items()}
        assert state == {"a": "paid", "b": "expired", "c": "failed", "d": "open",
                         "e": "failed", "x": "open", "lost": "paid"}, state
        assert store.user(8002).plan == "plus"
        assert abs(store.user(8002).paid_until - store.now() - 60 * DAY) < 60, \
            "each payment once, the one found by its order id too"
        assert len(alerts) == 4 and f"#{ids['a']}" in alerts[0], alerts
        assert any(f"#{ids['c']}" in a and "wrong_amount" in a for a in alerts), \
            "money that moved with no plan of it is the admins' to sort out"

        until = store.user(8002).paid_until
        asyncio.run(billing.check())
        assert len(alerts) == 4 and store.user(8002).paid_until == until, "nothing twice"

        # A payment the store cannot settle is logged; the pass goes on.
        def broken(*_, **__):
            raise RuntimeError("disk full")

        fresh = store.payment_open(8002, "plus", 1, 10)
        store.payment_invoice(fresh, "a", "https://pay.example")
        store.set_plan(8002, "plus", store.now() - 1)
        with patched(store, "pay", broken):
            asyncio.run(billing.check())
        assert store.payment(fresh)["status"] == "open" and store.user(8002).plan == "free", \
            "the plan still ended in the pass a payment failed in"


def test_a_payment_confirmed_after_its_invoice_expired_still_buys_the_plan():
    """Heleket's FAQ: an invoice that expires while its payment waits for the
    network's confirmations turns `paid` once they come. The invoice closed
    on `cancel` is read again for a while and settled then; one older than
    that is left alone."""
    alerts: list[str] = []
    read: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    statuses = {"late": "cancel", "old": "paid"}

    async def status(row) -> str:
        read.append(row["invoice"])
        return statuses[row["invoice"]]

    with nobody(8017), patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            patched(billing, "_status", status), _admins(told):
        set_up(8017)
        store.set_plan(8017, "free")
        now = store.now()
        old = store.payment_open(8017, "plus", 1, 10)
        store.payment_invoice(old, "old", "https://pay.example")
        store.conn().execute("UPDATE payments SET at = ?, status = 'expired' WHERE id = ?",
                             (now - billing.GIVE_UP - 1, old))
        store.conn().commit()
        late = store.payment_open(8017, "plus", 1, 10)
        store.payment_invoice(late, "late", "https://pay.example")

        asyncio.run(billing.check(now))
        assert store.payment(late)["status"] == "expired" and not alerts, \
            "an invoice that ran out is closed, and is not the admins'"
        assert _said(8017) == [texts.invoice_expired_notice(late)], "its payer is told"

        statuses["late"] = "paid"
        asyncio.run(billing.check(now + 3600))
        assert store.payment(late)["status"] == "paid" and store.user(8017).plan == "plus", \
            "paid after it expired: the plan all the same"
        assert [t for t in _said(8017) if "Оплата получена" in t], "the payer is told"
        assert len(alerts) == 1 and f"#{late}" in alerts[0] and "истёк" in alerts[0], \
            "and the admins, that it came late"
        assert "old" not in read and store.payment(old)["status"] == "expired", \
            "read again for a while, not for ever"


def test_the_open_invoices_are_read_first_and_the_expired_a_few_a_pass():
    """Every invoice closed unpaid is read again for two days (LATE_POLL),
    and OPEN_MOST caps the invoices open at once, not the ones made: one
    account tapping terms leaves about 144 expired in two days. Read first
    and all at once, they held a real payment behind them (I1-002). The open
    invoices are read first, and the expired ones a few a pass - the longest
    unread first, each at most every LATE_POLL - so every one still comes
    round."""
    calls: list[int] = []

    async def status(row) -> str:
        calls.append(row["id"])
        return "paid" if row["invoice"] == "uuid-real" else "cancel"

    async def told(text: str) -> None:
        pass

    tapper, payer = 8040, 8041
    with nobody(tapper, payer), patched(cfg, "heleket_merchant", "m"), \
            patched(cfg, "heleket_key", "k"), patched(billing, "_status", status), \
            _admins(told), patched(billing, "poke", lambda: None), \
            patched(billing, "_late_seen", {}):
        for who in (tapper, payer):
            set_up(who)
            store.set_plan(who, "free")
        now = store.now()
        expired = []
        for i in range(144):
            made = now - billing.GIVE_UP + 600 + i * 1000
            expired.append(store.payment_open(tapper, "plus", 1, 10))
            store.conn().execute(
                "UPDATE payments SET at = ?, invoice = ?, status = 'expired', detail = 'cancel',"
                " done = ? WHERE id = ?", (made, f"uuid-{i}", made + billing.LIFETIME, expired[-1]))
        store.conn().commit()
        real = store.payment_open(payer, "plus", 1, 10)
        store.payment_invoice(real, "uuid-real", "https://pay.example")

        asyncio.run(billing.check(now))
        late = [c for c in calls if c in expired]
        assert real in calls and not [c for c in calls[:calls.index(real)] if c in expired], \
            "the real payment is read before any expired invoice"
        assert store.payment(real)["status"] == "paid"
        assert 0 < len(late) <= billing.LATE_MOST, len(late)

        passes = 1
        while len(set(late)) < len(expired):
            calls.clear()
            asyncio.run(billing.check(now + passes * billing.POLL))
            fresh = [c for c in calls if c in expired]
            assert 0 < len(fresh) <= billing.LATE_MOST and not set(fresh) & set(late), \
                "the longest unread first: none twice before every one once"
            late += fresh
            passes += 1
        assert passes * billing.POLL < billing.LATE_POLL, "every one within LATE_POLL"
        calls.clear()
        asyncio.run(billing.check(now + passes * billing.POLL))
        assert not [c for c in calls if c in expired], "and none again before LATE_POLL"


def test_money_that_bought_no_plan_is_told_to_whoever_paid_it():
    """Paying $10 from an exchange that takes its fee out of the sum lands
    short: the invoice is closed for the admins to sort out, and the payer
    is told too, in their language, with the number to quote to support,
    which the invoice's own screen shows."""
    from src.tgparser.delivery import texts_en

    async def told(text: str) -> None:
        pass

    statuses = {"short": "wrong_amount", "held": "locked"}

    async def status(row) -> str:
        return statuses[row["invoice"]]

    with nobody(8018, 8019), patched(cfg, "heleket_merchant", "m"), \
            patched(cfg, "heleket_key", "k"), patched(billing, "_status", status), \
            _admins(told), patched(billing, "poke", lambda: None):
        for who in (8018, 8019):
            set_up(who)
            store.set_plan(who, "free")
        store.set_lang(8019, "en")
        short = store.payment_open(8018, "plus", 1, 10)
        store.payment_invoice(short, "short", "https://pay.example")
        held = store.payment_open(8019, "plus", 1, 10)
        store.payment_invoice(held, "held", "https://pay.example")
        assert f"№{short}" in billing.invoice_screen(store.payment(short))[0], \
            "the invoice says its number"

        asyncio.run(billing.check())
        asyncio.run(billing.check())
        assert store.payment(short)["status"] == store.payment(held)["status"] == "failed"
        assert store.user(8018).plan == store.user(8019).plan == "free"
        (ru,) = _said(8018)
        assert f"№{short}" in ru and "/support" in ru and "меньше $10" in ru, ru
        (en,) = _said(8019)
        assert en == texts_en.payment_trouble_notice(held, 10, "locked") and f"#{held}" in en


def test_an_invoice_whose_status_cannot_be_read_is_told_and_given_up_on():
    """A revoked key or a broken info endpoint: every read fails, and no
    invoice of its own would say so. The admins are told once while it
    lasts, and an invoice still unread two days on is closed and told by its
    number, as one the provider never settled is."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    async def status(row) -> str:
        raise billing.ProviderError('/payment/info: HTTP 401: {"state":1}')

    with nobody(8020), patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            patched(billing, "_status", status), _admins(told), \
            patched(billing, "_unread", {"since": None, "told": False}):
        set_up(8020)
        store.set_plan(8020, "free")
        payment = store.payment_open(8020, "plus", 1, 10)
        store.payment_invoice(payment, "unreadable", "https://pay.example")
        now = store.now()
        for minutes in (0, 1, 5, 30, 60, 600):
            asyncio.run(billing.check(now + minutes * 60))
        assert len(alerts) == 1 and "HTTP 401" in alerts[0], "told once, while it lasts"
        assert store.payment(payment)["status"] == "open", "and read on meanwhile"

        asyncio.run(billing.check(now + billing.GIVE_UP + 60))
        assert store.payment(payment)["status"] == "failed", "given up on two days on"
        assert len(alerts) == 2 and f"#{payment}" in alerts[1] and "HTTP 401" in alerts[1]
        assert not _said(8020), "an invoice nobody can say was paid is the admins' alone"


def test_a_payer_who_had_stopped_the_bot_hears_of_the_payment():
    """/stop, then a payment from /settings. Paying for their own plan asks
    for the feed, as «Готово» does: the stop is lifted and «Оплата получена»
    comes; a pause from before the stop stays theirs to lift, one tap on the
    notice. A Team payment asks for the group's feed, not their own: the
    stop becomes a pause, so the notice and its link reach them and their
    own cards stay off."""
    from tests import test_team as team

    plain, paused, owner = 8021, 8022, 8023
    with team._team(plain, paused, owner), patched(cfg, "dry_run", False), \
            patched(billing, "poke", lambda: None):
        for who in (plain, paused, owner):
            set_up(who)
            store.set_plan(who, "free")
            store.set_flag(who, "stopped", True)
        store.set_flag(paused, "paused", True)
        for who in (plain, paused):
            store.pay(store.payment_open(who, "plus", 1, 10), billing._paid, "paid")
        store.pay(store.payment_open(owner, "team", 1, users.PRICES[("team", 1)]),
                  billing._paid, "paid")
        took = {chat: (text, markup) for chat, text, markup in flush()
                if chat in (plain, paused, owner)}
        assert set(took) == {plain, paused, owner}, "every payer hears of it"
        assert all("Оплата получена" in text for text, _ in took.values())
        assert store.user(plain).gets_cards, "their own plan: the feed is back"

        user = store.user(paused)
        assert user.paused and not user.stopped and not user.gets_cards
        (switch,) = [b for row in took[paused][1].inline_keyboard for b in row
                     if b.text == texts.RESUME]
        assert texts.RESUME in took[paused][0] and texts.RESUME not in took[plain][0]
        Phone(paused).press(switch.callback_data)
        assert store.user(paused).gets_cards, "one tap turns it on"

        user = store.user(owner)
        assert not user.stopped and user.paused and not user.gets_cards, \
            "a group's plan bought: their own cards stay off"
        assert texts.GROUP_ADD in [b.text for row in took[owner][1].inline_keyboard for b in row]

        # Money that bought nothing is told the same way, and turns no feed on.
        store.set_flag(plain, "stopped", True)
        short = store.payment_open(plain, "plus", 1, 10)
        assert store.payment_close(short, "failed", "wrong_amount", notice={"text": "short"})
        user = store.user(plain)
        assert user.takes_messages and not user.gets_cards


def test_a_paid_invoice_the_store_will_not_settle_is_closed_and_told():
    """A group's renewal paid after the group became someone else's: a
    group's term is its owner's to buy, and store.pay refuses it. Closed and
    told - the admins with what to do, the payer with the number - rather
    than read every half minute for ever."""
    from tests import test_team as team

    alerts: list[str] = []
    read: list[int] = []

    async def told(text: str) -> None:
        alerts.append(text)

    async def status(row) -> str:
        read.append(row["id"])
        return "paid"

    payer, other = 8024, 8025
    with team._team(payer, other), patched(cfg, "heleket_merchant", "m"), \
            patched(cfg, "heleket_key", "k"), patched(billing, "_status", status), \
            _admins(told), patched(billing, "poke", lambda: None):
        set_up(payer)
        set_up(other)
        group = store.pay(store.payment_open(other, "team", 1, users.PRICES[("team", 1)]),
                          lambda g: {"text": "оплачено"}, "test")
        renewal = store.payment_open(payer, "team", 1, users.PRICES[("team", 1)], group.group)
        store.payment_invoice(renewal, "renewal", "https://pay.example")
        for _ in range(3):
            asyncio.run(billing.check())
        assert read.count(renewal) == 1 and store.payment(renewal)["status"] == "failed", \
            "closed, not read for ever"
        assert store.group(group.group).owner == other
        (alert,) = alerts
        assert f"#{renewal}" in alert and "/plan" in alert and "Heleket" in alert, alert
        assert [t for t in _said(payer) if f"№{renewal}" in t], "the payer is told"


def test_an_invoice_shown_again_says_when_it_runs_out():
    """A second tap within an invoice's life shows the same one again, maybe
    with minutes left: it says until when it can be paid, not «an hour»."""
    from datetime import datetime

    from src.tgparser.core import config

    async def made(row) -> tuple[str, str]:
        return f"uuid-{row['id']}", "https://pay.example/inv"

    with nobody(8026), patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            patched(billing, "_create", made), patched(cfg, "stars_per_usd", 0):
        set_up(8026)
        store.set_plan(8026, "free")
        phone = Phone(8026)
        phone.send("/tariff")
        phone.tap(texts.plan_button("plus"))
        phone.tap(texts.buy_button("plus", 1))
        (row,) = _open(8026)
        opened = row["at"] - 50 * 60
        store.conn().execute("UPDATE payments SET at = ? WHERE id = ?", (opened, row["id"]))
        store.conn().commit()
        phone.tap(texts.BACK)
        phone.tap(texts.buy_button("plus", 1))
        assert [r["id"] for r in _open(8026)] == [row["id"]], "the same invoice"
        end = datetime.fromtimestamp(opened + billing.LIFETIME, config.tz())
        assert f"до {end:%H:%M}" in phone.text() and "действует час" not in phone.text(), \
            phone.text()


def test_an_invoice_tells_a_first_timer_how_to_pay():
    """Most who pay have never paid in crypto (R09-002): the invoice says
    how, in steps and in their language - a coin and a network chosen on
    the provider's page, the exact sum sent from an exchange or a wallet,
    no card - and that the plan comes by itself once the network confirms.
    Which coins are offered is the owner's Heleket setting: none is named."""
    from src.tgparser.delivery import texts_en

    row = {"id": 41, "plan": "pro", "months": 1, "usd": 20, "at": store.now(),
           "invoice": "uuid-41", "url": "https://pay.example/41", "group_id": None,
           "stars": None}
    ru = billing.invoice_screen(row)[0]
    with texts.use("en"):
        en = billing.invoice_screen(row)[0]
    for text, words in ((ru, ("1. ", "2. ", "3. ", "4. ", "монету и сеть", "с биржи или кошелька",
                              "Картой оплатить нельзя", "сеть подтвердит", "включится сам",
                              f"«{texts.pay_button(20)}»", "№41", "/support")),
                        (en, ("1. ", "2. ", "3. ", "4. ", "a coin and a network",
                              "from an exchange or a wallet", "Cards are not accepted",
                              "network confirms", "turns on by itself",
                              f"“{texts_en.pay_button(20)}”", "#41", "/support"))):
        missing = [w for w in words if w not in text]
        assert not missing, (missing, text)
        assert not any(coin in text for coin in ("USDT", "TRON", "BTC", "TON")), text
    assert "1. " not in billing.invoice_screen({**row, "invoice": f"{billing.STUB}41"})[0], \
        "a test invoice is paid by its button alone"


def test_one_user_holds_a_few_open_invoices_at_most():
    """Every open invoice is read back from the provider every POLL seconds,
    one after another: one user tapping every term of every plan held about
    nine open an hour, and a few accounts doing it held a real payment's
    settling up behind theirs (R12-010). Past billing.OPEN_MOST invoices
    still payable, a new one is refused with why — the same plan and term
    still shows its own invoice again — and once they run out, one opens."""
    made: list[int] = []

    async def create(row) -> tuple[str, str]:
        made.append(row["id"])
        return f"uuid-{row['id']}", "https://pay.example/inv"

    terms = [("plus", 1), ("plus", 3), ("plus", 12), ("pro", 1), ("pro", 3)]
    with nobody(8027), patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            patched(billing, "_create", create), patched(cfg, "stars_per_usd", 0):
        set_up(8027)
        store.set_plan(8027, "free")
        phone = Phone(8027)
        for plan, months in terms:
            phone.press(f"{account.BUY}{plan}:{months}")
        assert len(_open(8027)) == billing.OPEN_MOST == 3, [r["plan"] for r in _open(8027)]
        assert phone.toasts[-1] == texts.INVOICES_OPEN and phone.alerts[-1], "and told why"
        assert phone.press(f"{account.BUY}plus:3") == "" and "Plus на 3 месяца" in phone.text(), \
            "a term already open is shown again"
        assert len(made) == 3

        # An hour on, those can no longer be paid: a new one opens.
        store.conn().execute("UPDATE payments SET at = at - ? WHERE user_id = ?",
                             (billing.LIFETIME, 8027))
        store.conn().commit()
        assert phone.press(f"{account.BUY}pro:3") == "" and "Pro на 3 месяца" in phone.text(), \
            (phone.toasts[-1], phone.text())
        assert len(made) == 4


def test_support_tells_the_bot_s_own_invoice_from_a_scammer_s():
    """The bot sells plans, so /support must not say it is free and never
    asks for payment: it says payment is only the invoice /tariff makes, and
    never money sent in a private message."""
    from src.tgparser.delivery import texts_en

    ru, en = texts.support_screen(["team"]), texts_en.support_screen(["team"])
    assert "бесплатный" not in ru and "/tariff" in ru and "мошенник" in ru, ru
    assert "is free" not in en and "/tariff" in en and "scammer" in en, en


def test_a_provider_that_will_not_make_an_invoice_is_told_and_nothing_is_left_open():
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    async def refused(path: str, payload: dict) -> dict:
        raise billing.ProviderError("HTTP 401")

    with nobody(8003), patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            patched(billing, "_call", refused), _admins(told):
        set_up(8003)
        user = store.user(8003)
        assert asyncio.run(billing.open_invoice(user, "pro", 1)) is None
        assert not _open(8003) and len(alerts) == 1


def test_a_plan_set_by_hand_releases_the_held_cards_too():
    with nobody(8010):
        set_up(8010)
        store.set_plan(8010, "free")
        store.outbox_add([8010], batch="order:1", order_id=9_800_002,
                         not_before=store.now() + 7200)
        store.capped(8010, billing.message("кончились"), store.now() + 7200)
        store.set_plan(8010, "pro")
        (card,) = [r for r in _owed(8010) if r["order_id"]]
        assert card["not_before"] <= store.now() and not _said(8010)


def test_the_trial_begins_on_the_first_done_only():
    with nobody(8004):
        store.join(8004, "Тая")
        assert store.finish_setup(8004, users.TRIAL_PLAN, users.TRIAL_DAYS)
        user = store.user(8004)
        assert user.plan == "plus" and abs(user.paid_until - store.now() - 5 * DAY) < 60
        assert not store.finish_setup(8004, users.TRIAL_PLAN, users.TRIAL_DAYS), "never twice"
        store.end_plan(8004, user.paid_until, billing.message("x"), user.paid_until)
        assert not store.finish_setup(8004, users.TRIAL_PLAN, users.TRIAL_DAYS), \
            "not after it ended either"
        assert store.user(8004).plan == "free"


def test_a_plan_ends_after_one_reminder():
    with nobody(8005):
        set_up(8005)
        now = store.now()
        store.set_plan(8005, "plus", now + 3600)
        asyncio.run(billing.check(now))
        asyncio.run(billing.check(now + 60))
        assert len(_said(8005)) == 1 and "закончится" in _said(8005)[0], "reminded once"
        assert store.user(8005).plan == "plus"

        # Renewed: the new end is reminded of again, and the old one is not.
        store.set_plan(8005, "plus", now + 7200)
        asyncio.run(billing.check(now + 3601))
        assert store.user(8005).plan == "plus" and len(_said(8005)) == 2

        asyncio.run(billing.check(now + 7200))
        user = store.user(8005)
        assert user.plan == users.DEFAULT_PLAN and user.paid_until is None
        assert "закончился" in _said(8005)[-1] and len(_said(8005)) == 3
        asyncio.run(billing.check(now + 9000))
        assert len(_said(8005)) == 3, "and ends once"

        # A plan given with no end never ends.
        store.set_plan(8005, "pro")
        asyncio.run(billing.check(now + 400 * DAY))
        assert store.user(8005).plan == "pro"


def test_the_default_plan_waits_and_stops_at_its_cards_a_day():
    free, pro = 8006, 8007
    with nobody(free, pro):
        set_up(free)
        set_up(pro)
        store.set_plan(free, "free")
        readers = [store.user(free), store.user(pro)]
        allows = users.allows("free")
        for k in range(allows.daily + 2):
            bot._queue(9_800_100 + k, readers)
        cards = [r for r in _owed(free) if r["order_id"]]
        assert len(cards) == allows.daily, "no more cards a day than the plan has"
        assert all(r["not_before"] >= store.now() + allows.delay - 60 for r in cards), \
            "each after the plan's delay"
        assert all(r["not_before"] == 0 for r in _owed(pro)) and \
            len(_owed(pro)) == allows.daily + 2, "a paid plan's at once, every one"
        said = _said(free)
        assert len(said) == 1 and said[0] == texts.capped_notice(allows.daily), \
            "the cap is said once a day"
        assert store.cards_on(free, store.now() + allows.delay) == allows.daily
        bot._queue(9_800_100, readers)
        assert len([r for r in _owed(free) if r["order_id"]]) == allows.daily, \
            "a card owed already is not a card more"


def test_profiles_past_what_the_plan_allows_are_kept_and_not_matched():
    with nobody(8008):
        set_up(8008, users.Settings(sections=["order"], niches={"design": users.ALL}))
        dev = users.Settings(sections=["order"], niches={"dev": users.ALL})
        second = store.add_profile(8008, dev, users.allows("pro").profiles)
        assert second
        for _ in range(3):
            store.add_profile(8008, dev, 5)
        assert store.add_profile(8008, dev, 5) is None, "no more than the plan allows"
        user = store.user(8008)
        assert len(user.profiles) == 5 and match.wants(user, MATCHED), "on Pro: every one"

        store.set_plan(8008, "plus")
        user = store.user(8008)
        assert match.wants(user, MATCHED) and not user.frozen(user.profiles[1][0]) \
            and user.frozen(user.profiles[2][0]), "on Plus the first two"
        store.set_plan(8008, "free")
        user = store.user(8008)
        assert not match.wants(user, MATCHED), "on Free the first alone"
        assert user.frozen(second) and not user.frozen(user.profiles[0][0])
        assert user.wanted.niches == {"design": users.ALL}

        for pid, _ in user.profiles[1:]:
            assert store.drop_profile(8008, pid)
        assert not store.drop_profile(8008, user.profiles[0][0]), "the last one stays"


def test_settings_from_before_profiles_become_the_first_profile_once():
    whole = users.Settings(sections=["order", "vacancy"],
                           niches={"dev": ["frontend"], "video": users.ALL}, min_budget_usd=300)
    with nobody(8013, 8014):
        store.join(8013, "Старый")
        store.join(8014, "Новый")
        store.conn().execute("UPDATE users SET settings = ? WHERE user_id = 8013",
                             (whole.to_json(),))
        store.conn().commit()
        store._settings_to_profiles()
        store._settings_to_profiles()
        user = store.user(8013)
        assert [s for _, s in user.profiles] == [whole], "moved whole, and once"
        assert store.user(8014).profiles == [], "nothing for a user who had none"
        (kept,) = store.conn().execute(
            "SELECT settings FROM users WHERE user_id = 8013").fetchone()
        assert users.Settings.from_json(kept) == whole, "the column is left for a rollback"

        # Edited since: a restart does not bring the old settings back.
        store.save_settings(8013, users.Settings(sections=["order"], niches={"dev": users.ALL}))
        store._settings_to_profiles()
        assert len(store.user(8013).profiles) == 1
        assert store.user(8013).settings.sections == ["order"]


def test_a_profile_narrowed_before_the_catalog_was_cut_finer_keeps_its_posts():
    """Whoever picked "scraping and data" gets data engineering too, once: a
    sub-niche they turn off afterwards stays off, and a whole niche needs
    nothing."""
    def niches_of(user_id: int) -> list[dict]:
        return [s.niches for _, s in store.user(user_id).profiles]

    with nobody(8016):
        set_up(8016, users.Settings(sections=["order"], niches={"dev": ["bots", "parsing"]}))
        store.add_profile(8016, users.Settings(sections=["order"], niches={"video": users.ALL}), 5)
        store.conn().execute("PRAGMA user_version = 0")
        store._split_subs()
        assert niches_of(8016) == [{"dev": ["bots", "parsing", "data"]}, {"video": users.ALL}]
        store.save_settings(8016, users.Settings(sections=["order"], niches={"dev": ["parsing"]}))
        store._split_subs()
        assert niches_of(8016)[0] == {"dev": ["parsing"]}, "once a database"


def test_a_profile_s_button_changes_that_profile_alone():
    with nobody(8015):
        set_up(8015, users.Settings(sections=["order"], niches={"dev": users.ALL}))
        second = store.add_profile(
            8015, users.Settings(sections=["vacancy"], niches={"video": users.ALL}), 5)
        first = store.user(8015).profiles[0][0]
        phone = Phone(8015)
        phone.send("/settings")
        assert phone.press(f"u:e.{second}:sal:2000") == ""
        user = store.user(8015)
        assert dict(user.profiles)[second].min_salary_usd == 2000
        assert dict(user.profiles)[first].min_salary_usd == 0, "the other one is as it was"
        assert phone.press(f"u:e:bud:300") == "" and \
            store.user(8015).settings.min_budget_usd == 300, "no id: the first profile"
        assert phone.press(f"u:e.{second}:drop:1") == texts.DELETED
        assert phone.press(f"u:e.{second}:sal:1000") == texts.PROFILE_GONE
        assert texts.MENU_HEAD in phone.text()
        assert phone.press("u:e.²:go:menu") == texts.STALE, "a forged id is a stale button"
        assert phone.press(f"u:e.{first}:drop:1") == texts.LAST_PROFILE

        # Adding the one profile there is opens it: the menu, with one.
        assert phone.press("u:e:add:order:dev") == texts.PROFILE_EXISTS
        assert texts.MENU_HEAD in phone.text() and texts.DELETE_PROFILE not in phone.labels()

        # A new profile lives where the first one does.
        assert phone.press("u:e:reg:eu") == texts.region_toast(users.region("eu"))
        assert phone.press("u:e:add:vacancy:design") == texts.PROFILE_ADDED
        assert [s.home_region for _, s in store.user(8015).profiles] == ["eu", "eu"]


def test_a_profile_kept_from_before_takes_off_what_is_tapped():
    """A profile from before profiles has both sections and several niches,
    all marked: a tap on one takes it off, as it did then, never the
    others; a niche not chosen picks it, and says which went."""
    whole = users.Settings(sections=["order", "vacancy"],
                           niches={"dev": users.ALL, "design": users.ALL, "video": users.ALL})
    with nobody(8016):
        set_up(8016, whole)
        phone = Phone(8016)
        phone.send("/settings")
        phone.tap(texts.PARTS["sec"])
        said = phone.tap("✅ Вакансии")
        assert store.user(8016).settings.sections == ["order"], "the one tapped went"
        assert said == texts.section_toast("order", [], ["sal", "fmt"])
        assert phone.tap("✅ Заказы") == "" and store.user(8016).settings.sections == ["order"]
        phone.tap(texts.PART_DONE)
        phone.tap(texts.PARTS["nic"])
        phone.tap("✅ Дизайн")
        assert set(store.user(8016).settings.niches) == {"dev", "video"}
        store.save_settings(8016, whole)
        phone.send("/settings")
        phone.tap(texts.PARTS["nic"])
        phone.press("u:e:nic:video:0")
        assert set(store.user(8016).settings.niches) == {"dev", "design"}, \
            "an old button that took one off still does"


def _open(*user_ids: int) -> list:
    """The open payments of these users: other checks share the database."""
    return [r for r in store.open_payments() if r["user_id"] in user_ids]


def test_a_plan_is_chosen_first_and_its_term_next():
    user_id = 8013
    with nobody(user_id):
        set_up(user_id)
        store.set_plan(user_id, "free")
        phone = Phone(user_id)
        phone.send("/tariff")
        assert phone.labels() == [texts.plan_button("plus"), texts.plan_button("pro"),
                                  texts.TEAM_BUTTON, texts.TO_MENU], "a button a plan, no terms yet"
        assert "$10 в месяц" in phone.text() and "$49 в месяц за группу" in phone.text()

        assert phone.tap(texts.plan_button("pro")) == ""
        assert phone.labels() == [texts.buy_button("pro", m) for m in (0, 1, 3, 12)] + [
            texts.TO_PLANS], "the plan's terms, each with its sum"
        assert phone.labels()[:4] == ["1 неделя - 350 ⭐ ($7)", "1 месяц - 1 000 ⭐ ($20)",
                                      "3 месяца - 2 500 ⭐ ($50)",
                                      "12 месяцев - 10 000 ⭐ ($200)"], "in Stars, and in dollars"
        assert "звёздами Telegram (Stars)" in phone.text()
        with patched(cfg, "stars_per_usd", 0):
            assert texts.buy_button("pro", 3) == "3 месяца - $50", "no Stars, no Stars named"
        assert "Pro" in phone.text() and "до 5 профилей" in phone.text().lower()
        assert phone.tap(texts.TO_PLANS) == "" and phone.labels()[0] == texts.plan_button("plus")

        # The terms of a plan no longer on offer — a button drawn before the
        # plan changed — land on the plans as they stand, and say so.
        store.set_plan(user_id, "pro", store.now() + 30 * DAY)
        assert phone.tap(texts.plan_button("plus")) == texts.NO_OFFER
        assert phone.labels() == [texts.plan_button("pro"), texts.TEAM_BUTTON, texts.TO_MENU]
        assert phone.press(f"{account.PREFIX}{account.EDIT}:go:plan.gold") == texts.NO_OFFER


def test_the_stub_sells_to_admins_alone_with_a_test_invoice():
    admin_id, user_id = 8011, 8009
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    with nobody(user_id, admin_id), _admins(told), \
            patched(account, "ADMINS", {admin_id}), patched(cfg, "stars_per_usd", 0):
        assert not billing.live() and not billing.stars_on()
        for who in (admin_id, user_id):
            set_up(who)
            store.set_plan(who, "free")

        user = Phone(user_id)
        user.send("/tariff")
        user.tap(texts.plan_button("plus"))
        assert user.labels()[:4] == [texts.buy_button("plus", m) for m in (0, 1, 3, 12)]
        assert user.tap(texts.buy_button("plus", 1)) == \
            texts.pay_soon(account.support_team()) and user.alerts[-1], \
            "a user is told payment comes soon"
        assert not _open(user_id)

        admin = Phone(admin_id)
        admin.send("/tariff")
        admin.tap(texts.plan_button("pro"))
        admin.tap(texts.buy_button("pro", 1))
        assert "тестовый счёт" in admin.text() and admin.labels() == [
            texts.TEST_PAY, texts.BACK]
        admin.tap(texts.BACK)  # back to the plan's terms
        admin.tap(texts.buy_button("pro", 1))
        (payment,) = _open(admin_id)  # a second tap, the same invoice
        assert user.press(f"{billing.TEST_PAID}{payment['id']}") == texts.INVOICE_GONE, \
            "nobody pays another's invoice"
        assert store.user(admin_id).plan == "free"

        assert admin.tap(texts.TEST_PAY) == ""
        settled = store.user(admin_id)
        assert settled.plan == "pro" and abs(settled.paid_until - store.now() - 30 * DAY) < 60
        assert texts.plan_line(settled) in admin.text() and len(alerts) == 1, \
            "the plans as they stand now, and the admins told"
        assert admin.press(f"{billing.TEST_PAID}{payment['id']}") == texts.INVOICE_GONE
        assert admin.press(f"{account.BUY}plus:1") == texts.NO_OFFER, \
            "a cheaper plan is not sold over a dearer one running"
        assert admin.press(f"{account.BUY}gold:1") == texts.NO_OFFER
        assert admin.press(f"{account.BUY}pro:²") == texts.NO_OFFER

        # A plan given with no end has nothing to buy.
        store.set_plan(admin_id, "pro")
        admin.send("/tariff")
        assert admin.labels() == [texts.TEAM_BUTTON, texts.TO_MENU], \
            "a group's Team is still there to buy"


def test_a_live_provider_s_invoice_is_its_page():
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    async def made(row) -> tuple[str, str]:
        return f"uuid-{row['id']}", "https://pay.example/inv"

    async def refused(path: str, payload: dict) -> dict:
        raise billing.ProviderError("HTTP 401: <b>no</b>")

    with nobody(8012), patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            _admins(told):
        set_up(8012)
        store.set_plan(8012, "free")
        phone = Phone(8012)
        phone.send("/tariff")
        phone.tap(texts.plan_button("plus"))
        with patched(billing, "_create", made):
            assert phone.tap(texts.buy_button("plus", 3)) == ""
            assert phone.labels() == [texts.stars_pay_button(1250), texts.CRYPTO_PAY, texts.BACK], \
                "in Stars, and the same term in crypto under it"
            assert phone.tap(texts.CRYPTO_PAY) == ""
        (button, back) = phone.buttons()
        assert button.text == texts.pay_button(25) and button.url == "https://pay.example/inv"
        assert back.text == texts.BACK and "Plus на 3 месяца - $25" in phone.text()
        (row,) = [r for r in _open(8012) if not r["stars"]]
        assert row["invoice"] == f"uuid-{row['id']}" and row["usd"] == 25

        (stars,) = [r for r in _open(8012) if r["stars"]]
        phone.tap(texts.BACK)
        phone.tap(texts.TO_PLANS)
        phone.tap(texts.plan_button("pro"))
        with patched(billing, "_call", refused), patched(cfg, "stars_per_usd", 0):
            assert phone.press(f"{account.BUY}pro:1") == texts.INVOICE_FAILED
        assert phone.alerts[-1] and len(_open(8012)) == 2, "the refused one is closed"
        assert alerts == [texts.invoice_not_made(row["id"] + 1, "HTTP 401: <b>no</b>")]
        assert stars["id"] < row["id"], "the Stars one was made first"
        assert "&lt;b&gt;" in alerts[0], "what the provider said is escaped"


def test_a_heleket_call_is_signed_over_the_bytes_it_sends():
    import base64
    import hashlib

    sent = {}

    class Response:
        status = 200

        async def text(self):
            return '{"state":0,"result":{"uuid":"u-1","url":"https://pay.example/u-1"}}'

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    class Session:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def post(self, url, data, headers):
            sent.update(url=url, data=data, headers=headers)
            return Response()

    with patched(cfg, "heleket_merchant", "merchant-1"), patched(cfg, "heleket_key", "key-1"), \
            patched(billing.aiohttp, "ClientSession", Session), \
            patched(account, "bot_name", "finder_bot"):
        row = {"id": 5, "at": 1_800_000_000, "usd": 25}
        assert asyncio.run(billing._create(row)) == ("u-1", "https://pay.example/u-1")
    body = json.loads(sent["data"])
    assert sent["url"] == billing.API + "/payment"
    assert body == {"amount": "25", "currency": "USD", "order_id": "tgparser-5-1800000000",
                    "lifetime": billing.LIFETIME, "accuracy_payment_percent": 1,
                    "url_return": "https://t.me/finder_bot",
                    "url_success": "https://t.me/finder_bot"}
    assert b"https:\\/\\/t.me\\/finder_bot" in sent["data"], \
        "slashes go out escaped, as PHP writes them, and are signed that way"
    assert sent["headers"]["merchant"] == "merchant-1"
    assert sent["headers"]["sign"] == hashlib.md5(
        base64.b64encode(sent["data"]) + b"key-1").hexdigest()


# --- Heleket's answers, read back through the real call ------------------------

# Heleket's answer to POST /v1/payment/info, copied from its public docs
# (doc.heleket.com/methods/payments/payment-information), not recorded from a
# live call: no invoice has been read back from Heleket yet (docs/billing.md).
# _info puts an invoice's own uuid, order id and status into it.
_INFO = """{
    "state": 0,
    "result": {
        "uuid": "70b8db5c-b952-406d-af26-4e1c34c27f15",
        "order_id": "65bbe87b4098c17a31cff3e71e515243",
        "amount": "15.00",
        "payment_amount": "0.00",
        "payer_amount": "15.75",
        "discount_percent": -5,
        "discount": "-0.75",
        "payer_currency": "USDT",
        "currency": "USDT",
        "comments": null,
        "merchant_amount": "15.43500000",
        "network": "tron",
        "address": "TXhfYSWt2oKRrHAJVJeYRuit6ZzKuoEKXj",
        "from": null,
        "txid": null,
        "payment_status": "cancel",
        "url": "https://pay.heleket.com/pay/70b8db5c-b952-406d-af26-4e1c34c27f15",
        "expired_at": 1689099831,
        "status": "cancel",
        "is_final": true,
        "additional_data": null,
        "created_at": "2023-07-11T20:23:52+03:00",
        "updated_at": "2023-07-11T21:24:17+03:00"
    }
}"""
# An invoice Heleket does not know, by uuid or order id: the docs give this
# answer, with code 422, where a method finds an invoice the way /payment/info
# does (doc.heleket.com/methods/payouts/refund).
_NOT_FOUND = (422, '{"state": 1, "message": "Payment was not found"}')
# Heleket's own failure (doc.heleket.com/host-to-host.md, «Error handling»).
_SERVER_ERROR = (500, '{"message": "Server error, #1", "code": 500, "error": null}')
# Not from the docs: a gateway's page where JSON was expected, served as a 200.
_NOT_JSON = (200, "<html><head><title>Maintenance</title></head><body>Back soon</body></html>")


def _info(uuid: str, order_id: str, status: str) -> tuple[int, str]:
    body = json.loads(_INFO)
    body["result"].update(uuid=uuid, order_id=order_id, payment_status=status, status=status,
                          url=f"https://pay.heleket.com/pay/{uuid}")
    return 200, json.dumps(body)


def _heleket(answers: dict[str, tuple[int, str]], sent: list[dict]):
    """aiohttp.ClientSession as billing._call uses it: every request kept in
    `sent`, and answered by the uuid or order id it asks for from `answers`
    (HTTP status, body) - one it has not, as Heleket answers an invoice it
    does not know."""
    class Response:
        def __init__(self, status: int, body: str):
            self.status, self.body = status, body

        async def text(self):
            return self.body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    class Session:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def post(self, url, data, headers):
            asked = json.loads(data)
            sent.append({"url": url, "asked": asked, "data": data, "headers": headers})
            ref = asked.get("uuid") or asked.get("order_id")
            return Response(*answers.get(ref, _NOT_FOUND))

    return Session


def _live(answers: dict, sent: list, told) -> contextlib.ExitStack:
    """A live provider behind the fake session, and billing's own state as a
    fresh start has it."""
    stack = contextlib.ExitStack()
    for owner, name, value in (
            (cfg, "heleket_merchant", "merchant-1"), (cfg, "heleket_key", "key-1"),
            (billing.aiohttp, "ClientSession", _heleket(answers, sent)),
            (billing, "poke", lambda: None),
            (billing, "_late_seen", {}), (billing, "_unread", {"since": None, "told": False})):
        stack.enter_context(patched(owner, name, value))
    stack.enter_context(_admins(told))
    return stack


def _signed(request: dict) -> bool:
    import base64
    import hashlib

    return request["url"] == billing.API + "/payment/info" \
        and request["headers"]["merchant"] == "merchant-1" \
        and request["headers"]["sign"] == hashlib.md5(
            base64.b64encode(request["data"]) + b"key-1").hexdigest()


def test_heleket_s_answers_read_back_through_the_real_call_settle_close_or_tell():
    """Heleket's documented /payment/info answers through the real _call,
    _status and check, not a fake of _status (R10-002): an invoice is asked
    for by its uuid, and one whose uuid a restart lost by its order id;
    `paid` and `paid_over` buy the plan, `cancel` closes it, `wrong_amount`
    is the admins' and its payer's, and a `cancel` that turns `paid` later
    is settled on the late read."""
    alerts: list[str] = []
    sent: list[dict] = []
    answers: dict[str, tuple[int, str]] = {}

    async def told(text: str) -> None:
        alerts.append(text)

    payer = 8030
    with nobody(payer), _live(answers, sent, told):
        set_up(payer)
        store.set_plan(payer, "free")
        ids = {"restarted": store.payment_open(payer, "plus", 1, 10)}
        for status in ("paid", "paid_over", "cancel", "wrong_amount"):
            ids[status] = store.payment_open(payer, "plus", 1, 10)
            store.payment_invoice(ids[status], f"uuid-{status}",
                                  f"https://pay.heleket.com/pay/uuid-{status}")
        order = {key: billing._order_id(store.payment(at)) for key, at in ids.items()}
        for status in ("paid", "paid_over", "cancel", "wrong_amount"):
            answers[f"uuid-{status}"] = _info(f"uuid-{status}", order[status], status)
        answers[order["restarted"]] = _info("uuid-restarted", order["restarted"], "paid")
        now = store.now()

        asyncio.run(billing.check(now))
        mine = [r for r in sent if r["asked"].get("uuid", "").startswith("uuid-")
                or r["asked"].get("order_id") in order.values()]
        assert [r["asked"] for r in mine] == [
            {"order_id": order["restarted"]},
            *({"uuid": f"uuid-{s}"} for s in ("paid", "paid_over", "cancel", "wrong_amount"))], \
            "by its uuid, and by the order id it was made with when the uuid was lost"
        assert all(_signed(r) for r in mine)
        state = {key: store.payment(at)["status"] for key, at in ids.items()}
        assert state == {"restarted": "paid", "paid": "paid", "paid_over": "paid",
                         "cancel": "expired", "wrong_amount": "failed"}, state
        user = store.user(payer)
        assert user.plan == "plus" and abs(user.paid_until - now - 90 * DAY) < 60, \
            "each of three paid months once"
        said = _said(payer)
        assert len([t for t in said if "Оплата получена" in t]) == 3, said
        assert [t for t in said if f"№{ids['wrong_amount']}" in t and "меньше $10" in t], said
        about = [a for a in alerts if any(f"#{at}" in a for at in ids.values())]
        assert len(about) == 4 and [a for a in about if "wrong_amount" in a], about

        # Read again, nothing is settled twice.
        sent.clear()
        asyncio.run(billing.check(now + billing.POLL))
        assert not [r for r in sent if r["asked"].get("uuid", "").startswith("uuid-")], \
            "a settled or closed invoice is not read again before LATE_POLL"
        assert len(_said(payer)) == len(said) and store.user(payer).paid_until == user.paid_until

        # The network confirmed it after the invoice ran out: the late read.
        answers["uuid-cancel"] = _info("uuid-cancel", order["cancel"], "paid")
        asyncio.run(billing.check(now + billing.LATE_POLL + 1))
        assert {"uuid": "uuid-cancel"} in [r["asked"] for r in sent]
        assert store.payment(ids["cancel"])["status"] == "paid"
        assert abs(store.user(payer).paid_until - now - 120 * DAY) < 60
        assert [a for a in alerts if f"#{ids['cancel']}" in a and "истёк" in a], alerts


def test_heleket_s_refusals_are_read_on_then_given_up_on_or_closed_as_never_made():
    """What Heleket answers when it will not say a status, through the real
    _call: an HTTP error and a page that is not JSON are read on, told to
    the admins once they have lasted, and closed and told by number two days
    on; an order id it does not know - asked for, and a restart came before
    it was made - says nothing of the key, and is closed `expired` as never
    made two days on (R10-002)."""
    alerts: list[str] = []
    sent: list[dict] = []
    answers: dict[str, tuple[int, str]] = {}

    async def told(text: str) -> None:
        alerts.append(text)

    payer = 8031
    with nobody(payer), _live(answers, sent, told):
        set_up(payer)
        store.set_plan(payer, "free")
        never = store.payment_open(payer, "plus", 1, 10)
        server = store.payment_open(payer, "plus", 1, 10)
        store.payment_invoice(server, "uuid-server", "https://pay.heleket.com/pay/uuid-server")
        page = store.payment_open(payer, "plus", 1, 10)
        store.payment_invoice(page, "uuid-page", "https://pay.heleket.com/pay/uuid-page")
        answers.update({"uuid-server": _SERVER_ERROR, "uuid-page": _NOT_JSON})
        ids = (never, server, page)
        now = store.now()

        for minutes in (0, 1, 5):
            asyncio.run(billing.check(now + minutes * 60))
        asked = [r["asked"] for r in sent]
        assert {"order_id": billing._order_id(store.payment(never))} in asked
        assert {"uuid": "uuid-server"} in asked and {"uuid": "uuid-page"} in asked
        assert [store.payment(at)["status"] for at in ids] == ["open"] * 3
        assert not [a for a in alerts if "Heleket" in a], "not yet: one failed read says little"

        asyncio.run(billing.check(now + billing.UNREAD + 60))
        (unread,) = [a for a in alerts if "не отдаёт статус" in a]
        assert "HTTP 200: &lt;html&gt;" in unread, "what came instead is in it, escaped"

        asyncio.run(billing.check(now + billing.GIVE_UP + 60))
        assert [store.payment(at)["status"] for at in ids] == ["expired", "failed", "failed"]
        assert store.payment(never)["detail"] == "never made"
        assert "HTTP 500" in store.payment(server)["detail"]
        assert [a for a in alerts if f"#{server}" in a and "HTTP 500" in a]
        assert [a for a in alerts if f"#{page}" in a and "HTTP 200" in a]
        assert not [a for a in alerts if f"#{never}" in a], "never made: nothing to sort out"
        assert not _said(payer), "nobody can say they were paid: the admins' alone"


def test_a_test_invoice_nobody_pressed_is_closed_two_days_on_and_never_asked_of_heleket():
    """The stub's test invoice is settled by an admin's button, never read
    from the provider - not even once a provider is set up - and one nobody
    pressed is closed after two days; so is a real invoice of a provider
    since switched off, which nobody can read any more (R10-002)."""
    sent: list[dict] = []

    async def told(text: str) -> None:
        pass

    payer = 8032
    with nobody(payer):
        set_up(payer)
        dummy = store.payment_open(payer, "pro", 1, 20)
        store.payment_invoice(dummy, f"{billing.STUB}{dummy}", None)
        real = store.payment_open(payer, "pro", 1, 20)
        store.payment_invoice(real, "uuid-real", "https://pay.heleket.com/pay/uuid-real")
        now = store.now()

        with _admins(told):
            assert not billing.live()
            asyncio.run(billing.check(now + billing.GIVE_UP - 60))
            assert [store.payment(at)["status"] for at in (dummy, real)] == ["open", "open"]
            asyncio.run(billing.check(now + billing.GIVE_UP + 60))
            assert [store.payment(at)["status"] for at in (dummy, real)] == ["expired"] * 2
            assert store.payment(dummy)["detail"] == store.payment(real)["detail"] == "never paid"

        store.conn().execute("UPDATE payments SET status = 'open' WHERE id = ?", (dummy,))
        store.conn().commit()
        with _live({}, sent, told):
            asyncio.run(billing.check(now + 60))
            assert store.payment(dummy)["status"] == "open"
            asyncio.run(billing.check(now + billing.GIVE_UP + 60))
            assert store.payment(dummy)["status"] == "expired"
        assert not [r for r in sent if r["asked"].get("uuid", "").startswith(billing.STUB)], \
            "a test invoice is never asked of Heleket"


def test_an_invoice_that_ran_out_unpaid_is_told_to_its_payer_once():
    """An invoice lasts an hour, and one that ran out unpaid closed in
    silence (R09-002): its payer is told once, in their language and by its
    number, that a new one is in /tariff - and that a payment the network
    is still confirming needs nothing, since it is settled when it comes
    (the late read), and says so. Not told: an invoice they moved on from -
    another opened since, or one paid - and a payer who stopped the bot or
    blocked it. One that failed rather than ran out is told otherwise."""
    from src.tgparser.delivery import texts_en

    sent: list[dict] = []
    answers: dict[str, tuple[int, str]] = {}

    async def told(text: str) -> None:
        pass

    def invoice(who: int, status: str, months: int = 1) -> int:
        made = store.payment_open(who, "plus", months, users.PRICES[("plus", months)])
        store.payment_invoice(made, f"uuid-{made}", f"https://pay.heleket.com/pay/uuid-{made}")
        answers[f"uuid-{made}"] = _info(f"uuid-{made}", f"order-{made}", status)
        return made

    people = alone, english, moved, bought, stopped, blocked, failed = range(8033, 8040)
    with nobody(*people), _live(answers, sent, told):
        for who in people:
            set_up(who)
            store.set_plan(who, "free")
        store.set_lang(english, "en")
        store.set_flag(stopped, "stopped", True)
        store.set_flag(blocked, "reachable", False)
        ran_out = {who: invoice(who, "cancel") for who in (alone, english, stopped, blocked)}
        error = invoice(failed, "fail")
        # Another term tapped while the first was open, or the same one again
        # with minutes left: a new invoice, and the first is no news.
        older, newer = invoice(moved, "cancel"), invoice(moved, "check", 3)
        # The first one paid, the second left to run out.
        invoice(bought, "paid")
        lapsed = invoice(bought, "cancel", 3)
        now = store.now()

        asyncio.run(billing.check(now))
        (ru,) = _said(alone)
        assert f"№{ran_out[alone]}" in ru and "/tariff" in ru and "истёк" in ru, ru
        (body,) = [json.loads(r["body"]) for r in _owed(alone)]
        assert [b["text"] for row in body["markup"]["inline_keyboard"] for b in row] == \
            [texts.TARIFF], "and the button to the plans"
        assert _said(english) == [texts_en.invoice_expired_notice(ran_out[english])]
        assert _said(failed) == [texts.payment_failed_notice(error)], \
            "a payment error is not an invoice that ran out"
        assert store.payment(older)["status"] == "expired" and not _said(moved), \
            "a newer invoice is open: the older one is no news"
        assert store.payment(lapsed)["status"] == "expired" and \
            [t for t in _said(bought) if "Оплата получена" in t] == _said(bought), \
            "paid with another: not told the one left over ran out"
        assert not _said(stopped) and not _said(blocked)
        assert store.user(stopped).stopped and not store.user(stopped).paused, \
            "a stop is theirs: nothing about an invoice lifts it"

        answers[f"uuid-{newer}"] = _info(f"uuid-{newer}", f"order-{newer}", "cancel")
        asyncio.run(billing.check(now + billing.POLL))
        (last,) = _said(moved)
        assert f"№{newer}" in last and f"№{older}" not in last
        assert len(_said(alone)) == 1, "told once"

        # The network confirmed it after the invoice ran out: settled all the
        # same, and said so after.
        answers[f"uuid-{ran_out[alone]}"] = _info(f"uuid-{ran_out[alone]}", "order", "paid")
        asyncio.run(billing.check(now + billing.LATE_POLL + 1))
        assert store.payment(ran_out[alone])["status"] == "paid"
        assert [t.split("\n")[0] for t in _said(alone)][1:] == ["✅ <b>Оплата получена!</b>"]


def test_a_money_alert_that_reached_no_admin_is_kept_until_one_did():
    """An invoice closed for the admins to sort out is closed in the pass
    that reads it, and no later pass reads it again; reads that keep failing
    are told once while they last. Said once to nobody - Telegram down, or
    no admin who has opened the bot yet - each was a loss told to nobody
    (R17-001). Kept (notify.Owed), and said by a later pass once an admin is
    reached, once."""
    heard: list[str] = []
    admins = {"up": False}

    async def told(text: str) -> bool:
        if admins["up"]:
            heard.append(text)
        return admins["up"]

    async def status(row) -> str:
        if row["invoice"] == "unread":
            raise billing.ProviderError("/payment/info: HTTP 401")
        return "wrong_amount"

    payer = 8042
    with nobody(payer), patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            patched(billing, "_status", status), _admins(told), patched(notify, "AGAIN", (0,)), \
            patched(billing, "poke", lambda: None), \
            patched(billing, "_unread", {"since": None, "told": False}):
        set_up(payer)
        store.set_plan(payer, "free")
        short = store.payment_open(payer, "plus", 1, 10)
        store.payment_invoice(short, "short", "https://pay.example")
        unread = store.payment_open(payer, "plus", 1, 10)
        store.payment_invoice(unread, "unread", "https://pay.example")
        now = store.now()
        for seconds in (0, billing.UNREAD + 1):
            asyncio.run(billing.check(now + seconds))
        assert store.payment(short)["status"] == "failed" and not heard, "nobody reached"

        admins["up"] = True
        asyncio.run(billing.check(now + billing.UNREAD + billing.POLL))
        assert [a for a in heard if f"#{short}" in a and "wrong_amount" in a], heard
        assert [a for a in heard if "не отдаёт статус" in a], heard
        asyncio.run(billing.check(now + billing.UNREAD + 2 * billing.POLL))
        assert len(heard) == 2, ("each once", heard)


def test_a_banned_payer_s_money_buys_nothing_and_is_the_admins_to_return():
    """A payment of someone banned - the invoice's page still open in their
    browser, or the network confirming it late - put the plan on an account
    that cannot use the bot, told the payer nothing (a ban drops every
    message) and reached the admins as an ordinary sale (R14-001). /ban
    closes the person's open invoices; one paid all the same is refused and
    closed, and the admins told plainly: return it in Heleket, or /unban and
    /plan. The same for a banned person erased since (/forget keeps their
    bare row). An alert says the payer was written to only when they can be:
    not when they blocked the bot."""
    alerts: list[str] = []
    statuses: dict[str, str] = {}

    async def told(text: str) -> None:
        alerts.append(text)

    async def status(row) -> str:
        return statuses[row["invoice"]]

    people = banned, before, erased, blocked, short = range(8043, 8048)
    with nobody(*people), patched(cfg, "heleket_merchant", "m"), \
            patched(cfg, "heleket_key", "k"), patched(billing, "_status", status), \
            _admins(told), patched(billing, "poke", lambda: None), \
            patched(billing, "_late_seen", {}):
        ids = {}
        for who in people:
            set_up(who)
            store.set_plan(who, "free")
            ids[who] = store.payment_open(who, "plus", 1, 10)
            store.payment_invoice(ids[who], f"inv-{who}", "https://pay.example")
            statuses[f"inv-{who}"] = "check"
        Phone(ADMIN).send(f"/ban {banned}")
        # Banned before /ban closed anything: an invoice still open.
        store.ban(before)
        store.ban(erased)
        assert store.forget(erased) is not None
        for who in (blocked, short):
            store.set_flag(who, "reachable", False)
        statuses.update({f"inv-{banned}": "paid", f"inv-{before}": "paid",
                         f"inv-{erased}": "paid", f"inv-{blocked}": "cancel",
                         f"inv-{short}": "wrong_amount"})
        now = store.now()

        asyncio.run(billing.check(now))
        assert store.payment(ids[before])["status"] == "failed", "refused, not settled"
        assert store.user(before).plan == "free" and not _said(before)
        assert store.payment(ids[banned])["status"] == "expired", "/ban closed it"

        statuses[f"inv-{blocked}"] = "paid"
        asyncio.run(billing.check(now + billing.LATE_POLL + 1))
        for who in (banned, before, erased):
            assert store.payment(ids[who])["status"] == "failed", (who, store.payment(ids[who]))
            assert store.user(who).plan == "free" and not _said(who), who
            (alert,) = [a for a in alerts if f"#{ids[who]}" in a]
            assert "бан" in alert and f"/unban {who}" in alert and "Heleket" in alert, alert
            assert "написано" not in alert, alert
        assert store.user(blocked).plan == "plus", "a block is no ban: the plan is theirs"
        for who in (blocked, short):
            (alert,) = [a for a in alerts if f"#{ids[who]}" in a]
            assert "написано" not in alert, ("nobody can write to them", alert)


def test_a_payment_error_is_told_to_its_payer_and_to_the_admins():
    """Heleket's `fail` (a payment error) and `system_fail` (a system error)
    may follow money the payer sent, unlike `cancel` - and both closed the
    invoice in silence (R14-003). Its payer is told, in their language and
    by its number, that the payment did not go through, to write to
    /support with the number if money left them, and that a new invoice is
    in /tariff; the admins are told by its number. It is read again as any
    invoice closed unpaid, and settled if it turns paid."""
    from src.tgparser.delivery import texts_en

    alerts: list[str] = []
    statuses: dict[str, str] = {}

    async def told(text: str) -> None:
        alerts.append(text)

    async def status(row) -> str:
        return statuses[row["invoice"]]

    ru, en = 8048, 8049
    with nobody(ru, en), patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            patched(billing, "_status", status), _admins(told), \
            patched(billing, "poke", lambda: None), patched(billing, "_late_seen", {}):
        ids = {}
        for who, error in ((ru, "fail"), (en, "system_fail")):
            set_up(who)
            store.set_plan(who, "free")
            ids[who] = store.payment_open(who, "plus", 1, 10)
            store.payment_invoice(ids[who], f"inv-{who}", "https://pay.example")
            statuses[f"inv-{who}"] = error
        store.set_lang(en, "en")
        now = store.now()

        asyncio.run(billing.check(now))
        for who, error in ((ru, "fail"), (en, "system_fail")):
            assert store.payment(ids[who])["status"] == "expired"
            (alert,) = [a for a in alerts if f"#{ids[who]}" in a]
            assert f"«{error}»" in alert and "Heleket" in alert and "написано" in alert, alert
        (said,) = _said(ru)
        assert f"№{ids[ru]}" in said and "/support" in said and "/tariff" in said, said
        assert "истёк" not in said, "an error is not an invoice that ran out"
        assert _said(en) == [texts_en.payment_failed_notice(ids[en])]

        statuses[f"inv-{ru}"] = "paid"
        asyncio.run(billing.check(now + billing.LATE_POLL + 1))
        assert store.payment(ids[ru])["status"] == "paid" and store.user(ru).plan == "plus"


@contextlib.contextmanager
def _reads_only(*user_ids: int):
    """billing's passes reading these users' invoices alone, open or closed
    unpaid: other checks share the database, and one they left would be
    read beside them, in their place in line."""
    every_open, every_late = store.open_payments, store.late_payments
    with patched(store, "open_payments",
                 lambda: [r for r in every_open() if r["user_id"] in user_ids]), \
            patched(store, "late_payments",
                    lambda since: [r for r in every_late(since) if r["user_id"] in user_ids]):
        yield


def _expired(user_id: int, invoice: str, made: float) -> int:
    """An invoice of `user_id` that ran out unpaid an hour after `made`."""
    payment = store.payment_open(user_id, "plus", 1, 10)
    store.conn().execute(
        "UPDATE payments SET at = ?, invoice = ?, status = 'expired', detail = 'cancel',"
        " done = ? WHERE id = ?", (int(made), invoice, int(made) + billing.LIFETIME, payment))
    store.conn().commit()
    return payment


def test_late_reads_that_keep_failing_are_told_though_no_invoice_is_open():
    """Only the open invoices' reads were watched (R14-004): with none open -
    the common case at night - Heleket down or its key revoked for the rest
    of an expired invoice's two days meant a payment confirmed after it ran
    out was never seen, and nobody was told the reads failed. A late read
    that fails counts as an open one's does, and a pass with nothing to read
    neither starts that nor ends it: failing for UNREAD, the admins are told
    once."""
    alerts: list[str] = []
    heleket = {"up": False}

    async def told(text: str) -> None:
        alerts.append(text)

    async def status(row) -> str:
        if not heleket["up"]:
            raise billing.ProviderError("/payment/info: HTTP 503")
        return "paid"

    payer = 8050
    with nobody(payer), _reads_only(payer), patched(cfg, "heleket_merchant", "m"), \
            patched(cfg, "heleket_key", "k"), patched(billing, "_status", status), \
            _admins(told), patched(billing, "poke", lambda: None), \
            patched(billing, "_late_seen", {}), \
            patched(billing, "_unread", {"since": None, "told": False}):
        set_up(payer)
        store.set_plan(payer, "free")
        now = store.now()
        late = _expired(payer, "uuid-late", now - 2 * billing.LIFETIME)
        assert not _open(payer), "nothing open: only the late reads ask Heleket"
        for seconds in range(0, 3 * int(billing.LATE_POLL) + 1, int(billing.POLL)):
            asyncio.run(billing.check(now + seconds))
        (unread,) = [a for a in alerts if "не отдаёт статус" in a]
        assert "HTTP 503" in unread, unread

        heleket["up"] = True
        asyncio.run(billing.check(now + 4 * billing.LATE_POLL))
        assert store.payment(late)["status"] == "paid" and store.user(payer).plan == "plus"


def test_an_invoice_never_made_is_no_sign_that_heleket_is_down():
    """A restart between asking Heleket for an invoice and writing its id
    down leaves one read by its order id, which Heleket may never have
    heard of: its failed reads say nothing of the key or the endpoint, and
    alone, past UNREAD, tell the admins nothing (R15-003)."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    async def status(row) -> str:
        raise billing.ProviderError('/payment/info: HTTP 422: {"state": 1}')

    payer = 8051
    with nobody(payer), _reads_only(payer), patched(cfg, "heleket_merchant", "m"), \
            patched(cfg, "heleket_key", "k"), patched(billing, "_status", status), \
            _admins(told), patched(billing, "_late_seen", {}), \
            patched(billing, "_unread", {"since": None, "told": False}):
        set_up(payer)
        never = store.payment_open(payer, "plus", 1, 10)
        now = store.now()
        for seconds in (0, billing.POLL, billing.UNREAD, 2 * billing.UNREAD):
            asyncio.run(billing.check(now + seconds))
        assert store.payment(never)["status"] == "open" and not alerts, alerts


def test_money_that_moved_on_a_late_read_is_closed_and_told():
    """An invoice that ran out, read again: money that moved on it and
    bought nothing - an exchange's fee taken out of a payment confirmed
    late - is closed for the admins and told to the payer, as an open
    invoice's is, rather than left `expired` with nobody told (R15-003)."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    async def status(row) -> str:
        return "wrong_amount"

    payer = 8052
    with nobody(payer), _reads_only(payer), patched(cfg, "heleket_merchant", "m"), \
            patched(cfg, "heleket_key", "k"), patched(billing, "_status", status), \
            _admins(told), patched(billing, "poke", lambda: None), \
            patched(billing, "_late_seen", {}):
        set_up(payer)
        store.set_plan(payer, "free")
        now = store.now()
        late = _expired(payer, "uuid-short", now - 2 * billing.LIFETIME)
        asyncio.run(billing.check(now))
        assert store.payment(late)["status"] == "failed" and store.user(payer).plan == "free"
        (alert,) = alerts
        assert f"#{late}" in alert and "wrong_amount" in alert and "написано" in alert, alert
        (said,) = _said(payer)
        assert f"№{late}" in said and "меньше $10" in said, said


def test_the_late_reads_go_longest_unread_first_and_a_failed_one_to_the_back():
    """LATE_MOST a pass, the longest unread first - by when each was last
    read or closed, not by its number - and one Heleket will not answer for
    goes to the back with the rest, read or not: eleven whose reads fail
    hold a payment confirmed late back by one pass at most, not until
    GIVE_UP (R15-003)."""
    calls: list[int] = []
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    async def status(row) -> str:
        calls.append(row["id"])
        if row["invoice"] == "uuid-paid":
            return "paid"
        raise billing.ProviderError("/payment/info: HTTP 500")

    payer, tapper = 8053, 8054
    with nobody(payer, tapper), _reads_only(payer, tapper), \
            patched(cfg, "heleket_merchant", "m"), patched(cfg, "heleket_key", "k"), \
            patched(billing, "_status", status), _admins(told), \
            patched(billing, "poke", lambda: None), patched(billing, "_late_seen", {}), \
            patched(billing, "_unread", {"since": None, "told": False}):
        for who in (payer, tapper):
            set_up(who)
            store.set_plan(who, "free")
        now = store.now()
        # The paid one is made first and ran out last; each of the others
        # ran out a minute before the one made before it.
        paid = _expired(payer, "uuid-paid", now - 2 * billing.LIFETIME)
        failing = [_expired(tapper, f"uuid-{i}", now - 3 * billing.LIFETIME - i * 60)
                   for i in range(billing.LATE_MOST + 1)]

        asyncio.run(billing.check(now))
        assert calls == failing[::-1][:billing.LATE_MOST], \
            ("the longest unread first, whatever their numbers", calls)
        assert store.payment(paid)["status"] == "expired"

        calls.clear()
        asyncio.run(billing.check(now + billing.POLL))
        assert calls == [failing[0], paid], ("the failed ones went to the back", calls)
        assert store.payment(paid)["status"] == "paid" and store.user(payer).plan == "plus"


def test_an_invoice_its_payer_never_saw_is_not_told_to_them():
    """A restart between Heleket making an invoice and the bot writing it
    down leaves a row read by its order id whose page the payer never got:
    the tap was never answered. It ran out an hour on, and the payer was
    told «Счёт №7 истёк» of an invoice they never saw (R14-008). Closed all
    the same, and not told - nor an error on it, which nobody could have
    paid."""
    alerts: list[str] = []
    statuses: dict[int, str] = {}

    async def told(text: str) -> None:
        alerts.append(text)

    async def status(row) -> str:
        return statuses[row["id"]]

    people = (8055, 8056)
    with nobody(*people), _reads_only(*people), patched(cfg, "heleket_merchant", "m"), \
            patched(cfg, "heleket_key", "k"), patched(billing, "_status", status), \
            _admins(told), patched(billing, "poke", lambda: None), \
            patched(billing, "_late_seen", {}):
        ids = []
        for who, answer in zip(people, ("cancel", "fail"), strict=True):
            set_up(who)
            store.set_plan(who, "free")
            ids.append(store.payment_open(who, "plus", 1, 10))
            statuses[ids[-1]] = answer
        asyncio.run(billing.check())
        assert [store.payment(at)["status"] for at in ids] == ["expired", "expired"]
        assert not _said(people[0]) and not _said(people[1]), [_said(who) for who in people]


# --- Telegram Stars ------------------------------------------------------------

def _stars_row(user_id: int):
    """The newest invoice in Stars of a user."""
    return store.conn().execute(
        "SELECT * FROM payments WHERE user_id = ? AND stars IS NOT NULL ORDER BY id DESC LIMIT 1",
        (user_id,)).fetchone()


def _star_tx(payload: str, charge: str, user_id: int, stars: int, at: float,
             affiliate: int = 0):
    """A payment in the bot's list of Stars, as getStarTransactions gives it:
    `stars` paid, of which an affiliate program took `affiliate` — the bot's
    share is what the list says it got."""
    from aiogram.types import AffiliateInfo, StarTransaction, TransactionPartnerUser
    from aiogram.types import User as TgUser

    return StarTransaction(id=charge, amount=stars - affiliate, date=int(at),
                           source=TransactionPartnerUser(
                               transaction_type="invoice_payment", invoice_payload=payload,
                               user=TgUser(id=user_id, is_bot=False, first_name="x"),
                               affiliate=AffiliateInfo(commission_per_mille=180, amount=affiliate)
                               if affiliate else None))


def test_a_plan_is_paid_in_stars_through_telegram_s_own_window():
    """A term's button opens an invoice in Stars: a link to Telegram's own
    window, its one price in XTR and the order id as its payload. Telegram
    asks before it takes the Stars and is told yes; the payment it sends is
    settled as Heleket's are — the plan, the payer told, the admins told in
    Stars — and the same message twice settles once and gives nothing back."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    with nobody(8101), _admins(told):
        assert billing.stars_on() and not billing.live(), "Stars by default, no Heleket"
        set_up(8101)
        store.set_plan(8101, "free")
        phone = Phone(8101)
        phone.send("/tariff")
        phone.tap(texts.plan_button("plus"))
        assert phone.tap(texts.buy_button("plus", 1)) == ""
        row = _stars_row(8101)
        assert row["stars"] == 500 and row["usd"] == 10 and row["status"] == "open"
        (link,) = phone.links
        assert link.currency == "XTR" and link.payload == billing._order_id(row) \
            and [(p.label, p.amount) for p in link.prices] == [(texts.stars_title("plus", 1), 500)]
        assert not link.provider_token and len(link.title) <= 32 and len(link.description) <= 255
        assert f"№{row['id']}" in link.description
        (pay, back) = phone.buttons()
        assert pay.text == texts.stars_pay_button(500) and pay.url == "https://t.me/$invoice1"
        assert back.text == texts.BACK, "no crypto under it: Heleket is not set up"
        assert f"№{row['id']}" in phone.text() and "/support" in phone.text() \
            and "500 ⭐" in phone.text()
        phone.tap(texts.BACK)
        phone.tap(texts.buy_button("plus", 1))
        assert len(phone.links) == 1 and _stars_row(8101)["id"] == row["id"], "the same one again"

        payload = billing._order_id(row)
        assert phone.checkout(payload, 500) == (True, None)
        assert _stars_row(8101)["detail"] == "checkout"
        phone.pay(payload, 500, "charge-1")
        user, row = store.user(8101), _stars_row(8101)
        assert user.plan == "plus" and abs(user.paid_until - store.now() - 30 * DAY) < 60
        assert row["status"] == "paid" and row["charge"] == "charge-1"
        assert any("Оплата получена" in said for said in _said(8101))
        assert len(alerts) == 1 and "500 ⭐ ($10)" in alerts[0] and f"#{row['id']}" in alerts[0]

        phone.pay(payload, 500, "charge-1")
        assert store.user(8101).paid_until == user.paid_until and not phone.refunds \
            and len(alerts) == 1, "the same payment twice: settled once, nothing given back"
        assert phone.checkout(payload, 500) == (False, texts.STARS_GONE), "paid: no more yes"

        # A second payment of the one invoice — two windows opened at once —
        # buys nothing twice: its Stars go back, and its payer is told so.
        phone.pay(payload, 500, "charge-2")
        assert phone.refunds == [(8101, "charge-2")]
        assert store.user(8101).paid_until == user.paid_until
        assert _stars_row(8101)["charge"] == "charge-1" and _stars_row(8101)["status"] == "paid"
        assert texts.stars_back_notice(row["id"], 500, True) in _said(8101)
        assert len(alerts) == 2 and "вторая оплата" in alerts[1]


def test_telegram_is_told_no_before_stars_are_taken_for_what_cannot_be_sold():
    """Telegram asks before it takes the Stars, and nothing is taken on a
    no: another's invoice, another sum or currency, an invoice the bot does
    not know, one closed or past its hour, a banned payer — said in the
    payer's language."""
    from src.tgparser.delivery import texts_en

    with nobody(8102, 8103):
        set_up(8102)
        store.set_plan(8102, "free")
        # A stranger whose Telegram is in English, with someone else's link.
        phone, other = Phone(8102), Phone(8103, lang="en")
        phone.press(f"{account.BUY}pro:3")
        row = _stars_row(8102)
        payload = billing._order_id(row)
        assert row["stars"] == 2500
        assert other.checkout(payload, 2500) == (False, texts_en.STARS_NOT_YOURS)
        assert phone.checkout(payload, 2499) == (False, texts.STARS_GONE)
        assert phone.checkout(payload, 2500, currency="USD") == (False, texts.STARS_GONE)
        assert phone.checkout(f"tgparser-{row['id'] + 1000}-{row['at']}", 2500)[0] is False
        assert phone.checkout(f"tgparser-{row['id']}-{row['at'] + 1}", 2500)[0] is False
        assert phone.checkout("not ours", 1)[0] is False
        assert _stars_row(8102)["detail"] is None, "nothing said yes to"

        store.ban(8102)
        assert phone.checkout(payload, 2500) == (False, texts.BANNED)
        store.ban(8102, False)
        store.conn().execute("UPDATE payments SET at = at - ? WHERE id = ?",
                             (billing.LIFETIME + 1, row["id"]))
        store.conn().commit()
        assert phone.checkout(payload, 2500) == (False, texts.STARS_GONE), "past its hour"
        asyncio.run(billing.check())
        assert _stars_row(8102)["status"] == "expired", "closed by the pass, told nobody"
        assert not _said(8102), "an invoice in Stars that ran out is no news"


def test_stars_that_can_buy_no_plan_go_back_by_themselves():
    """A payer banned between Telegram's yes and the payment: the plan is
    not given, and the Stars go back by themselves. When Telegram will not
    take them back, the invoice is closed `failed` and the admins told how
    to return them — /refund, which leaves any plan as it is."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    with nobody(8104, 8105), _admins(told):
        for who in (8104, 8105):
            set_up(who)
            store.set_plan(who, "free")
        phone = Phone(8104)
        phone.press(f"{account.BUY}plus:1")
        row = _stars_row(8104)
        assert phone.checkout(billing._order_id(row), 500) == (True, None)
        store.ban(8104)
        phone.pay(billing._order_id(row), 500, "charge-b")
        assert phone.refunds == [(8104, "charge-b")] and store.user(8104).plan == "free"
        assert _stars_row(8104)["status"] == "refunded" and _stars_row(8104)["detail"] == "banned"
        assert not _said(8104), "a banned payer is told nothing"
        assert alerts == [texts.stars_refunded(row["id"], 8104, 500, "banned", False)]

        # Telegram will not give them back: the admins' to do, with /refund.
        alerts.clear()
        payer = Phone(8105)
        payer.press(f"{account.BUY}plus:1")
        row = _stars_row(8105)
        assert payer.checkout(billing._order_id(row), 500) == (True, None)
        store.conn().execute("UPDATE payments SET status = 'failed' WHERE id = ?", (row["id"],))
        store.conn().commit()
        payer.fail_refund = "Bad Request: CHARGE_ALREADY_REFUNDED"
        payer.pay(billing._order_id(row), 500, "charge-c")
        assert not payer.refunds and _stars_row(8105)["status"] == "failed"
        assert _stars_row(8105)["charge"] == "charge-c", "written down for /refund"
        assert texts.payment_trouble_notice(row["id"], 10, "paid") in _said(8105)
        assert len(alerts) == 1 and f"/refund {row['id']}" in alerts[0] \
            and "Пользователю написано" in alerts[0], alerts

        admin = Phone(ADMIN)
        (answer,) = admin.send(f"/refund №{row['id']}")
        assert admin.refunds == [(8105, "charge-c")] and answer == texts.refund_done(row)
        assert _stars_row(8105)["status"] == "refunded"
        assert admin.send(f"/refund {row['id']}") == [texts.refund_refused(_stars_row(8105))]
        assert admin.send("/refund") == [texts.REFUND_USAGE]
        assert len(admin.refunds) == 1, "given back once"


def test_a_payment_whose_message_was_lost_is_found_in_the_bot_s_stars():
    """Telegram was told yes, and its message with the payment never got
    written down — a restart between the two. The bot's own list of Stars
    is looked through, from the first pass after a start and every
    LATE_POLL while such an invoice is open: found, it is settled as the
    message would have, for what its payer paid — an affiliate program's
    share added back to the bot's. One never found is closed two days on:
    quietly when the list was read, and told to the admins when it could
    not be."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    with nobody(8106, 8107), _admins(told):
        for who in (8106, 8107):
            set_up(who)
            store.set_plan(who, "free")
        phone, quiet = Phone(8106), Phone(8107)
        phone.press(f"{account.BUY}pro:1")
        quiet.press(f"{account.BUY}plus:1")
        row, never = _stars_row(8106), _stars_row(8107)
        assert phone.checkout(billing._order_id(row), 1000) == (True, None)
        assert quiet.checkout(billing._order_id(never), 500) == (True, None)
        # Newest first, and older payments past them: the list is read until
        # it reaches back past the invoices it looks for.
        phone.stars_list = [_star_tx(billing._order_id(row), "charge-l", 8106, 1000, store.now(),
                                     affiliate=180)] + [
            _star_tx(f"tgparser-{n}-1", f"old-{n}", 9, 1, 1_000_000 + n) for n in range(250)]
        reads: list[int] = []
        real = phone.bot.get_star_transactions

        async def counted(**kw):
            reads.append(kw.get("offset", 0))
            return await real(**kw)

        with patched(billing, "api", phone.bot), patched(phone.bot, "get_star_transactions",
                                                          counted), \
                patched(billing, "_stars_read", {"at": 0.0, "error": None}):
            asyncio.run(billing.check())
            assert reads == [0], "one page: it reached back past the invoice"
            assert store.user(8106).plan == "pro" and _stars_row(8106)["charge"] == "charge-l"
            assert not phone.refunds, "820 to the bot and 180 to an affiliate: the 1 000 asked"
            assert any("Оплата получена" in said for said in _said(8106)) and len(alerts) == 1
            asyncio.run(billing.check())
            assert reads == [0], "not again before LATE_POLL"

            # Two days on, the other was never paid: closed, nobody told.
            asyncio.run(billing.check(at=never["at"] + billing.GIVE_UP + 1))
            assert _stars_row(8107)["status"] == "expired" and len(alerts) == 1
            assert not _said(8107)

        # The same, and the list could not be read: the admins are told.
        quiet.press(f"{account.BUY}plus:3")
        lost = _stars_row(8107)
        assert quiet.checkout(billing._order_id(lost), 1250) == (True, None)

        async def unreadable(bot, since):
            raise RuntimeError("Telegram is down")

        with patched(billing, "api", quiet.bot), patched(billing, "_stars_paid", unreadable), \
                patched(billing, "_stars_read", {"at": 0.0, "error": None}):
            asyncio.run(billing.check(at=lost["at"] + billing.GIVE_UP + 1))
        assert _stars_row(8107)["status"] == "failed"
        assert alerts[-1] == texts.stars_unsettled(lost["id"], 8107, "Telegram is down")


def test_a_payment_message_is_neither_held_nor_turned_away():
    """Telegram's message with the Stars is not a person writing: a payer
    held by the pace, or banned since the yes, still has it handled —
    settled or given back — never dropped with what they wrote."""
    async def told(text: str) -> None:
        pass

    with nobody(8108), _admins(told):
        set_up(8108)
        store.set_plan(8108, "free")
        phone = Phone(8108)
        phone.press(f"{account.BUY}plus:1")
        row = _stars_row(8108)
        assert phone.checkout(billing._order_id(row), 500) == (True, None)
        account.pace.seen[8108] = (0.0, 0.0, float("inf"))
        try:
            assert phone.send("/me") == [], "what they write is held"
            phone.pay(billing._order_id(row), 500, "charge-p")
        finally:
            account.pace.seen.pop(8108, None)
        assert store.user(8108).plan == "plus" and _stars_row(8108)["status"] == "paid"



def test_stars_in_billionths_add_up_to_what_was_paid():
    """An affiliate program's share is counted in Stars and billionths of
    one, and so is the bot's: together they are the invoice's price."""
    from aiogram.types import AffiliateInfo, StarTransaction, TransactionPartnerUser
    from aiogram.types import User as TgUser

    source = TransactionPartnerUser(
        transaction_type="invoice_payment", invoice_payload="p",
        user=TgUser(id=1, is_bot=False, first_name="x"),
        affiliate=AffiliateInfo(commission_per_mille=180, amount=179, nanostar_amount=820_000_000))
    tx = StarTransaction(id="c", amount=819, nanostar_amount=180_000_000, date=1, source=source)
    assert billing._paid_stars(tx, source) == 999
    plain = source.model_copy(update={"affiliate": None})
    assert billing._paid_stars(tx.model_copy(update={"amount": 999, "nanostar_amount": None}),
                               plain) == 999


def test_an_invoice_is_told_yes_once_and_kept_for_its_payment_through_a_ban_or_an_erasure():
    """Yes is said once: a second window on an invoice is told no, and a tap
    of its term makes a new one. An invoice told yes stays open through /ban
    and /forget, which close the rest: its payment, if its message was lost,
    is still found in the bot's Stars — and given back, since it can buy
    nothing for whom it was paid by."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    with nobody(8109, 8110), _admins(told):
        for who in (8109, 8110):
            set_up(who)
            store.set_plan(who, "free")
        phone, gone = Phone(8109), Phone(8110)
        phone.press(f"{account.BUY}plus:1")
        row = _stars_row(8109)
        payload = billing._order_id(row)
        assert phone.checkout(payload, 500) == (True, None)
        assert phone.checkout(payload, 500) == (False, texts.STARS_GONE), "a second window"
        phone.press(f"{account.BUY}plus:1")
        assert _stars_row(8109)["id"] != row["id"], "a new invoice, not the one told yes"
        assert len(phone.links) == 2

        gone.press(f"{account.BUY}plus:1")
        erased = _stars_row(8110)
        assert gone.checkout(billing._order_id(erased), 500) == (True, None)

        store.ban(8109)
        store.payments_expire(8109, "banned")  # as /ban does it
        assert store.forget(8110) is not None
        assert store.payment(row["id"])["status"] == "open", "told yes: left to billing"
        assert _stars_row(8109)["status"] == "expired", "the other one closed by the ban"
        assert store.payment(erased["id"])["status"] == "open"

        phone.stars_list = [
            _star_tx(payload, "charge-ban", 8109, 500, store.now()),
            _star_tx(billing._order_id(erased), "charge-gone", 8110, 500, store.now())]
        with patched(billing, "api", phone.bot), \
                patched(billing, "_stars_read", {"at": 0.0, "error": None}):
            asyncio.run(billing.check())
        assert sorted(phone.refunds) == [(8109, "charge-ban"), (8110, "charge-gone")]
        assert store.payment(row["id"])["status"] == "refunded" \
            and store.payment(row["id"])["detail"] == "banned"
        assert store.payment(erased["id"])["status"] == "refunded" \
            and store.payment(erased["id"])["detail"] == "gone"
        assert store.user(8109).plan == "free" and not _said(8109)
        assert sorted(alerts) == sorted([
            texts.stars_refunded(row["id"], 8109, 500, "banned", False),
            texts.stars_refunded(erased["id"], 8110, 500, "gone", False)])


def test_a_paid_invoice_is_never_closed_as_if_unpaid():
    """Two days on, an invoice told yes is closed `expired` only when the
    bot's list of Stars was read whole and its payment was not there. A list
    longer than is read is as good as unread: the admins are told. Stars
    that came and whose plan could not be given, each try failing, are told
    to the admins too — and /refund gives them back, once, whatever the
    invoice's status."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    with nobody(8111, 8112), _admins(told):
        for who in (8111, 8112):
            set_up(who)
            store.set_plan(who, "free")
        phone, stuck = Phone(8111), Phone(8112)
        phone.press(f"{account.BUY}plus:1")
        row = _stars_row(8111)
        assert phone.checkout(billing._order_id(row), 500) == (True, None)
        # Oldest first, and the payment past the pages that are read.
        phone.stars_list = [_star_tx(f"tgparser-{n}-1", f"old-{n}", 9, 1, 1_000_000 + n)
                            for n in range(5)] + [
            _star_tx(billing._order_id(row), "charge-far", 8111, 500, store.now())]
        with patched(billing, "api", phone.bot), patched(billing, "STARS_PAGE", 2), \
                patched(billing, "STARS_PAGES", 2), \
                patched(billing, "_stars_read", {"at": 0.0, "error": None}):
            asyncio.run(billing.check(at=row["at"] + billing.GIVE_UP + 1))
        assert _stars_row(8111)["status"] == "failed"
        assert alerts == [texts.stars_unsettled(row["id"], 8111,
                                                "over 4 payments, the rest not read")]

        # Paid, and settling it fails every time: closed, and the admins told.
        alerts.clear()
        stuck.press(f"{account.BUY}plus:1")
        paid = _stars_row(8112)
        payload = billing._order_id(paid)
        assert stuck.checkout(payload, 500) == (True, None)
        stuck.stars_list = [_star_tx(payload, "charge-s", 8112, 500, store.now())]

        async def broken(*args, **kwargs):
            raise RuntimeError("the database is locked")

        with patched(billing, "api", stuck.bot), patched(billing, "settle", broken), \
                patched(billing, "_stars_read", {"at": 0.0, "error": None}):
            asyncio.run(billing.check())
            assert _stars_row(8112)["status"] == "open" \
                and _stars_row(8112)["charge"] == "charge-s"
            asyncio.run(billing.check(at=paid["at"] + billing.GIVE_UP + 1))
        assert _stars_row(8112)["status"] == "failed" and not stuck.refunds
        assert alerts == [texts.stars_stuck(paid["id"], 8112, 500, "charge-s")]
        assert f"/refund {paid['id']}" in alerts[0]

        admin = Phone(ADMIN)
        assert admin.send(f"/refund {paid['id']}") == [texts.refund_done(_stars_row(8112))]
        assert admin.refunds == [(8112, "charge-s")]
        stuck.pay(payload, 500, "charge-s")
        assert not stuck.refunds and _stars_row(8112)["status"] == "refunded", \
            "its message, late: dealt with already"
        assert store.user(8112).plan == "free"


def test_one_payment_brought_twice_at_once_is_dealt_with_once():
    """A payment's message and the bot's list of Stars can bring it at the
    same moment. When it buys nothing it goes back once, and its payer and
    the admins hear of it once."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    with nobody(8113), _admins(told):
        set_up(8113)
        store.set_plan(8113, "free")
        phone = Phone(8113)
        phone.press(f"{account.BUY}plus:1")
        row = _stars_row(8113)
        payload = billing._order_id(row)
        assert phone.checkout(payload, 500) == (True, None)
        store.ban(8113)
        real = phone.bot.refund_star_payment

        async def slow(**kwargs):
            await asyncio.sleep(0)
            return await real(**kwargs)

        async def both():
            await asyncio.gather(*(billing.take(phone.bot, 8113, payload, "charge-x", 500)
                                   for _ in range(2)))

        with patched(phone.bot, "refund_star_payment", slow), \
                patched(billing, "_taking", asyncio.Lock()):
            asyncio.run(both())
        assert phone.refunds == [(8113, "charge-x")]
        assert alerts == [texts.stars_refunded(row["id"], 8113, 500, "banned", False)]


def test_stars_for_no_invoice_of_this_one_go_back_and_are_told():
    """Stars for an invoice the bot does not know, or for another sum than
    its own: given back, and the admins told — the invoice, if any, left as
    it was."""
    alerts: list[str] = []

    async def told(text: str) -> None:
        alerts.append(text)

    with nobody(8114), _admins(told):
        set_up(8114)
        store.set_plan(8114, "free")
        phone = Phone(8114)
        phone.press(f"{account.BUY}plus:1")
        row = _stars_row(8114)
        phone.pay("tgparser-999999-1", 5, "charge-u")
        phone.pay(billing._order_id(row), 499, "charge-a")
        assert phone.refunds == [(8114, "charge-u"), (8114, "charge-a")]
        assert alerts == [texts.stars_refunded(None, 8114, 5, "unknown", False),
                          texts.stars_refunded(row["id"], 8114, 499, "amount", False)]
        assert _stars_row(8114)["status"] == "open" and _stars_row(8114)["charge"] is None
        assert store.user(8114).plan == "free"
