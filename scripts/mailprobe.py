"""Show what the forums actually send, read-only.

    set -a && . ./.env && set +a && uv run python scripts/mailprobe.py [count] [--all]
    # and write the new topics for replay, one line per letter on screen:
    uv run python scripts/mailprobe.py 300 --brief -o mail.jsonl
    uv run python scripts/replay.py run mail.jsonl

Opens the folder with EXAMINE and fetches with BODY.PEEK, so nothing is marked
read, moved or deleted — a human still reads this mailbox. For each of the last
few letters it prints the headers the adapter filters on, the verdict
`examine` gives it, and the post it would hand to the models, so the constants
at the top of src/tgparser/sources/mail/adapter.py can be checked against a real
message before the filter is trusted. `--all` prints every header instead, which is how to find a
header this adapter does not know about yet.

`-o` writes every letter that passes the header filter as a post replay.py
reads, which is how a prompt change is checked against real forum topics
before it is deployed: nothing is claimed, nothing is sent.

Needs MAIL_USER and MAIL_PASS in the environment, nothing else.
"""

import email
import email.policy
import imaplib
import json
import os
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

    conn = imaplib.IMAP4_SSL(host, port, timeout=60)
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
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            if mail is not None:
                verdict, forum, post = mail.examine(raw)
                if post is not None:
                    rows.append({
                        "source": post.source, "external_id": post.external_id,
                        "text": post.text, "url": post.url, "author": post.author,
                        "created_at": post.created_at, "context": list(post.context),
                    })
                if brief:
                    title = post.raw["title"] if post else " ".join(str(msg.get("Subject", "")).split())
                    print(f"{uid:>7} {verdict:<11} {(forum.key if forum else '-'):<5} {title[:90]}")
                    continue

            print(f"--- uid {uid} " + "-" * 60)
            names = msg.keys() if show_all else HEADERS
            for name in names:
                for value in msg.get_all(name, []):
                    print(f"{name}: {' '.join(str(value).split())[:300]}")
            if mail is not None:
                print(f"\nverdict: {verdict}" + (f" · {forum.title}" if forum else ""))
                if post is not None:
                    print(f"  key: {mail.topic_key(post)}")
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
        print(f"\nwrote {len(rows)} new topic(s) to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
