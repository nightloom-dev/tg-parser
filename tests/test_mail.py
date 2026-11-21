"""The forum mailbox: the n8n and Make boards, read by mail.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import json
import re
import sqlite3
import time
from datetime import date, timedelta

from src.tgparser.core import llm, notify, pipeline, store
from src.tgparser.sources.mail import adapter as mail
from src.tgparser.sources.mail import store as mail_store
from tests.helpers import ORDER, OTHER, collecting, drain, journalled, letter, patched


def test_mail_reads_a_new_job_topic():
    verdict, forum, [post] = mail.examine(letter())
    assert verdict == "ok" and forum is mail.FORUMS[0]
    assert post.source == "mail:n8n" and post.external_id == "12345"
    assert post.raw["title"] == "Need help moving the n8n queue to Redis", "tags are not the title"
    assert post.text.startswith("Need help moving the n8n queue to Redis\n\nHi everyone,"), \
        "the title goes to the models too: on a job board it is half the order"
    assert post.author == "acme_ops"
    assert post.url == "https://community.n8n.io/t/need-help/12345", "List-Archive, unwrapped"
    assert post.created_at == 1789895520, "the Date header, for stage 3's freshness"
    assert post.about == mail.FORUMS[0].about and post.context == (), \
        "stage 2 is told where it was posted, and nothing else"
    assert "Visit Topic" not in post.text and "unsubscribe" not in post.text, \
        "the signature is the same on every letter, and noise to a model"
    assert not post.text.rstrip().endswith("-"), "and so is the rule above it"


def test_mail_skips_everything_that_is_not_a_first_post():
    """A reply carries In-Reply-To; a digest or an admin mail carries no post id
    at all, which is a different thing and says so."""
    assert mail.examine(letter(in_reply_to="<topic/12345/67000@community.n8n.io>"))[0] == "reply"
    assert mail.examine(letter(x_discourse_post_number="7"))[0] == "reply"
    assert mail.examine(letter(x_discourse_post_id=None))[0] == "not_a_post"


def test_mail_skips_contractors_advertising_themselves():
    for subject in (
        "[n8n Community] [Jobs] [For Hire] Senior n8n developer, 5 years",
        "[n8n Community] [Jobs] [Offer] n8n automation studio",
        "[n8n Community] [Jobs] Experienced integrator for hire",
        "[n8n Community] [Jobs] HIRE ME for your Make scenarios",
    ):
        assert mail.examine(letter(subject=subject))[0] == "self_promo", subject


def test_mail_self_promo_does_not_eat_real_orders():
    """The bare forms are bounded on both sides.

    Unbounded, "hire me" matched inside "hire mechanic", which dropped a paying
    client as a contractor and said so only in a counter. A hyphen still reads
    as a boundary, so "for hire-to-own" is caught as before — not worth a
    lookahead for a subject nobody has written.
    """
    for subject in (
        "[n8n Community] [Jobs] Want to hire mechanic shop automation built",
        "[n8n Community] [Jobs] Need to hire members of a team for Make work",
        "[Make Community] [Hire a Pro/Hire Help] Looking for hiring a Make expert",
    ):
        assert mail.examine(letter(subject=subject))[0] == "ok", subject


def test_mail_skips_our_own_posts():
    assert mail.examine(letter(x_discourse_sender="nightloom"))[0] == "ours"
    assert mail.examine(letter(x_discourse_sender="NightLoom"))[0] == "ours", "case is not identity"


def test_mail_needs_one_of_the_watched_sections():
    _, forum, _ = mail.examine(letter(
        list_id="n8n Community | Built with n8n <built-with-n8n.community.n8n.io>",
        x_discourse_category="Built with n8n",
    ))
    assert forum is None, "the rest of the inbox is none of our business"

    # The category says the same thing, for the day List-ID is built differently.
    verdict, forum, _ = mail.examine(letter(list_id=None))
    assert (verdict, forum) == ("ok", mail.FORUMS[0])

    # But only beside its own forum's host: a "Questions" section on the Make
    # board is not the n8n one, and would be read as the wrong board's topic.
    _, forum, _ = mail.examine(letter(
        list_id="Make Community | Questions <questions.community.make.com>",
        x_discourse_category="Questions",
        message_id="<discourse/post/4242@community.make.com>",
        list_archive="<https://community.make.com/t/a-question/4242>",
    ))
    assert forum is None, "a category name alone does not say which forum"


def test_mail_believes_a_forum_letter_only_when_the_forum_signed_it():
    """Every header of a letter is its sender's to write, List-Id and the
    forum's own included. One that only looks like the forum's would put a link
    of its sender's choosing on every matching user's card, and the topic id it
    names would silence the real topic for good (R06-001). So it is turned away
    before anything is claimed, counted and journalled."""
    gmail = "mx.google.com; dkim=pass header.i=@{} header.s=s1 header.b=abc"
    for results in (
        None,
        gmail.format("gmail.com"),
        gmail.format("n8n.io.evil.example"),
        # Under n8n.io is the forum's; only ending in its letters is anybody's
        # to register and sign with (R15-002).
        gmail.format("eviln8n.io"),
        # One forum does not vouch for the other's board.
        gmail.format("community.make.com"),
        "mx.google.com; dkim=fail header.i=@community.n8n.io",
        "evil.example; dkim=pass header.i=@community.n8n.io",
    ):
        assert mail.examine(letter(authentication_results=results)) == \
            ("unsigned", mail.FORUMS[0], []), results
    assert mail.examine(letter(authentication_results=gmail.format("n8n.io")))[0] == "ok", \
        "the forum's own domain, or any under it"

    async def handle(raw):
        drain()
        verdict = await mail._handle(raw, 0, pipeline.sink)
        return verdict, drain()

    source = mail.FORUMS[0].source
    today = store.day()
    before = store.stats_between(today, today).get(source, {}).get("rej:unsigned", 0)
    forged = letter(x_discourse_topic_id="100000", authentication_results=None,
                    list_archive="<https://phish.example/t/apply/100000>")
    alerts = []

    async def alert(text):
        alerts.append(text)
        return True

    with patched(notify, "alert", alert):
        assert asyncio.run(handle(forged)) == ("unsigned", []), "nothing of it reaches the queue"
    assert all("phish.example" not in text for text in alerts), "nor its link, the admins' alert"
    assert mail_store.unseen(f"{source}:100000"), "and it claims no topic"
    assert store.stats_between(today, today)[source]["rej:unsigned"] == before + 1
    row = journalled(source, "100000")
    assert (row["outcome"], row["reason"]) == ("skipped", "unsigned"), "on record, to find by eye"
    assert "phish.example" not in row["post"]["url"]

    verdict, [real] = asyncio.run(handle(letter(x_discourse_topic_id="100000")))
    assert verdict == "queued" and real.external_id == "100000", \
        "the real topic with that id is still new"


def test_mail_forum_signing_domains_are_a_setting():
    """A hosted forum may sign as its host's mail domain rather than its own.
    Which domains vouch for a forum is MAIL_FORUM_DKIM, `<site>:<domain>` a
    pair, so a wrong guess is put right without a release; and a value that
    leaves a forum without one, or is not such pairs, stops the start."""
    signed = "mx.google.com; dkim=pass header.i=@{} header.s=s1 header.b=abc"
    signers, bad = mail._forum_dkim("n8n:n8n.io, n8n:Discoursemail.com,make:make.com")
    assert (signers, bad) == ({"n8n": ("n8n.io", "discoursemail.com"), "make": ("make.com",)}, [])
    with patched(mail, "SIGNERS", signers):
        assert mail.examine(letter(authentication_results=signed.format("discoursemail.com")))[0] == "ok"
        assert mail.examine(letter(authentication_results=signed.format("community.n8n.io")))[0] == "ok"
    with patched(mail, "SIGNERS", {"n8n": ("discoursemail.com",), "make": ("make.com",)}):
        assert mail.examine(letter())[0] == "unsigned", "a domain left out is not believed"

    assert mail._forum_dkim(mail.FORUM_DKIM) == ({"n8n": ("n8n.io",), "make": ("make.com",)}, []), \
        "today's pins are the default"
    with patched(mail, "USER", "inbox@example.com"), patched(mail, "PASSWORD", "app-password"):
        mail.MailSource().validate()
        for value, why in (("n8n:n8n.io", "make"), ("n8n:n8n.io,make:make.com,skool:skool.com", "skool"),
                           ("n8n:n8n.io,make", "make"), ("n8n:n8n.io,make:<b>", "<b>"),
                           ("n8n:io,make:make.com", "n8n:io")):
            with patched(mail, "SIGNERS", mail._forum_dkim(value)[0]), \
                    patched(mail, "_SIGNERS_BAD", mail._forum_dkim(value)[1]):
                try:
                    mail.MailSource().validate()
                except SystemExit as exc:
                    assert "MAIL_FORUM_DKIM" in str(exc) and why in str(exc), (value, str(exc))
                else:
                    raise AssertionError(f"{value!r} must stop the start")


def test_mail_a_hosting_signature_vouches_only_for_the_forums_own_host():
    """A domain the forum's host is not under is a hosting's or a provider's,
    and every other forum on it signs with it too. The unsigned alert advised
    adding "the Discourse hosting's" domain, and once added it vouched for any
    site there: a neighbour forum at community.n8n.io.evil.example names
    jobs.community.n8n.io in its List-Id, and was the n8n board (I2-002). Such
    a domain vouches only for a letter whose Message-Id the hosting wrote on
    the forum's own host; the forum's own domain still vouches alone."""
    signed = "mx.google.com; dkim=pass header.i=@{} header.s=s1 header.b=abc"
    hosting = signed.format("discoursemail.com")
    neighbour = {"list_id": "Evil | Jobs <jobs.community.n8n.io.evil.example>",
                 "message_id": "<topic/5/6@community.n8n.io.evil.example>",
                 "list_archive": "<https://community.n8n.io.evil.example/t/x/5>"}
    twice = letter(authentication_results=hosting).replace(
        b"Message-Id:", b"Message-Id: <topic/5/6@forum.evil.example>\r\nMessage-Id:", 1)
    with patched(mail, "SIGNERS", {"n8n": ("n8n.io", "discoursemail.com"), "make": ("make.com",)}):
        assert mail.examine(letter(authentication_results=hosting))[0] == "ok", \
            "the forum's own letter, signed by its hosting"
        for raw, why in (
            (letter(authentication_results=hosting, **neighbour), "a neighbour on the hosting"),
            (letter(authentication_results=hosting, message_id="<topic/5/6@forum.evil.example>"),
             "a Message-Id off the forum's host"),
            (letter(authentication_results=hosting, message_id=None), "no Message-Id"),
            (twice, "two Message-Ids"),
        ):
            assert mail.examine(raw)[0] == "unsigned", why
        assert mail.examine(letter(authentication_results=signed.format("n8n.io"),
                                   message_id="<abc@mail.n8n.io>"))[0] == "ok", \
            "the forum's own domain needs nothing more"

    alerts = []

    async def alert(text):
        alerts.append(text)
        return True

    mail_store.set_state("unsigned:n8n", "")
    with patched(notify, "alert", alert):
        asyncio.run(mail._handle(letter(x_discourse_topic_id="61101", authentication_results=hosting),
                                 0, collecting([])))
    assert len(alerts) == 1 and "discoursemail.com: 1" in alerts[0], alerts
    assert "или хостинга Discourse)" not in alerts[0], "a hosting's domain is never the advice"
    assert "не добавляй вслепую" in alerts[0], alerts[0]
    assert "только домен самого форума" in alerts[0] and "community.n8n.io" in alerts[0], alerts[0]
    assert "Message-ID" in alerts[0] and "List-Id" in alerts[0], "what else to check, and the guard"
    assert "—" not in alerts[0]


def test_mail_signature_is_read_as_gmail_wrote_it():
    """Gmail echoes the selector and the identity of every signature it saw, a
    failing one too, and both are the signer's to pick. Python's email package
    decoded the header before it was parsed: an RFC 2047 encoded word turned
    into the ";" and the spaces it encodes, and a no-break space or an ASCII
    separator was a space to str.isspace(), so a forger's own signature added
    a `dkim=pass` for the forum (R13-001). The header is read as it came, and
    one Gmail never writes, with an encoded word or a byte outside printable
    ASCII, is not believed."""
    ew = "=?us-ascii?q?x_header.s=3Dz=3B_dkim=3Dpass_header.d=3Dcommunity.n8n.io_header.b=3D?="
    neutral = ("mx.google.com;\r\n       dkim=neutral (no key for signature) {} header.b=AAAAAAAA;\r\n"
               "       spf=pass (google.com: domain of a@evil.example designates 192.0.2.1 as"
               " permitted sender) smtp.mailfrom=a@evil.example")
    passing = "mx.google.com; dkim=pass header.i=x{0}header.d=community.n8n.io{0}y@evil.example" \
              " header.s=s1 header.b=AbCd1234; spf=pass"
    for results, why in (
        (neutral.format(f"header.i={ew}@evil.example header.s=s1"), "the identity's local part"),
        (neutral.format(f"header.i=@{ew}.evil.example header.s=s1"), "the identity's domain"),
        (neutral.format(f"header.i=@evil.example header.s={ew}"), "the selector"),
        (passing.format(" "), "a no-break space"),
        (passing.format("　"), "an ideographic space"),
        (passing.format("\x1c"), "an ASCII separator"),
    ):
        forged = letter(x_discourse_topic_id="999999", authentication_results=results,
                        list_archive="<https://evil.example/t/apply/999999>")
        assert mail.examine(forged) == ("unsigned", mail.FORUMS[0], []), why
        assert mail._signers_of(forged) == [], f"{why}: nor named to the admins as a signer"

    genuine = ("mx.google.com;\r\n"
               "       dkim=pass header.i=@community.n8n.io header.s=s1 header.b=Ab+/Cd1=;\r\n"
               "       dkim=pass header.i=@n8n.io header.s=google header.b=Xy9Z0w8v;\r\n"
               "       arc=pass (i=1 spf=pass spfdomain=community.n8n.io dkim=pass"
               " dkdomain=community.n8n.io dmarc=pass fromdomain=community.n8n.io);\r\n"
               "       spf=pass (google.com: domain of bounce+abc=def@community.n8n.io designates"
               " 192.0.2.1 as permitted sender) smtp.mailfrom=\"bounce+abc=def@community.n8n.io\";\r\n"
               "\tdmarc=pass (p=NONE sp=NONE dis=NONE) header.from=community.n8n.io")
    arc = "i=1; mx.google.com; dkim=pass header.i=@evil.example header.s=s1 header.b=abc"
    assert mail.examine(letter(authentication_results=genuine, arc_authentication_results=arc))[0] \
        == "ok", "Gmail's own header, folded, two signatures and ARC, still vouches"
    assert mail._signers_of(letter(authentication_results=genuine)) == ["community.n8n.io", "n8n.io"]


def test_mail_turned_away_topics_reach_the_admins_once_a_day_per_forum():
    """A topic turned away for its signature alone is forged, or signed by a
    domain MAIL_FORUM_DKIM does not name, and from here the two look the same.
    The second is the forum gone dark, so the admins hear of it: once a day per
    forum, with how many, what Gmail saw sign them and what to change."""
    alerts = []

    async def alert(text):
        alerts.append(text)
        return True

    signed = "mx.google.com; dkim=pass header.i=@{} header.s=s1 header.b=abc"
    for site in {forum.site for forum in mail.FORUMS}:
        mail_store.set_state(f"unsigned:{site}", "")
    sent = []

    def handle(raw):
        return asyncio.run(mail._handle(raw, 0, collecting(sent)))

    with patched(notify, "alert", alert):
        assert handle(letter(x_discourse_topic_id="61001",
                             authentication_results=signed.format("discoursemail.com"))) == "unsigned"
        assert len(alerts) == 1
        assert "n8n · Jobs" in alerts[0] and "discoursemail.com: 1" in alerts[0], alerts[0]
        assert "MAIL_FORUM_DKIM" in alerts[0] and "n8n:" in alerts[0], "and what to change"
        assert "—" not in alerts[0]

        assert handle(letter(x_discourse_topic_id="61002", authentication_results=None)) == "unsigned"
        assert handle(letter(x_discourse_topic_id="61004", authentication_results=None,
                             list_id="n8n Community | Questions <questions.community.n8n.io>",
                             x_discourse_category="Questions")) == "unsigned"
        assert handle(letter(in_reply_to="<topic/61001@community.n8n.io>",
                             authentication_results=None)) == "reply"
        assert len(alerts) == 1, "once a day for a forum, any of its sections, and a reply is no topic"

        handle(letter(x_discourse_topic_id="61003", authentication_results=None,
                      list_id="Make Community | Hire Help <hire-help.hire-a-pro.community.make.com>"))
        assert len(alerts) == 2 and "Make · Hire a Pro" in alerts[1]
        assert "подписи нет: 1" in alerts[1], "a letter with no signature says so"

    # The next day, as the tally sees it: today's alert is yesterday's.
    tally = json.loads(mail_store.state("unsigned:n8n"))
    yesterday = store.day(-1)
    mail_store.set_state("unsigned:n8n", json.dumps({**tally, "since": yesterday, "alerted": yesterday}))
    with patched(notify, "alert", alert):
        handle(letter(x_discourse_topic_id="61005",
                      authentication_results=signed.format("discoursemail.com")))
        assert len(alerts) == 3, "and again the next day"
        assert f"с {yesterday}: 3" in alerts[2], f"what came after the last alert counts too: {alerts[2]}"
        assert "подписи нет: 2" in alerts[2] and "discoursemail.com: 1" in alerts[2], alerts[2]

    assert sent == [], "an alert, and still nothing queued"
    assert all(mail_store.unseen(f"mail:{key}") for key in
               ("n8n:61001", "n8n:61002", "n8n-questions:61004", "make:61003", "n8n:61005")), \
        "and nothing claimed"


def test_mail_turned_away_topics_are_told_once_an_admin_can_be_told():
    """The day's alert is marked sent before it goes, so a letter read again
    does not send it twice. One that reached no admin, Telegram down, is kept
    and sent again with every cycle until one got it, rather than with the
    next day's first unsigned letter; and once it got there, never again."""
    alerts, up = [], [False]

    async def alert(text):
        alerts.append(text)
        return up[0]

    for site in {forum.site for forum in mail.FORUMS}:
        mail_store.set_state(f"unsigned:{site}", "")

    def handle(topic_id):
        return asyncio.run(mail._handle(
            letter(x_discourse_topic_id=topic_id, authentication_results=None), 0, collecting([])))

    def cycle():
        asyncio.run(mail._cycle(collecting([])))

    # No wait before the next try: notify.AGAIN's pace is test_bot's to check.
    with patched(notify, "alert", alert), patched(notify, "AGAIN", (0,)), \
            patched(mail, "_fetch_new", lambda known, last_uid: (known, last_uid, [])):
        assert handle("63001") == "unsigned" and len(alerts) == 1, "tried at once"
        cycle()
        assert len(alerts) == 2 and alerts[1] == alerts[0], "and again with the next cycle"
        up[0] = True
        cycle()
        assert len(alerts) == 3 and alerts[2] == alerts[0], "until an admin got it"
        cycle()
        assert handle("63002") == "unsigned"
        assert len(alerts) == 3, "and never twice once one did, nor again that day"


