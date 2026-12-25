"""LinkedIn job alerts, read by mail.

Run through test_pipeline.py at the repo root.
"""

import asyncio
import contextlib
import dataclasses
import json
import sqlite3

from src.tgparser.core import llm, notify, pipeline, store
from src.tgparser.core.models import Post
from src.tgparser.delivery import telegram as bot
from src.tgparser.delivery import texts
from src.tgparser.sources.mail import adapter as mail
from src.tgparser.sources.mail import store as mail_store
from tests.helpers import (
    _restart,
    _settle,
    answered,
    collecting,
    drain,
    gibberish,
    patched,
    journalled,
    post,
    provider,
    queued,
    quick_pipeline,
    stage_1_answers_all,
    wired,
)

# What a digest's links carry and its footer says. None of it may reach a post,
# the journal or a log line.
LI_SECRETS = ("SECRETMID", "SECRETSIG", "SECRETAUTH", "trackingId", "Ivan Petrov", "Nightloom CTO")
LI_DIGEST = "email_job_alert_digest_01"
LI_CREATED = "email_job_alert_confirmation_01"
LI_JOBS = (
    ("4474359728", "Automation Engineer - Influencers", "ElevenLabs", "Spain", ()),
    ("4472881272", "Automation Engineer (Customer Service)", "Jobgether", "Netherlands",
     ("This company is actively hiring", "Apply with resume & profile")),
    ("4470000001", "Freelance AWS Engineer", "DiscoverIT Recruitment", "Germany", ()),
    ("4470000002", "n8n Developer | Part-time, remote", "Data Pal", "European Union",
     ("Apply with resume & profile",)),
)
LI_RULE = "\n---------------------------------------------------------\n\n\n"


def li_letter(jobs=LI_JOBS, template: str = LI_DIGEST, signed: bool = True, *,
              head: str | None = None, alert: str = "7712345", unsubscribe: bool = True,
              **over) -> bytes:
    """A LinkedIn job alert as it arrives forwarded: multipart/alternative, the
    receiving Gmail's Authentication-Results on top, tokens in every link and
    the owner's name in the footer. `jobs` is (job id, title, company, location,
    flags) per block; `over` sets or (with None) drops headers."""
    from email.message import EmailMessage

    created = template == LI_CREATED
    if head is None:
        head = ("Your job alert has been created:  n8n in European Union.\n"
                "You’ll receive notifications when new jobs are posted that match your"
                " preferences." if created else
                f"Your job alert for n8n in European Union\n{len(jobs) * 5} new jobs match"
                " your preferences.")
    track = (f"?alertAction=markasviewed&savedSearchId={alert}&savedSearchAuthToken=SECRETAUTH"
             if created else
             "?trackingId=abc%3D%3D&midToken=SECRETMID&midSig=SECRETSIG&trk=eml-{t}"
             "-primary_job_list-0-jobcard_body_text_0_jobid_{j}_ssid_{a}_fmid_x")
    blocks = []
    for job_id, title, company, location, flags in jobs:
        link = (f"https://www.linkedin.com/comm/jobs/view/{job_id}/"
                + track.format(t=template, j=job_id, a=alert))
        blocks.append("\n".join([title, company, location, *flags, f"View job: {link}"]))
    body = (f"{head}\n\n" + LI_RULE.join(blocks) + LI_RULE
            + "See all jobs on LinkedIn:  https://www.linkedin.com/comm/jobs/search-results/"
            "?keywords=n8n&f_TPR=a&f_SAL=f_SA_id_227001&geoId=91000000&midToken=SECRETMID\n\n"
            "This email was intended for Ivan Petrov (Nightloom CTO)\n"
            f"Unsubscribe: https://www.linkedin.com/job-alert-email-unsubscribe?savedSearchId={alert}"
            "&savedSearchAuthToken=SECRETAUTH\n")
    msg = EmailMessage()
    headers = {
        "From": "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>",
        "To": "ivan.petrov@gmail.com",
        "Subject": f"“n8n”: {jobs[0][2]} - {jobs[0][1]} posted on 10/1/26" if jobs else "“n8n”",
        "Date": "Thu, 01 Oct 2026 07:10:00 +0000",
        "Message-ID": f"<{alert}.{template}.{len(jobs)}@linkedin.com>",
        "X-LinkedIn-Class": "SAVEDSEARCH",
        "X-LinkedIn-Template": template,
        "Authentication-Results": (
            "mx.google.com; dkim=pass header.i=@linkedin.com header.s=d2048-201806 header.b=abc;"
            " arc=pass (i=1 spf=pass dkim=pass dkdomain=linkedin.com); spf=pass"
            if signed else
            "mx.google.com; dkim=pass header.i=@evil.example header.s=s1 header.b=abc; spf=fail"
        ),
    }
    if unsubscribe and not created:
        headers["List-Unsubscribe"] = (
            "<https://www.linkedin.com/job-alert-email-unsubscribe?savedSearchId="
            f"{alert}&savedSearchAuthToken=SECRETAUTH>")
    for key, value in over.items():
        name = "-".join(word.capitalize() for word in key.split("_"))
        if value is None:
            headers.pop(name, None)
        else:
            headers[name] = value
    for name, value in headers.items():
        msg[name] = value
    msg.set_content(body)
    msg.add_alternative("<html><body>LinkedIn</body></html>", subtype="html")
    return msg.as_bytes()


