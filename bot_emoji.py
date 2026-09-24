"""Telegram custom emoji, in one place.

Every emoji the bot SAYS is turned into an animated icon from Mohsen's three
packs. Nothing is decorated at the call sites: `decorate()` runs once inside
`tg_api`, so a plain "✅" typed anywhere in 40k lines comes out as the icon and
there is no second style of writing a message to remember.

WHERE THE ICONS COME FROM, and why the order matters:

    TgAndroidIcons   first — Telegram's own Android icon set. Every glyph in it
                     carries `needs_repainting`, so Telegram tints it to the
                     surrounding TEXT colour: it follows the user's theme and
                     the whole bot reads as one product.
    ToastEmoji       next.
    IconsEmoji_JABA  last, for what the other two lack — these are full-colour.

`needs_repainting` has one sharp edge: a repainted 🔴 is drawn in the text
colour and STOPS BEING RED. Where colour carries the meaning (the 🟢/🟡/🔴
status dots) the table deliberately takes the full-colour JABA glyph instead,
and ⚪/⚫ are left as plain emoji rather than shipped as an ambiguous tinted
circle. A status light that is not lit is a broken feature, not a restyle.

FOUR THINGS MEASURED AGAINST THE REAL API, not read in a doc:

1. A custom emoji works in message TEXT and CAPTIONS only. Inline keyboard
   buttons are NOT parsed for HTML — a tag in a button caption is shown to the
   user as literal `<tg-emoji …>` text. `_sanitise_button_emoji` in tg_api
   reduces any that gets there, so a button caption is always plain text.
   A button gets its icon the other way, through `icon_custom_emoji_id`:
   `icon_for_button` below lifts the emoji a caption STARTS with out of the
   text and into that field, which is the same pack icon, animated, drawn
   before the label. Telegram only allows it while the bot's owner holds
   Premium, so `plain_icon` puts the glyph back into the caption on the
   retry described next.
2. A bad ID does not degrade — it fails the WHOLE message with
   `Bad Request: DOCUMENT_INVALID`. If a pack owner ever deletes their pack,
   every message carrying it would die, so tg_api resends once with the icons
   stripped. Decoration must never be able to mute the bot.
3. The 4096-character limit is measured on the FINAL text, not on the raw
   HTML — decoration is free, length-wise. (Verified: 6021 bytes of HTML
   carrying 3941 characters of text was accepted.)
4. Telegram silently caps a message at 100 custom-emoji entities and keeps the
   extras as their plain fallback. It does NOT sacrifice <b>/<code> to make
   room. MAX_PER_MESSAGE matches that cap so behaviour is ours, not a surprise.

Text inside <code>/<pre> is never decorated: those blocks exist to be copied
(translations, wallet addresses, «تغییر متن» output) and an entity inside one
would ride along into the clipboard.

Adding an ordinary icon: put the plain emoji in ICONS with an ID resolved
through getCustomEmojiStickers, and every message that already types that emoji
picks it up. Crypto logos are the exception: the AnimatedCryptoEmojis pack uses
the same 💰 fallback for every coin, so CRYPTO_ICONS names them explicitly and
wallet call sites use crypto_tag()/crypto_icon(). IDs live nowhere else — a
test enforces it. An emoji with no entry here is simply sent as itself, which
is why the tables only carry what the bot actually says rather than every glyph
in the source packs.
"""
import re

#: One switch. If a pack ever disappears, this turns the whole layer back into
#: ordinary emoji without touching a single message.
ENABLED = True

#: Telegram's own ceiling; past it the extras arrive as plain emoji anyway.
MAX_PER_MESSAGE = 100

