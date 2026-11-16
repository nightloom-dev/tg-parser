# The source text

Stage 2 is the last call a model gets about an order: what it parsed is what
the card says.

Every order also keeps the message it was read from, whole, in `orders.text`.
The card links to it next to the client — `👤 @client · 📄 исходный текст` — as
a deep link into the bot, `/start text_<id>_<sig>`: the text arrives in the DM
of whoever tapped it, and that `/start` subscribes nobody.
The source link on the card goes to the chat, which is no help once the client
has deleted the post or to a reader who is not a member there. The text lives
as long as the order does; an order from before this was kept says so.

The link is signed — an HMAC of the order id keyed off `BOT_TOKEN` — because
order ids count up from one, and unsigned, every order still on disk would be
a loop away for anyone who can find the bot. Rotating the token retires the
links on old cards, which only live a week anyway. The bot learns its own
username for the link at startup and keeps retrying until Telegram answers, so
a `getMe` that failed once does not leave every card without it.