@contextlib.contextmanager
def linkedin_on(on: bool = True):
    saved = mail.LINKEDIN
    mail.LINKEDIN = on
    try:
        yield
    finally:
        mail.LINKEDIN = saved


def li_examine(raw: bytes):
    with linkedin_on():
        return mail.examine(raw)


def test_linkedin_digest_becomes_a_post_per_role():
    verdict, alert, posts = li_examine(li_letter())
    assert verdict == "ok" and alert.source == "mail:li:7712345"
    assert alert.title == "LinkedIn · n8n · European Union"
    assert (alert.new, alert.shown) == ("20", 4)
    assert [p.external_id for p in posts] == ["4474359728", "4472881272", "4470000001", "4470000002"]
    first = posts[0]
    assert first.source == "mail:li:7712345"
    assert first.text == "Automation Engineer - Influencers\nElevenLabs\nSpain"
    assert first.url == "https://www.linkedin.com/jobs/view/4474359728/", "rebuilt, not the letter's"
    assert first.author == "ElevenLabs" and first.author_key == "mail:li/elevenlabs"
    assert first.created_at == 1790838600, "the letter's Date"
    assert "“n8n” in European Union" in first.about and "not read" in first.about
    assert first.raw == {"title": "Automation Engineer - Influencers",
                         "job_ids": ["4474359728"], "alert": "7712345"}
    assert posts[1].text == "Automation Engineer (Customer Service)\nJobgether\nNetherlands", \
        "the flags under a job are LinkedIn's, not the job's"
    for post in posts:
        dumped = json.dumps(dataclasses_asdict(post), ensure_ascii=False)
        for secret in (*LI_SECRETS, "See all jobs", "Unsubscribe", "View job"):
            assert secret not in dumped, (secret, post.external_id)

    # The head as the digests read in November 2026: a third line, a link to
    # the alert's settings that logs its holder in. Read as the first job's
    # line, it was that job's title, and its text went to the models.
    head = ("Your job alert for n8n in European Union\n20 new jobs match your preferences.\n"
            "Manage alerts: https://www.linkedin.com/comm/jobs/alerts?midToken=SECRETMID"
            "&midSig=SECRETSIG&otpToken=SECRETOTP&eid=x")
    verdict, _, managed = li_examine(li_letter(head=head))
    assert verdict == "ok" and [p.text for p in managed] == [p.text for p in posts]
    assert managed[0].raw["title"] == "Automation Engineer - Influencers"
    for post in managed:
        dumped = json.dumps(dataclasses_asdict(post), ensure_ascii=False)
        for secret in ("SECRETOTP", "SECRETMID", "Manage alerts"):
            assert secret not in dumped, (secret, post.external_id)


def test_linkedin_post_tells_stage_2_it_is_title_only():
    """Stage 2 judges a listing of only a title by that title, never as
    no_task, and tells one from its POSTED IN line. Reworded on one side
    alone, the rule matches nothing and such roles go back to being dropped."""
    _, _, posts = li_examine(li_letter())
    assert posts and all("job alert" in p.about for p in posts)
    assert "POSTED IN says it came from a job alert" in llm.PARSE_PROMPT
    assert all(p.title_only for p in posts), "and the pipeline that there is nothing else"
    assert "always a vacancy" in llm.PARSE_PROMPT and all(p.vacancy for p in posts), \
        "LinkedIn has no orders, and both the prompt and the pipeline are told so"
    other = post("telegram:-1", "1", "нужен бот", "l")
    assert not other.title_only and not other.vacancy, "which no other post is"


