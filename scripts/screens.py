"""Every screen of the bot as a person sees it, for reading: the whole of
tests/test_ux.py's walk — setup, /settings, the commands, the cards, /me, the
owner's reports — written out as Markdown, a screen after a screen.

    uv run python scripts/screens.py            # to stdout
    uv run python scripts/screens.py -o screens.md
    uv run python scripts/screens.py --lang en  # as read in English

Read it before and after a change to a text or a screen: the checks hold the
screens to rules, and this is where they are read the way a user reads them.
It is safe to run with the production .env sourced: the walk happens in a
scratch database of its own with a placeholder bot token, and nothing is sent.
"""

import argparse
import os
import re
import sys
from pathlib import Path

# Forced, not defaulted: a shell that sourced .env carries the production
# database and the real token, and the walk is a session with a bot that must
# be neither. Every other setting goes the way test_pipeline.py drops it:
# Heleket's keys would have the walk open a real invoice.
_named = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", (
    Path(__file__).resolve().parent.parent / ".env.example").read_text(), re.M))
for _key in [k for k in os.environ if k in _named or k.startswith("MODEL_")
             or k.endswith(("_BASE_URL", "_API_KEY", "_TIMEOUT"))
             or k == "TG_DUMP_SESSION"]:
    os.environ.pop(_key)
os.environ.update(
    TG_API_ID="1", TG_API_HASH="x", TG_SESSION="", DB_PATH=":memory:", ADMIN_IDS="7",
    BOT_TOKEN="123456:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", LLM_API_KEY="x",
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.tgparser.core import store  # noqa: E402

store.connect()

from tests import test_ux  # noqa: E402

NOTE = (
    "Снято с настоящего диспетчера на тестовой базе (`tests/test_ux.py`). Текст — как его "
    "отдаёт бот: разметка Telegram (`<b>`, `<i>`, `<blockquote expandable>` — свёрнутая "
    "цитата). Кнопки — по рядам, как на телефоне; `↗` открывает ссылку. «Ответ на тап» — "
    "короткая всплывающая строка поверх чата или окно, которое закрывают кнопкой «OK»."
)


def written(shots: list) -> str:
    out = ["# Экраны бота", "", NOTE]
    part = None
    for n, shot in enumerate(shots, start=1):
        if shot.part != part:
            part = shot.part
            out += ["", f"## {part}"]
        out += ["", f"### {n}. {shot.name}", "", f"*Как попал:* {shot.how} · *{shot.kind}*"]
        if shot.toast is not None:
            kind = "окно с «OK»" if shot.alert else "всплывающая строка"
            out.append(f"*Ответ на тап ({kind}):* «{shot.toast}»" if shot.toast
                       else "*Ответ на тап:* пусто")
        if shot.text:
            lines = shot.text.count("\n") + 1
            out += [f"*{len(shot.text)} знаков, {lines} строк*", "", "```", shot.text, "```"]
        if shot.rows:
            rows = ["  ".join(f"[ {label} ]" + ("↗" if label in shot.links else "")
                              for label in row) for row in shot.rows]
            out += ["", "```", *rows, "```"]
    return "\n".join(out) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-o", "--out", help="write to this file rather than stdout")
    parser.add_argument("--lang", default="ru", help="the language of the walk: ru or en")
    opts = parser.parse_args()
    text = written(test_ux.walk(opts.lang))
    if opts.out:
        Path(opts.out).write_text(text, encoding="utf-8")
        print(f"{opts.out}: {len(test_ux.walk(opts.lang))} screens")
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