def test_mail_card_link_is_always_on_the_forums_own_site():
    """List-Archive is the sender's to write like any header. A link to another
    host is not the topic's, whoever signed the letter."""
    _, _, [item] = mail.examine(letter(list_archive="<https://phish.example/t/need-help/12345>"))
    assert item.url == "https://community.n8n.io/t/12345"
    _, _, [item] = mail.examine(letter(list_archive="<https://community.n8n.io.evil.example/t/x/12345>"))
    assert item.url == "https://community.n8n.io/t/12345"


def test_mail_reads_the_make_board_too():
    verdict, forum, [item] = mail.examine(letter(
        subject="[Make Community] [Hire a Pro/Hire Help] Stripe webhook into a Make scenario",
        list_id="Make Community | Hire Help <hire-help.hire-a-pro.community.make.com>",
        list_archive="<https://community.make.com/t/stripe-webhook/777>",
        x_discourse_category="Hire a Pro/Hire Help",
        x_discourse_topic_id="777",
        body="We need a scenario that verifies the Stripe signature before writing to Airtable.",
    ))
    assert verdict == "ok" and forum is mail.FORUMS[1]
    assert item.raw["title"] == "Stripe webhook into a Make scenario"
    assert item.url == "https://community.make.com/t/stripe-webhook/777"
    assert item.source == "mail:make" and "Make Community" in item.about