def test_linkedin_listing_is_always_a_vacancys_card():
    """A LinkedIn alert's listing is a title, a company and a place, and
    linkedin.com is not read. For someone looking for a job the link is the
    point, so it is a vacancy's card like any other — it used to be rejected
    as `title_only` — and says its description is behind the link. A contract
    title is a vacancy too, even where stage 2 calls it an order; from any
    other feed the same title is an order's card, which quotes the listing
    rather than stage 2's guess. Two employers' listings for one role stay
    two cards."""
    jobs = (
        ("4610000001", "Automation Engineer", "Acme Robotics", "London, United Kingdom", ()),
        ("4610000002", "n8n Developer", "Globex", "United Kingdom",
         ("This company is actively hiring",)),
        ("4610000003", "Contract n8n Developer – 6 months", "Initech", "United Kingdom", ()),
        ("4610000004", "Contract n8n Developer – 6 months", "Umbrella", "United Kingdom", ()),
    )
    verdict, alert, listings = li_examine(li_letter(jobs, alert="6100001"))
    assert verdict == "ok" and len(listings) == 4
    source, elsewhere = alert.source, "telegram:-1006100"
    # A job board's listing with no text: only a title as well, but the board
    # has orders, so stage 2's word on it stands.
    board = dataclasses.replace(
        listings[2], source=elsewhere, external_id="bare", vacancy=False,
        text="Contract n8n Developer – 6 months\nHooli\nUnited Kingdom", author="Hooli",
        author_id="hooli", url="https://example.invalid/jobs/1")
    staff = post(elsewhere, "go", "нужен Go-разработчик в штат, офис в Берлине",
                 "https://t.me/c/61/1")
    guessed = "Настроить сценарии n8n для CRM и сдать их с документацией."
    # Words no other check's orders share: these stay in the database.
    staff_words = "Компания ищет разработчика в штат: " + gibberish(612)

    async def create(**kw):
        system, user = kw["messages"][0]["content"], kw["messages"][1]["content"]
        if system == llm.CLASSIFY_PROMPT:
            return stage_1_answers_all(kw)
        text = user.split("CANDIDATE:\n", 1)[1]
        if text.startswith("Contract"):
            # No quote: the listing names nothing but its role, which the
            # prompt rules out as evidence, and a model that obeys says null.
            return answered(json.dumps({
                "is_order": True, "reject": None, "evidence": None,
                "niches": {"dev": ["automation"]},
                "title": "n8n-разработчик на контракт", "stack": ["n8n"],
                "description": guessed, "red_flags": []}))
        return answered(json.dumps({
            "is_order": True, "section": "vacancy", "reject": None, "evidence": None,
            "niches": {"dev": ["automation"]}, "country": "GB",
            "company": text.split("\n")[1] if "\n" in text else None,
            "title": "Разработчик в штат " + gibberish(613 + len(text), 3), "stack": [],
            "red_flags": [], "description": staff_words if "\n" not in text else guessed}))

    vacancy = {"is_order": True, "section": "vacancy", "reject": None, "tier": "v"}
    assert pipeline.stage_2_outcome(vacancy) == ("order", None)
    assert pipeline.stage_2_outcome({"reject": None, "tier": "a"}) == ("order", None)
    assert pipeline.stage_2_outcome(None) == ("not_order", None)

    sent: list[int] = []

    async def go():
        drain()
        for one in (*listings, board, staff):
            assert await pipeline.sink(one)
        worker = asyncio.create_task(pipeline.run())
        await _settle(lambda: not queued(source) and not queued(elsewhere))
        await _restart(worker)

    with provider(create), quick_pipeline(), wired(sent):
        asyncio.run(go())

    got = {p.external_id: journalled(source, p.external_id) for p in listings}
    vacancies, contract = (got["4610000001"], got["4610000002"]), got["4610000003"]
    rival = got["4610000004"]
    bare = journalled(elsewhere, "bare")
    for row in vacancies:
        assert (row["outcome"], row["reason"]) == ("order", None), row
        assert row["order_id"], row
    assert contract["outcome"] == "order" and contract["order_id"], contract
    assert rival["outcome"] == "order" and rival["order_id"] != contract["order_id"], \
        "the same answer about another company's listing is not a repost"
    assert bare["outcome"] == "order" and bare["order_id"], bare
    other = journalled(elsewhere, "go")
    assert other["outcome"] == "order" and other["order_id"], other
    assert sorted(sent) == sorted(
        [*(row["order_id"] for row in vacancies), contract["order_id"], rival["order_id"],
         bare["order_id"], other["order_id"]]), sent

    today = store.day()
    counted = store.stats_between(today, today)
    assert counted[source].get("vacancies") == 4 and "rej:title_only" not in counted[source], \
        counted[source]
    assert "orders" not in counted[source] and "dupes" not in counted[source], counted[source]
    assert counted[elsewhere].get("vacancies") == 1 and counted[elsewhere].get("orders") == 1
    assert ("вакансия без описания (старая причина)", 3) in bot._rejects(
        {"rej:title_only": 3}), "older days' counters still read"

    role = json.loads(store.get_order(vacancies[1]["order_id"])["payload"])
    assert role["title_only"] is True and role["tier"] == "v" and role["section"] == "vacancy"
    assert role["description"] == listings[1].text, "the listing, not a guess"
    assert (role["company"], role["country"], role["niches"]) == (
        "Globex", "GB", {"dev": ["automation"]}), role
    shown = bot.render(role, ["https://www.linkedin.com/jobs/view/4610000002/"])
    assert shown.startswith("<b>Разработчик в штат") and "\n💼 Вакансия" in shown, shown
    assert texts.TITLE_ONLY in shown and guessed not in shown, shown
    assert "<blockquote" not in shown, "the listing is not quoted: the card says all of it"

    hired = json.loads(store.get_order(contract["order_id"])["payload"])
    assert (hired["section"], hired["tier"]) == ("vacancy", "v"), \
        "a contract on LinkedIn is a vacancy whatever stage 2 called it"
    assert "\n💼 Вакансия" in bot.render(hired, [listings[2].url]), hired

    card = json.loads(store.get_order(bare["order_id"])["payload"])
    assert card["title_only"] is True and card["tier"] == "a", card
    assert card["description"] == board.text, \
        "what the card quotes is the listing, not the guess"
    shown = bot.render(card, [board.url])
    assert texts.TITLE_ONLY in shown and guessed not in shown, shown
    assert "<blockquote" not in shown, "the listing is not quoted: the card says all of it"
    assert shown.startswith("<b>n8n-разработчик на контракт</b>"), shown
    kept = json.loads(store.get_order(other["order_id"])["payload"])
    assert "title_only" not in kept and kept["tier"] == "v", kept
    assert staff_words in bot.render(kept, ["https://t.me/c/61/1"]), \
        "a vacancy with words of its own keeps them on its card"

    # An answer that brings the flag itself does not hide anybody's description.
    data = {"is_order": True, "reject": None, "title": "Бот " + gibberish(614, 3),
            "description": "Сделать бота: " + gibberish(615), "stack": [], "title_only": True,
            "tier": "a"}
    sent.clear()
    with wired(sent):
        payload = dict(data)

        async def parse(context, candidate, about="", title_only=False):
            return payload

        saved = llm.parse
        llm.parse = parse
        try:
            asyncio.run(pipeline._handle(post(elsewhere, "flag", "нужен бот " + gibberish(611),
                                              "https://t.me/c/61/2")))
        finally:
            llm.parse = saved
    assert sent and "title_only" not in payload, payload