#: plain emoji -> custom emoji id. Comments mark anything that is not an exact
#: match, or not from TgAndroidIcons.
ICONS = {
    # ── Status — the three the bot says most ──────────────────────────
    "✅": "5776375003280838798",
    "❌": "5778527486270770928",
    "⚠": "5881702736843511327",
    "❓": "5873121512445187130",
    "🚫": "5872829476143894491",
    "⛔": "5872829476143894491",   # nearest: 🚫
    # ── Assistant & text ──────────────────────────────────────────────
    "🤖": "5931415565955503486",
    "🧠": "5931415565955503486",   # nearest: 🤖
    "📝": "5886330010054168711",
    "✍": "5985774024968379294",   # nearest: 🖊
    "💬": "5886666250158870040",
    "🎙": "5897853622057700958",
    "🌐": "5879585266426973039",
    "📖": "5897850551156084824",
    "📚": "5897850551156084824",   # nearest: 📖
    # ── Money & wallet ────────────────────────────────────────────────
    "👛": "5769403330761593044",
    "🪙": "5992430854909989581",
    "💰": "5811989245761426317",
    "💵": "5967390100357648692",
    "💳": "5967548335542767952",
    "💎": "5963312935148195483",
    "💱": "5364066964727678118",   # IconsEmoji_JABA
    "🏦": "5456421728097943238",   # IconsEmoji_JABA
    "📈": "5776219138917668486",
    "📊": "5877485980901971030",
    "💸": "5967390100357648692",   # nearest: 💵
    "🧾": "5839323457015256759",   # nearest: 📄
    "📤": "5877540355187937244",
    "📥": "5877307202888273539",
    "🔑": "6005570495603282482",
    "🛡": "5926783847453692661",
    "🔒": "5832546462478635761",
    "🔓": "6034962180875490251",
    "🔐": "5832546462478635761",   # nearest: 🔒
    # ── Downloads & media ─────────────────────────────────────────────
    "🎬": "5882002216323125435",   # nearest: 🎥
    "🎞": "5775981206319402773",
    "🎵": "5891249688933305846",
    "🎧": "6007938409857815902",
    "🖼": "5888799736508454231",
    "🖥": "5318801600020509151",   # IconsEmoji_JABA
    "🔇": "5890838600433536921",
    # ── Files & storage ───────────────────────────────────────────────
    "📁": "5875206779196935950",
    "🗂": "5875462364110787088",
    "🗄": "5875462364110787088",   # nearest: 🗂
    "📄": "5839323457015256759",
    "📋": "5839323457015256759",   # nearest: 📄
    "📜": "5839323457015256759",   # nearest: 📄
    "📦": "5924720918826848520",
    "💾": "5884448719889240368",
    "🗑": "5879896690210639947",
    "🧹": "5845947563601041174",
    # ── Time & alerts ─────────────────────────────────────────────────
    "⏳": "5877613700344450910",   # nearest: ⏲
    "⏱": "5877613700344450910",   # nearest: ⏲
    "🕐": "5877613700344450910",   # nearest: ⏲
    "🕒": "5778605968208170641",
    "⏰": "5985616167740379273",
    "📅": "5967412305338568701",
    "📆": "5967412305338568701",   # nearest: 📅
    "🗓": "5967412305338568701",   # nearest: 📅
    "🔔": "5909201569898827582",
    "🚨": "5287388737498529298",   # IconsEmoji_JABA
    # ── People & access ───────────────────────────────────────────────
    "👤": "5771887475421090729",
    "👥": "5915556996215476302",
    "👑": "5807868868886009920",
    "🏆": "5961051261204696786",   # nearest: 🥇
    "⭐": "5958376256788502078",
    "❤": "5899833370052923106",
    "🥳": "5321529789016740670",   # IconsEmoji_JABA
    "💪": "5321494205212692799",   # IconsEmoji_JABA
    "👍": "5992199545151295755",
    "👎": "5994368422031397063",
    # ── Controls ──────────────────────────────────────────────────────
    "⚙": "5877260593903177342",
    "🔄": "5839200986022812209",
    "♻": "5839200986022812209",   # nearest: 🔄
    "🔁": "6005843436479975944",
    "🔎": "5874960879434338403",
    "🔍": "5321244246705989720",   # IconsEmoji_JABA
    "🔗": "5877465816030515018",
    "✏": "5879841310902324730",
    "➕": "5877219383691972108",
    "➖": "5390831560238839648",   # IconsEmoji_JABA
    "✖": "5363975280060812479",   # IconsEmoji_JABA
    "📌": "5908961403917570106",
    "🏷": "5854776233950188167",
    "🆕": "5886306834410640699",
    "🧪": "5897607722295103204",
    "🔧": "5988023995125993550",   # nearest: 🛠
    "🛠": "5988023995125993550",
    # ── Signals ───────────────────────────────────────────────────────
    "⚡": "5843553939672274145",
    "🔥": "6008118472066732010",
    "🎁": "6032937473162614352",
    "🐦": "5233634911096693865",   # IconsEmoji_JABA
    "🟢": "5332440771180116150",   # IconsEmoji_JABA
    "🟡": "5332345843812943191",   # IconsEmoji_JABA
    "🟠": "5332369556327383798",   # IconsEmoji_JABA
    "🔴": "5377620300965888937",   # IconsEmoji_JABA
    "➡": "5877468380125990242",
    # ── the rest ──────────────────────────────────────────────────────
    "🔋": "5778546461436284629",
    "🎛": "5875431869842985304",
    "🎉": "5994502837327892086",
    "↩": "5875082500023258804",   # nearest: ⬅
    "🤔": "5924719252379537729",
    "👁": "5960714428394507968",
    "🎂": "5864128984798730231",
    "👻": "5897962422169243693",
    "🫥": "5814652112600043672",
    "⌨": "5877396173135811032",
    "🗣": "5908864771448376860",
    "❄": "5985347654974967782",
    "🏠": "5967822972931542886",
    "💤": "5886366951067883092",
    "💼": "5967389567781703494",
    "📍": "5944940516754853337",
    "📎": "5877495434124988415",}

