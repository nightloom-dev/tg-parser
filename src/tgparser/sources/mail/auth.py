"""Who vouches for a letter: the receiving server's DKIM verdict.

Every header of a letter is its sender's to write — From, List-Id, a forum's
X-Discourse-* — so a letter is believed only when Gmail itself says that a
DKIM signature from the expected domain held. Gmail prepends its
Authentication-Results, so the top one is its own; any further down came with
the letter, and a forger can write anything there.

The header is parsed, not searched. Gmail copies text the sender chose into
it: the envelope sender into the SPF result's comment and `smtp.mailfrom`, the
upstream hops' claims into ARC's comment. A quoted local part may hold ";" and
spaces, and a ")" in one ends the comment it was copied into. So comments are
dropped and quoted strings kept whole before the header is split into results,
a header whose quotes or brackets do not balance is not believed, and only the
run of `dkim` results Gmail writes first is read: everything a sender can steer
comes after it.

It is read as it came off the wire, never as Python's email package decodes
it. Gmail echoes the selector and the identity of every signature it saw, a
failing one too, and the signer picks both: decoded, an RFC 2047 encoded word
in one became the ";" and the spaces it encodes, and a no-break space was a
space to `str.isspace()`, so a forger's own signature read as a `dkim=pass`
for any domain they wrote. Gmail writes its header in printable ASCII with no
encoded word, so one that holds either is not believed, and words are split at
the spaces and tabs it folds with, nothing else.
"""

import re
from email.message import EmailMessage

# The receiving server, whose Authentication-Results is the top one.
AUTHSERV = "mx.google.com"
# What a signer has to look like: a plain host name, nothing quoted around it.
# A domain named in a setting is held to the same.
DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
# All Gmail writes in its header: printable ASCII, folded with CRLF and a
# space or a tab. A byte outside it came from a sender (the parser keeps one
# as a lone surrogate), and so does an encoded word.
_WIRE = re.compile(r"[ -~\t\r\n]*")
_SPACE = " \t\r\n"


def _results(header: str) -> list[list[str]] | None:
    """The header as its results, each a list of words: split at every ";"
    and run of spaces outside a quoted string or a comment, the comments
    dropped. None when a quote or a bracket does not close."""
    results: list[list[str]] = [[]]
    word: list[str] = []
    depth = 0
    quoted = escaped = False

    def end_word() -> None:
        if word:
            results[-1].append("".join(word))
            word.clear()

    for ch in header:
        if escaped:
            escaped = False
            if not depth:
                word.append(ch)
        elif ch == "\\" and (quoted or depth):
            escaped = True
            if not depth:
                word.append(ch)
        elif quoted:
            word.append(ch)
            quoted = ch != '"'
        elif ch == "(":
            # Comments nest, and one is a space between words.
            depth += 1
            end_word()
        elif depth:
            depth -= ch == ")"
        elif ch == ")":
            return None
        elif ch == '"':
            quoted = True
            word.append(ch)
        elif ch == ";":
            end_word()
            results.append([])
        elif ch in _SPACE:
            end_word()
        else:
            word.append(ch)
    if quoted or depth:
        return None
    end_word()
    return results


def _signer(word: str) -> str:
    """The domain a `header.d=` or `header.i=` word names, or "" for any other
    word. An identity's local part is the signer's to choose; only what follows
    its last "@" is a domain."""
    for prop in ("header.d=", "header.i="):
        if word.startswith(prop):
            value = word[len(prop):].rpartition("@")[2]
            return value if DOMAIN.fullmatch(value) else ""
    return ""


def signers(msg: EmailMessage) -> list[str]:
    """Every domain Gmail found a valid DKIM signature by on this letter, in
    the order it lists them, each once. Empty when there is none, and when the
    top Authentication-Results is not Gmail's, holds what Gmail never writes,
    or cannot be read."""
    top = next((value for name, value in msg.raw_items()
                if name.lower() == "authentication-results"), "")
    # A header set through the API instead of parsed is an object that holds
    # the decoded text, not what came: only a check builds a letter that way.
    if type(top) is not str or "=?" in top or not _WIRE.fullmatch(top):
        return []
    results = _results(top.lower())
    if not results or results[0][:1] != [AUTHSERV]:
        return []
    domains: list[str] = []
    for words in results[1:]:
        if not words or not words[0].startswith("dkim="):
            # Gmail's dkim results come first; arc, spf and dmarc after them
            # carry the sender's own words, and are never read for this.
            break
        if words[0] != "dkim=pass":
            continue
        for word in words[1:]:
            if (signer := _signer(word)) and signer not in domains:
                domains.append(signer)
    return domains


def signed_by(msg: EmailMessage, *domains: str) -> bool:
    """Whether Gmail found a valid DKIM signature by one of `domains`, or by a
    domain under one of them, on this letter."""
    return any(signer == domain or signer.endswith("." + domain)
               for signer in signers(msg) for domain in domains)
