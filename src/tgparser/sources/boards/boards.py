"""Which job boards this source knows how to read.

Each one publishes its listings in a form it hands to anyone — an RSS feed, a
public JSON API, an API behind a free key — and its own terms allow reading it
with a script, on conditions this list keeps: a link back to the listing the
board names, the board named as the source (its label, on every card), no more
reads than it asks for (`every`). A board whose terms forbid scripts is not
here and is never added: see docs/boards.md for the ones turned down and why.

`BOARDS` picks which of them are read. Adding one is an entry below, a reader
for its form in feeds.py if none fits, and its key there — nothing in the
adapter names a board, and a check in the self-test holds it to that.
"""

from dataclasses import dataclass

DAY = 86400


@dataclass(frozen=True, slots=True)
class Board:
    #: The feed is `boards:<key>` and BOARDS names it by this. Never renamed:
    #: a new key is a new feed, and its statistics start over from nothing.
    key: str
    #: The board's own name. The card says where a listing came from with it,
    #: which is the credit Remote OK, Remotive and Hashtag Web3 ask for.
    label: str
    #: What is read: the feed or the API endpoint.
    url: str
    #: Which reader in feeds.py turns the answer into listings.
    form: str
    #: The board's front page, for /list.
    site: str
    #: The least time between two reads, in seconds, when the board asks for
    #: fewer reads than BOARDS_INTERVAL makes, or a read is heavy. 0: none.
    every: int = 0
    #: How long the board holds a listing back after it went up, dated when it
    #: went up: it is that old when it is first shown. BOARDS_MAX_AGE has to
    #: cover it and an interval on top, or the board's every listing is too old.
    lag: int = 0
    #: How long the board may go without a listing new to it before the admins
    #: are told. A feed that stopped being updated answers 200 all the same —
    #: remote3.co's had stood still for three months when it was looked at.
    quiet: int = 3 * DAY
    #: The setting that holds the key the board's API takes, when it takes one.
    #: The key goes in the query and never in a log.
    token: str = ""


BOARDS = (
    # A public JSON API: the latest ~100 listings with their full text, one to
    # six new a day, mostly remote development and design. Its terms: a link to
    # the listing on remoteok.com and the name Remote OK as the source. ~640 KB
    # an answer and no validators to ask whether it changed, so half-hourly.
    Board(
        key="remoteok",
        label="Remote OK",
        url="https://remoteok.com/api",
        form="remoteok",
        site="https://remoteok.com",
        every=1800,
        quiet=7 * DAY,
    ),
    # An RSS feed of the latest 100 listings, ~80 a day, gathered from the
    # hiring pages of crypto and fintech companies. Its terms allow reading by
    # program with the board credited and a deep link, at most 120 requests a
    # minute, under an honest User-Agent. The CDN keeps the feed for an hour.
    Board(
        key="hashtagweb3",
        label="Hashtag Web3",
        url="https://hashtagweb3.com/jobs/feed.xml",
        form="rss",
        site="https://hashtagweb3.com",
        quiet=2 * DAY,
    ),
    # The JSON API behind web3.career, with a free key from
    # web3.career/web3-jobs-api: the latest 100 listings. Its terms: the link is
    # the listing's `apply_url`, left exactly as it comes, and the key stays
    # private. There is no feed to read without the key.
    Board(
        key="web3career",
        label="web3.career",
        url="https://web3.career/api/v1",
        form="web3career",
        site="https://web3.career",
        quiet=2 * DAY,
        token="WEB3CAREER_TOKEN",
    ),
    # crypto.jobs is the same board under another name. The RSS feed is the
    # latest 100 listings with their full text and no dates; the link is the
    # listing's canonical URL on cryptojobslist.com, as its API's terms ask.
    Board(
        key="cryptojobslist",
        label="CryptoJobsList",
        url="https://api.cryptojobslist.com/jobs.rss",
        form="rss",
        site="https://cryptojobslist.com",
    ),
    # RSS of what the public API serves: a handful of listings a week, every
    # field of work, held back 24 hours after they go up on the site. Its terms:
    # a link back, Remotive named as the source, and no more than four reads a
    # day — the data changes no faster than that.
    Board(
        key="remotive",
        label="Remotive",
        url="https://remotive.com/remote-jobs/feed",
        form="rss",
        site="https://remotive.com",
        every=6 * 3600,
        lag=DAY,
        quiet=14 * DAY,
    ),
)
