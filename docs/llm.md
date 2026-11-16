# Models, providers and outages

## Models and providers

A provider is any OpenAI-compatible endpoint: `<NAME>_BASE_URL`,
`<NAME>_API_KEY` and `<NAME>_TIMEOUT`. Any name works once both its base URL and
its key are set — both, so a stray `ANTHROPIC_BASE_URL` another tool exported
does not make `anthropic:` a provider — and three need only the key:

| Name | Base URL | Key | Timeout |
|---|---|---|---|
| `nim` | `https://integrate.api.nvidia.com/v1` (NVIDIA NIM, free models) | `NIM_API_KEY` | `NIM_TIMEOUT`, 40 s |
| `openrouter` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` | `OPENROUTER_TIMEOUT`, `LLM_TIMEOUT` |
| `llm` | `LLM_BASE_URL` | `LLM_API_KEY` | `LLM_TIMEOUT`, 120 s |

Each `MODEL_*` is a chain of `provider:model` words, most preferred first:

```
MODEL_CHEAP=nim:<free model> openrouter:<free model>:free openrouter:openai/gpt-4o-mini
MODEL_SMART=nim:<free model> openrouter:<free model>:free openrouter:openai/gpt-4o
```

**The last model is the reserve** — the stable, paid one. A word with no known
provider in front is a model on `LLM_BASE_URL`, so a single bare name is exactly
what it always was, and a model's own colon (`qwen/qwen3.8-27b:free`) is never
read as a provider. A key is required for every provider a running chain uses,
and nothing else: a chain with no model, a model after `nim:` missing, or one
model twice stops the start. So does a word that was surely meant for a
provider that does not exist — `groq:…` with only one of `GROQ_BASE_URL` and
`GROQ_API_KEY` set, or a typo like `nmi:org/model` — which would otherwise go to
`LLM_BASE_URL` as a model name and fail there on every call. A local tag like
`llama3:8b` is still a model, and `llm:nim:x` asks for one called `nim:x` on
purpose.

A call goes to the first model in the chain that can take it:

* **A free model that fails is gone around at once.** A 429, a 5xx, a
  timeout, a dropped connection, a 401/403 or a 404 from it, and the same call
  goes to the next model in the same second. The one that failed is paused for
  everybody the way a lone model always was — its `Retry-After` or reset, or
  `LLM_RETRY_MIN` doubling to `LLM_RETRY_MAX` — so while it rests nobody asks it,
  and nothing waits: the next one takes the traffic. Once it is due, one call
  goes to see whether it is back, and the others go on to the next model
  rather than line up behind that probe. When it answers, the traffic is its
  again.
* **A free model that is up and refuses everything** — one that takes no
  system role, or never answers in JSON — is set aside after three such
  requests in a row, like a model that is down: paused, shown in `/status`,
  probed at the same pace, and counted towards the stretch on the reserve
  below. Otherwise the reserve would pay for every call and nobody would hear.
* **Two free models in front of the reserve** share the load that way on their
  own: while the first rests after a 429, the second carries it, and the paid
  model is asked only when both are out.
* **A refusal of one request** — a 400, a context too long, a moderation 403 —
  sends that request to the next model and pauses nobody; if the next is on a
  short pause, the request waits for one try of it rather than give up. **An
  answer with no JSON** sends the retry to the next model too: at temperature 0
  a model that could not do it once will not the second time.
* **A retired model** — NIM answers 410 for one, before it even looks at the
  key — is rested for `LLM_RETRY_MAX` at once, and the admins hear about it
  right away, as they do about a 401 or 404 on a model the chain went around:
  none of those pass by themselves.
* **Every model down** — the free ones limited and the reserve out of credits —
  and the chain behaves as a lone model does below: the call waits, the posts
  wait in the queue, and the admins hear that none of the models answers. A
  waiting call goes to whichever model is back first: the reserve's credits
  topped up while the free model is still limited is enough.

Some NIM models refuse `response_format` with a 400; such a model is asked
again without it, and from then on never with. A reasoning model's
`<think>…</think>` is cut before the answer is read.

The score, the vacancy check and the draft are waited for, `SCORE_TIMEOUT` and
`REPLY_TIMEOUT`, and for them the chain is raced rather than walked: a model
that has not answered in `LLM_HEDGE_AFTER` seconds (5) is left to go on, the
next one is asked as well, and the first answer that reads wins — the calls
still out are called off, which pauses nobody. The same score takes a free NIM
model three seconds in the morning and a minute in the evening: asked one at a
time, the first model to hang spent the whole budget while the next, idle,
would have answered in four, and cutting each short instead would lose the
slow ones that work. An answer with no JSON in a race is one more refusal; the
models still thinking go on. Half of the budget is kept for the reserve: it
joins the race the moment the free half is over, and before that only once no
free model is left with the request. A reserve that is down — out of credits,
say — keeps nothing, and the free models have the whole budget.
`LLM_HEDGE_AFTER=0` asks one model at a time, as before: a free one is then cut
short at half the budget, and that time-out only sends the call on — it does
not pause the model.

**What it costs.** While the reserve alone answers — every model in front of it
down — for longer than `LLM_FALLBACK_ALERT_AFTER` (30 minutes), the admins get
one 🟡 message: the free models are out, and this is being billed. One more
when a free model answers again. Put a spending limit on the OpenRouter key as
well: over it, OpenRouter answers 403, and the chain waits instead of paying.
`/stats`, the recap and `/llm` show the reserve's share of the answers. A race
spends free requests: one score can be out with every free model at once, and
a provider counts the calls called off against its limits all the same.

## When the provider dies

Nothing is lost to it. A post is claimed and written to the `pending` table in
one transaction the moment a source hands it over, and it leaves that table
only with a verdict, or with its card sent. The table is the queue: a restart
reads whatever is left in it — a post stage 1 already let through goes
straight to stage 2, and one that had already become an order gets its card
finished, skipping any chat that already has it. A source never waits on the
models to hand a post over.

Everything below is about a model with nothing left behind it: a lone model,
or the last of a chain whose others are down too. A model with another behind
it is gone around instead (see [models and providers](#models-and-providers)).

**An account-wide outage is waited out.** A rate limit (429), no credits
(402), a dead key (401), a key or budget over its limit (a 403 without
moderation metadata) or a retired model (410) pauses the calls to that model
instead of failing them.
The pause is per model, because limits are: a free model's daily cap does not
hold up the paid one the score runs on. One call at a time goes out to see
whether it is back, `LLM_RETRY_MIN` seconds later (default 15), doubling up to
`LLM_RETRY_MAX` (default 600). When the provider names its reset —
`Retry-After`, or OpenRouter's `X-RateLimit-Reset` in the error body — that
moment is waited out instead, but the model is still asked every
`LLM_RETRY_MAX` seconds, so credits bought mid-way are picked up within
minutes. New posts keep arriving and wait in the queue; once the model
answers, the backlog is read oldest first.

**Anything else sets the post aside, and evidence decides whose fault it
was.** A 5xx, 404, 408, a timeout or a dropped connection (after three in a
row), a refusal such as a 400 or a moderation 403, an answer with no JSON,
an empty answer, or an object without the keys asked for — none of them is a
verdict. The post goes back to the queue with a `not_before`, and its
stage-2 slot is free for the others meanwhile. What happens next depends on
whether the same model answered other posts since this one last failed:

* **Nobody was answered:** the model is down, whatever the error said. Nothing
  counts against the post; it is tried again in `LLM_RETRY_MIN`, doubling to
  `LLM_RETRY_MAX`, for as long as that lasts.
* **Others were answered:** it is this post — a strike. After three, a post
  still at stage 1 goes to stage 2 on its own, like any batch stage 1 cannot
  read; a post at stage 2 is counted `unparsed`, logged with its link, and
  from then on tried every 6 hours, because on a bad day a provider fails at
  random and a post that was only unlucky still gets read.

A card Telegram would not take is set aside the same way and sent on the next
try. The only place a queued post is ever given up is the retention sweep, a
week after it arrived, with an error in the log. Stage 1 also keeps its old
fallback: a batch whose answer is refused or unreadable three times goes
through to stage 2 whole. The draft, the score and the vacancy check give up
after `LLM_JSON_ATTEMPTS`, as before: a card is waiting on them, and goes out
without them — without its score or its check, to private chats only.

A single request may take `LLM_TIMEOUT` seconds (default 120), or its
provider's own `<NAME>_TIMEOUT`; the SDK's own retries are off, so the rules
above are the only ones. `/status` shows, per model, whether it is failing or
paused, and the queue depth; `/llm` the details.

After `LLM_ALERT_AFTER` consecutive failed requests to a model (default 3) the
admins get a DM with the error text, the model, what happens meanwhile — the
posts wait, or the cards go out without a score and a draft, and so only to
private chats — how many posts
are queued and, when the provider said, when its limit resets. On a chain it
comes only when no model of it is left to answer, and names each of them with
its last error. It is repeated every `LLM_ALERT_EVERY` seconds (default 1800)
while it lasts, and once more when a model of it answers again. A chain that
goes out again within `LLM_ALERT_EVERY` of its last alert — a free model
flapping in front of a reserve that is down all day — is not a new one. Alerts never
reach a bound topic, and a failed alert is logged rather than raised.
