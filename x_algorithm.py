# -*- coding: utf-8 -*-
"""X's own ranking and visibility code, as this app models it.

Everything here is transcribed from the algorithm X published at
`github.com/xai-org/x-algorithm`, read at the commit pinned in
`ALGORITHM_SOURCE`. Nothing is invented: every constant, rule name and
threshold carries the file it came from, so a future release can be diffed
against this file instead of re-derived from folklore.

The module is deliberately PURE — stdlib only, no network, no database, no
clock it does not receive. That is what lets the whole visibility model be
tested against the published rule order without an X account.

Why this exists at all: the goal is that a giveaway host SEES our comment.
The published code settles a question that guesswork had been getting wrong
for a long time. `OONRetweetReplyFilter` removes *every* reply from an
out-of-network author before the For You feed is even scored
(`home-mixer/filters/oon_retweet_reply_filter.rs`), so a giveaway reply never
travels through For You to a stranger, no matter how it is written. The two
paths that remain are the host's notifications and the conversation under
their post — and what decides whether a reply survives on those paths is
`visibility-filtering/`, plus the labels the rules in `botmaker-rules/` and
the models in `agatha/` and `bdsm/` attach to the account and the post.

So the useful work is not "score higher". It is: carry no label, look like a
person rather than a pipeline, and be early.
"""

import hashlib
import math
import re
import unicodedata

ALGORITHM_SOURCE = {
    "repo": "https://github.com/xai-org/x-algorithm",
    "commit": "3aa0fa336c4a20e4149b6151629b6050897bb8a5",
    "commit_date": "2026-09-22",
    "read_at": "2026-09-22",
}

MODEL_VERSION = "xalg-1"


# ===========================================================================
# 1. The labels — visibility-filtering/, and under-the-hood/'s own wording
# ===========================================================================
#
# `effect` is the one that matters here, and it comes verbatim in meaning from
# `under-the-hood/strato/lib/underTheHoodLabels.strato`, which is X telling
# people what each label does to them. Three effect classes appear there and
# they are NOT interchangeable for our purpose:
#
#   GONE       "Post is not shown on X"  — the host cannot see the reply at
#              all. This is the only thing that deserves the word گوست‌بن.
#   PROFILE    "discoverability restricted to the author's profile" — the reply
#              leaves the conversation. Same practical outcome for us.
#   NO_RECS    "hidden from recommendations to non-followers" — the reply still
#              exists under the post; it stops being *recommended* anywhere.
#              Bad for reach, NOT invisibility, and calling it a ghost ban is
#              exactly the overstatement that made the old verdict untrusted.
#   WARNING    shown behind an interstitial the viewer can tap through.
#
E_GONE = "gone"
E_PROFILE = "profile_only"
E_NO_RECS = "no_recs"
E_WARNING = "interstitial"

EFFECT_FA = {
    E_GONE: "اصلاً روی ایکس نمایش داده نمی‌شود",
    E_PROFILE: "فقط در پروفایل خودت می‌ماند و از مکالمه بیرون می‌رود",
    E_NO_RECS: "به کسانی که فالوت نمی‌کنند پیشنهاد نمی‌شود",
    E_WARNING: "پشت هشدار محتوا نمایش داده می‌شود",
}

#: Which viewers a rule spares. `visibility-filtering/rules/rule_spec.rs`
#: Audience: the author ALWAYS still sees their own post — that is the whole
#: reason a ghost ban is invisible from the inside, and why this app needs a
#: neutral observer at all.
A_EXCEPT_AUTHOR = "except_author"
A_EXCEPT_AUTHOR_AND_FOLLOWERS = "except_author_and_followers"
A_EVERYONE = "everyone"

POST_LABELS = {
    "SPAM": {
        "effect": E_GONE, "audience": A_EXCEPT_AUTHOR,
        "rule": "SpamTweetLabelRule", "policy": "shared",
        "fa_about": "پست به‌عنوان نقض سیاست «اصالت» ایکس شناسایی شده",
        "fa_effect": "پست اصلاً روی ایکس نمایش داده نمی‌شود",
    },
    "PDNA": {
        "effect": E_GONE, "audience": A_EXCEPT_AUTHOR,
        "rule": "PdnaTweetLabelRule", "policy": "shared",
        "fa_about": "پست احتمالاً ناقض قوانین ایکس تشخیص داده شده",
        "fa_effect": "تا وقتی بررسی نشده، اصلاً نمایش داده نمی‌شود",
    },
    "BOUNCE": {
        "effect": E_GONE, "audience": A_EXCEPT_AUTHOR,
        "rule": "BounceTweetLabelRule", "policy": "shared",
        "fa_about": "پست ناقض قوانین ایکس تشخیص داده شده و باید خودت پاکش کنی",
        "fa_effect": "تا وقتی پاکش نکنی، نمایش داده نمی‌شود",
    },
    "FOR_EMERGENCY_USE_ONLY": {
        "effect": E_GONE, "audience": A_EXCEPT_AUTHOR,
        "rule": "ForEmergencyUseOnlyDropRule", "policy": "shared",
        "fa_about": "برچسب اضطراری با اعلان اختصاصی",
        "fa_effect": "از تایم‌لاین خانه برداشته می‌شود",
    },
    "FOSNR_ABUSE": {
        "effect": E_PROFILE, "audience": A_EXCEPT_AUTHOR,
        "rule": "FosnrAbuseDropRule", "policy": "shared",
        "fa_about": "گزارش کاربر، به‌عنوان نقض سیاست آزار و اذیت",
        "fa_effect": "فقط در پروفایل خودت دیده می‌شود",
    },
    "FOSNR_HATEFUL_CONDUCT": {
        "effect": E_PROFILE, "audience": A_EXCEPT_AUTHOR,
        "rule": "FosnrHatefulConductDropRule", "policy": "shared",
        "fa_about": "نقض سیاست «رفتار نفرت‌پراکنانه»",
        "fa_effect": "فقط در پروفایل خودت دیده می‌شود",
    },
    "FOSNR_VIOLENT_SPEECH": {
        "effect": E_PROFILE, "audience": A_EXCEPT_AUTHOR,
        "rule": "FosnrViolentSpeechDropRule", "policy": "shared",
        "fa_about": "نقض سیاست «محتوای خشونت‌آمیز»",
        "fa_effect": "فقط در پروفایل خودت دیده می‌شود",
    },
    "FOSNR_CIVIC_INTEGRITY": {
        "effect": E_PROFILE, "audience": A_EXCEPT_AUTHOR,
        "rule": "FosnrCivicIntegrityDropRule", "policy": "shared",
        "fa_about": "نقض سیاست «یکپارچگی مدنی»",
        "fa_effect": "فقط در پروفایل خودت دیده می‌شود",
    },
    "FOSNR_ABUSE_INSULTS": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "FosnrAbuseInsultsOonDropRule", "policy": "recs",
        "fa_about": "توهین، طبق سیاست آزار و اذیت",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود و همه برچسبش را می‌بینند",
    },
    "SPAM_HIGH_RECALL": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "SpamHighRecallDropRule", "policy": "recs",
        "fa_about": "سیستم خودکار احتمال اسپم داده",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "MALICIOUS_URL": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "MaliciousUrlOonDropRule", "policy": "recs",
        "fa_about": "لینکِ داخل پست مخرب تشخیص داده شده",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "DO_NOT_AMPLIFY": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "DoNotAmplifyOonDropRule", "policy": "recs",
        "fa_about": "برچسب قدیمیِ لینک مخرب — جایش را به MALICIOUS_URL می‌دهد",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "NSFW_HIGH_RECALL": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "NsfwHighRecallDropRule", "policy": "recs",
        "fa_about": "احتمال محتوای بزرگسال",
        "fa_effect": "به غیرفالوئرها، کاربران زیر سن و خارج‌شده‌ها نمایش داده نمی‌شود",
    },
    "NSFW_HIGH_PRECISION": {
        "effect": E_WARNING, "audience": A_EXCEPT_AUTHOR,
        "rule": "NsfwHighPrecisionInterstitialRule", "policy": "shared",
        "fa_about": "محتوای بزرگسال، با اطمینان بالا",
        "fa_effect": "پشت هشدار محتوا و بدون پیشنهاد به غیرفالوئرها",
    },
    "NSFW_TEXT": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "NsfwTextTweetLabelDropRule", "policy": "recs",
        "fa_about": "متنِ جنسیِ صریح",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "NSFW_CARD_IMAGE": {
        "effect": E_WARNING, "audience": A_EXCEPT_AUTHOR,
        "rule": "NsfwCardImageInterstitialRule", "policy": "shared",
        "fa_about": "تصویرِ کارتِ لینک، محتوای بزرگسال",
        "fa_effect": "پشت هشدار محتوا و بدون پیشنهاد به غیرفالوئرها",
    },
    "GORE_AND_VIOLENCE_HIGH_PRECISION": {
        "effect": E_WARNING, "audience": A_EXCEPT_AUTHOR,
        "rule": "GoreAndViolenceInterstitialRule", "policy": "shared",
        "fa_about": "محتوای خشن یا دلخراش",
        "fa_effect": "پشت هشدار محتوا و بدون پیشنهاد به غیرفالوئرها",
    },
}

