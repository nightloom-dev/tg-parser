"""Show what the forums and LinkedIn actually send, read-only.

    set -a && . ./.env && set +a && uv run python scripts/mailprobe.py [count] [--all]
    # and write the new topics for replay, one line per letter on screen:
    uv run python scripts/mailprobe.py 300 --brief -o mail.jsonl
    uv run python scripts/replay.py run mail.jsonl
    # the letters themselves, for a new kind of letter to write a test from:
    uv run python scripts/mailprobe.py 20 --brief --save letters/

Opens the folder with EXAMINE and fetches with BODY.PEEK, so nothing is marked
read, moved or deleted — a human still reads this mailbox. For each of the last
few letters it prints the headers the adapter filters on, the verdict
`examine` gives it, and the post it would hand to the models, so the constants
at the top of src/tgparser/sources/mail/adapter.py can be checked against a real
message before the filter is trusted. `--all` prints every header instead, which is how to find a
header this adapter does not know about yet.

`-o` writes every post a letter becomes — a forum topic, or each role in a
LinkedIn alert — as a row replay.py reads, which is how a prompt change is
checked against real letters before it is deployed: nothing is claimed,
nothing is sent. LinkedIn letters are read as LinkedIn unless
MAIL_LINKEDIN=0, as in the bot; then they are `li_off`.

`--save DIR` writes each letter as it came, `<uid>.eml`. Those hold the
LinkedIn owner's name and live tokens in every link: they are for writing a
test from, never for the repository.

Needs MAIL_USER and MAIL_PASS in the environment, nothing else.
"""

import dataclasses
import email
import email.policy
import imaplib
import json
import os
import ssl
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# The verdict is a bonus: the adapter reads its settings at import, so a broken
# .env costs the verdicts and not the dump, which is the point of the script.
try:
    from src.tgparser.sources.mail import adapter as mail
except Exception as exc:  # noqa: BLE001 - any import failure is just less output
    mail = None
    print(f"note: no verdicts, the mail adapter did not import ({exc})\n")

HEADERS = (
    "Date", "From", "Subject", "Message-Id", "In-Reply-To", "References",
    "List-ID", "List-Archive", "List-Unsubscribe",
    "X-Discourse-Post-Id", "X-Discourse-Post-Number", "X-Discourse-Topic-Id",
    "X-Discourse-Category", "X-Discourse-Sender",
    "X-LinkedIn-Template", "Authentication-Results",
)


def main() -> int:
    args = sys.argv[1:]
    show_all, brief = "--all" in args, "--brief" in args
    out = None
    if "-o" in args:
        at = args.index("-o")
        if at + 1 >= len(args):
            print("-o needs a file to write to")
            return 2
        out = Path(args.pop(at + 1))
        args.pop(at)
    save = None
    if "--save" in args:
        at = args.index("--save")
        if at + 1 >= len(args):
            print("--save needs a directory to write to")
            return 2
        save = Path(args.pop(at + 1))
        args.pop(at)
        save.mkdir(parents=True, exist_ok=True)
    counts = [a for a in args if a.isdigit()]
    count = int(counts[0]) if counts else 5
    if out is not None and mail is None:
        print("-o needs the adapter to build the posts, and it did not import")
        return 2
    rows = []

    user, password = os.environ.get("MAIL_USER"), os.environ.get("MAIL_PASS")
    if not user or not password:
        print("set MAIL_USER and MAIL_PASS first (app password, never a real one)")
        return 2
    host = os.environ.get("MAIL_HOST", "imap.gmail.com")
    port = int(os.environ.get("MAIL_PORT", "993"))
    folder = os.environ.get("MAIL_FOLDER", "INBOX")

    # A verifying context, as the adapter's: imaplib's own checks no certificate.
    conn = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=60)
    try:
        conn.login(user, password)
        typ, _ = conn.select(folder, readonly=True)  # EXAMINE: no flag can change
        if typ != "OK":
            print(f"cannot open {folder}: {typ}")
            return 1
        typ, dat = conn.uid("SEARCH", None, "ALL")
        uids = sorted(int(x) for x in dat[0].split()) if typ == "OK" and dat[0] else []
        print(f"{folder}: {len(uids)} letters, showing the last {min(count, len(uids))}\n")

        for uid in uids[-count:]:
            typ, dat = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
            raw = next(
                (p[1] for p in dat if isinstance(p, tuple) and len(p) > 1), b""
            ) if typ == "OK" else b""
            if not raw:
                print(f"--- uid {uid}: nothing fetched ({typ})\n")
                continue
            if save is not None:
                (save / f"{uid}.eml").write_bytes(raw)
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            if mail is not None:
                verdict, feed, posts = mail.examine(raw)
                for post in posts:
                    # Every field but `raw`, which replay.py fills with the row.
                    rows.append({k: v for k, v in dataclasses.asdict(post).items() if k != "raw"})
                if brief:
                    title = (posts[0].raw["title"] if posts
                             else " ".join(str(msg.get("Subject", "")).split()))
                    if isinstance(feed, mail.linkedin.Alert):
                        # Jobs in the letter, of how many the alert found, and
                        # how many posts they made once roles were merged.
                        title = f"{feed.shown}/{feed.new or '?'} → {len(posts)}: {title}"
                    print(f"{uid:>7} {verdict:<11} {(feed.source if feed else '-'):<18} {title[:90]}")
                    continue

            print(f"--- uid {uid} " + "-" * 60)
            names = msg.keys() if show_all else HEADERS
            for name in names:
                for value in msg.get_all(name, []):
                    print(f"{name}: {' '.join(str(value).split())[:300]}")
            if mail is not None:
                print(f"\nverdict: {verdict}" + (f" · {feed.title} · {feed.source}" if feed else ""))
                for post in posts:
                    linked = isinstance(feed, mail.linkedin.Alert)
                    print(f"  key: {mail.linkedin.role_key(post) if linked else mail.topic_key(post)}")
                    print(f"  author: {post.author}")
                    print(f"  url: {post.url}")
                    print("  text, as the models get it:")
                    print("    " + "\n    ".join(post.text.splitlines()[:16]))
            else:
                body = msg.get_body(preferencelist=("plain",))
                if body is not None:
                    print("\nbody (raw, first 400 chars):")
                    print(str(body.get_content())[:400])
            print()
    finally:
        try:
            conn.logout()  # never close(): CLOSE is the command that expunges
        except (OSError, imaplib.IMAP4.error):
            pass
    if out is not None:
        with out.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"\nwrote {len(rows)} post(s) to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