def dataclasses_asdict(post: Post) -> dict:
    return dataclasses.asdict(post)


def test_linkedin_one_role_in_four_cities_is_one_post():
    jobs = [(f"44800000{i}", "Automation Engineer - Influencers", "ElevenLabs ", city, ())
            for i, city in enumerate(("Spain", "Germany", "Poland", "Spain"))]
    jobs.insert(2, ("4480000099", "Sales Lead", "ElevenLabs", "Spain", ()))
    jobs.append(("4480000098", "automation engineer -  influencers", "elevenlabs", "Italy", ()))
    _, alert, posts = li_examine(li_letter(jobs))
    assert alert.shown == 6 and len(posts) == 2, "case and spacing do not make another role"
    role = posts[0]
    assert role.text == "Automation Engineer - Influencers\nElevenLabs\nSpain\nGermany\nPoland\nItaly"
    assert role.raw["job_ids"] == ["448000000", "448000001", "448000002", "448000003", "4480000098"]
    assert role.external_id == "448000000"


def test_linkedin_confirmation_is_read_like_a_digest():
    verdict, alert, posts = li_examine(li_letter(template=LI_CREATED, alert="8800001"))
    assert verdict == "ok" and alert.source == "mail:li:8800001", \
        "no List-Unsubscribe: the id is in the links"
    assert (alert.query, alert.place, alert.new) == ("n8n", "European Union", "")
    assert len(posts) == 4 and all("SECRETAUTH" not in p.url for p in posts)


def test_linkedin_heads_it_knows():
    for head, query, place, new in (
        ("Your job alert for devops in European Union\n1 new job matches your preferences.",
         "devops", "European Union", "1"),
        ("Your job alert for automation engineer in United States\n30+ new jobs match.",
         "automation engineer", "United States", "30+"),
        ('Your job alert for Integration Engineer OR "API Integration" in Europe\n7 new jobs match.',
         'Integration Engineer OR "API Integration"', "Europe", "7"),
        ("Your job alert for jobs in tech in Berlin\n2 new jobs match your preferences.",
         "jobs in tech", "Berlin", "2"),
    ):
        verdict, alert, posts = li_examine(li_letter(head=head))
        assert verdict == "ok" and (alert.query, alert.place, alert.new) == (query, place, new), head
        assert posts[0].raw["title"] == "Automation Engineer - Influencers", \
            "the head is two lines, the job starts after them"


def test_linkedin_titles_are_read_by_the_line():
    odd = (
        ("4490000001", "Senior DevOps | AWS | Remote", "Order and Chaos - Carrière", "France", ()),
        ("4490000002", "🤖 Consultant \"IA", "NTT DATA", "Spain", ("This company is actively hiring",)),
        ("4490000003", "Backend / Integrations – contract", "Free-Work", "Belgium",
         ("Apply with resume & profile", "This company is actively hiring")),
    )
    _, _, posts = li_examine(li_letter(odd))
    assert [(p.raw["title"], p.author) for p in posts] == [
        ("Senior DevOps | AWS | Remote", "Order and Chaos - Carrière"),
        ("🤖 Consultant \"IA", "NTT DATA"),
        ("Backend / Integrations – contract", "Free-Work"),
    ]
    assert all("hiring" not in p.text and "Apply with" not in p.text for p in posts)