#: Coin/network logo -> (custom emoji id, readable plain fallback).
#:
#: All entries below were resolved from the exact pack Mohsen supplied:
#: https://t.me/addemoji/AnimatedCryptoEmojis. The pack assigns 💰 as the
#: Telegram fallback to every sticker, which cannot distinguish BTC from TON;
#: our fallback is therefore the symbol the wallet already used before the
#: premium icon layer. Aliases are kept separately so each document id appears
#: once and auditing the pack remains straightforward.
CRYPTO_ICONS = {
    "btc": ("5325660233295475057", "₿"),
    "eth": ("5327988852894215909", "⟠"),
    "usdt": ("5328138210381933279", "₮"),
    "usdc": ("5328198327039175240", "$"),
    "bnb": ("5328192215300712261", "🟡"),
    "sol": ("5328001724911203903", "◎"),
    "avax": ("5325601426603257249", "🔺"),
    "pol": ("5327836179691745456", "🟣"),
    "ton": ("5325942910863027525", "💎"),
    "trx": ("5328233472756560211", "🔻"),
    "ltc": ("5325560894996884846", "Ł"),
    "apt": ("5325877704669539957", "🅰"),
    "op": ("5325752871445080330", "🔴"),
    "arb": ("5328142062967597851", "🔵"),
}

_CRYPTO_ALIASES = {
    "bitcoin": "btc",
    "ethereum": "eth",
    "evm": "eth",
    "bsc": "bnb",
    "polygon": "pol",
    "avalanche": "avax",
    "arbitrum": "arb",
    "optimism": "op",
    # Base's native asset is ETH; the supplied pack has no Base logo.
    "base": "eth",
    "tron": "trx",
    "litecoin": "ltc",
    "solana": "sol",
    "aptos": "apt",
}

# U+FE0F (the "render as emoji" selector) is invisible and turns up in some
# copies of an emoji and not others, so every key is matched with it optional
# between and after each character. Longest first, so 1️⃣ never matches as 1.
_ICON_RE = re.compile("|".join(
    "️?".join(re.escape(ch) for ch in key) + "️?"
    for key in sorted(ICONS, key=len, reverse=True)))

#: The same table read backwards, for putting an icon back into a button
#: caption when Telegram refuses it. Several emoji can share one id (📋 borrows
#: 📄's icon); the first key wins, which is the glyph that icon actually draws.
_PLAIN_BY_ID = {}
for _plain, _id in ICONS.items():
    _PLAIN_BY_ID.setdefault(_id, _plain)
for _id, _plain in CRYPTO_ICONS.values():
    _PLAIN_BY_ID.setdefault(_id, _plain)

#: A caption's LEADING emoji — the one a button label conventionally opens
#: with ("👛 کیف‌پول"). Anchored, so an emoji in the middle of a label is left
#: where the author put it.
_LEADING_ICON_RE = re.compile(r"^\s*(?:" + _ICON_RE.pattern + r")\s*")

_TAG_RE = re.compile(r"<[^>]*>")
_CUSTOM_RE = re.compile(r'<tg-emoji\s+emoji-id="\d+">(.*?)</tg-emoji>', re.S)

#: Inside these, text is content to be copied — never decorate it.
_OPAQUE = ("code", "pre", "tg-emoji")


def _wrap(plain, emoji_id):
    return '<tg-emoji emoji-id="%s">%s</tg-emoji>' % (emoji_id, plain)


def _crypto_entry(key):
    """Return one named crypto-logo entry, accepting chain/symbol aliases."""
    name = str(key or "").strip().lower()
    name = _CRYPTO_ALIASES.get(name, name)
    return CRYPTO_ICONS.get(name)