ACCOUNT_LABELS = {
    "ReadOnly": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "ReadOnlyUserLabelRule", "policy": "recs",
        "fa_about": "اکانت به حالت فقط‌خواندنی قفل شده تا پستِ ناقض را پاک کنی",
        "fa_effect": "تا پاک‌کردن آن پست نمی‌توانی چیزی بنویسی، و پست‌هایت به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "Compromised": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "CompromisedUserLabelRule", "policy": "recs",
        "fa_about": "اکانت هک‌شده تشخیص داده شده",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود؛ باید رمز را عوض کنی",
    },
    "SpamHighRecall": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "SpamHighRecallUserLabelRule", "policy": "recs",
        "fa_about": "سیستم خودکار، احتمالِ اسپم‌فرستادنِ اکانت",
        "fa_effect": "هیچ‌کدام از پست‌هایت به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "AbusiveHighRecall": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR_AND_FOLLOWERS,
        "rule": "AbusiveHighRecallRule", "policy": "recs",
        "fa_about": "احتمال نقض سیاست اصالت",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود و برای جلوگیری از ربات، چالش امنیتی می‌گیری",
    },
    "DoNotAmplify": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR_AND_FOLLOWERS,
        "rule": "DoNotAmplifyNonFollowerRule", "policy": "recs",
        "fa_about": "احتمال نقض قوانین ایکس — در انتظار بررسی",
        "fa_effect": "تا پایان بررسی، به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "ImpersonationHighPrecision": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "ImpersonationHighPrecisionUserLabelRule", "policy": "recs",
        "fa_about": "احتمال جعل هویت",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "NsfwHighRecall": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "NsfwHighRecallUserLabelRule", "policy": "recs",
        "fa_about": "احتمال انتشار محتوای بزرگسال",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "NsfwHighPrecision": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "NsfwHighPrecisionUserLabelRule", "policy": "recs",
        "fa_about": "محتوای بزرگسال، با اطمینان بالا",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "NsfwAvatarImage": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "NsfwAvatarImageRule", "policy": "recs",
        "fa_about": "عکس پروفایل، محتوای بزرگسال تشخیص داده شده",
        "fa_effect": "همهٔ پست‌هایت به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "NsfwBannerImage": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "NsfwBannerImageRule", "policy": "recs",
        "fa_about": "کاور پروفایل، محتوای بزرگسال تشخیص داده شده",
        "fa_effect": "همهٔ پست‌هایت به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "NsfwNearPerfect": {
        "effect": E_NO_RECS, "audience": A_EXCEPT_AUTHOR,
        "rule": "NsfwNearPerfectAuthorRule", "policy": "recs",
        "fa_about": "احتمال انتشار محتوای بزرگسال",
        "fa_effect": "به غیرفالوئرها پیشنهاد نمی‌شود",
    },
    "NsfwAdmin": {
        "effect": E_WARNING, "audience": A_EXCEPT_AUTHOR,
        "rule": "DropNsfwAdminAuthorRule", "policy": "recs",
        "fa_about": "با گزارش کاربر، اکانتی که عمدتاً محتوای بزرگسال می‌گذارد",
        "fa_effect": "پست‌هایت پشت هشدار و بدون پیشنهاد به غیرفالوئرها",
    },
}

#: Author states, which are not labels but sit at the very top of the rule
#: order. `visibility-filtering/rules/author_rules.rs::AUTHOR_STATE_DROPS`
AUTHOR_STATES = {
    "suspended": {"rule": "SuspendedAuthorRule", "effect": E_GONE,
                  "audience": A_EXCEPT_AUTHOR, "fa": "اکانت معلق (ساسپند) شده"},
    "deactivated": {"rule": "DeactivatedAuthorRule", "effect": E_GONE,
                    "audience": A_EXCEPT_AUTHOR, "fa": "اکانت غیرفعال شده"},
    "protected": {"rule": "ProtectedAuthorDropRule", "effect": E_GONE,
                  "audience": A_EXCEPT_AUTHOR_AND_FOLLOWERS,
                  "fa": "اکانت خصوصی (قفل) است — فقط فالوئرها می‌بینند"},
}

#: The published rule order, both policies, exactly as
#: `registry.rs::wired_rule_order_matches_pre_migration_sequence` asserts it.
#: Order matters: evaluation stops at the FIRST rule that answers drop, so the
#: name this app reports has to be the first one that could have fired, not
#: whichever one is most interesting.
TIMELINE_HOME_RULES = (
    "SuspendedAuthorRule", "DeactivatedAuthorRule", "ErasedAuthorRule",
    "OffboardedAuthorRule", "ProtectedAuthorDropRule", "ViewerBlocksAuthorRule",
    "ViewerMutesAuthorRule", "MutedRetweetsRule", "PdnaTweetLabelRule",
    "BounceTweetLabelRule", "SpamTweetLabelRule", "ForEmergencyUseOnlyDropRule",
    "FosnrHatefulConductDropRule", "FosnrViolentSpeechDropRule",
    "FosnrAbuseDropRule", "FosnrCivicIntegrityDropRule",
    "NullcastedTweetDropRule", "DropStaleTweetsRule",
    "DropLegalTakendownPostRule", "DropLocalLawsTakendownPostRule",
    "SensitiveViewerLoggedOutDropRule", "SensitiveViewerUnderageDropRule",
    "SensitiveViewerNoStatedAgeDropRule", "DropExclusiveTweetContentRule",
    "NsfwHighPrecisionAdultInterstitialRule", "NsfwHighPrecisionInterstitialRule",
    "GoreAndViolenceInterstitialRule", "NsfwCardImageInterstitialRule",
    "NsfwAdminInterstitialRule", "NsfwUserInterstitialRule",
)

RECOMMENDATION_ONLY_RULES = (
    "DropTweetsWithDmcaMediaRule", "DropTweetsWithGeoRestrictedMediaRule",
    "DropNsfwUserAuthorRule", "DropNsfwAdminAuthorRule", "TweetNsfwUserDropRule",
    "TweetNsfwAdminDropRule", "NsfwHighRecallDropRule",
    "NsfwHighPrecisionOonDropRule", "GoreAndViolenceOonDropRule",
    "NsfwCardImageOonDropRule", "DoNotAmplifyOonDropRule",
    "MaliciousUrlOonDropRule", "SpamHighRecallDropRule",
    "NsfwTextTweetLabelDropRule", "FosnrAbuseInsultsOonDropRule",
    "NsfwHighRecallUserLabelRule", "NsfwHighPrecisionUserLabelRule",
    "SpamHighRecallUserLabelRule", "CompromisedUserLabelRule",
    "ReadOnlyUserLabelRule", "ImpersonationHighPrecisionUserLabelRule",
    "NsfwAvatarImageRule", "NsfwBannerImageRule", "AbusiveHighRecallRule",
    "NsfwNearPerfectAuthorRule", "DoNotAmplifyNonFollowerRule",
)

#: `MAX_POST_AGE` in `home-mixer/params/config.rs`, enforced twice — once in
#: `tweet_mixer_source.rs` as posts arrive and again as `AgeFilter` in the
#: pipeline. Nothing older than 48 hours is a For You candidate at all.
#:
#: Read it carefully, because the obvious reading is wrong: the age measured is
#: the CANDIDATE's own, derived from its snowflake id. A comment written now is
#: zero seconds old however old the post above it is, so this rule does not
#: disqualify a late entry. What it does is retire the GIVEAWAY POST: after 48
#: hours that post stops being recommended to anybody, the thread stops
#: receiving new readers, and a comment added to it is landing in a room people
#: have left. The cost of being late is real, and it is traffic, not a rule.
#:
#: `DropStaleTweetsRule` is NOT part of this and never was. `rule_spec.rs` maps
#: it to `tweet.is_stale()`, which `models/mod.rs` defines as "this tweet id is
#: not the last entry in its own edit chain" — an superseded version of an
#: EDITED post. It has nothing to do with age.
MAX_CANDIDATE_AGE_SECONDS = 48 * 3600


def rule_count():
    """(30, 56) — the two numbers `registry.rs` asserts."""
    return (len(TIMELINE_HOME_RULES),
            len(TIMELINE_HOME_RULES) + len(RECOMMENDATION_ONLY_RULES))


