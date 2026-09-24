"""Capability, quota and tier aware Gemini model intelligence.

This module is deliberately pure: no network, no database, no secrets, no
clock beyond what the caller passes in.  It answers four questions that the
router used to answer with hand-maintained per-feature ladders:

  1. What can each model actually do, and at what published rate limit,
     separately for a free project and for the one paid project?
  2. What kind of work is this request?
  3. Given that work, which models should be tried, in what order, and on
     which key tier?
  4. If the request is too large for one call, how should it be split across
     independent projects so no single key absorbs the whole cost?

The quota numbers come from the owner's own AI Studio dashboards (a free
project and the single prepaid project).  They are recorded here verbatim so
that routing decisions and the admin screen agree on one source of truth.
`UNLIMITED` means the dashboard displayed no daily ceiling; it is not a
promise of unmetered capacity, and paid rows are rate limits, never free
allowances.
"""
from __future__ import annotations

import math
import re

UNLIMITED = None

# Task kinds.  These are capability classes, not product features: several
# product features (qa, weekly, relations) map onto the same kind depending on
# what the individual request actually needs.
TRANSLATE = "translate"
TRANSCRIBE = "transcribe"
CHAT_SIMPLE = "chat_simple"
CHAT_COMPLEX = "chat_complex"
REASONING = "reasoning"
SEARCH = "search"
AGENTIC = "agentic"
CODE = "code"
VISION = "vision"
BULK = "bulk"
DEEP_RESEARCH = "deep_research"
SUMMARIZE = "summarize"

TASK_KINDS = (
    TRANSLATE, TRANSCRIBE, CHAT_SIMPLE, CHAT_COMPLEX, REASONING, SEARCH,
    AGENTIC, CODE, VISION, BULK, DEEP_RESEARCH, SUMMARIZE,
)

TASK_LABELS_FA = {
    TRANSLATE: "ترجمه",
    TRANSCRIBE: "تبدیل صوت به متن",
    CHAT_SIMPLE: "پرسش ساده",
    CHAT_COMPLEX: "پرسش پیچیده",
    REASONING: "استدلال عمیق",
    SEARCH: "جست‌وجوی وب",
    AGENTIC: "کار عاملی و سرور",
    CODE: "کد و پیکربندی",
    VISION: "تحلیل تصویر",
    BULK: "پردازش انبوه",
    DEEP_RESEARCH: "پژوهش عمیق",
    SUMMARIZE: "خلاصه‌سازی",
}


def _limits(rpm, tpm, rpd):
    return {"rpm": rpm, "tpm": tpm, "rpd": rpd}