def test_linkedin_unsigned_letter_is_not_an_order():
    """From says LinkedIn, the signature does not: anyone can write the first."""
    forged = (
        li_letter(signed=False),
        # Gmail's own verdict is the top one; a pass further down came with the letter.
        li_letter(authentication_results="mx.google.com; dkim=fail header.i=@linkedin.com"),
        li_letter(authentication_results="mx.google.com; dkim=pass header.d=linkedin.com.evil.example"),
        # A domain under linkedin.com is LinkedIn's; one that only ends in its
        # letters is anybody's to register and sign with (R15-002).
        li_letter(authentication_results="mx.google.com; dkim=pass header.i=@evillinkedin.com"),
        li_letter(authentication_results="evil.example; dkim=pass header.i=@linkedin.com"),
        li_letter(authentication_results=None),
    )
    for raw in forged:
        verdict, alert, posts = li_examine(raw)
        assert (verdict, posts) == ("li_unsigned", []), raw[:400]
        assert alert.source == "mail:li", "an unsigned letter's alert id is not believed"
    raw = li_letter(authentication_results="mx.google.com; dkim=pass header.d=mail.linkedin.com")
    assert li_examine(raw)[0] == "ok", "LinkedIn signs from subdomains too"

    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Authentication-Results"] = "mx.google.com; dkim=fail header.i=@linkedin.com"
    msg["Authentication-Results"] = "mx.google.com; dkim=pass header.i=@linkedin.com"
    assert not mail.linkedin.signed(msg), "only the topmost header is Gmail's"

    async def go():
        drain()
        verdict = await mail._handle(li_letter(signed=False, alert="9900001"), 0, pipeline.sink)
        return verdict, drain()

    with linkedin_on():
        verdict, queued = asyncio.run(go())
    assert (verdict, queued) == ("li_unsigned", []), "nothing of it reaches the queue"
    row = journalled("mail:li", "<9900001.email_job_alert_digest_01.4@linkedin.com>")
    assert (row["outcome"], row["reason"]) == ("skipped", "li_unsigned")
    assert "ElevenLabs" in row["post"]["text"], "the jobs it carried, to find it by"
    assert not any(secret in json.dumps(row, ensure_ascii=False) for secret in LI_SECRETS)


def test_linkedin_body_is_not_read_before_the_signature_is_checked():
    """A From is anyone's to write. The body of a letter that only says it is
    LinkedIn's is not read to decide what it is: that is where a hostile one
    spends the time (R06-003, R02-002)."""
    def unread(msg):
        raise AssertionError("the body was read before the signature was checked")

    with linkedin_on(), patched(mail, "body_text", unread):
        verdict, alert, posts = mail.examine(li_letter(signed=False))
    assert (verdict, alert.source, posts) == ("li_unsigned", "mail:li", [])


def test_linkedin_signature_is_gmails_verdict_not_the_senders_words():
    """Gmail copies the envelope sender into its own header, in the SPF
    result's comment and in smtp.mailfrom. A quoted local part may hold ";"
    and spaces, and a ")" in it ends the comment early: neither may make the
    sender's words read as a result of Gmail's (R06-011)."""
    import email
    import email.policy

    def signed(results: str) -> bool:
        raw = (f"Authentication-Results: {results}\r\n"
               "From: LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>\r\n\r\nbody\r\n")
        return mail.linkedin.signed(email.message_from_bytes(raw.encode(), policy=email.policy.default))

    def gmail(dkim: str, sender: str) -> str:
        return (f"mx.google.com;\r\n       {dkim};\r\n"
                f"       spf=pass (google.com: domain of {sender} designates 5.6.7.8 as permitted"
                f" sender) smtp.mailfrom={sender};\r\n"
                "       dmarc=fail (p=REJECT sp=REJECT dis=NONE) header.from=linkedin.com")

    theirs = "dkim=pass header.i=@evil.example header.s=s1 header.b=XyZ"
    for sender in ("a@evil.example",
                   '"x; dkim=pass header.d=linkedin.com y"@evil.example',
                   '"a); dkim=pass header.i=@linkedin.com; x=(b"@evil.example'):
        assert not signed(gmail(theirs, sender)), sender
    # A header that cannot be read whole is not read in part: a quote that
    # does not close, a ")" outside any comment, a signer that is not a plain
    # host name (R15-002).
    for broken in ('dkim=pass header.i=@linkedin.com header.s="s1',
                   "dkim=pass header.i=@linkedin.com header.s=s1)",
                   'dkim=pass header.d="evil.example".linkedin.com'):
        assert not signed(gmail(broken, "s-1@bounce.linkedin.com")), broken
    assert signed(gmail("dkim=pass header.i=@linkedin.com header.s=d2048-201806 header.b=AbC",
                        "s-1@bounce.linkedin.com")), \
        "Gmail's own header, folded as it arrives, still reads as signed"