def question(body: str, board: str = "Questions", topic: str = "319102", **over) -> bytes:
    """A letter from one of the n8n question boards, as they really arrive."""
    host = {"Questions": "questions", "Help me Build my Workflow": "help-me-build-my-workflow"}[board]
    return letter(body, **{
        "subject": "n8n Community: Best way to process presentation PDFs in n8n?",
        "list_id": f"n8n Community | {board} <{host}.community.n8n.io>",
        "list_archive": f"<https://community.n8n.io/t/best-way/{topic}>",
        "message_id": "<discourse/post/595630@community.n8n.io>",
        "x_discourse_category": board,
        "x_discourse_topic_id": topic,
        "x_discourse_post_number": None,
        **over,
    })


def test_mail_reads_the_question_boards_only_when_they_pay():
    """Questions and Help me Build my Workflow are people after free advice.
    Only a topic that talks money is worth a model's time; the rest is counted
    and journalled, so a paying one the word list missed can be found."""
    free = "I want n8n to extract text from PDFs and summarise it. What would be the better workflow?"
    for board in ("Questions", "Help me Build my Workflow"):
        verdict, forum, posts = mail.examine(question(free, board))
        assert (verdict, posts) == ("unpaid", []), board
        assert forum is not None and forum.paid_only and forum.source != "mail:n8n", board

    verdict, forum, [post] = mail.examine(question(
        free + " Happy to pay someone to build it, budget around $200.",
        "Help me Build my Workflow",
    ))
    assert verdict == "ok" and forum.source == "mail:n8n-build"
    assert post.source == "mail:n8n-build" and post.external_id == "319102"
    assert post.raw["title"] == "Best way to process presentation PDFs in n8n?"
    assert post.about == forum.about and "free advice" in post.about, \
        "stage 2 is told what the board is, so a question is not taken for an order"
    verdict, forum, _ = mail.examine(question("Looking to hire a freelancer for this.", subject=None))
    assert (verdict, forum.source) == ("ok", "mail:n8n-questions"), "the subject is not needed"

    # The Jobs board is a hiring board: no money word is asked of it.
    assert mail.examine(letter(body="We need a Redis queue for n8n."))[0] == "ok"


def test_mail_paid_words_are_offers_to_pay_not_talk_of_payments():
    paid = (
        "Willing to pay for a working version.", "We can pay hourly.", "Budget: 300",
        "Paid gig, two weeks.", "I'd like to hire someone.", "Is anyone freelancing on this?",
        "$150 for the fix", "50 USD per workflow", "Bounty: EUR 100", "Compensation offered.",
        "$1,500 fixed", "€1.200 for both", "$5k budget-wise", "100$ for it", "1.500 € total",
        "I'll pay for your time.", "We’d pay for a solution", "Open to paying for help",
        "Paying for a working solution.", "This is a paid request.",
    )
    free = (
        "I'm on a paid plan and the webhook times out.", "A Stripe payment workflow fails.",
        "Hitting the rate limit on the HubSpot node.", "Use {{ $json.total }} in the field.",
        "Replace with $1 in the regex.", "Has anyone ever paid for a tool to catch this?",
        "Support on billing is unresponsive, I was charged twice.",
        "The API allows 500 calls per hour, how do I throttle?", "My workflow runs hourly.",
        "Set {{ 5 $json.count }} as the limit.",
    )
    for text in paid:
        assert mail.PAID.search(text), text
    for text in free:
        assert not mail.PAID.search(text), text

    # A forum post is untrusted input: a long run of numbers must not stall
    # the loop. Unbounded, this took seconds, growing with the square.
    started = time.perf_counter()
    assert not mail.PAID.search(",".join("7" for _ in range(20000)))
    assert time.perf_counter() - started < 0.5, "PAID backtracks over digit runs"

    # Searched with its whitespace folded: a hard-wrapped line or an &nbsp;
    # from the HTML part is still one space.
    for body in ("I am willing to\npay for this", "I am willing to\xa0pay for this"):
        assert mail.examine(question(body))[0] == "ok", repr(body)