def crypto_icon(key):
    """Custom emoji id for a wallet network/asset, or None when unavailable."""
    entry = _crypto_entry(key)
    return entry[0] if ENABLED and entry else None


def crypto_tag(key, fallback=None):
    """A crypto logo for HTML message text with a readable plain fallback.

    Buttons must use crypto_icon() through icon_custom_emoji_id instead; their
    captions are not HTML-parsed by Telegram.

    Telegram validates the text covered by a custom-emoji entity and rejects
    ordinary symbols such as ``•``, ``₿`` or ``$`` with
    ``ENTITY_TEXT_INVALID``.  Wallet callers use those symbols as their plain
    fallback, so keep that fallback for the no-custom-emoji path but put one
    real Unicode emoji inside the entity itself.  The custom emoji document is
    what Telegram renders; the inner glyph is only its compatibility shell.
    """
    entry = _crypto_entry(key)
    plain = str(fallback if fallback is not None
                else (entry[1] if entry else ""))
    if not ENABLED or not entry:
        return plain
    return _wrap("🪙", entry[0])


def _tag_name(tag):
    m = re.match(r"</?\s*([a-zA-Z-]+)", tag)
    return m.group(1).lower() if m else ""


def decorate(text):
    """Turn every emoji in an HTML message body into its pack icon.

    Skips the insides of tags, and the insides of <code>/<pre>/<tg-emoji>.
    Stops at MAX_PER_MESSAGE so the result matches what Telegram will do.
    """
    if not ENABLED or not text or "<tg-emoji" == text:
        return text
    budget = [MAX_PER_MESSAGE]

    def sub_segment(segment):
        if budget[0] <= 0 or not segment:
            return segment

        def one(m):
            if budget[0] <= 0:
                return m.group(0)
            found = m.group(0)
            emoji_id = ICONS.get(found) or ICONS.get(found.replace("️", ""))
            if not emoji_id:
                return found
            budget[0] -= 1
            return _wrap(found, emoji_id)

        return _ICON_RE.sub(one, segment)

    out = []
    pos = 0
    depth = 0
    for m in _TAG_RE.finditer(text):
        chunk = text[pos:m.start()]
        out.append(chunk if depth else sub_segment(chunk))
        tag = m.group(0)
        name = _tag_name(tag)
        if name in _OPAQUE and not tag.startswith("</") and not tag.endswith("/>"):
            depth += 1
        elif name in _OPAQUE and tag.startswith("</"):
            depth = max(0, depth - 1)
        out.append(tag)
        pos = m.end()
    tail = text[pos:]
    out.append(tail if depth else sub_segment(tail))
    return "".join(out)


def strip(text):
    """Replace every custom emoji with its plain fallback — the safety net
    behind rule 2, and the way to get a plain-text copy of a bot message."""
    if not text or "<tg-emoji" not in text:
        return text
    return _CUSTOM_RE.sub(lambda m: m.group(1), text)


def icon_for_button(text):
    """Split a button caption into (custom emoji id, the label without it).

    Returns (None, text) unchanged when the caption does not start with an
    emoji this table knows — and when the emoji IS the whole caption: a
    button's text may not be empty, and an icon cannot carry the label on its
    own. Pagination arrows («◀️», «▶️») stay exactly as they are for that
    reason.
    """
    if not ENABLED or not text:
        return None, text
    m = _LEADING_ICON_RE.match(text)
    if not m:
        return None, text
    label = text[m.end():].strip()
    if not label:
        return None, text
    found = m.group(0).strip()
    emoji_id = ICONS.get(found) or ICONS.get(found.replace("️", ""))
    return (emoji_id, label) if emoji_id else (None, text)


def plain_icon(emoji_id):
    """The plain emoji behind an icon id, or None — the way back."""
    return _PLAIN_BY_ID.get(str(emoji_id or ""))


def looks_like_custom_emoji_error(description):
    """Is this Telegram refusing a message BECAUSE of a custom emoji?"""
    d = str(description or "").upper()
    # A button ICON is the second way one enters a request, and it is gated on
    # the owner's Premium — so a refusal can also name the icon or the
    # subscription. The retry drops both kinds and keeps the message alive,
    # which is the right answer to all of them.
    return ("DOCUMENT_INVALID" in d
            or "CUSTOM_EMOJI" in d
            or "EMOJI_INVALID" in d
            or "ICON" in d
            or "PREMIUM" in d)