def test_linkedin_signature_is_read_as_gmail_wrote_it():
    """The selector and the identity Gmail echoes are the signer's to pick, a
    failing signature's too. Read after Python's email package decoded them,
    an encoded word or a Unicode space in either added a `dkim=pass` for
    linkedin.com, and a forger's made-up jobs became cards (R13-001). The
    header is read as it came off the wire, and one Gmail never writes is not
    believed."""
    import email
    import email.policy

    def signed(results: str) -> bool:
        raw = (f"Authentication-Results: {results}\r\n"
               "From: LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>\r\n\r\nbody\r\n")
        msg = email.message_from_bytes(raw.encode(), policy=email.policy.default)
        return mail.linkedin.signed(msg)

    ew = "=?us-ascii?q?x_header.s=3Dz=3B_dkim=3Dpass_header.d=3Dlinkedin.com_header.b=3D?="
    neutral = "mx.google.com; dkim=neutral (no key for signature) {} header.b=AAAAAAAA; spf=none"
    for results in (
        neutral.format(f"header.i=@{ew}.evil.example header.s=s1"),
        neutral.format(f"header.i=@evil.example header.s={ew}"),
        "mx.google.com; dkim=pass header.i=x header.d=linkedin.com y@evil.example"
        " header.s=s1 header.b=AbCd1234; spf=pass",
    ):
        assert not signed(results), results
    assert signed(
        "mx.google.com;\r\n"
        "       dkim=pass header.i=@linkedin.com header.s=d2048-201806-01 header.b=ZBYm+W/4;\r\n"
        "       dkim=pass header.i=@bounce.linkedin.com header.s=d2048-201806-02 header.b=Q2hp9a0=;\r\n"
        "       arc=pass (i=1 spf=pass spfdomain=bounce.linkedin.com dkim=pass dkdomain=linkedin.com"
        " dmarc=pass fromdomain=linkedin.com);\r\n"
        "       spf=pass (google.com: domain of s-2abc+def=ghi@bounce.linkedin.com designates"
        " 108.174.3.12 as permitted sender) smtp.mailfrom=\"s-2abc+def=ghi@bounce.linkedin.com\";\r\n"
        "       dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=linkedin.com"), \
        "Gmail's own header, with both of LinkedIn's signatures and ARC, still reads as signed"


def test_linkedin_letters_it_cannot_read_are_journalled():
    async def go(raw):
        with linkedin_on():
            return await mail._handle(raw, 0, collecting([]))

    today = store.day()
    before = store.stats_between(today, today).get("mail:li:9900002", {})
    paused = li_letter((), template="email_job_alert_paused_01", alert="9900002")
    assert asyncio.run(go(paused)) == "li_template"
    row = journalled("mail:li:9900002", "<9900002.email_job_alert_paused_01.0@linkedin.com>")
    assert (row["reason"], row["note"]) == ("li_template", "email_job_alert_paused_01")

    empty = li_letter((), alert="9900002")
    assert asyncio.run(go(empty)) == "li_empty", "a known template with no jobs: the format moved"
    assert journalled("mail:li:9900002", "<9900002.email_job_alert_digest_01.0@linkedin.com>")
    after = store.stats_between(today, today)["mail:li:9900002"]
    assert after["rej:li_template"] - before.get("rej:li_template", 0) == 1
    assert after["rej:li_empty"] - before.get("rej:li_empty", 0) == 1
    assert after["letters"] - before.get("letters", 0) == 2


def test_linkedin_reads_what_it_can_rather_than_lose_it():
    """A renamed template, or a letter that names no alert, still carries jobs:
    those are orders, and the template and the id are only bookkeeping."""
    verdict, alert, posts = li_examine(li_letter(template="email_job_alert_digest_02"))
    assert verdict == "ok" and len(posts) == 4
    raw = li_letter(unsubscribe=False, alert="")
    verdict, alert, posts = li_examine(raw.replace(b"ssid__fmid", b"_fmid"))
    assert verdict == "ok" and alert.source == "mail:li" and len(posts) == 4