def test_mail_unpaid_question_is_journalled_and_counted():
    source = "mail:n8n-questions"
    today = store.day()
    before = store.stats_between(today, today).get(source, {})
    sent = []
    verdict = asyncio.run(mail._handle(question("How do I loop over items?", topic="319901"), 0,
                                       collecting(sent)))
    assert (verdict, sent) == ("unpaid", [])
    after = store.stats_between(today, today)[source]
    assert after.get("rej:unpaid", 0) - before.get("rej:unpaid", 0) == 1
    assert after.get("letters", 0) - before.get("letters", 0) == 1, "a feed of its own in /stats"
    row = journalled(source, "319901")
    assert (row["outcome"], row["reason"]) == ("skipped", "unpaid")
    assert "loop over items" in row["post"]["text"]
    assert source in mail.MailSource().titles(), "and a name in the recap"


def test_mail_author_is_one_account_across_a_forums_sections():
    """One sign-up posts in Jobs and in the question boards alike, so «Блок»
    on one of their cards has to hold in the others."""
    _, _, [job] = mail.examine(letter(x_discourse_sender="Spammer"))
    _, _, [asked] = mail.examine(question("Willing to pay $50.", x_discourse_sender="spammer"))
    assert job.author_key == asked.author_key == "mail:n8n/spammer"
    _, _, [make] = mail.examine(letter(
        x_discourse_sender="spammer",
        list_id="Make Community | Hire Help <hire-help.hire-a-pro.community.make.com>",
    ))
    assert make.author_key == "mail:make/spammer", "the other forum is another account"


def test_mail_lifts_the_title_out_of_the_subjects_the_boards_really_send():
    """Both boards mail "n8n Community: <title>" and "📣 <title> — Make
    Community", not the bracketed form. Unread, the board's name rode along
    in front of every card's title."""
    _, _, [item] = mail.examine(letter(subject="n8n Community: Need a HubSpot sync built"))
    assert item.raw["title"] == "Need a HubSpot sync built"
    _, _, [item] = mail.examine(letter(
        subject="📣 Make.com Developer Needed – Karbon & RingCentral Integration — Make Community",
        list_id="Make Community | Hire a Pro Hire Help <hire-help.hire-a-pro.community.make.com>",
        x_discourse_category="Hire a Pro/Hire Help",
    ))
    assert item.raw["title"] == "Make.com Developer Needed – Karbon & RingCentral Integration", \
        "a dash inside the title stays, the board's name after the last one goes"
    # Neither shape: the subject is not the Make board's, the tags come off and
    # it is logged, rather than read as a title with the board's name in it.
    assert mail.title_of("[Make Community] Quick fix", mail.FORUMS[1]) == "Quick fix"


def test_mail_subject_shape_is_not_a_gate():
    """The headers have already said what the letter is. A forum that changes
    its subject format must not quietly cost us orders."""
    verdict, _, [item] = mail.examine(letter(subject="[n8n Community] Quick fix on a workflow"))
    assert verdict == "ok"
    assert item.raw["title"] == "Quick fix on a workflow", "leading tags are still stripped"


def test_mail_falls_back_to_a_link_it_can_build():
    _, _, [item] = mail.examine(letter(list_archive=None))
    assert item.url == "https://community.n8n.io/t/12345", "/t/<id> is what Discourse redirects"
    # No List-Archive and a Message-Id where the topic id should be: the board,
    # never an empty link on the card.
    _, _, [item] = mail.examine(letter(list_archive=None, x_discourse_topic_id=None))
    assert item.external_id == "<topic/12345/67890@community.n8n.io>"
    assert item.url == "https://community.n8n.io"


def test_mail_hands_the_models_the_whole_post():
    """Job posts put the stack in a requirements block at the bottom. The card
    used to show 800 characters of it, and a word list read the rest; now the
    models read it, so the adapter cuts nothing but the forum's own signature."""
    tail = "Stack: Postgres and Redis, self-hosted."
    long_post = ("We are a small agency looking for a long-term partner. " * 40 + tail
                 + "\n---\n[Visit Topic](https://x) or reply to this email.\n")
    _, _, [post] = mail.examine(letter(body=long_post))
    assert post.text.endswith(tail), "the bottom of the post survives, the signature does not"
    assert len(post.text) > 2000, "no excerpt: the stages cut to their own windows"


def test_mail_topic_is_alerted_on_once():
    assert mail_store.claim_topic("t-12345") is True
    assert mail_store.claim_topic("t-12345") is False, "one topic is one alert, forever"
    assert mail_store.claim_topic("t-12346") is True


def test_mail_state_survives_a_rewrite():
    mail_store.set_state("probe", "42")
    mail_store.set_state("probe", "43")
    assert mail_store.state("probe") == "43"
    assert mail_store.state("never-written") is None


def test_mail_queues_each_topic_once_and_counts_every_letter():
    """A new topic goes into the one queue every feed shares, and meets the same
    two stages there. The headers stop the rest before a model is billed."""
    source = mail.FORUMS[0].source
    today = store.day()
    before = store.stats_between(today, today).get(source, {})

    async def go():
        drain()  # whatever an earlier check left queued is not this one's
        for raw in (
            letter(x_discourse_topic_id="55501"),
            # The same topic again: a redelivered letter, or a restart mid-cycle.
            letter(x_discourse_topic_id="55501"),
            letter(x_discourse_topic_id="55502",
                   subject="[n8n Community] [Jobs] [For Hire] n8n consultant"),
            b"Subject: password reset\r\n\r\nhello",
        ):
            await mail._handle(raw, 0, pipeline.sink)
        return drain()

    queued = asyncio.run(go())
    after = store.stats_between(today, today)[source]
    delta = {kind: n - before.get(kind, 0) for kind, n in after.items()}
    assert [(p.source, p.external_id) for p in queued] == [(source, "55501")], \
        "a topic already queued is not queued twice, and a [For Hire] never is"
    assert delta["letters"] == 3, "a letter that belongs to no watched list is not counted at all"
    assert delta["seen"] == 1, "what reached the models, counted by the sink like any feed's"
    assert delta["dupes"] == 1 and delta["rej:self_promo"] == 1
    assert delta.get("orders", 0) == 0 and delta.get("dropped", 0) == 0, \
        "whether it is an order is the models' to say, and to count"


def test_mail_topic_already_in_the_queue_is_not_queued_again():
    """The sink's claim and the ledger's are two commits. A read that failed
    between them gave the ledger's back; the next read of the letter must find
    the post already queued, not queue a second copy of it."""
    raw = letter(x_discourse_topic_id="55601")
    _, _, [post] = mail.examine(raw)

    async def go():
        drain()
        assert await pipeline.sink(post), "the first read got as far as the queue"
        return await mail._handle(raw, 0, pipeline.sink), drain()

    verdict, queued = asyncio.run(go())
    assert verdict == "dupe" and len(queued) == 1, "one post in the queue, not two"
    assert not mail_store.claim_topic(mail.topic_key(post)), "and the ledger has it now"