# ---------------------------------------------------------------------------
# Model registry
# ---------------------------------------------------------------------------
# `free`/`paid`   published RPM / TPM / RPD for one project of that tier.
#                 rpd == 0 means the model is not callable on that tier at all.
# `skills`        task kinds this model is a good primary choice for.
# `quality`       relative answer quality for ranking within a skill (0-100).
# `search_rpd`    Google Search grounding daily allowance per tier.  The free
#                 projects show 0 for the whole Gemini 3 family, so grounded
#                 search on a free key must use a Gemini 2.x model.
# `modalities`    accepted input kinds beyond plain text.
MODEL_CATALOG = {
    # ---- Gemini 3.8 / 3.7 Flash: newest, and measurably the quickest -------
    # Added 2026-09-04 after a live probe over five projects: a one-word
    # answer took 3.2s on 3.8-flash and 4.0s on 3.7-flash against 17.8s on
    # 3.6-flash, which was leading nearly every ladder.  Same free-tier quota
    # shape as the rest of the Flash family (20 requests a day per project).
    "gemini-3.8-flash": {
        "label": "Gemini 3.8 Flash",
        "family": "gemini-3",
        "free": _limits(5, 250_000, 20),
        "paid": _limits(1_000, 2_000_000, 10_000),
        "skills": frozenset({CHAT_COMPLEX, CHAT_SIMPLE, REASONING, SUMMARIZE,
                             VISION, TRANSCRIBE, CODE, AGENTIC, SEARCH,
                             TRANSLATE}),
        "quality": 95,
        "search_rpd": {"free": 1_500, "paid": 1_500},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    "gemini-3.7-flash": {
        "label": "Gemini 3.7 Flash",
        "family": "gemini-3",
        "free": _limits(5, 250_000, 20),
        "paid": _limits(1_000, 2_000_000, 10_000),
        "skills": frozenset({CHAT_COMPLEX, CHAT_SIMPLE, REASONING, SUMMARIZE,
                             VISION, TRANSCRIBE, CODE, AGENTIC, SEARCH,
                             TRANSLATE}),
        "quality": 94,
        "search_rpd": {"free": 1_500, "paid": 1_500},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    # ---- Gemini 3.6 / 3.5 Flash: best general free-tier quality, 20 RPD ----
    "gemini-3.6-flash": {
        "label": "Gemini 3.6 Flash",
        "family": "gemini-3",
        "free": _limits(5, 250_000, 20),
        "paid": _limits(1_000, 2_000_000, 10_000),
        "skills": frozenset({CHAT_COMPLEX, REASONING, SUMMARIZE, VISION,
                             TRANSCRIBE, CODE, AGENTIC, SEARCH}),
        "quality": 92,
        # Verified live: Gemini 3 flash performs grounded Google Search on the
        # free tier.  Per-request volume is bounded by the model's own 20 RPD.
        "search_rpd": {"free": 1_500, "paid": 1_500},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    "gemini-3.5-flash": {
        "label": "Gemini 3.5 Flash",
        "family": "gemini-3",
        "free": _limits(5, 250_000, 20),
        "paid": _limits(1_000, 2_000_000, 10_000),
        "skills": frozenset({CHAT_COMPLEX, REASONING, SUMMARIZE, VISION,
                             TRANSCRIBE, CODE, SEARCH}),
        "quality": 89,
        "search_rpd": {"free": 1_500, "paid": 1_500},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    "gemini-3-flash-preview": {
        "label": "Gemini 3 Flash",
        "family": "gemini-3",
        "free": _limits(5, 250_000, 20),
        "paid": _limits(1_000, 2_000_000, 10_000),
        "skills": frozenset({CHAT_COMPLEX, SUMMARIZE, VISION, TRANSCRIBE,
                             SEARCH}),
        "quality": 84,
        "search_rpd": {"free": 1_500, "paid": 1_500},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    # ---- Flash-Lite: the free tier's real workhorse at 500 RPD ------------
    "gemini-3.5-flash-lite": {
        "label": "Gemini 3.5 Flash Lite",
        "family": "gemini-3",
        "free": _limits(15, 250_000, 500),
        "paid": _limits(4_000, 4_000_000, 150_000),
        "skills": frozenset({TRANSLATE, CHAT_SIMPLE, BULK, SUMMARIZE, VISION,
                             SEARCH}),
        "quality": 76,
        "search_rpd": {"free": 1_500, "paid": 1_500},
        "modalities": frozenset({"text", "image", "video"}),
        "tools": True,
    },
    "gemini-3.1-flash-lite": {
        "label": "Gemini 3.1 Flash Lite",
        "family": "gemini-3",
        "free": _limits(15, 250_000, 500),
        "paid": _limits(4_000, 4_000_000, 150_000),
        "skills": frozenset({TRANSLATE, CHAT_SIMPLE, BULK, SUMMARIZE, SEARCH}),
        "quality": 72,
        "search_rpd": {"free": 1_500, "paid": 1_500},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    # ---- Gemini 3 Pro: paid-only reasoning ceiling ------------------------
    "gemini-3.1-pro-preview": {
        "label": "Gemini 3.1 Pro",
        "family": "gemini-3",
        "free": _limits(0, 0, 0),
        "paid": _limits(25, 2_000_000, 250),
        "skills": frozenset({REASONING, CHAT_COMPLEX, CODE, DEEP_RESEARCH,
                             AGENTIC, VISION}),
        "quality": 98,
        "search_rpd": {"free": 0, "paid": 1_500},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    # ---- Antigravity: high RPM/RPD agentic model, generous on free --------
    # 60 RPM and 100 RPD per free project with a 100K TPM ceiling makes this
    # the only free model that can sustain a long tool-calling loop.
    "antigravity-preview-05-2026": {
        "label": "Antigravity",
        "family": "antigravity",
        "free": _limits(60, 100_000, 100),
        "paid": _limits(30, 200_000, 1_000),
        "skills": frozenset({AGENTIC, CODE, CHAT_COMPLEX, REASONING}),
        "quality": 88,
        "search_rpd": {"free": 0, "paid": 0},
        "modalities": frozenset({"text", "image"}),
        "tools": True,
    },
    # ---- Gemini 2.x: the ONLY free path to grounded Google Search ---------
    "gemini-2.5-flash": {
        "label": "Gemini 2.5 Flash",
        "family": "gemini-2.5",
        "free": _limits(5, 250_000, 20),
        "paid": _limits(1_000, 1_000_000, 10_000),
        "skills": frozenset({SEARCH, CHAT_COMPLEX, SUMMARIZE, VISION}),
        "quality": 70,
        "search_rpd": {"free": 1_500, "paid": UNLIMITED},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    "gemini-2.5-flash-lite": {
        "label": "Gemini 2.5 Flash Lite",
        "family": "gemini-2.5",
        "free": _limits(10, 250_000, 20),
        "paid": _limits(4_000, 4_000_000, UNLIMITED),
        "skills": frozenset({SEARCH, CHAT_SIMPLE, BULK, TRANSLATE}),
        "quality": 60,
        "search_rpd": {"free": 1_500, "paid": UNLIMITED},
        "modalities": frozenset({"text", "image", "video"}),
        "tools": True,
    },
    "gemini-2.5-pro": {
        "label": "Gemini 2.5 Pro",
        "family": "gemini-2.5",
        "free": _limits(0, 0, 0),
        "paid": _limits(150, 2_000_000, 1_000),
        "skills": frozenset({REASONING, SEARCH, CODE, DEEP_RESEARCH}),
        "quality": 86,
        "search_rpd": {"free": 0, "paid": UNLIMITED},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    "gemini-2.0-flash": {
        "label": "Gemini 2 Flash",
        "family": "gemini-2",
        "free": _limits(0, 0, 0),
        "paid": _limits(2_000, 4_000_000, UNLIMITED),
        "skills": frozenset({SEARCH, CHAT_SIMPLE, BULK}),
        "quality": 52,
        "search_rpd": {"free": 1_500, "paid": UNLIMITED},
        "modalities": frozenset({"text", "image", "audio", "video"}),
        "tools": True,
    },
    "gemini-2.0-flash-lite": {
        "label": "Gemini 2 Flash Lite",
        "family": "gemini-2",
        "free": _limits(0, 0, 0),
        "paid": _limits(4_000, 4_000_000, UNLIMITED),
        "skills": frozenset({BULK, CHAT_SIMPLE}),
        "quality": 45,
        "search_rpd": {"free": 0, "paid": UNLIMITED},
        "modalities": frozenset({"text", "image", "video"}),
        "tools": True,
    },
    # ---- Deep research and computer use: paid only ------------------------
    "deep-research-pro-preview-12-2025": {
        "label": "Deep Research Pro",
        "family": "deep-research",
        "free": _limits(0, 0, 0),
        "paid": _limits(1, 500_000, 1_440),
        "skills": frozenset({DEEP_RESEARCH, SEARCH}),
        "quality": 95,
        "search_rpd": {"free": 500, "paid": UNLIMITED},
        "modalities": frozenset({"text"}),
        "tools": True,
    },
    "gemini-2.5-computer-use-preview-10-2025": {
        "label": "Computer Use",
        "family": "gemini-2.5",
        "free": _limits(0, 0, 0),
        "paid": _limits(150, 2_000_000, 10_000),
        "skills": frozenset({AGENTIC}),
        "quality": 65,
        "search_rpd": {"free": 500, "paid": UNLIMITED},
        "modalities": frozenset({"text", "image"}),
        "tools": True,
    },
    # ---- Gemma: open models, same generous limits on both tiers -----------
    "gemma-4-31b-it": {
        "label": "Gemma 4 31B",
        "family": "gemma",
        "free": _limits(30, 16_000, 14_400),
        "paid": _limits(30, 16_000, 14_400),
        "skills": frozenset({BULK, CHAT_SIMPLE, TRANSLATE}),
        "quality": 48,
        "search_rpd": {"free": 0, "paid": 0},
        "modalities": frozenset({"text"}),
        "tools": False,
    },
    "gemma-4-26b-a4b-it": {
        "label": "Gemma 4 26B",
        "family": "gemma",
        "free": _limits(30, 16_000, 14_400),
        "paid": _limits(30, 16_000, 14_400),
        "skills": frozenset({BULK, CHAT_SIMPLE}),
        "quality": 44,
        "search_rpd": {"free": 0, "paid": 0},
        "modalities": frozenset({"text"}),
        "tools": False,
    },
}

# Alias resource names that resolve to a concrete catalogued model.
MODEL_ALIASES = {
    "gemini-flash-latest": "gemini-3.6-flash",
    "gemini-flash-lite-latest": "gemini-3.5-flash-lite",
    "gemini-pro-latest": "gemini-3.1-pro-preview",
    "gemini-2.0-flash-001": "gemini-2.0-flash",
    "gemini-2.0-flash-lite-001": "gemini-2.0-flash-lite",
    "gemini-3.1-flash-lite-preview": "gemini-3.1-flash-lite",
    "gemini-3.1-pro-preview-customtools": "gemini-3.1-pro-preview",
    "nano-banana-pro-preview": "gemini-3-pro-image-preview",
}

# Models that exist in models.list but must never be selected for text
# generation: image, speech, music, video and embedding endpoints.
NON_TEXT_PATTERNS = (
    "-image", "-tts", "imagen", "veo-", "lyria", "embedding", "nano-banana",
)

# Models that are NOT plain generateContent text models, or that need an
# execution path this deployment does not implement (Antigravity's agentic
# loop, the deep-research pipeline, computer use).  They are never *assumed*
# available: they are routed to only when models.list actually returns them,
# so the bot never claims to use a model whose real capability it cannot
# invoke.  Antigravity in particular used to be a hard first choice for code
# and agentic work even though every request still went through ordinary
# generateContent — that fake routing is what this set removes.
REQUIRES_DISCOVERY = frozenset({
    "antigravity-preview-05-2026",
    "deep-research-pro-preview-12-2025",
    "gemini-2.5-computer-use-preview-10-2025",
})

# Models the provider has retired for this account: they still appear in
# models.list but every call returns 404 "no longer available to new users".
# They are never routed to (they remain in the catalog only so historical
# usage can still be described).  Verified live: the whole Gemini 2.x/2.0 line
# is retired for this project, while the Gemini 3 family — including grounded
# Google Search — works on the free tier.
RETIRED = frozenset({
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
    "gemini-2.5-computer-use-preview-10-2025",
})


def canonical_model(name):
    """Resolve an alias to its catalogued model id, or return the input."""
    model = str(name or "").strip().lower()
    if model.startswith("models/"):
        model = model[7:]
    return MODEL_ALIASES.get(model, model)


def is_text_model(name):
    model = canonical_model(name)
    if model in MODEL_CATALOG:
        return True
    return not any(token in model for token in NON_TEXT_PATTERNS)


def model_info(name):
    """Registry entry for a model, or None when it is not catalogued."""
    return MODEL_CATALOG.get(canonical_model(name))


def tier_limits(model, tier):
    """Published (rpm, tpm, rpd) for one model on 'free' or 'paid'.

    Returns (None, None, None) for an uncatalogued model so the caller keeps
    its existing behaviour instead of inventing a ceiling.
    """
    info = model_info(model)
    if not info:
        return (None, None, None)
    limits = info["paid"] if tier == "paid" else info["free"]
    return (limits["rpm"], limits["tpm"], limits["rpd"])


def model_supports_tier(model, tier):
    """False when the published daily quota for this tier is exactly zero."""
    info = model_info(model)
    if not info:
        return True
    limits = info["paid"] if tier == "paid" else info["free"]
    return not (limits["rpd"] == 0 or limits["rpm"] == 0)


def search_allowance(model, tier):
    """Grounded-Search daily allowance; 0 means Search is unusable here."""
    info = model_info(model)
    if not info:
        return 0
    return info["search_rpd"].get("paid" if tier == "paid" else "free", 0)


# ---------------------------------------------------------------------------
# Task classification
# ---------------------------------------------------------------------------
# Persian and English cues.  Classification is intentionally conservative:
# when nothing matches, the caller's product feature decides.
_SEARCH_CUES = (
    "سرچ", "جست‌وجو", "جستجو", "گوگل", "اینترنت", "آخرین خبر", "خبر",
    "قیمت روز", "امروز چه", "چه خبر", "منبع", "لینک", "وب",
    "search", "google", "latest news", "current price", "look up", "web",
    "who won", "today's", "right now",
)
_REASONING_CUES = (
    "چرا", "تحلیل کن", "مقایسه", "استدلال", "اثبات", "راهکار", "استراتژی",
    "برنامه‌ریزی کن", "پیچیده", "عمیق",
    "analyse", "analyze", "compare", "explain why", "reason", "strategy",
    "prove", "trade-off", "architecture",
)
_CODE_CUES = (
    "کد", "اسکریپت", "باگ", "خطا", "پایتون", "جاوااسکریپت", "دیتابیس",
    "کوئری", "ریپو", "کامیت",
    "code", "script", "bug", "traceback", "python", "javascript", "sql",
    "regex", "docker", "config", "yaml", "json schema",
)
_AGENTIC_CUES = (
    "سرور", "اجرا کن", "نصب کن", "ریستارت", "لاگ", "دیپلوی", "بکاپ",
    "فایل را", "پوشه", "دستور",
    "server", "run this", "install", "restart", "deploy", "backup",
    "shell", "ssh", "systemctl", "logs",
)
_DEEP_CUES = (
    "پژوهش", "تحقیق کامل", "گزارش جامع", "بررسی کامل",
    "deep research", "comprehensive report", "literature", "in depth",
)
_TRANSLATE_CUES = (
    "ترجمه", "translate", "به فارسی", "به انگلیسی", "into persian",
    "into english",
)
_SUMMARIZE_CUES = (
    "خلاصه", "جمع‌بندی", "summarize", "summary", "tl;dr", "recap",
)
# Explicit, conservative opt-in for the single prepaid project.  The prepaid
# key is NEVER a silent fallback: it is only ever eligible when the owner
# writes one of these phrases in the request itself ("if the free ones fail,
# you may use the paid key").  Phrase-based so the bare word "پولی" (monetary)
# in an unrelated sentence can never authorise spending.
_PAID_OPTIN_CUES = (
    "کلید پولی", "کلید پرداختی", "کلید ویژه", "از کلید پولی", "کلید پول",
    "پولی استفاده", "اگر نشد پولی", "اگر نشد از پولی", "با کلید پولی",
    "paid key", "paid project", "use paid", "use the paid", "premium key",
    "you may spend", "spend money",
)

# Product features whose kind is fixed regardless of the prompt text.
PURPOSE_KIND = {
    "translate": TRANSLATE,
    "transcribe": TRANSCRIBE,
    "voice": CHAT_COMPLEX,
    "comment": CHAT_COMPLEX,
    "relations": CHAT_COMPLEX,
    # Screening a foreign-language post for a real, enterable offer is a
    # judgement call, not a short chat: pinning it to CHAT_COMPLEX keeps a Lite
    # model from being chosen for it by capability routing.
    "giveaway": CHAT_COMPLEX,
    # Briefing one pasted post in a sentence: a summary, filed and routed as one.
    "giveaway_brief": SUMMARIZE,
    "weekly": SUMMARIZE,
    # Naturalising a text is a faithful transformation of text already in
    # hand — the same capability class as a summary, and the same ladder.
    "natural": SUMMARIZE,
    "files": SUMMARIZE,
    # «عیار AI» is handed finished figures and asked for a sentence about
    # them — a small job, and its route is pinned anyway, so this only decides
    # how the request is FILED.
    "gold": CHAT_SIMPLE,
    # Reading a payment receipt for tampering is a careful, one-off judgement
    # on an image, and money rides on it: a capability class that keeps it off
    # a Lite model unless the owner puts one there himself.
    "ayar_receipt": CHAT_COMPLEX,
    # «پیشنهاد ارتقا» reads one account's whole measured picture and decides
    # what matters first. That is a judgement over a lot of context, not a
    # short answer — the same class as screening a giveaway post.
    "x_advice": CHAT_COMPLEX,
    "admin": CHAT_SIMPLE,
}

# Below this many characters with no complexity cue, a question is "simple"
# and belongs on a 500-RPD Lite model instead of a scarce 20-RPD Flash slot.
SIMPLE_CHAR_LIMIT = 180


# Persian words glue affixes on with a zero-width non-joiner, so cues are
# matched as whole words or word prefixes rather than as bare substrings.
# A plain `in` test is wrong here: "وب" (web) occurs inside "خوبی" (fine),
# and "خبر" (news) occurs inside unrelated words.
_WORD_SPLIT = re.compile(r"[^0-9A-Za-z؀-ۿ‌']+")


def _hits(text, cues):
    words = {word for word in _WORD_SPLIT.split(text) if word}
    for cue in cues:
        if " " in cue:
            if cue in text:
                return True
        elif any(word == cue or (len(cue) >= 3 and word.startswith(cue))
                 for word in words):
            return True
    return False


def classify_task(text=None, purpose=None, has_audio=False, has_image=False,
                  needs_tools=False, force_kind=None):
    """Decide which capability class this single request belongs to.

    `purpose` is the product feature (qa, translate, comment, ...).  Features
    with a fixed modality win outright; open-ended features are classified
    from the prompt so that a one-line question and a research request stop
    consuming the same scarce model.
    """
    if force_kind in TASK_KINDS:
        return force_kind
    if has_audio:
        return TRANSCRIBE if purpose == "transcribe" else CHAT_COMPLEX
    purpose = str(purpose or "").strip().lower()
    fixed = PURPOSE_KIND.get(purpose)
    if fixed and purpose in ("translate", "transcribe"):
        return fixed
    body = str(text or "").strip().lower()
    if body:
        if _hits(body, _DEEP_CUES):
            return DEEP_RESEARCH
        if _hits(body, _SEARCH_CUES):
            return SEARCH
        if _hits(body, _AGENTIC_CUES):
            return AGENTIC
        if _hits(body, _CODE_CUES):
            return CODE
        if _hits(body, _TRANSLATE_CUES):
            return TRANSLATE
        if _hits(body, _REASONING_CUES):
            return REASONING
        if _hits(body, _SUMMARIZE_CUES):
            return SUMMARIZE
    if has_image:
        return VISION
    if fixed:
        return fixed
    if body and len(body) <= SIMPLE_CHAR_LIMIT and not needs_tools:
        return CHAT_SIMPLE
    return CHAT_COMPLEX


def wants_paid(text):
    """True only when the prompt explicitly authorises the prepaid project.

    This is the *only* thing that makes the single prepaid key eligible.  It
    does not force paid use — the router still exhausts every free option
    first and then asks the owner to confirm the spend — it only unlocks the
    possibility.  Detection is deliberately phrase-based and conservative.
    """
    body = str(text or "").strip().lower()
    if not body:
        return False
    return _hits(body, _PAID_OPTIN_CUES)


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------
# Explicit fallback chains by kind.  Order inside a kind is quality-first;
# `rank_models` then filters by what the tier can actually run.
KIND_LADDERS = {
    TRANSLATE: ["gemini-3.8-flash", "gemini-3.7-flash",
                "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
                "gemini-3.6-flash", "gemini-3.5-flash"],
    SUMMARIZE: ["gemini-3.8-flash", "gemini-3.7-flash",
                "gemini-3.5-flash-lite", "gemini-3.6-flash",
                "gemini-3.5-flash", "gemini-3.1-flash-lite"],
    CHAT_SIMPLE: ["gemini-3.8-flash", "gemini-3.7-flash",
                  "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
                  "gemini-3.6-flash"],
    BULK: ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemma-4-31b-it"],
    CHAT_COMPLEX: ["gemini-3.8-flash", "gemini-3.7-flash",
                   "gemini-3.6-flash", "gemini-3.5-flash",
                   "gemini-3-flash-preview", "gemini-3.5-flash-lite",
                   "gemini-3.1-pro-preview"],
    REASONING: ["gemini-3.8-flash", "gemini-3.7-flash",
                "gemini-3.1-pro-preview", "gemini-3.6-flash",
                "gemini-3.5-flash", "antigravity-preview-05-2026",
                "gemini-3-flash-preview"],
    # Real generateContent models lead these ladders; Antigravity is only a
    # discovered-only tail option (see REQUIRES_DISCOVERY) so we never route to
    # it unless models.list actually exposes it.
    CODE: ["gemini-3.8-flash", "gemini-3.7-flash",
           "gemini-3.1-pro-preview", "gemini-3.6-flash", "gemini-3.5-flash",
           "antigravity-preview-05-2026"],
    AGENTIC: ["gemini-3.8-flash", "gemini-3.7-flash",
              "gemini-3.6-flash", "gemini-3.1-pro-preview", "gemini-3.5-flash",
              "antigravity-preview-05-2026"],
    VISION: ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash",
             "gemini-3.5-flash", "gemini-3.5-flash-lite"],
    TRANSCRIBE: ["gemini-3.8-flash", "gemini-3.7-flash",
                 "gemini-3.6-flash", "gemini-3.5-flash",
                 "gemini-3-flash-preview", "gemini-3.1-flash-lite"],
    # Grounded Google Search works on the free tier with the Gemini 3 family
    # (verified live); the Gemini 2.x models that used to serve this are now
    # retired for this account (see RETIRED) and must never be tried.
    SEARCH: ["gemini-3.8-flash", "gemini-3.7-flash",
             "gemini-3.6-flash", "gemini-3.5-flash", "gemini-3-flash-preview",
             "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
             "gemini-3.1-pro-preview"],
    DEEP_RESEARCH: ["deep-research-pro-preview-12-2025",
                    "gemini-3.1-pro-preview", "gemini-3.6-flash"],
}


def rank_models(kind, tier, available=None, require_search=False,
                require_tools=False):
    """Ordered model ids worth trying for `kind` on one key tier.

    Models the tier cannot run (published quota of zero) are dropped, as are
    models that cannot satisfy a hard requirement such as grounded Search or
    function calling.  `available` restricts the result to models this
    deployment has actually discovered.
    """
    ladder = list(KIND_LADDERS.get(kind) or KIND_LADDERS[CHAT_COMPLEX])
    # Any other catalogued model that claims this skill is a valid tail
    # option, ranked by quality, so a new model becomes usable as soon as it
    # is added to the registry.
    tail = sorted(
        (m for m, info in MODEL_CATALOG.items()
         if kind in info["skills"] and m not in ladder),
        key=lambda m: -MODEL_CATALOG[m]["quality"])
    allowed = None
    if available is not None:
        allowed = {canonical_model(m) for m in available}
    out = []
    for model in ladder + tail:
        # A retired model 404s on every call; it is never a routing option.
        if model in RETIRED:
            continue
        if allowed is not None and model not in allowed:
            continue
        # A specialist/agentic model is only ever offered when this deployment
        # has actually discovered it; it is never assumed present.
        if model in REQUIRES_DISCOVERY and (
                allowed is None or model not in allowed):
            continue
        if not model_supports_tier(model, tier):
            continue
        info = MODEL_CATALOG[model]
        if require_tools and not info["tools"]:
            continue
        if require_search and not search_allowance(model, tier):
            continue
        out.append(model)
    return out


def plan_route(kind, free_available=None, paid_available=None,
               require_search=False, require_tools=False, allow_paid=True):
    """Full attempt plan as ordered (model, tier) pairs.

    Every free option is exhausted before the single prepaid project is
    touched, which is the owner's stated cost rule.  A kind that no free
    model can serve (deep research, grounded Search on Gemini 3, Pro-class
    reasoning) therefore escalates to paid instead of failing.
    """
    plan = [(model, "free") for model in rank_models(
        kind, "free", free_available, require_search, require_tools)]
    if allow_paid:
        for model in rank_models(kind, "paid", paid_available,
                                 require_search, require_tools):
            plan.append((model, "paid"))
    return plan


def paid_escalation_reason(kind, free_available=None, require_search=False,
                           require_tools=False):
    """Why the paid project is needed, or None when free capacity suffices."""
    if rank_models(kind, "free", free_available, require_search,
                   require_tools):
        return None
    if require_search:
        return "search_grounding_unavailable_on_free_tier"
    if kind == DEEP_RESEARCH:
        return "deep_research_is_paid_only"
    if kind == REASONING:
        return "no_free_model_meets_reasoning_requirement"
    return "no_free_model_supports_task"


# ---------------------------------------------------------------------------
# Token estimation and single-project chunking
# ---------------------------------------------------------------------------
# Gemini bills whole tokens.  A local estimate only needs to be good enough to
# choose a chunk count and a cost estimate, so it is deliberately conservative
# (over-estimates rather than under-estimates) and never replaces the
# provider's usageMetadata in accounting.
#
# NOTE ON PROVIDER TERMS: there is deliberately no function here that spreads a
# single logical request across several projects.  Pooling separate projects to
# get past one project's quota violates the provider terms and can get the keys
# and the account disabled.  An oversized request stays on ONE project and is
# processed as ordered chunks — that project legitimately doing its own work.
_CJK = re.compile(r"[　-鿿가-힯]")
_RTL = re.compile(r"[؀-ۿ]")


def estimate_tokens(text):
    """Conservative token estimate for routing, chunking and cost estimates."""
    body = str(text or "")
    if not body:
        return 0
    cjk = len(_CJK.findall(body))
    rtl = len(_RTL.findall(body))
    other = max(0, len(body) - cjk - rtl)
    # Persian and CJK pack fewer characters per token than Latin text.
    return int(math.ceil(cjk + rtl / 2.2 + other / 3.6)) + 8


def single_request_budget(model, tier, safety=0.8, reserve_output=8_000):
    """Usable input tokens for ONE request on ONE project.

    A fraction of the published TPM is held back because TPM is a per-minute
    ceiling shared with the response, not a per-request allowance, and a
    further slice is reserved for the model's own output.
    """
    _rpm, tpm, _rpd = tier_limits(model, tier)
    if not tpm:
        return None
    return max(1_000, int(tpm * safety) - max(0, int(reserve_output)))


def plan_single_key_chunks(total_tokens, model, tier, reserve_output=8_000):
    """How many sequential chunks ONE project needs for an oversized request.

    Returns a dict.  ``chunks == 1`` means the request fits in a single call
    and must not be chunked.  The whole job always stays on one project — this
    never spreads a request across keys (that would pool projects to beat a
    per-project limit, which the provider terms forbid).
    """
    total = max(0, int(total_tokens or 0))
    budget = single_request_budget(model, tier, reserve_output=reserve_output)
    if not budget:
        return {"chunks": 1, "budget_per_chunk": None,
                "reason": "no_published_tpm"}
    if total <= budget:
        return {"chunks": 1, "budget_per_chunk": budget,
                "reason": "fits_single_request"}
    chunks = int(math.ceil(total / budget))
    return {"chunks": chunks, "budget_per_chunk": budget,
            "reason": "sequential_chunks_one_key"}


def split_text_into_chunks(text, chunks):
    """Split text on paragraph then sentence boundaries into `chunks` parts.

    Splitting never happens mid-word.  Parts are returned in order so the
    caller can label them "part i of n", process them on ONE key, and
    recombine deterministically.
    """
    body = str(text or "")
    count = max(1, int(chunks or 1))
    if count == 1 or not body:
        return [body]
    target = int(math.ceil(len(body) / count))
    blocks = re.split(r"(\n\s*\n)", body)
    parts, current = [], ""
    for block in blocks:
        if current and len(current) + len(block) > target and \
                len(parts) < count - 1:
            parts.append(current)
            current = block.lstrip("\n")
        else:
            current += block
    if current:
        parts.append(current)
    # Paragraph boundaries may not yield enough parts; fall back to sentence
    # boundaries for the longest remaining block.
    while len(parts) < count:
        longest = max(range(len(parts)), key=lambda i: len(parts[i]))
        block = parts[longest]
        if len(block) < 2:
            break
        pieces = re.split(r"(?<=[.!?؟۔])\s+", block)
        if len(pieces) < 2:
            middle = len(block) // 2
            space = block.rfind(" ", 0, middle) or middle
            pieces = [block[:space], block[space:]]
            half = 1
        else:
            half = max(1, len(pieces) // 2)
        parts[longest:longest + 1] = [" ".join(pieces[:half]),
                                      " ".join(pieces[half:])]
    return [p for p in parts if p.strip()] or [body]


def describe_plan(plan):
    """Human-readable Persian summary of an attempt plan, for the admin UI."""
    seen, out = set(), []
    for model, tier in plan:
        info = model_info(model)
        label = info["label"] if info else model
        text = "%s (%s)" % (label, "پولی" if tier == "paid" else "رایگان")
        if text not in seen:
            seen.add(text)
            out.append(text)
    return " ← ".join(out) if out else "—"