def test_linkedin_role_in_two_alerts_is_read_once_until_it_expires():
    role = (("4500000001", "Make.com Automation Consultant", "TwoAlerts GmbH", "Austria", ()),)
    again = (("4500000002", "Make.com automation consultant", "TwoAlerts GmbH", "Vienna", ()),)
    today = store.day()
    before = store.stats_between(today, today).get("mail:li:5500002", {})

    async def go(raw):
        drain()
        with linkedin_on():
            verdict = await mail._handle(raw, 0, pipeline.sink)
        return verdict, drain()

    assert asyncio.run(go(li_letter(role, alert="5500001")))[0] == "queued"
    verdict, queued = asyncio.run(go(li_letter(again, alert="5500002")))
    assert (verdict, queued) == ("dupe", []), "the same role from another alert"
    after = store.stats_between(today, today)["mail:li:5500002"]
    assert after["dupes"] - before.get("dupes", 0) == 1
    assert after["jobs"] - before.get("jobs", 0) == 1
    row = journalled("mail:li:5500002", "4500000002")
    assert (row["reason"], row["note"]) == (
        "li_repeat", "mail:linkedin:twoalerts gmbh|make.com automation consultant"), \
        "a role is a guess about two jobs being one, and the journal can show it wrong"

    key = "mail:linkedin:twoalerts gmbh|make.com automation consultant"
    store._db.execute("UPDATE mail_seen SET at = at - ? WHERE topic_id = ?",
                      (mail.LI_ROLE_TTL + 1, key))
    store._db.commit()
    verdict, queued = asyncio.run(go(li_letter(again, alert="5500002")))
    assert verdict == "queued" and [p.external_id for p in queued] == ["4500000002"], \
        "a role opened again after the TTL is a new order"


def test_linkedin_sink_failing_mid_letter_keeps_the_cursor_and_the_roles():
    jobs = tuple((f"46000000{i}", f"Integration Engineer {i}", "MidLetter Ltd", "Remote", ())
                 for i in range(3))
    raw = li_letter(jobs, alert="5600001")
    taken, calls = [], []

    async def flaky(post):
        calls.append(post.external_id)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        taken.append(post.external_id)
        return True

    def fetch(known_validity, last_uid):
        return known_validity, last_uid, [(last_uid + 1, raw)]

    store._db.execute("DELETE FROM mail_state")
    mail_store.set_state("uidvalidity", "99")
    mail_store.set_state("last_uid", "300")
    saved = mail._fetch_new
    mail._fetch_new = fetch
    try:
        with linkedin_on():
            try:
                asyncio.run(mail._cycle(flaky))
            except sqlite3.OperationalError:
                pass
            else:
                raise AssertionError("the failure has to reach the cycle")
            assert mail_store.state("last_uid") == "300", "the cursor stays behind the letter"
            assert taken == ["460000000"]
            asyncio.run(mail._cycle(flaky))
    finally:
        mail._fetch_new = saved
    assert taken == ["460000000", "460000001", "460000002"], \
        "the role already queued is a repeat, the two after it are read"
    assert mail_store.state("last_uid") == "301"


def test_linkedin_switched_off_is_not_counted_as_foreign():
    """Not read, and not "не с форумов" either: a day of alerts counted there
    reads as new mail from somewhere nobody watches."""
    with linkedin_on(False):
        assert mail.examine(li_letter()) == ("li_off", None, [])
    today = store.day()
    before = store.platform_stats(today, today).get("mail", {})
    with linkedin_on(False):
        asyncio.run(mail._handle(li_letter(), 0, collecting([])))
    after = store.platform_stats(today, today)["mail"]
    assert after.get("li_off", 0) - before.get("li_off", 0) == 1
    assert after.get("foreign", 0) == before.get("foreign", 0), "LinkedIn is not a stranger"


def test_linkedin_alerts_are_feeds_after_a_restart():
    async def go():
        with linkedin_on():
            await mail._handle(li_letter(alert="5700001"), 0, collecting([]))

    asyncio.run(go())
    fresh = mail.MailSource()  # what a restart builds: nothing in memory
    assert fresh.titles()["mail:li:5700001"] == "LinkedIn · n8n · European Union"
    assert fresh.titles()["mail:n8n"] == "n8n · Jobs"
    assert any("mail:li:5700001" in line for line in fresh.describe())
    row = mail_store.recent_letters(1)[0]
    assert (row["forum"], row["subject"]) == (
        "LinkedIn · n8n · European Union", "4 из 20: Automation Engineer - Influencers")