def test_mail_topics_meet_the_same_gate_as_a_chat_message():
    """Mail used to go to the chat on a word list, and the chat filled up with
    every topic the boards had. Now stage 2 reads a topic with the board as its
    context, and what it rejects stays out of the feed."""
    read, cards = [], []

    async def fake_parse(context, candidate, about="", title_only=False):
        read.append((about, candidate))
        if "[offer]" in candidate.lower() or "my services" in candidate:
            return dict(OTHER, tier="b", reject="self_promo", is_order=True)
        return dict(ORDER, role="n8n-разработчик", stack=["n8n", "Redis"], tier="a",
                    reject=None, is_order=True, client=None,
                    description="Перенести очередь self-hosted n8n на Redis и писать заказы в Postgres.")

    async def fake_deliver(order_id, payload, links):
        cards.append((payload, links))

    _, _, [order] = mail.examine(letter(x_discourse_topic_id="55701"))
    _, _, [promo] = mail.examine(letter(
        x_discourse_topic_id="55702", subject="[n8n Community] [Jobs] Automation agency",
        body="Check out my services: 200 workflows shipped, DM me.\n",
    ))
    saved = llm.parse, notify.deliver
    llm.parse, notify.deliver = fake_parse, fake_deliver
    try:
        asyncio.run(pipeline._handle(order))
        asyncio.run(pipeline._handle(promo))
    finally:
        llm.parse, notify.deliver = saved

    assert read[0][0] == mail.FORUMS[0].about, "stage 2 is told which board it reads"
    assert read[0][1].startswith("Need help moving the n8n queue to Redis"), \
        "and gets the title with the post"
    assert len(cards) == 1, "the contractor's advert never reaches the chat"
    payload, links = cards[0]
    assert payload["client"] == "acme_ops", "the forum handle, when stage 2 names nobody"
    assert links == ["https://community.n8n.io/t/need-help/12345"], "the card opens the topic"


def test_mail_first_run_does_not_replay_the_inbox():
    """A fresh install starts at the newest letter. Replaying an inbox would be
    a hundred alerts for topics that closed months ago."""
    sent, calls = [], []

    def fake_fetch(known_validity, last_uid):
        calls.append((known_validity, last_uid))
        if last_uid < 0:
            return 99, 4321, []
        return 99, last_uid, [(4322, letter(x_discourse_topic_id="9001"))]

    store._db.execute("DELETE FROM mail_state")
    store._db.commit()
    saved = mail._fetch_new
    mail._fetch_new = fake_fetch
    try:
        asyncio.run(mail._cycle(collecting(sent)))
        assert sent == [], "the first cycle only writes down where the mailbox is"
        assert mail_store.state("last_uid") == "4321"
        asyncio.run(mail._cycle(collecting(sent)))
    finally:
        mail._fetch_new = saved

    assert len(sent) == 1 and sent[0].external_id == "9001"
    assert mail_store.state("last_uid") == "4322", "the cursor moves per letter, not per cycle"
    assert calls == [(0, -1), (99, 4321)], "the second cycle resumes where the first stopped"