def label_info(label_id):
    """Whatever this app knows about one label, post- or account-level."""
    if label_id in POST_LABELS:
        return dict(POST_LABELS[label_id], id=label_id, kind="post")
    if label_id in ACCOUNT_LABELS:
        return dict(ACCOUNT_LABELS[label_id], id=label_id, kind="account")
    return None


def labels_with_effect(effect):
    """Every label whose published effect is `effect`, post- and account-level."""
    out = []
    for table, kind in ((POST_LABELS, "post"), (ACCOUNT_LABELS, "account")):
        for label_id, info in table.items():
            if info["effect"] == effect:
                out.append(dict(info, id=label_id, kind=kind))
    return sorted(out, key=lambda item: item["id"])


# ===========================================================================
# 2. Ranking — home-mixer/params/param.rs + scorers/ranking_scorer.rs
# ===========================================================================
#
# Each weight multiplies the PREDICTED PROBABILITY of that action, never a raw
# count. X put a paragraph in `param.rs` about this precise misreading, and it
# is repeated here because the whole point of carrying the numbers is to stop
# the app reasoning about them wrongly: a report weighing 468 times a like does
# NOT mean one report cancels 468 likes.
RANKING_WEIGHTS = {
    "favorite": 0.5,
    "reply": 5.0,
    "retweet": 1.0,
    "quote": 5.0,
    "share": 2.0,
    "share_via_dm": 5.0,
    "share_via_copy_link": 20.0,
    "click": 0.4,
    "open_link": 0.2,
    "photo_expand": 0.05,
    "video_open": 0.07,
    "profile_click": 0.0,
    "vqv": 0.0,
    "quoted_click": 0.05,
    "quoted_vqv": 0.0,
    "dwell": 0.05,
    "follow_author": 4.0,
    "post_unexplored": 0.02,
    "cont_dwell_time": 0.004,
    "cont_click_dwell_time": 0.0,
    "cont_active_secs_5m_residual_norm": 0.0,
    "not_interested": -43.2,
    "block_author": -31.2,
    "mute_author": -58.8,
    "report": -234.0,
    "not_dwelled": -0.02,
}

#: `bidirectional_boost_eligible` in `ranking_scorer.rs` — and note what it
#: requires: the candidate must NOT be a reply and NOT be a retweet. So this
#: +15 on the reply weight is earned by ORIGINAL posts shown to a mutual, and
#: nothing an account does to its giveaway replies can collect it.
BIDIRECTIONAL_FOLLOW_REPLY_BOOST = 15.0
BIDIRECTIONAL_FOLLOW_DWELL_BOOST = 0.0

OON_WEIGHT_FACTOR = 0.75
TOPIC_OON_WEIGHT_FACTOR = 0.5
AUTHOR_DIVERSITY_DECAY = 0.5
AUTHOR_DIVERSITY_FLOOR = 0.25

#: `author_cold_start` — an author under BOTH ceilings, on a post younger than
#: 48h, is lifted toward slot 15-16. Every account in this system is far below
#: both, which is the one structural advantage a small account has.
COLD_START_IMPRESSION_THRESHOLD = 1000
COLD_START_FOLLOWER_CAP = 1000
COLD_START_SLOT = (15, 16)
COLD_START_MAX_POST_AGE_SECONDS = 172800

#: `IsHighPageRankUser.df` — the exemption that every spam rule in
#: `botmaker-rules/` checks before it labels anybody. Either a user-cred-v2
#: PageRank score above the (unpublished) threshold, a PREDICTED_HIGH_PAGE_RANK
#: label, or — only when no PageRank exists at all — more than 25,000
#: followers. Worth knowing precisely, because it is the only published way an
#: account becomes immune to the duplicate-text and bad-URL rules, and 25,000
#: followers is not a plan.
PAGERANK_FALLBACK_FOLLOWER_THRESHOLD = 25000


def weighted_score(probabilities, is_reply=False, mutual_follow=False,
                   in_network=True, topic_request=False):
    """`Final Score = Σ (weight_i × P(action_i))`, then the published multipliers.

    `probabilities` maps a key of RANKING_WEIGHTS to a predicted probability.
    Unknown keys are ignored rather than guessed at — a missing prediction is
    not a zero one, and inventing it would make the number look authoritative.
    """
    total = 0.0
    for action, probability in (probabilities or {}).items():
        weight = RANKING_WEIGHTS.get(action)
        if weight is None:
            continue
        if (action == "reply" and mutual_follow and not is_reply):
            weight += BIDIRECTIONAL_FOLLOW_REPLY_BOOST
        if (action == "dwell" and mutual_follow and not is_reply):
            weight += BIDIRECTIONAL_FOLLOW_DWELL_BOOST
        try:
            total += weight * float(probability)
        except (TypeError, ValueError):
            continue
    # `oon_applies`: out-of-network anything, or an in-network reply/retweet.
    if (not in_network) or is_reply:
        total *= TOPIC_OON_WEIGHT_FACTOR if topic_request else OON_WEIGHT_FACTOR
    return total


def author_diversity_multiplier(rank_among_own_posts):
    """`(1 - floor) * decay ** k + floor` — the k-th post by one author.

    k is 0 for that author's best-scoring post, so the first one is never
    penalized and the fifth is already at the floor.
    """
    k = max(0, int(rank_among_own_posts))
    return ((1.0 - AUTHOR_DIVERSITY_FLOOR)
            * (AUTHOR_DIVERSITY_DECAY ** k) + AUTHOR_DIVERSITY_FLOOR)


def reply_reaches_for_you(in_network):
    """False for every reply by an account the viewer does not follow.

    `OONRetweetReplyFilter` partitions those out BEFORE scoring, together with
    any reply whose ancestor chain is missing. This single line is why the
    giveaway strategy is about the conversation and the host's notifications,
    and not about the feed.
    """
    return bool(in_network)


# ===========================================================================
# 3. Behaviour — bdsm/, the sequence model that decides challenge vs suspend
# ===========================================================================
#
# `bdsm/README.md`: a transformer over the account's action sequence with
# time-aware RoPE, "so the model natively represents inter-action timing
# (burstiness, mechanical cadence)". Eight heads, named here with the flywheel
# labels each one was trained against (`bdsm/runtime/heads.py`). The published
# thresholds are redacted (9.99 placeholders in `sink_policy.yaml`), so this
# module never claims to reproduce a verdict — it reproduces the SHAPE the
# model is looking for and says how much of that shape an account is showing.
BDSM_HEADS = {
    "ReplySpamBot": {
        "fa": "ربات ریپلای‌اسپم",
        "labels": ("REPLY_SPAM_NO_CONSUMPTION", "REPLY_SPAM_BOT",
                   "CONVERSATION_SPAMMER"),
        "fa_why": "ریپلای‌های پشت‌سرهم بدون اینکه چیزی بخوانی",
    },
    "EngagementAmplifier": {
        "fa": "تقویت‌کنندهٔ تعامل",
        "labels": ("FOLLOW_THEN_REPLY_PIPELINE", "REPLY_THEN_FOLLOW_PIPELINE",
                   "LIKE_RETWEET_PAIR", "FOLLOW_THEN_FAV_PIPELINE",
                   "ENGAGEMENT_AMPLIFIER", "FOLLOW_LIKE_AMPLIFIER",
                   "OUTREACH_PIPELINE_BOT"),
        "fa_why": "همیشه همان زنجیره: فالو، لایک، ریتوییت، ریپلای — پشت هم",
    },
    "FollowBot": {
        "fa": "ربات فالو",
        "labels": ("FOLLOW_UNFOLLOW_CYCLE", "PURE_FOLLOW_API_BURST",
                   "API_ONLY_BOT", "GROWTH_SERVICE_BOT", "FOLLOW_FARM_BOT"),
        "fa_why": "فالو کردن انبوه، یا فالو و آنفالوِ چرخه‌ای",
    },
    "LikeBot": {
        "fa": "ربات لایک",
        "labels": ("PURE_LIKE_API_BURST", "LIKE_UNLIKE_CYCLE",
                   "STEADY_LIKE_DRIP", "LIKE_FARM_BOT"),
        "fa_why": "لایکِ انبوه یا لایکِ قطره‌ای با فاصله‌های یکنواخت",
    },
    "TweetSpamBot": {
        "fa": "ربات پست‌اسپم",
        "labels": ("TWEET_CREATE_BURST", "QUOTE_TWEET_SPAMMER",
                   "CONTENT_AMPLIFIER"),
        "fa_why": "پشت‌سرهم پست گذاشتن",
    },
    "RTBot": {
        "fa": "ربات ریتوییت",
        "labels": ("PURE_RETWEET_API_BURST", "RETWEET_UNRETWEET_CYCLE"),
        "fa_why": "ریتوییتِ انبوه یا ریتوییت و لغوِ چرخه‌ای",
    },
    "MultiActionBot": {
        "fa": "ربات چندکاره",
        "labels": ("MULTI_ACTION_ENGAGEMENT_BOT", "SCROLL_AND_LIKE",
                   "MIXED_AUTOMATION", "SCROLL_BOT_NO_ENGAGEMENT",
                   "COORDINATED_INAUTHENTIC_BOT", "SYNTHETIC_CONSUMER",
                   "AUTOMATED_ENGAGEMENT_BOT", "PASSIVE_SURVEILLANCE_BOT",
                   "MIXED_ENGAGEMENT_AUTOMATION"),
        "fa_why": "الگوی ماشینیِ ترکیبی، یا چند اکانت که هماهنگ حرکت می‌کنند",
    },
    "LegitimateUser": {
        "fa": "کاربر واقعی",
        "labels": ("LEGITIMATE_ORGANIC_USER", "INFREQUENT_LEGITIMATE_USER",
                   "POWER_USER_API_CLIENT", "NEW_ACCOUNT_ONBOARDING",
                   "LEGITIMATE_USER", "DEVELOPER_TESTING"),
        "fa_why": "همان چیزی که می‌خواهیم شبیهش باشیم",
    },
}