def test_linkedin_silence_reaches_the_admins_once():
    """Counted from the last letter that was read, or from the switch-on: a
    forward broken from the first day is a silence too, and a day of letters
    refused for their signature is as quiet, for orders, as no letters. An
    alert that reached no admin is kept and said again with a later cycle."""
    sent, up = [], [False]

    async def alert(text):
        sent.append(text)
        return up[0]

    long_ago = str(store.now() - mail.LI_QUIET - 60)
    store._db.execute("DELETE FROM mail_state WHERE key LIKE 'li_%'")
    store._db.commit()
    saved = notify.alert, mail._li_alerted, mail._owed, notify.AGAIN
    # No wait before the next try: notify.AGAIN's pace is test_bot's to check.
    notify.alert, mail._li_alerted, mail._owed, notify.AGAIN = alert, False, notify.Owed(), (0,)
    try:
        with linkedin_on():
            mail._li_arm()
            assert mail._li_quiet() is None, "switched on just now"
            mail_store.set_state(mail.LI_SINCE, long_ago)
            asyncio.run(mail._li_health())
            assert len(sent) == 1 and "LinkedIn" in sent[0], "from day one"
            up[0] = True
            asyncio.run(mail._li_health())
            assert len(sent) == 1, "not made again while it is owed"
            asyncio.run(mail._owed.tell())  # what the next cycle starts with
            asyncio.run(mail._li_health())
            asyncio.run(mail._owed.tell())
            assert len(sent) == 2 and sent[1] == sent[0], \
                "once per silence, but kept until an admin got it"
            assert any("LinkedIn молчит" in line for line in mail.MailSource().vitals())

            asyncio.run(mail._handle(li_letter(signed=False, alert="5800001"), 0, collecting([])))
            assert mail._li_quiet() is not None, "a refused letter does not end the silence"
            asyncio.run(mail._handle(li_letter(alert="5800001"), 0, collecting([])))
            asyncio.run(mail._li_health())
            assert mail._li_quiet() is None and mail._li_alerted is False, "a letter read ends it"

            # Off for weeks and on again: the letters that came meanwhile are
            # not a silence.
            mail_store.set_state(mail.LI_LAST, long_ago)
            mail_store.set_state(mail.LI_SINCE, long_ago)
            with linkedin_on(False):
                mail._li_arm()
            mail._li_arm()
            assert mail._li_quiet() is None
    finally:
        notify.alert, mail._li_alerted, mail._owed, notify.AGAIN = saved


def test_linkedin_block_it_cannot_place_is_read_alone():
    """A line LinkedIn adds above a title shifts every field by one. Guessed,
    two companies' jobs would merge under a role neither of them is, and that
    role would swallow the next one for a month."""
    promoted = (
        ("4610000001", "Promoted\nDevOps Engineer", "Acme", "Spain", ()),
        ("4610000002", "Promoted\nDevOps Engineer", "Globex", "Spain", ()),
        ("4610000003", "Integrations Lead", "Initech", "Remote", ()),
    )
    verdict, alert, posts = li_examine(li_letter(promoted, alert="5900001",
                                                 subject="“n8n”: Acme - DevOps Engineer"))
    assert verdict == "ok" and alert.shown == 3
    assert [p.external_id for p in posts] == ["4610000001", "4610000002", "4610000003"], \
        "not merged: nobody knows which line is the company"
    assert posts[0].text == "Promoted\nDevOps Engineer\nAcme\nSpain" and posts[0].author is None
    assert mail.linkedin.role_key(posts[0]) == "mail:linkedin:job:4610000001"
    assert posts[2].author == "Initech", "the usual three lines are read as before"

    # No head it knows: its lines land in the first block, which is then read
    # the same way rather than keyed under "22 new jobs match…".
    verdict, alert, posts = li_examine(li_letter(head="Your job alert for n8n\n22 new jobs match.",
                                                 alert="5900002"))
    assert verdict == "ok" and len(posts) == 4 and posts[0].author is None
    assert "Automation Engineer - Influencers" in posts[0].text


def test_linkedin_footer_never_reaches_the_feed_name():
    """Off an HTML part the head and the owner's name can share a line."""
    raw = li_letter(head="Your job alert for n8n in EU See all jobs on LinkedIn Ivan Petrov",
                    alert="5900003")
    _, alert, _ = li_examine(raw)
    assert alert.title == "LinkedIn · n8n · EU"


def test_linkedin_alert_keeps_its_name_through_a_letter_without_a_head():
    async def go(raw):
        with linkedin_on():
            await mail._handle(raw, 0, collecting([]))

    asyncio.run(go(li_letter(alert="5900004")))
    asyncio.run(go(li_letter((), head="", alert="5900004")))
    assert mail.MailSource().titles()["mail:li:5900004"] == "LinkedIn · n8n · European Union"


def test_linkedin_job_without_an_id_is_counted_and_journalled():
    jobs = (("4620000001", "Zapier Specialist", "NoIdCo", "Remote", ()),
            ("4620000002", "Make Specialist", "NoIdCo", "Remote", ()))
    raw = li_letter(jobs, alert="5900005").replace(
        b"/comm/jobs/view/4620000002/", b"/comm/jobs/redirect/")
    today = store.day()
    before = store.stats_between(today, today).get("mail:li:5900005", {})
    with linkedin_on():
        verdict = asyncio.run(mail._handle(raw, 0, collecting([])))
    assert verdict == "queued"
    after = store.stats_between(today, today)["mail:li:5900005"]
    assert after["rej:li_block"] - before.get("rej:li_block", 0) == 1
    row = journalled("mail:li:5900005", "<5900005.email_job_alert_digest_01.2@linkedin.com>")
    assert row["reason"] == "li_block"