class FakeIMAP:
    """Just enough of imaplib to exercise the IMAP half offline, including the
    two quirks the adapter has to get right: `response()` answers with the code
    as its status, and `UID SEARCH n:*` is a range, not a lower bound."""

    def __init__(self, letters: dict, fails: set = frozenset(), gone: set = frozenset(),
                 validity: bytes = b"1234567"):
        self.letters = letters
        self.fails, self.gone = fails, gone
        self.fetched, self.selected, self.logged_in = [], None, None
        self.untagged = {"UIDVALIDITY": [validity]}

    def login(self, user, password):
        self.logged_in = (user, password)
        return "OK", [b"LOGIN completed"]

    def select(self, mailbox, readonly=False):
        self.selected = (mailbox, readonly)
        return "OK", [str(len(self.letters)).encode()]

    def response(self, code):
        # Not "OK": imaplib hands back the code itself as the status.
        return code, self.untagged.pop(code, [None])

    def logout(self):
        return "BYE", [b""]

    def noop(self):
        return "OK", [b""]

    def uid(self, command, *args):
        args = [a for a in args if a is not None]
        uids = sorted(self.letters)
        if command == "SEARCH":
            spec = " ".join(args).removeprefix("UID ").strip()
            if spec == "*:*":
                hits = uids[-1:]
            else:
                low = int(spec.split(":")[0])
                # The quirk this exists for: a range starting past the newest uid
                # is not empty, the server answers with that newest message.
                hits = [u for u in uids if u >= low] or uids[-1:]
            return "OK", [" ".join(str(u) for u in hits).encode()]
        if command == "FETCH":
            uid = int(args[0])
            self.fetched.append((uid, args[1]))
            if uid in self.fails:
                return "NO", [None]
            if uid in self.gone:
                # Deleted between the search and the fetch: OK, and nothing in it.
                return "OK", [None]
            # As a server answers: the size when it is asked for, and only the
            # bytes a partial fetch (`BODY.PEEK[]<0.n>`) names.
            raw, spec = self.letters[uid], args[1]
            if partial := re.search(r"<0\.(\d+)>", spec):
                raw = raw[:int(partial[1])]
            size = f"RFC822.SIZE {len(self.letters[uid])} " if "RFC822.SIZE" in spec else ""
            return "OK", [(f"1 (UID {uid} {size}BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        raise AssertionError(command)


def test_mail_search_survives_the_uid_range_quirk():
    conn = FakeIMAP({10: letter(x_discourse_topic_id="810"), 11: letter(x_discourse_topic_id="811")})
    saved = mail._conn
    mail._conn = conn
    try:
        _, _, nothing = mail._fetch_new(mail._validity, 11)
        assert nothing == [], "'12:*' answers with the newest letter; it is not a new one"
        _, _, fresh = mail._fetch_new(mail._validity, 10)
        assert [uid for uid, _ in fresh] == [11]
        _, baseline, _ = mail._fetch_new(mail._validity, -1)
        assert baseline == 11, "with no cursor, start at the newest letter"
    finally:
        mail._conn = saved
    assert conn.fetched and all("PEEK" in spec for _, spec in conn.fetched), \
        "a plain BODY[] fetch would mark the letter read on the server"


def test_mail_connect_is_read_only_and_reads_the_uidvalidity():
    """EXAMINE, and a UIDVALIDITY that is actually parsed: imaplib's response()
    returns the code as its status, so checking it for "OK" silently left the
    adapter unable to notice a rebuilt mailbox."""
    conn = FakeIMAP({})
    saved_cls, saved_conn, saved_validity = mail.imaplib.IMAP4_SSL, mail._conn, mail._validity
    mail.imaplib.IMAP4_SSL = lambda host, port, **_: conn
    mail._conn = None
    try:
        assert mail._connect() is conn
        assert conn.selected == (mail.FOLDER, True), "read-only, so nothing can be flagged"
        assert conn.logged_in == (mail.USER, mail.PASSWORD)
        assert mail._validity == 1234567, "a validity of 0 would never re-baseline"
    finally:
        mail.imaplib.IMAP4_SSL, mail._conn, mail._validity = saved_cls, saved_conn, saved_validity


def test_mail_connect_checks_the_servers_certificate():
    """IMAP4_SSL without a context of its own checks no certificate at all
    (PEP 476 made only HTTPS verify), so LOGIN and the app password would go to
    whoever answered on imap.gmail.com:993 (R06-002)."""
    import ssl

    conn, asked = FakeIMAP({}), {}

    def connect(host, port, **kw):
        asked.update(kw)
        return conn

    with patched(mail.imaplib, "IMAP4_SSL", connect), patched(mail, "_conn", None), \
            patched(mail, "_validity", mail._validity):
        mail._connect()
    context = asked.get("ssl_context")
    assert context is not None, "the default context is the one that checks nothing"
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_mail_dump_checks_the_servers_certificate_too():
    """scripts/dump_all.py logs in to the same mailbox with the same app
    password, so it checks the certificate as the adapter does (R06-002)."""
    import importlib.util
    import pathlib
    import ssl
    import types

    spec = importlib.util.spec_from_file_location(
        "dump_all", pathlib.Path(__file__).parent.parent / "scripts" / "dump_all.py")
    dump = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dump)
    asked = {}

    class Asked(Exception):
        pass

    def connect(host, port, **kw):
        asked.update(kw)
        raise Asked

    with patched(mail.imaplib, "IMAP4_SSL", connect), patched(mail, "USER", "u"), \
            patched(mail, "PASSWORD", "p"), contextlib.suppress(Asked):
        dump._mail(dump.Known(), sqlite3.connect(":memory:"), types.SimpleNamespace(days=7))
    context = asked.get("ssl_context")
    assert context is not None, "the default context is the one that checks nothing"
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_mail_topic_ids_do_not_collide_between_the_two_boards():
    """Topic ids are per forum and both boards are in the same low range, so a
    bare id as the ledger key would let one board silence the other."""
    _, _, [n8n] = mail.examine(letter(x_discourse_topic_id="4120"))
    _, _, [make] = mail.examine(letter(
        subject="[Make Community] [Hire a Pro/Hire Help] Airtable sync",
        list_id="Make Community | Hire Help <hire-help.hire-a-pro.community.make.com>",
        x_discourse_category="Hire a Pro/Hire Help",
        x_discourse_topic_id="4120",
    ))
    assert mail.topic_key(n8n) != mail.topic_key(make) and n8n.external_id == make.external_id == "4120"
    assert mail_store.claim_topic(mail.topic_key(n8n)), "first board, first alert"
    assert mail_store.claim_topic(mail.topic_key(make)), \
        "the other board's topic 4120 is a different topic"


def test_mail_fetches_at_most_a_megabyte_of_a_letter():
    """Every letter in the folder is fetched, and one with attachments is
    megabytes: a batch of fifty was held whole before the first was read, about
    a gigabyte, the OOM killer's, and the same batch again after the restart
    (R06-008). The first megabyte holds the headers and the text, which come
    first; the rest is not fetched, and the letter is counted as cut."""
    megabyte = 1024 * 1024
    big = letter("We need an n8n developer for a HubSpot sync.\n\n"
                 + "attachment " * (3 * megabyte // 11), x_discourse_topic_id="99101")
    sent, today = [], store.day()
    before = store.platform_stats(today, today).get("mail", {}).get("too_big", 0)
    store._db.execute("DELETE FROM mail_state")
    mail_store.set_state("uidvalidity", str(mail._validity))
    mail_store.set_state("last_uid", "29")
    store._db.commit()
    conn = FakeIMAP({30: big, 31: letter(x_discourse_topic_id="99102")})
    with patched(mail, "_conn", conn):
        _, _, letters = mail._fetch_new(mail._validity, 29)
        assert [uid for uid, _ in letters] == [30, 31]
        assert len(letters[0][1]) <= megabyte, "no more of a letter than that is held"
        assert mail._cut == {30}
        asyncio.run(mail._cycle(collecting(sent)))
    assert [p.external_id for p in sent] == ["99101", "99102"], "the cut letter is still read"
    assert "\n\nWe need an n8n developer for a HubSpot sync." in sent[0].text
    assert store.platform_stats(today, today)["mail"]["too_big"] == before + 1
    assert any("больше 1 МБ" in line for line in mail.MailSource().vitals()), "/status says so"
    assert mail_store.state("last_uid") == "31"


def test_mail_cut_letter_is_counted_once_however_often_it_is_read():
    """A cycle that fails after the cut letter was fetched — the next letter's
    fetch refused, or the queue down for the one after it — reads the batch
    again a minute later, the cut letter with it. It was counted `too_big`
    by every one of those reads (I2-009): a letter is cut once."""
    megabyte = 1024 * 1024
    big = letter("We need an n8n developer.\n\n" + "attachment " * (2 * megabyte // 11),
                 x_discourse_topic_id="99201")
    sent, today = [], store.day()
    before = store.platform_stats(today, today).get("mail", {}).get("too_big", 0)
    store._db.execute("DELETE FROM mail_state")
    mail_store.set_state("uidvalidity", str(mail._validity))
    mail_store.set_state("last_uid", "39")
    store._db.commit()
    conn = FakeIMAP({40: big, 41: letter(x_discourse_topic_id="99202"),
                     42: letter(x_discourse_topic_id="99203")}, fails={41})
    queue_down = True

    async def sink(post):
        if queue_down and post.external_id == "99203":
            raise sqlite3.OperationalError("database is locked")
        sent.append(post)
        return True

    saved = dict(mail._retries)
    try:
        with patched(mail, "_conn", conn):
            # The fetch after the cut letter's is refused: the cycle fails.
            with contextlib.suppress(mail.imaplib.IMAP4.error):
                asyncio.run(mail._cycle(sink))
            assert mail_store.state("last_uid") == "39"
            # Fetched whole this time, and the queue fails on the letter after.
            conn.fails = set()
            with contextlib.suppress(sqlite3.OperationalError):
                asyncio.run(mail._cycle(sink))
            assert mail_store.state("last_uid") == "41"
            queue_down = False
            asyncio.run(mail._cycle(sink))
    finally:
        mail._retries.clear()
        mail._retries.update(saved)
    assert mail_store.state("last_uid") == "42"
    assert [p.external_id for p in sent] == ["99201", "99202", "99203"]
    assert store.platform_stats(today, today)["mail"]["too_big"] == before + 1, \
        "one cut letter, read three times"


def test_mail_cursor_never_passes_a_letter_it_could_not_read():
    conn = FakeIMAP({20: letter(), 21: letter()}, fails={21})
    saved = mail._conn
    mail._conn = conn
    try:
        try:
            mail._fetch_new(mail._validity, 19)
        except mail.imaplib.IMAP4.error:
            pass
        else:
            raise AssertionError("a letter that answered NO must stop the cycle, not be skipped")

        # A letter deleted from the phone between the search and the fetch is a
        # different thing: it is gone, and waiting for it would wedge the loop.
        conn = FakeIMAP({22: letter(), 23: letter()}, gone={22})
        mail._conn = conn
        _, _, letters = mail._fetch_new(mail._validity, 21)
        assert [uid for uid, _ in letters] == [23]
    finally:
        mail._conn = saved


def test_mail_gives_the_claim_back_when_the_queue_fails():
    """A database that will not take the post raises past the sink. The topic
    must not stay claimed, or the retry would count it as a duplicate and lose
    the order."""
    async def boom(post):
        raise sqlite3.OperationalError("database is locked")

    raw = letter(x_discourse_topic_id="7700")
    try:
        asyncio.run(mail._handle(raw, 0, boom))
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("the failure has to reach the cycle, which keeps the cursor back")

    _, _, [post] = mail.examine(raw)
    assert mail_store.claim_topic(mail.topic_key(post)), "the topic is free again for the next read"


def test_mail_first_letter_into_an_empty_inbox_is_delivered():
    """A fresh mailbox baselines at uid 0, and a missing cursor is not uid 0:
    reading them as the same swallows the first letter that ever arrives."""
    sent = []
    store._db.execute("DELETE FROM mail_state")
    mail_store.set_state("uidvalidity", str(mail._validity))
    store._db.commit()
    saved_conn = mail._conn
    try:
        mail._conn = FakeIMAP({})
        asyncio.run(mail._cycle(collecting(sent)))
        assert sent == [] and mail_store.state("last_uid") == "0", \
            "an empty inbox still writes down where it starts"
        mail._conn = FakeIMAP({7: letter(x_discourse_topic_id="7007")})
        asyncio.run(mail._cycle(collecting(sent)))
    finally:
        mail._conn = saved_conn

    assert [p.external_id for p in sent] == ["7007"], "the first letter is read, not a baseline"
    assert mail_store.state("last_uid") == "7"


def test_mail_without_a_sender_is_not_mistaken_for_our_own_post():
    """With MAIL_SELF left blank, comparing two empty strings would call every
    letter our own and drop the entire feed."""
    saved = mail.SELF
    mail.SELF = ""
    try:
        verdict, _, [item] = mail.examine(letter(x_discourse_sender=None))
        assert verdict == "ok" and item.author is None
    finally:
        mail.SELF = saved


def test_mail_reads_a_letter_shaped_the_way_discourse_sends_them():
    """The fixtures above are single-part ASCII. The real thing is
    multipart/alternative, quoted-printable, with an encoded subject."""
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["Authentication-Results"] = "mx.google.com; dkim=pass header.i=@community.n8n.io header.s=s1 header.b=abc"
    msg["From"] = "n8n Community <noreply@community.n8n.io>"
    msg["Subject"] = "[n8n Community] [Jobs] Café API sur un n8n self-hosted"
    msg["List-Id"] = "n8n Community | Jobs <jobs.community.n8n.io>"
    msg["List-Archive"] = "<https://community.n8n.io/t/cafe-api/4242>"
    msg["X-Discourse-Post-Id"] = "9001"
    msg["X-Discourse-Topic-Id"] = "4242"
    msg["X-Discourse-Category"] = "Jobs"
    msg["X-Discourse-Sender"] = "le_client"
    msg.set_content(
        "Nous avons besoin d'une API café déployée sur Docker.\n\n"
        "---\n\n[Visit Topic](https://community.n8n.io/t/cafe-api/4242/1)"
        " or reply to this email to respond.\n"
    )
    msg.add_alternative("<p>Nous avons besoin d'une API caf\u00e9.</p>", subtype="html")
    raw = msg.as_bytes()
    assert b"=?utf-8?" in raw.lower(), "the subject really is RFC 2047 encoded"

    verdict, forum, [item] = mail.examine(raw)
    assert verdict == "ok" and forum is mail.FORUMS[0]
    assert item.raw["title"] == "Café API sur un n8n self-hosted", "encoded subjects decode"
    assert item.text == ("Café API sur un n8n self-hosted\n\n"
                         "Nous avons besoin d'une API café déployée sur Docker."), \
        "the plain part, decoded, without the signature"


def test_mail_reads_a_hostile_letter_in_linear_time():
    """A post is its forum user's to write, and a letter anyone's. Cleaning it
    was quadratic on a run of rules, of blank lines or of spaces, and on
    unclosed `<script` or `<`: a few hundred KB held the whole bot for minutes,
    and again after every restart (R06-003, R02-002). Each of these took
    seconds at a tenth of this size."""
    html = 'text/html; charset="UTF-8"'
    for body, kind in (
        ("\n---" * 50_000 + "\nx", "text/plain"),
        ("\n " * 100_000 + "x", "text/plain"),
        ("x\n" + " " * 200_000 + "x\n\nVisit Topic", "text/plain"),
        ("<script " * 25_000, html),
        ("< " * 100_000, html),
        ("x" + " " * 200_000 + "\nx", html),
    ):
        raw = letter(body, content_type=kind)
        started = time.perf_counter()
        verdict, _, [item] = mail.examine(raw)
        took = time.perf_counter() - started
        assert verdict == "ok" and took < 1, (body[:12], kind, f"{took:.1f}s")
        assert len(item.text) <= len(item.raw["title"]) + 2 + mail.BODY_MAX, \
            "a post is bounded: the stages read its first few thousand characters"


def test_mail_letter_is_read_off_the_event_loop():
    """However long one letter takes, the bot answers meanwhile: cards, commands
    and every other source run on the same loop (R06-003)."""
    real = mail.examine

    def slow(raw):
        time.sleep(0.3)
        return real(raw)

    async def handle(raw):
        ticks = 0

        async def tick():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        ticker = asyncio.create_task(tick())
        await mail._handle(raw, 0, collecting([]))
        ticker.cancel()
        return ticks

    with patched(mail, "examine", slow):
        assert asyncio.run(handle(letter(x_discourse_topic_id="88001"))) >= 10, \
            "the loop ran on while the letter was read"

    # A letter turned away is read once more, for the journal: in a thread
    # too (R15-007).
    real_skipped = mail._skipped

    def slow_skipped(raw, uid, feed):
        time.sleep(0.3)
        return real_skipped(raw, uid, feed)

    promo = letter(subject="[n8n Community] [Jobs] [For Hire] Senior n8n developer",
                   x_discourse_topic_id="88002")
    with patched(mail, "_skipped", slow_skipped):
        assert asyncio.run(handle(promo)) >= 10, \
            "the loop ran on while a letter turned away was read for the journal"


def test_mail_falls_back_to_the_html_part():
    """Discourse sends both parts, but an HTML-only letter must not turn into a
    card with nothing to read."""
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["Authentication-Results"] = "mx.google.com; dkim=pass header.i=@community.n8n.io header.s=s1 header.b=abc"
    msg["Subject"] = "[n8n Community] [Jobs] Webhook work"
    msg["List-Id"] = "n8n Community | Jobs <jobs.community.n8n.io>"
    msg["X-Discourse-Post-Id"] = "3"
    msg["X-Discourse-Topic-Id"] = "4243"
    msg["X-Discourse-Sender"] = "client"
    msg.set_content("<p>We need a <b>webhook</b> &amp; a queue worker.</p>", subtype="html")

    _, _, [item] = mail.examine(msg.as_bytes())
    assert "webhook" in item.text and "<b>" not in item.text, "tags out, text kept"
    assert "&amp;" not in item.text and "&" in item.text, "entities are unescaped"


def test_mail_rebuilt_mailbox_starts_over_at_the_newest_letter():
    """UIDVALIDITY is the only signal that the uids restarted. _connect reads
    it and _fetch_new acts on it — this is the test that joins the two halves,
    which is what made the broken read of it invisible before."""
    sent = []
    store._db.execute("DELETE FROM mail_state")
    store._db.commit()
    saved = mail.imaplib.IMAP4_SSL, mail._conn, mail._validity
    mail._conn = None
    mail.imaplib.IMAP4_SSL = lambda host, port, **_: FakeIMAP(
        {40: letter(x_discourse_topic_id="8001")}, validity=b"111"
    )
    try:
        asyncio.run(mail._cycle(collecting(sent)))
        assert (mail_store.state("uidvalidity"), mail_store.state("last_uid")) == ("111", "40")

        # The folder is rebuilt: same mailbox, new numbering from 1.
        mail._conn = None
        mail.imaplib.IMAP4_SSL = lambda host, port, **_: FakeIMAP(
            {1: letter(x_discourse_topic_id="8002")}, validity=b"222"
        )
        asyncio.run(mail._cycle(collecting(sent)))
    finally:
        mail.imaplib.IMAP4_SSL, mail._conn, mail._validity = saved

    assert mail_store.state("uidvalidity") == "222"
    assert mail_store.state("last_uid") == "1", "the cursor follows the new numbering"
    assert sent == [], "a rebuild re-baselines; it does not replay the folder"


def test_mail_one_unreadable_letter_does_not_stop_the_feed_forever():
    """The cursor waits for a letter the server refuses — but not indefinitely,
    or one bad uid would hold up every order behind it."""
    sent = []
    store._db.execute("DELETE FROM mail_state")
    mail_store.set_state("uidvalidity", str(mail._validity))
    mail_store.set_state("last_uid", "49")
    conn = FakeIMAP(
        {50: letter(x_discourse_topic_id="8100"), 51: letter(x_discourse_topic_id="8101")},
        fails={50},
    )
    saved = mail._conn, dict(mail._retries)
    mail._conn = conn
    mail._retries.clear()
    try:
        for attempt in range(mail.RETRIES - 1):
            try:
                asyncio.run(mail._cycle(collecting(sent)))
            except mail.imaplib.IMAP4.error:
                pass
            else:
                raise AssertionError(f"attempt {attempt}: a refused fetch has to fail the cycle")
            assert mail_store.state("last_uid") == "49", "the cursor stays behind the letter"
            assert sent == [], "and nothing behind it is delivered out of order"
        asyncio.run(mail._cycle(collecting(sent)))  # the last attempt gives up on uid 50
    finally:
        mail._conn = saved[0]
        mail._retries.clear()
        mail._retries.update(saved[1])

    assert [p.external_id for p in sent] == ["8101"], "the letter behind it finally gets through"
    assert mail_store.state("last_uid") == "51"


def test_mail_journal_reads_the_database_and_nothing_else():
    """A command that opened its own IMAP connection would add logins and
    fetches outside the schedule; every row here was read by a scheduled cycle."""
    sink = collecting([])
    conn = store.conn()
    conn.execute("DELETE FROM mail_log")
    conn.commit()
    asyncio.run(mail._handle(letter(x_discourse_topic_id="9001"), 42, sink))
    asyncio.run(mail._handle(
        letter(subject="[n8n Community] [For Hire] Python dev", x_discourse_topic_id="9002"), 0, sink
    ))
    # Not from a watched forum: never counted against one, never journalled.
    asyncio.run(mail._handle(b"Subject: password reset\r\n\r\nhello", 0, sink))

    rows = mail_store.recent_letters(10)
    assert len(rows) == 2, "only letters from a watched forum are kept"
    assert rows[0]["verdict"] == "self_promo", "newest first"
    assert rows[1]["uid"] == 42 and rows[1]["subject"], "a queued topic keeps its title"
    assert rows[1]["topic_id"] == "9001" and rows[1]["sender"] == "acme_ops"

    lines = mail.MailSource().letters(10)
    assert any("рекламирует" in line for line in lines), "a verdict with no title still reads"
    assert all("<pre" not in line for line in lines)

    for i in range(mail_store.LOG_KEEP + 5):
        mail_store.log_letter("n8n · Jobs", "reply", uid=i)
    kept = conn.execute("SELECT COUNT(*) n FROM mail_log").fetchone()["n"]
    assert kept == mail_store.LOG_KEEP, "letters are personal data; the journal is a tail"
    conn.execute("DELETE FROM mail_log")
    conn.commit()


def test_mail_counts_its_cycles_strangers_and_replies():
    """The mailbox's own numbers: cycles and why they failed, letters that are
    no forum's at all, and what the headers stopped before a model saw it."""
    # Counted on a day of its own: the checks that cut a letter or fail a
    # cycle count into today as well, and their warnings came above the lines
    # this one reads in any order but by name (R15-009).
    def own_day(offset: int = 0) -> str:
        return (date(2001, 9, 3) + timedelta(days=offset)).isoformat()

    sent = []
    sink = collecting(sent)
    source = mail.FORUMS[0].source
    saved = mail.POLL, mail._fails, mail._last_lag
    with patched(store, "day", own_day):
        today = store.day()
        assert not store.platform_stats(today, today) and \
            not store.stats_between(today, today), "a day nothing else counts on"
        try:
            asyncio.run(mail._handle(letter(x_discourse_topic_id="77001"), 0, sink))
            asyncio.run(mail._handle(letter(
                x_discourse_topic_id="77001", in_reply_to="<topic/77001@community.n8n.io>",
            ), 0, sink))
            asyncio.run(mail._handle(b"Subject: password reset\r\n\r\nhello", 0, sink))

            cycles = []

            async def cycle(sink):
                cycles.append(1)
                if len(cycles) == 1:
                    raise mail.imaplib.IMAP4.error("AUTHENTICATIONFAILED")
                raise asyncio.CancelledError

            mail.POLL = 0
            with contextlib.suppress(asyncio.CancelledError):
                with patched(mail, "_cycle", cycle):
                    asyncio.run(mail.MailSource().run(None))
            vitals = mail.MailSource().vitals()
        finally:
            mail.POLL, mail._fails, mail._last_lag = saved
        delta = store.stats_between(today, today)[source]
        ops_delta = store.platform_stats(today, today)["mail"]

    assert [p.external_id for p in sent] == ["77001"], "the reply stays out of the queue"
    assert delta["letters"] == 2 and delta["rej:reply"] == 1
    assert ops_delta["letters"] == 3 and ops_delta["foreign"] == 1, \
        "a letter that is no forum's is counted, just not against a forum"
    assert ops_delta["cycle"] == 2 and ops_delta["cycle_fail"] == 1
    assert ops_delta["err:imap"] == 1, "and the failure says it was the mailbox"
    assert vitals[0] == "⚠️ неудачных циклов: 1", "a failure first, a line of its own"
    assert "последнее письмо" in vitals[1] and "от форума до разбора" in vitals[1], vitals
    assert "циклов" in vitals[2], vitals


def test_mail_cycle_after_a_stop_waits_for_the_one_still_in_its_thread():
    """/off cancels the mailbox's cycle, but not the thread its IMAP request
    runs in. imaplib is not thread-safe: the cycle that /on starts must not
    talk on the same connection until that thread is done with it."""
    inside, most = [0], [0]

    def slow(known, last_uid):
        inside[0] += 1
        most[0] = max(most[0], inside[0])
        time.sleep(0.05)
        inside[0] -= 1
        return known, last_uid, []

    async def go():
        stopped = asyncio.create_task(asyncio.to_thread(mail._fetch_new, 1, 10))
        await asyncio.sleep(0.01)
        stopped.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stopped
        # The thread of the cancelled one is still in its request here.
        await asyncio.gather(asyncio.to_thread(mail._fetch_new, 1, 10),
                             asyncio.to_thread(mail._close))

    with patched(mail, "_read_new", slow):
        asyncio.run(go())
    assert most[0] == 1, "two threads were on the connection at once"


def test_mail_a_dead_mailbox_nobody_can_hear_of_is_one_alert_kept():
    """With the mailbox down and no admin reachable, the alert was tried at
    every cycle, with the count of failures in its text: never the same text
    twice, so the bot's log-once never knew it, and every minute logged it
    whole at ERROR (R17-002). Now it is one text, kept until an admin got it
    and tried again at notify.AGAIN's pace."""
    tried = []

    async def alert(text):
        tried.append(text)
        return False

    async def cycles() -> None:
        for _ in range(mail.ALERT_AFTER + 5):
            await mail._owed.tell()  # what a cycle starts with
            await mail._health(OSError("connection reset"))

    with patched(notify, "alert", alert), patched(mail, "_fails", 0), \
            patched(mail, "_alerted_at", None), patched(mail, "_down", None), \
            patched(mail, "_owed", notify.Owed()):
        asyncio.run(cycles())
        assert len(tried) == 1, f"tried at once, and again at its pace, not every cycle: {tried}"
        mail._owed._next = 0.0  # its wait is over
        asyncio.run(cycles())
    assert len(set(tried)) == 1 and len(tried) == 2, f"one text, kept: {tried}"


def test_mail_a_dead_mailbox_is_told_once_an_admin_can_be_told():
    """The alert that the mailbox stopped answering, and the one that it is
    back, are each kept until an admin got it: tried again with a later cycle
    rather than marked sent whatever came of it, which told nobody for
    MAIL_ALERT_EVERY or, the second, for good. Once one got there, not again
    before MAIL_ALERT_EVERY; and a mailbox nobody heard was down is not said
    to be back."""
    alerts, up = [], [False]

    async def alert(text):
        alerts.append(text)
        return up[0]

    down = OSError("connection reset")

    async def a_cycle(exc) -> None:
        await mail._owed.tell()  # what a cycle starts with
        await mail._health(exc)

    def cycle(exc):
        asyncio.run(a_cycle(exc))

    # No wait before the next try: notify.AGAIN's pace is test_bot's to check.
    with patched(notify, "alert", alert), patched(mail, "_fails", 0), \
            patched(mail, "_alerted_at", None), patched(mail, "_down", None), \
            patched(mail, "_owed", notify.Owed()), patched(notify, "AGAIN", (0,)):
        for _ in range(mail.ALERT_AFTER):
            cycle(down)
        assert len(alerts) == 1 and "Почта не читается" in alerts[0], alerts
        cycle(down)
        assert len(alerts) == 2 and alerts[1] == alerts[0], \
            "it reached nobody: tried again with the next cycle, as it was"
        up[0] = True
        cycle(down)
        assert len(alerts) == 3
        cycle(down)
        assert len(alerts) == 3, "it got there: not again before MAIL_ALERT_EVERY"

        up[0] = False
        cycle(None)
        assert len(alerts) == 4 and "снова читается" in alerts[3], alerts
        cycle(None)
        assert len(alerts) == 5 and "снова читается" in alerts[4], \
            "an admin told it is down is told it is back, however long that takes"
        up[0] = True
        cycle(None)
        cycle(None)
        assert len(alerts) == 6, "and once"

        up[0] = False
        for _ in range(mail.ALERT_AFTER):
            cycle(down)
        cycle(None)
        assert len(alerts) == 8 and alerts[-1] == alerts[-2] and "снова" not in alerts[-1], \
            "down and back before anyone heard of it: nothing to say"
        up[0] = True
        cycle(None)
        assert len(alerts) == 8 and not mail._owed, "and the alert it was down is taken back"