def _intervals(timestamps):
    stamps = sorted(float(t) for t in (timestamps or []) if t)
    return [b - a for a, b in zip(stamps, stamps[1:]) if b > a]


def cadence_regularity(timestamps):
    """0..1 — how mechanical the spacing between actions is.

    The published model reads inter-action timing directly, so the thing worth
    measuring is not the rate but the VARIANCE of the rate. A person's gaps are
    ragged; a script's are not. Implemented as 1 - (coefficient of variation),
    clamped, which is 1.0 for a perfect metronome and near 0 for human noise.

    Fewer than four actions cannot show a cadence at all, and saying so is
    better than scoring noise.
    """
    gaps = _intervals(timestamps)
    if len(gaps) < 3:
        return None
    mean = sum(gaps) / len(gaps)
    if mean <= 0:
        return None
    variance = sum((g - mean) ** 2 for g in gaps) / len(gaps)
    cv = math.sqrt(variance) / mean
    return max(0.0, min(1.0, 1.0 - cv))


def burstiness(timestamps, window_seconds=600, burst_size=5):
    """Share of actions that sit inside a `burst_size`-in-`window` cluster.

    `TWEET_CREATE_BURST`, `PURE_FOLLOW_API_BURST` and the other *_BURST
    flywheel labels are all this shape: many identical actions inside a few
    minutes.
    """
    stamps = sorted(float(t) for t in (timestamps or []) if t)
    if len(stamps) < burst_size:
        return 0.0
    in_burst = set()
    for i in range(len(stamps)):
        j = i
        while j < len(stamps) and stamps[j] - stamps[i] <= window_seconds:
            j += 1
        if j - i >= burst_size:
            in_burst.update(range(i, j))
    return len(in_burst) / float(len(stamps))


def behaviour_risk(actions, now=None, consumption_known=False):
    """Per-head exposure, 0..1, from this account's own recorded actions.

    `actions` is a list of `{"kind": ..., "at": epoch_seconds}`. Kinds this
    understands: reply, like, retweet, follow, post, read. Anything else is
    counted toward the total but toward no head, so an unknown action never
    manufactures a risk.

    `consumption_known` is the honest switch. REPLY_SPAM_NO_CONSUMPTION is the
    flywheel label this workflow is closest to, but "no consumption" can only
    be scored where reading is actually recorded. Where it is not — which is
    everywhere in this app today — the term is DROPPED rather than assumed to
    be the worst case. Assuming it put every one of the live accounts at the
    same middling risk and told Mohsen nothing about which to fix.

    This is exposure, not a verdict. X's thresholds are redacted in
    `bdsm/runtime/sink_policy.yaml` and this file does not pretend to hold them.
    """
    rows = [a for a in (actions or []) if isinstance(a, dict) and a.get("at")]
    total = len(rows)
    out = {"actions": total, "heads": {}, "cadence": None, "burstiness": 0.0,
           "top": None, "score": 0.0}
    if total < 8:
        # Too little to read. `min_actions_for_enforcement` exists in X's own
        # sink policy for the same reason.
        out["thin"] = True
        return out
    stamps = [float(a["at"]) for a in rows]
    kinds = {}
    for a in rows:
        kind = str(a.get("kind") or "other")
        kinds[kind] = kinds.get(kind, 0) + 1
        kinds.setdefault("_", 0)
    share = {k: v / float(total) for k, v in kinds.items() if k != "_"}
    cadence = cadence_regularity(stamps)
    burst = burstiness(stamps)
    out["cadence"] = cadence
    out["burstiness"] = burst
    mechanical = (cadence or 0.0)

    reply_share = share.get("reply", 0.0)
    read_share = share.get("read", 0.0)
    like_share = share.get("like", 0.0)
    follow_share = share.get("follow", 0.0)
    post_share = share.get("post", 0.0)
    retweet_share = share.get("retweet", 0.0)

    # REPLY_SPAM_NO_CONSUMPTION is the head this workflow walks straight into:
    # an account that replies and never reads anything is the training
    # example. Consumption is what pulls it back down — where it is recorded.
    if consumption_known:
        no_consumption = max(0.0, 1.0 - min(1.0, read_share * 4.0))
        reply_terms = (0.55 * no_consumption + 0.25 * mechanical + 0.20 * burst)
    else:
        out["consumption_unknown"] = True
        reply_terms = 0.55 * mechanical + 0.45 * burst
    heads = {
        "ReplySpamBot": reply_share * reply_terms,
        "EngagementAmplifier": _pipeline_share(rows) * (0.6 + 0.4 * mechanical),
        "FollowBot": follow_share * (0.5 + 0.5 * max(mechanical, burst)),
        "LikeBot": like_share * (0.35 * mechanical + 0.35 * burst),
        "TweetSpamBot": post_share * (0.4 * mechanical + 0.6 * burst),
        "RTBot": retweet_share * (0.4 * mechanical + 0.6 * burst),
        "MultiActionBot": mechanical * (0.5 + 0.5 * burst),
    }
    heads = {k: round(max(0.0, min(1.0, v)), 3) for k, v in heads.items()}
    out["heads"] = heads
    top = max(heads.items(), key=lambda kv: kv[1]) if heads else None
    if top and top[1] > 0:
        out["top"] = {"head": top[0], "risk": top[1],
                      "fa": BDSM_HEADS[top[0]]["fa"],
                      "fa_why": BDSM_HEADS[top[0]]["fa_why"]}
    out["score"] = round(max(heads.values()) if heads else 0.0, 3)
    return out


_PIPELINE_WINDOW = 180


def _pipeline_share(rows):
    """Share of replies that arrive within minutes of a follow on the same post.

    `FOLLOW_THEN_REPLY_PIPELINE` and `REPLY_THEN_FOLLOW_PIPELINE` are named
    flywheel labels of the EngagementAmplifier head, and «فالو کن، لایک کن،
    ریتوییت کن، کامنت بگذار» is the literal instruction on most giveaway posts.
    Doing all four inside one minute, every time, is the pattern the model was
    trained to recognise — so this measures exactly that and nothing else.
    """
    ordered = sorted((r for r in rows if r.get("at")), key=lambda r: float(r["at"]))
    replies = [r for r in ordered if str(r.get("kind")) == "reply"]
    if not replies:
        return 0.0
    hits = 0
    for reply in replies:
        at = float(reply["at"])
        target = reply.get("target")
        for other in ordered:
            if other is reply or str(other.get("kind")) not in ("follow", "like",
                                                                "retweet"):
                continue
            if abs(float(other["at"]) - at) > _PIPELINE_WINDOW:
                continue
            if target and other.get("target") and other["target"] != target:
                continue
            hits += 1
            break
    return hits / float(len(replies))


# ===========================================================================
# 4. Content — botmaker-rules/scarecrow/, the rules that actually label a post
# ===========================================================================

_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_URL_RE = re.compile(r"https?://\S+|\b[\w-]+\.(?:com|net|org|io|xyz|me|co|ly|gg|app)\b",
                     re.IGNORECASE)
_MENTION_RE = re.compile(r"@[A-Za-z0-9_]{1,15}")
_CASHTAG_RE = re.compile(r"\$[A-Za-z]{2,10}\b")


def _unigrams(text):
    """The token set `bbq_duplicate_text_unigrams` clusters on.

    Case-folded and accent-stripped so «Thanks!» and «thanks» are one token.
    CJK has no word boundaries, which is why X runs a separate
    `bbq_duplicate_text_characters_replies_cjk` job over characters — the same
    split is made here, because a lot of these comments are Chinese.
    """
    raw = unicodedata.normalize("NFKC", str(text or "")).casefold()
    words = set(_WORD_RE.findall(raw))
    cjk = {ch for ch in raw if "一" <= ch <= "鿿"}
    if len(cjk) >= 6 and len(words) < 4:
        return cjk
    return words | cjk


def text_similarity(a, b):
    """Jaccard over the token sets — the clustering shape X's job uses."""
    ta, tb = _unigrams(a), _unigrams(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


#: Above this, two comments belong in the same cluster for our purposes. X does
#: not publish its clustering threshold, so this is our own line and is named
#: as such everywhere it is reported.
COPYPASTA_SIMILARITY = 0.6


def copypasta_clusters(items, threshold=COPYPASTA_SIMILARITY):
    """Near-duplicate groups across everything these accounts have posted.

    `items` is a list of `{"id", "text", "account"}`. Returns the clusters with
    more than one member, largest first.

    This is the single highest-value check in the file. `BBQDuplicateTextProd`
    and `BBQDuplicateTextRepliesProd` label every post in a duplicate-text
    cluster `COPYPASTA_SPAM` — and the replies job is its own job, aimed
    exactly at what this system does all day. The exemptions are
    `IsHighPageRankUser`, gray verification and a test account; none of these
    accounts is any of those.
    """
    rows = [dict(i) for i in (items or []) if str((i or {}).get("text") or "").strip()]
    groups = []
    for row in rows:
        placed = False
        for group in groups:
            if text_similarity(row["text"], group["seed"]["text"]) >= threshold:
                group["members"].append(row)
                placed = True
                break
        if not placed:
            groups.append({"seed": row, "members": [row]})
    clusters = []
    for group in groups:
        if len(group["members"]) < 2:
            continue
        accounts = sorted({str(m.get("account") or "") for m in group["members"]}
                          - {""})
        clusters.append({
            "size": len(group["members"]),
            "accounts": accounts,
            "sample": group["seed"]["text"][:160],
            "ids": [str(m.get("id") or "") for m in group["members"]],
            # Across accounts is the dangerous one: a cluster inside ONE
            # account is a repetitive person, a cluster spanning several is
            # what «coordinated» means.
            "cross_account": len(accounts) > 1,
        })
    clusters.sort(key=lambda c: (c["cross_account"], c["size"]), reverse=True)
    return clusters


def content_risk(text, has_media=False):
    """What the published labelling rules would find in one comment.

    Each finding names the rule that would fire, because a warning that cannot
    be traced back to a rule is just an opinion.
    """
    body = str(text or "")
    findings = []
    urls = _URL_RE.findall(body)
    mentions = _MENTION_RE.findall(body)
    if urls:
        findings.append({
            "key": "url", "severity": 3,
            "rule": "Tweet_Spam_High_Recall_RTF_All_Bad_URL_Sources / "
                    "LQ_Tweets_With_LQ_URL_Verdict_At_Mention_To_NonFollower_v2",
            "fa": "این کامنت لینک دارد. اگر مقصدِ لینک «بی‌کیفیت» یا «بد» "
                  "ارزیابی شود، همین یک لینک برچسب SPAM_HIGH_RECALL را روی "
                  "پست می‌گذارد — و اکانت‌های ما مشمول معافیتِ PageRank نیستند.",
        })
    if len(mentions) >= 2:
        findings.append({
            "key": "mentions", "severity": 2,
            "rule": "LQ_Tweets_With_LQ_URL_Verdict_At_Mention_To_NonFollower_v2",
            "fa": "چند منشن در یک کامنت (%d تا). تگ‌کردنِ کسانی که تو را فالو "
                  "نمی‌کنند، کنار هر نشانهٔ دیگر، همان الگویی است که قانونِ "
                  "منشن‌به‌غیرفالوئر دنبالش می‌گردد." % len(mentions),
        })
    stripped = _MENTION_RE.sub("", _URL_RE.sub("", body)).strip()
    if len(stripped) < 12:
        findings.append({
            "key": "empty", "severity": 3,
            "rule": "bbq_duplicate_text_unigrams_replies",
            "fa": "بعد از برداشتن لینک و منشن تقریباً چیزی نمی‌ماند. "
                  "کامنت‌های تهی همگی شبیه هم می‌شوند و مستقیم در خوشهٔ "
                  "متنِ تکراری می‌افتند.",
        })
    cashtags = _CASHTAG_RE.findall(body)
    if len(cashtags) >= 3:
        findings.append({
            "key": "cashtags", "severity": 1,
            "rule": "AgathaSpamProduction__ApplySearchTopTweetLabel",
            "fa": "چند نماد ارز در یک کامنت (%d تا) — شکلِ تبلیغ است، و "
                  "گزارشِ اسپم را بالا می‌برد." % len(cashtags),
        })
    return {"findings": findings,
            "score": min(1.0, sum(f["severity"] for f in findings) / 6.0),
            "urls": len(urls), "mentions": len(mentions)}


def profile_findings(profile):
    """What an account's OWN numbers say, measured against published rules.

    `profile` is what `ghost_monitor.XAdapter.lookup_user` returns, read
    through the account's own session. Each finding names the rule or the
    parameter it comes from; nothing here is a preference.

    Everything this reads is a number X publishes to the account itself, so
    unlike the visibility question it needs no neutral observer — the author
    can see their own follower count. That is exactly the split: the account's
    own session answers "what am I", a stranger's session answers "am I seen".
    """
    p = profile or {}
    findings = []
    # Nothing read is not the same as nothing wrong. An empty dict used to fall
    # through to the bio check and come back with «بایو بنویس» about an account
    # nobody had looked at.
    if not p or not p.get("ok", False):
        return findings

    if p.get("protected"):
        findings.append({
            "key": "protected", "severity": 5,
            "rule": "visibility-filtering/rules/author_rules.rs — ProtectedAuthorDropRule",
            "fa": "این اکانت قفل (خصوصی) است. قانونِ اکانت خصوصی پنجمین قانون "
                  "از کل فهرست است و پست‌هایت را برای هر کسی که فالوئرت نیست "
                  "حذف می‌کند — یعنی برگزارکنندهٔ گیواوی اصلاً کامنتت را "
                  "نمی‌بیند. این را همین حالا باز کن.",
        })

    followers = p.get("followers")
    friends = p.get("friends")
    if isinstance(followers, int) and followers > COLD_START_FOLLOWER_CAP:
        findings.append({
            "key": "over_cold_start", "severity": 1,
            "rule": "home-mixer/params/param.rs — ColdStartFollowerCap",
            "fa": "با %s فالوئر، این اکانت از سقفِ «تقویت اکانت تازه» (۱۰۰۰ "
                  "فالوئر) گذشته و دیگر آن کمکِ رایگان را نمی‌گیرد. اشکالی "
                  "ندارد، ولی یعنی پست‌های اصلی‌اش دیگر خودکار بالا کشیده "
                  "نمی‌شوند." % followers,
        })

    if isinstance(friends, int) and friends < 5:
        findings.append({
            "key": "too_few_following", "severity": 3,
            "rule": "home-mixer/params/config.rs — NEW_USER_MIN_FOLLOWING",
            "fa": "این اکانت فقط %s نفر را فالو می‌کند. در کد، حداقلِ ۵ "
                  "فالووینگ شرطِ اینکه اکانت اصلاً فیدِ درست بگیرد است. "
                  "چند اکانت واقعی را فالو کن." % friends,
        })

    if (isinstance(friends, int) and isinstance(followers, int)
            and followers > 0 and friends >= 50 and friends > followers * 8):
        findings.append({
            "key": "follow_ratio", "severity": 2,
            "rule": "user-cred-v2/ — PageRank over the follow graph",
            "fa": "این اکانت %s نفر را فالو می‌کند ولی فقط %s فالوئر دارد. "
                  "در محاسبهٔ اعتبار، اعتبارِ تو بین کسانی که فالو می‌کنی "
                  "تقسیم می‌شود — پس فالوکردنِ زیاد، اعتبارِ خودت را رقیق "
                  "می‌کند و چیزی به تو برنمی‌گرداند." % (friends, followers),
        })

    if p.get("has_avatar") is False:
        findings.append({
            "key": "no_avatar", "severity": 3,
            "rule": "bdsm/runtime/heads.py — LegitimateUser",
            "fa": "این اکانت عکس پروفایل ندارد. سرِ «کاربر واقعی» مدل با "
                  "اکانت‌هایی آموزش دیده که پروفایلِ کامل دارند؛ اکانتِ بدون "
                  "عکس شبیهِ هیچ‌کدامشان نیست.",
        })

    if p.get("has_banner") is False:
        findings.append({
            "key": "no_banner", "severity": 1,
            "rule": "bdsm/runtime/heads.py — LegitimateUser",
            "fa": "کاور (بنر) ندارد. کوچک است، ولی یکی از چند چیزی است که "
                  "پروفایل را کامل نشان می‌دهد.",
        })

    if not str(p.get("description") or "").strip():
        findings.append({
            "key": "no_bio", "severity": 1,
            "rule": "bdsm/runtime/heads.py — LegitimateUser",
            "fa": "بایو خالی است. یک جملهٔ کوتاهِ انسانی بنویس.",
        })

    if p.get("pinned_tweet_id"):
        findings.append({
            "key": "has_pinned", "severity": 2,
            "rule": "botmaker-rules/scarecrow/bot/PinnedLowQualityOrBadUrl.bot",
            "fa": "این اکانت پستِ پین‌شده دارد. اگر آن پست لینکی داشته باشد که "
                  "«بی‌کیفیت» یا «بد» ارزیابی شود، یک هفته برچسب "
                  "SPAM_HIGH_RECALL روی خودِ اکانت می‌نشیند — و قانونِ دیگری "
                  "همان را هر بار که فالو می‌کنی دوباره اجرا می‌کند و "
                  "نوتیفیکیشن‌هایت را محدود می‌کند. پین را باز کن و لینکش را "
                  "ببین.",
        })

    statuses = p.get("statuses")
    if isinstance(statuses, int) and statuses < 10:
        findings.append({
            "key": "too_few_posts", "severity": 2,
            "rule": "bdsm/runtime/heads.py — NEW_ACCOUNT_ONBOARDING",
            "fa": "این اکانت فقط %s پست دارد. اکانتی که تقریباً هیچ پستی "
                  "ندارد و یک‌دفعه شروع به کامنت‌گذاشتن می‌کند، همان شکلی "
                  "است که سرِ ریپلای‌اسپم دنبالش می‌گردد." % statuses,
        })

    favourites = p.get("favourites")
    if (isinstance(favourites, int) and isinstance(statuses, int)
            and statuses >= 20 and favourites <= 5):
        findings.append({
            "key": "never_likes", "severity": 2,
            "rule": "bdsm/runtime/heads.py — REPLY_SPAM_NO_CONSUMPTION",
            "fa": "این اکانت %s پست دارد ولی تقریباً هیچ‌وقت چیزی را لایک "
                  "نکرده (%s تا). اکانتی که فقط تولید می‌کند و هیچ مصرفی "
                  "ندارد، دقیقاً همان الگویی است که «ریپلای‌اسپمِ بدون مصرف» "
                  "نام دارد." % (statuses, favourites),
        })

    return findings


def profile_health(findings):
    """0..1 from the profile findings — 5 is fatal, 1 is cosmetic."""
    worst = max([f["severity"] for f in (findings or [])] or [0])
    if worst >= 5:
        return 0.0
    return max(0.0, min(1.0, 1.0 - sum(
        f["severity"] for f in (findings or [])) / 12.0))


#: `AgathaSpamProduction__ApplySearchTopTweetLabel.bot` — the live thresholds,
#: published: AgathaAllSpamReportsPerFav above 0.9975 or AgathaSpamSuspended
#: above 0.98 puts AGATHA_SPAM on the post for a week. The model behind the
#: number is `agatha/`: "blocks and reports relative to favorites". What it
#: means in practice is that LIKES ON YOUR OWN POSTS ARE THE DENOMINATOR —
#: an account that never earns a like has nothing to divide a report by.
AGATHA_SPAM_REPORTS_PER_FAV = 0.9975
AGATHA_SPAM_SUSPENDED = 0.98


# ===========================================================================
# 5. Diagnosis — turning what an observer saw into a named rule
# ===========================================================================

D_HEALTHY = "healthy"
D_NO_RECS = "no_recs"
D_CONVERSATION = "conversation_drop"
D_GONE = "gone"
D_ACCOUNT_STATE = "account_state"
D_UNKNOWN = "unknown"

DIAGNOSIS_FA = {
    D_HEALTHY: "سالم",
    D_NO_RECS: "کاهش دسترسی به غیرفالوئرها",
    D_CONVERSATION: "ریپلای از مکالمه حذف می‌شود",
    D_GONE: "پست اصلاً نمایش داده نمی‌شود",
    D_ACCOUNT_STATE: "وضعیت خودِ اکانت",
    D_UNKNOWN: "هنوز قابل تشخیص نیست",
}


def diagnose(observation):
    """Name the rule family that best explains what an observer actually saw.

    `observation` carries only measured things:
      author_state          "" | "suspended" | "deactivated" | "protected"
      visible_to_stranger   True/False/None — a logged-in non-follower
      visible_to_follower   True/False/None
      visible_logged_out    True/False/None
      direct_visible        True/False/None — the post fetched by id
      only_behind_show_more True/False

    The audience split is the whole diagnostic instrument, and it comes
    straight out of `rule_spec.rs::Audience`. Two of the three values there
    spare the author, which is exactly why an account cannot check itself; the
    third spares followers too, and only five rules use it —
    ProtectedAuthorDropRule, AbusiveHighRecallRule and
    DoNotAmplifyNonFollowerRule among them. So «a follower can see it and a
    stranger cannot» is not a vague symptom: it is a short, named list.
    """
    obs = observation or {}
    state = str(obs.get("author_state") or "")
    if state in AUTHOR_STATES:
        info = AUTHOR_STATES[state]
        return {"family": D_ACCOUNT_STATE, "rule": info["rule"],
                "effect": info["effect"], "labels": [],
                "fa": info["fa"], "confidence": 1.0}

    stranger = obs.get("visible_to_stranger")
    follower = obs.get("visible_to_follower")
    logged_out = obs.get("visible_logged_out")
    direct = obs.get("direct_visible")

    if direct is False:
        # Not fetchable by id by anyone neutral: the GONE class, or deleted.
        # The rules cannot be told apart from outside, so they are named as a
        # set rather than guessed between.
        return {"family": D_GONE,
                "rule": "PdnaTweetLabelRule / BounceTweetLabelRule / SpamTweetLabelRule",
                "effect": E_GONE,
                "labels": ["PDNA", "BOUNCE", "SPAM"],
                "fa": "پست برای هیچ ناظر بی‌طرفی قابل گرفتن نیست — یا پاک "
                      "شده، یا یکی از برچسب‌هایی را دارد که پست را کامل از "
                      "ایکس برمی‌دارد",
                "confidence": 0.8}

    if stranger is False and follower is True:
        return {"family": D_NO_RECS,
                "rule": "AbusiveHighRecallRule / DoNotAmplifyNonFollowerRule",
                "effect": E_NO_RECS,
                "labels": ["AbusiveHighRecall", "DoNotAmplify"],
                "fa": "فالوئرها می‌بینند و غریبه‌ها نه — دقیقاً همان دو "
                      "قانونی که فالوئر را استثنا می‌کنند",
                "confidence": 0.75}

    if stranger is False and follower is None:
        # The ordinary shape of the evidence this app can gather: the monitor
        # runs ONE neutral observer, and `biased_accounts()` exists to keep it
        # from following anybody. So the follower channel is not measured —
        # which narrows nothing, but rules nothing out either. The account is
        # invisible to a stranger, and that is the finding; the confidence
        # says the audience split was not available to refine it.
        return {"family": D_CONVERSATION,
                # The rule NAME stays pure Latin. Mixing Persian into it put
                # the brackets on the wrong side of the line the moment the
                # screen isolated the identifier; the Persian belongs in `fa`,
                # which is where a reader looks for it anyway.
                "rule": "TimelineHomeRecommendations",
                "effect": E_PROFILE,
                "labels": ["SpamHighRecall", "Compromised", "ReadOnly",
                           "AbusiveHighRecall", "DoNotAmplify", "FOSNR_ABUSE"],
                "fa": "ناظر بی‌طرف ریپلای‌ها را نمی‌بیند — یکی از ۵۶ قانونِ "
                      "پیشنهاد به غیرفالوئرها. برای اینکه بشود دقیقاً نامش "
                      "را برد، یک ناظرِ فالوکننده هم لازم است؛ الان فقط "
                      "ناظر غریبه داریم",
                "confidence": 0.6}

    if stranger is False and follower is False:
        return {"family": D_CONVERSATION,
                "rule": "SpamHighRecallUserLabelRule / CompromisedUserLabelRule / "
                        "FosnrAbuseDropRule",
                "effect": E_PROFILE,
                "labels": ["SpamHighRecall", "Compromised", "ReadOnly",
                           "FOSNR_ABUSE"],
                "fa": "نه فالوئر می‌بیند نه غریبه، ولی خودِ پست هست — "
                      "برچسبی که فقط نویسنده را استثنا می‌کند",
                "confidence": 0.7}

    if stranger is True and logged_out is False:
        return {"family": D_NO_RECS,
                "rule": "SensitiveViewerLoggedOutDropRule",
                "effect": E_NO_RECS,
                "labels": ["NSFW_HIGH_RECALL", "NSFW_TEXT", "NSFW_HIGH_PRECISION"],
                "fa": "کاربر لاگین‌کرده می‌بیند و کاربر خارج‌شده نه — "
                      "برچسب محتوای حساس، نه گوست‌بن",
                "confidence": 0.65}

    if obs.get("only_behind_show_more"):
        # Not a visibility-filtering outcome at all: the reply survived every
        # rule and lost on RANK inside the conversation. Conversation ranking
        # is not in the published repository, and saying so is more useful
        # than naming a rule that did not fire.
        return {"family": D_NO_RECS,
                "rule": "(رتبه‌بندی داخل مکالمه — در مخزن منتشر نشده)",
                "effect": E_NO_RECS, "labels": [],
                "fa": "ریپلای هست ولی ته ترد است؛ از فیلترها رد شده و روی "
                      "رتبه باخته",
                "confidence": 0.5}

    if stranger is True:
        return {"family": D_HEALTHY, "rule": "", "effect": "", "labels": [],
                "fa": "یک ناظر بی‌طرف ریپلای را سر جایش می‌بیند",
                "confidence": 0.8}

    return {"family": D_UNKNOWN, "rule": "", "effect": "", "labels": [],
            "fa": "شواهد کافی برای نام‌بردن از قانون نیست", "confidence": 0.0}


# ===========================================================================
# 6. The account score, and the advice that comes out of it
# ===========================================================================
#
# One number Mohsen can sort by. It is NOT a prediction of winning a giveaway —
# nothing here can predict that. It is how much of the published machinery is
# currently working for this account rather than against it.

SCORE_PARTS = (
    ("visibility", 35, "دیده‌شدن"),
    ("behaviour", 20, "رفتار"),
    ("content", 18, "متن کامنت"),
    ("profile", 15, "پروفایل"),
    ("reputation", 12, "اعتبار اکانت"),
)


#: Above this, being invisible is no longer one weighted part among four.
VISIBILITY_GATE = 25


def account_score(parts):
    """0..100 from per-part 0..1 healths, with one hard gate.

    A missing part scores its own share at 0.6 rather than 1.0 — unknown is not
    healthy, and scoring it full marks is how an unmeasured account ends up at
    the top of the list.

    The gate: an account a neutral observer cannot see delivers nothing, no
    matter how clean its text or how varied its timing. A weighted average let
    three good parts carry such an account to 56 and park it mid-table, which
    is exactly the wrong place for the only account on the list whose comments
    are currently going nowhere. So a measured visibility of zero caps the
    total instead of merely subtracting from it.
    """
    total = 0.0
    detail = {}
    for key, share, fa in SCORE_PARTS:
        value = (parts or {}).get(key)
        health = 0.6 if value is None else max(0.0, min(1.0, float(value)))
        detail[key] = {"health": round(health, 3), "share": share, "fa": fa,
                       "known": value is not None}
        total += health * share
    score = int(round(total))
    gated = False
    visibility = (parts or {}).get("visibility")
    if visibility is not None and float(visibility) <= 0.0:
        score = min(score, VISIBILITY_GATE)
        gated = True
    return {"score": score, "parts": detail, "gated": gated}


#: Every suggestion this module can make. Each one names the file it is derived
#: from, so «why should I do this» always has an answer that is not "trust me".
#: `weight` orders them; `effort` is what it costs Mohsen to actually do it.
ADVICE = {
    "stop_copypasta": {
        "fa_title": "متن کامنت‌ها را واقعاً از هم جدا کن",
        "source": "botmaker-rules/scarecrow/bot/BBQDuplicateTextRepliesProd.bot",
        "weight": 100,
        "fa_body": "ایکس یک کارِ جداگانه فقط برای ریپلای‌ها دارد که متن‌های "
                   "شبیه هم را خوشه می‌کند و به همهٔ اعضای خوشه برچسب "
                   "COPYPASTA_SPAM می‌زند. معافیتش فقط برای اکانت‌های "
                   "پرPageRank و تیک‌طلایی است. هم‌پوشانی کلمات بین "
                   "کامنت‌ها باید کم بماند — نه فقط جمله‌بندیِ متفاوتِ همان حرف.",
    },
    "no_links": {
        "fa_title": "در کامنت گیواوی لینک نگذار",
        "source": "botmaker-rules/scarecrow/bot/LQ_Tweets_With_LQ_URL_Verdict_"
                  "At_Mention_To_NonFollower_v2.bot",
        "weight": 92,
        "fa_body": "یک لینک با ارزیابی «بی‌کیفیت» کافی است تا پست برچسب "
                   "SPAM_HIGH_RECALL بگیرد و از پیشنهاد به غیرفالوئرها بیفتد. "
                   "ارزیابی مالِ خودِ دامنه است، نه کامنت تو — یعنی کنترلش "
                   "دست تو نیست. نگذاشتنش تنها راهِ مطمئن است.",
    },
    "clean_pinned": {
        "fa_title": "پستِ پین‌شده و بایو را از لینکِ مشکوک پاک کن",
        "source": "botmaker-rules/scarecrow/bot/PinnedLowQualityOrBadUrl.bot",
        "weight": 88,
        "fa_body": "یک قانون جداگانه لحظه‌ای که پستی را پین کنی لینک‌هایش را "
                   "بررسی می‌کند و اگر بد باشند، یک هفته برچسب SPAM_HIGH_RECALL "
                   "روی خودِ اکانت می‌گذارد — نه روی آن پست. یعنی همهٔ "
                   "کامنت‌های آن هفته‌ات قربانی یک پینِ قدیمی می‌شوند.",
    },
    "earn_likes": {
        "fa_title": "برای پست‌های خودت لایک جمع کن، نه فقط کامنت بگذار",
        "source": "agatha/ + AgathaSpamProduction__ApplySearchTopTweetLabel.bot",
        "weight": 85,
        "fa_body": "مدل اسپمِ ایکس «گزارش‌ها به‌ازای هر لایک» را می‌سنجد و "
                   "بالای ۰٫۹۹۷۵ برچسب می‌زند. لایک در مخرجِ این کسر است: "
                   "اکانتی که هیچ لایکی نمی‌گیرد، با اولین گزارش به سقف "
                   "می‌رسد. چند پست معمولیِ خودت که لایک بگیرند، همین کسر را "
                   "پایین نگه می‌دارد.",
    },
    "consume_before_reply": {
        "fa_title": "قبل از کامنت‌گذاشتن، چند دقیقه واقعاً بخوان",
        "source": "bdsm/runtime/heads.py — REPLY_SPAM_NO_CONSUMPTION",
        "weight": 80,
        "fa_body": "یکی از هشت سرِ مدلِ رفتاری ایکس دقیقاً همین اسم را دارد: "
                   "«ریپلای‌اسپم بدون مصرف». اکانتی که فقط جواب می‌دهد و هیچ "
                   "چیزی نمی‌خواند، همان نمونه‌ای است که مدل با آن آموزش "
                   "دیده. اسکرول و باز کردن چند پست قبل از هر دور کامنت، "
                   "ارزان‌ترین کاری است که این سر را پایین می‌آورد.",
    },
    "break_cadence": {
        "fa_title": "فاصلهٔ بین کارها را نامنظم کن",
        "source": "bdsm/README.md — time-aware RoPE over inter-action timing",
        "weight": 78,
        "fa_body": "مدل، زمانِ بین کارها را مستقیم می‌خواند و صریحاً برای "
                   "دیدنِ «انفجار و ضربانِ ماشینی» ساخته شده. فاصلهٔ یکنواخت "
                   "خودش سیگنال است، حتی اگر متن‌ها عالی باشند. نامنظمی "
                   "واقعی لازم است، نه یک تأخیرِ ثابتِ دیگر.",
    },
    "break_pipeline": {
        "fa_title": "فالو، لایک، ریتوییت و کامنت را پشت سر هم انجام نده",
        "source": "bdsm/runtime/heads.py — FOLLOW_THEN_REPLY_PIPELINE",
        "weight": 74,
        "fa_body": "دقیقاً همان زنجیره‌ای که هر پستِ گیواوی می‌خواهد، یک "
                   "برچسبِ نام‌دار در مدل است. کارها لازم‌اند؛ اما اگر بین "
                   "آن‌ها فاصله بیفتد و ترتیبشان هر بار عوض شود، دیگر یک "
                   "خطِ لولهٔ تکرارشونده نیست.",
    },
    "profile_images": {
        "fa_title": "عکس پروفایل و کاور را بی‌خطر نگه دار",
        "source": "visibility-filtering/rules/author_rules.rs — "
                  "NsfwAvatarImageRule / NsfwBannerImageRule",
        "weight": 60,
        "fa_body": "دو قانونِ جدا فقط برای آواتار و کاور وجود دارد و هر "
                   "کدامشان همهٔ پست‌های اکانت را از پیشنهاد به غیرفالوئرها "
                   "بیرون می‌برد — حتی اگر خودِ کامنت بی‌عیب باشد.",
    },
    "be_early": {
        "fa_title": "زود کامنت بگذار",
        "source": "home-mixer/params/config.rs — MAX_POST_AGE + "
                  "filters/age_filter.rs",
        "weight": 58,
        "fa_body": "خودِ پستِ گیواوی بعد از ۴۸ ساعت دیگر به هیچ‌کس پیشنهاد "
                   "نمی‌شود؛ یعنی کسی تازه وارد آن ترد نمی‌شود و کامنت تو در "
                   "اتاقی می‌نشیند که مردم ترکش کرده‌اند. (دقت کن: این قانون "
                   "سنِ خودِ کامنت را می‌سنجد نه سنِ پست بالایی، پس کامنتِ دیر "
                   "«حذف» نمی‌شود — فقط کسی نیست که ببیندش.) برگزارکننده هم "
                   "ترد را از بالا می‌خواند. زودتر بودن تنها اهرمی است که هیچ "
                   "الگوریتمی نمی‌تواند از تو بگیرد.",
    },
    "not_for_you": {
        "fa_title": "روی «فور یو» حساب نکن — روی نوتیفیکیشن برگزارکننده حساب کن",
        "source": "home-mixer/filters/oon_retweet_reply_filter.rs",
        "weight": 55,
        "fa_body": "یک فیلترِ صریح، هر ریپلایِ اکانتی را که بیننده فالو نمی‌کند "
                   "قبل از امتیازدهی بیرون می‌اندازد. پس کامنت گیواوی هیچ‌وقت "
                   "از راهِ فور یو به برگزارکننده نمی‌رسد؛ فقط از راه "
                   "نوتیفیکیشن و خودِ مکالمه می‌رسد. یعنی کیفیتِ متن برای "
                   "خوانده‌شدن است، نه برای امتیازِ فید.",
    },
    "fix_ghost": {
        "fa_title": "تا وقتی این اکانت پنهان است، کامنت‌گذاشتن با آن هدر است",
        "source": "visibility-filtering/rules/registry.rs",
        "weight": 120,
        "fa_body": "شواهد می‌گوید ریپلای‌های این اکانت برای ناظر بی‌طرف "
                   "دیده نمی‌شوند. هر کامنتِ تازه با همین اکانت، وقتی است که "
                   "به اکانت سالم نرسیده.",
    },
}


def advise(profile):
    """Ranked, per-account suggestions. Pure: every input is measured elsewhere.

    `profile` may carry:
      diagnosis        the dict `diagnose` returned
      behaviour        the dict `behaviour_risk` returned
      content          the dict `content_risk` returned for recent comments
      copypasta        clusters this account appears in
      own_likes        likes earned on the account's own posts, recent
      has_links        the account posts links
      entry_lateness   median seconds between a giveaway post and our comment
    """
    prof = profile or {}
    picked = []

    def take(key, why="", bump=0):
        item = ADVICE.get(key)
        if not item:
            return
        picked.append({"key": key, "title": item["fa_title"],
                       "body": item["fa_body"], "source": item["source"],
                       "weight": item["weight"] + bump, "why": why})

    diagnosis = prof.get("diagnosis") or {}
    family = diagnosis.get("family")
    if family in (D_GONE, D_CONVERSATION, D_ACCOUNT_STATE):
        take("fix_ghost", diagnosis.get("fa", ""))
    elif family == D_NO_RECS:
        take("fix_ghost", diagnosis.get("fa", ""), bump=-50)

    clusters = prof.get("copypasta") or []
    if clusters:
        worst = clusters[0]
        take("stop_copypasta",
             "%d کامنت در یک خوشهٔ متنِ نزدیک به هم%s"
             % (worst.get("size", 0),
                "، روی چند اکانت" if worst.get("cross_account") else ""),
             bump=20 if worst.get("cross_account") else 0)

    content = prof.get("content") or {}
    keys = {f.get("key") for f in (content.get("findings") or [])}
    if "url" in keys or prof.get("has_links"):
        take("no_links", "در کامنت‌های اخیر لینک دیده شد")
    if "mentions" in keys:
        take("break_pipeline", "منشنِ چندتایی در کامنت")
    if "empty" in keys:
        take("stop_copypasta", "کامنت‌های تقریباً تهی همه شبیه هم می‌شوند",
             bump=10)

    behaviour = prof.get("behaviour") or {}
    heads = behaviour.get("heads") or {}
    # `consume_before_reply` is deliberately NOT triggered by the ReplySpamBot
    # head. Nothing in this system records reading, so the no-consumption term
    # is an assumption dressed as a measurement, and it fired on every account
    # the first time it ran. It lives in PRINCIPLES instead, said once, as the
    # thing it actually is.
    if (behaviour.get("cadence") or 0) >= 0.6:
        take("break_cadence", "فاصلهٔ بین کارها بیش از حد یکنواخت است")
    if behaviour.get("burstiness", 0) >= 0.5:
        take("break_cadence", "کارها در چند دقیقه تلنبار می‌شوند", bump=6)
    if heads.get("EngagementAmplifier", 0) >= 0.4:
        take("break_pipeline", "فالو/لایک/کامنت همیشه پشت سر هم")

    likes = prof.get("own_likes")
    if likes is not None and likes <= 2:
        take("earn_likes", "پست‌های خودِ این اکانت تقریباً لایکی نمی‌گیرند")

    lateness = prof.get("entry_lateness")
    if lateness is not None and lateness > 6 * 3600:
        take("be_early", "به‌طور متوسط %d ساعت بعد از انتشار پست کامنت می‌گذاری"
                         % int(lateness // 3600))

    if prof.get("nsfw_profile_flag"):
        take("profile_images", "برچسب تصویریِ پروفایل")

    # Profile findings carry their own Persian text and their own source, so
    # they are appended whole rather than mapped onto a generic suggestion.
    # They are the most concrete advice this module produces: «این اکانت قفل
    # است» needs no interpretation.
    for finding in prof.get("profile_findings") or []:
        picked.append({
            "key": "profile_%s" % finding["key"],
            "title": _PROFILE_TITLES.get(finding["key"], "پروفایل را درست کن"),
            "body": finding["fa"],
            "source": finding["rule"],
            "weight": 40 + finding["severity"] * 14,
            "why": "",
        })

    # Deduplicate by key, keeping the strongest reason for each.
    best = {}
    for item in picked:
        current = best.get(item["key"])
        if current is None or item["weight"] > current["weight"]:
            best[item["key"]] = item
    return sorted(best.values(), key=lambda i: i["weight"], reverse=True)


#: Short titles for the profile findings. The body text lives with the finding
#: itself in `profile_findings`, because it quotes the account's own numbers.
_PROFILE_TITLES = {
    "protected": "قفلِ اکانت را باز کن",
    "over_cold_start": "از سقفِ تقویتِ اکانت تازه گذشته‌ای",
    "too_few_following": "چند اکانت واقعی را فالو کن",
    "follow_ratio": "کمتر فالو کن، بیشتر فالو شو",
    "no_avatar": "عکس پروفایل بگذار",
    "no_banner": "کاور پروفایل بگذار",
    "no_bio": "بایو بنویس",
    "has_pinned": "لینکِ پستِ پین‌شده را چک کن",
    "too_few_posts": "چند پستِ عادیِ خودت بگذار",
    "never_likes": "با این اکانت چیزی هم لایک کن",
}


#: Two things that are true of every account here and cannot be measured per
#: account, so they are said once — in the digest — rather than pinned to
#: somebody as if they were a finding about them. The first time the advisor
#: ran, `consume_before_reply` fired on all 34 accounts, which is what a
#: measurement that is really an assumption looks like from the outside.
PRINCIPLES = ("not_for_you", "consume_before_reply", "break_pipeline")


def advice_title(key):
    """The Persian title for any advice key, however it was produced.

    The profile findings are generated per account rather than declared in
    `ADVICE`, so a lookup that only knew `ADVICE` printed the raw key —
    «profile_has_pinned» — on the summary line of the list screen.
    """
    key = str(key or "")
    if key in ADVICE:
        return ADVICE[key]["fa_title"]
    if key.startswith("profile_"):
        return _PROFILE_TITLES.get(key[len("profile_"):], "پروفایل را درست کن")
    return key


def principles():
    return [dict(ADVICE[key], key=key) for key in PRINCIPLES if key in ADVICE]


def advice_digest_key(handle, items):
    """A stable id for one account's advice set, so the same advice is not
    announced twice. Changing ANY suggestion changes the key; re-ordering
    alone does not."""
    payload = "|".join(sorted(i["key"] for i in (items or [])))
    return hashlib.sha256(("%s::%s" % (handle, payload)).encode("utf-8")).hexdigest()[:16]
