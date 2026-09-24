"""The عیار update queue, derived from git history.

WHY THIS EXISTS
---------------
An "update" is the unit Mohsen manages — not a build, not a commit. The old
system tried to make a whole docker image the unit, which meant publishing was
all-or-nothing, and then bolted per-feature `F()` flags on the side to get some
selectivity back. Two mechanisms that disagreed with each other.

Here there is one mechanism: **every commit declares which update it belongs
to**, with an `Ayar-Update: <id>` trailer, and the queue is simply the ordered
list of updates sitting between what customers run and what the test site runs.

Publishing means moving customers forward along that line. It is a prefix
operation, never a cherry-pick: `public/gold.html` is 17k lines and every
update touches it, so lifting one update out of the middle would conflict
almost every time. Instead, an update in the way is either published with the
rest or *removed* (reverted), which is the honest thing to do with work that
is not good enough to ship.

FAIL CLOSED
-----------
An id that is not in `ayar_features.json` cannot be committed (the commit-msg
hook refuses it) and, if one ever reaches history anyway, it blocks the queue
rather than slipping through unnoticed. Nothing undocumented reaches a
customer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(os.environ.get("AYAR_REPO", "/opt/mohsen-app"))
CATALOGUE = "ayar_features.json"

# The trailer that binds a commit to an update, and the one that marks a
# commit as undoing that update. Both are plain git trailers so `git log`,
# `git show` and any other ordinary tool can read them without our help.
TRAILER = "Ayar-Update"
REVERT_TRAILER = "Ayar-Revert"

ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

# The paths that belong to عیار. A commit touching none of these is a change to
# the personal app, codebase-memory, or agent tools, and needs no trailer.
TOP_LEVEL_PREFIXES = ("gold_", "ayar_", "gold.")
DIRECTORY_PREFIXES = ("gold-fonts/",)
PUBLIC_PREFIXES = ("public/gold", "public/ayar-")
# Two files the shop shares with the personal app rather than owning: the
# install engine every page loads, and «بررسی نصب». They carry no gold-specific
# logic, which is exactly why they were invisible here — and they still decide
# whether a shopkeeper can put عیار on a phone. A change to either changes what
# a customer's browser runs, so it gets named like everything else that does.
WATCHED_EXACT = {"Dockerfile", "ayar_features.json", "gold.html",
                 "public/pwa.js", "public/install.html"}


def touches_ayar(paths):
    for p in paths:
        if p in WATCHED_EXACT:
            return True
        if p.startswith(PUBLIC_PREFIXES) or p.startswith(DIRECTORY_PREFIXES):
            return True
        if "/" not in p and p.startswith(TOP_LEVEL_PREFIXES):
            return True
    return False


def commit_files(sha):
    """Files touched by commit `sha`."""
    out = []
    raw = git("diff-tree", "--root", "--no-commit-id", "--name-only", "-r", sha)
    for line in raw.splitlines():
        if line.strip():
            out.append(line.strip())
    return out


# The ref that records what customers are actually running. It is a real git
# ref, so it survives reboots, container rebuilds and a wiped control DB — and
# `git log ayar/published..HEAD` answers "what is waiting" from any shell.
PUBLISHED_REF = "refs/ayar/published"
PREVIOUS_REF = "refs/ayar/previous"


class QueueError(ValueError):
    """Anything the operator needs to read, in Persian."""


def git(*args, cwd=None, check=True, capture=True):
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd or ROOT),
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE,
        text=True,
    )
    if check and proc.returncode != 0:
        raise QueueError(
            "دستور گیت شکست خورد: git %s\n%s"
            % (" ".join(args), (proc.stderr or "").strip())
        )
    return (proc.stdout or "").strip() if capture else ""


def set_ref(ref, value):
    """Move a protected `refs/ayar/*` mirror.

    Carries the marker the reference-transaction hook looks for. Nothing else
    in the codebase sets it, so every other path — an agent's git, a stray
    script, a careless shell — is refused by the hook.
    """
    env = dict(os.environ, AYAR_REF_UPDATE="1")
    proc = subprocess.run(
        ["git", "update-ref", ref, value], cwd=str(ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise QueueError("جابه‌جایی %s نشد:\n%s" % (ref, (proc.stderr or "").strip()))


def rev(ref, default=None):
    """Resolve a ref, or return `default` when it does not exist yet."""
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "%s^{commit}" % ref],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if proc.returncode != 0:
        return default
    return proc.stdout.strip()


def trailers(message, name=TRAILER):
    """Every value of `name` in a commit message, in order.

    Deliberately scans the whole message rather than only the last paragraph:
    a squashed or amended commit can push the trailer block up, and silently
    losing the id there would let a change become invisible to the queue.
    """
    out = []
    pattern = re.compile(r"^\s*%s\s*:\s*(.+?)\s*$" % re.escape(name), re.IGNORECASE)
    for line in (message or "").splitlines():
        m = pattern.match(line)
        if m:
            out.append(m.group(1).strip())
    return out


def catalogue(ref=None):
    """The update catalogue as a dict id -> entry.

    `ref` reads it out of a git object instead of the worktree, which is what
    the commit-msg hook needs (the worktree copy may not be the staged one).
    """
    if ref is None:
        raw = (ROOT / CATALOGUE).read_text(encoding="utf-8")
    else:
        raw = git("show", "%s:%s" % (ref, CATALOGUE))
    data = json.loads(raw)
    updates = data.get("updates") or data.get("features") or []
    out = {}
    for entry in updates:
        uid = (entry.get("id") or "").strip()
        if not ID_RE.match(uid):
            raise QueueError("شناسهٔ نامعتبر در کاتالوگ: %r" % uid)
        if uid in out:
            raise QueueError("شناسهٔ تکراری در کاتالوگ: %s" % uid)
        if not (entry.get("title") or "").strip():
            raise QueueError("آپدیت «%s» عنوان ندارد." % uid)
        if not (entry.get("detail") or entry.get("description") or "").strip():
            raise QueueError("آپدیت «%s» توضیح ندارد." % uid)
        if entry.get("risk") not in ("low", "medium", "high"):
            raise QueueError("آپدیت «%s» درجهٔ خطر معتبر ندارد." % uid)
        for sha in entry.get("adopts") or []:
            if not re.match(r"^[0-9a-f]{40}$", sha or ""):
                raise QueueError("آپدیت «%s» کامیت نامعتبر در adopts دارد: %r" % (uid, sha))
        out[uid] = entry
    return out


def adopted(cat):
    """sha -> update id, for commits that went in without a trailer.

    A commit already in history cannot gain a trailer without rewriting it, and
    rewriting shared history is worse than the hole. So a catalogue entry may
    name such commits in `adopts` (full shas). Only a commit carrying no
    trailer of its own is ever adopted — a trailer always wins.
    """
    out = {}
    for uid, entry in (cat or {}).items():
        for sha in entry.get("adopts") or []:
            if sha in out and out[sha] != uid:
                raise QueueError("کامیت %s را دو آپدیت ادعا کرده‌اند (%s، %s)."
                                 % (sha[:7], out[sha], uid))
            out[sha] = uid
    return out


@dataclass
class Commit:
    sha: str
    subject: str
    update: str          # "" when the commit carries no trailer at all
    revert: bool
    at: int
    touches_ayar: bool = False

    @property
    def short(self):
        return self.sha[:7]


@dataclass
class Update:
    id: str
    commits: list = field(default_factory=list)
    entry: dict = field(default_factory=dict)

    @property
    def title(self):
        return (self.entry.get("title") or self.id).strip()

    @property
    def detail(self):
        return (self.entry.get("detail") or self.entry.get("description") or "").strip()

    @property
    def area(self):
        return (self.entry.get("area") or "عیار").strip()

    @property
    def risk(self):
        return self.entry.get("risk") or "medium"

    @property
    def known(self):
        """False when history names an id the catalogue does not describe."""
        return bool(self.entry)

    @property
    def removed(self):
        """True when the update's own revert commit is its final word.

        A removed update stays in history (that is what honest history means)
        but its net effect on the tree is nothing, so the centre lists it under
        «حذف‌شده‌ها» rather than offering it as something to publish.
        """
        for c in reversed(self.commits):
            return c.revert
        return False

    @property
    def last(self):
        return self.commits[-1].sha if self.commits else ""

    @property
    def first(self):
        return self.commits[0].sha if self.commits else ""


def commits(base, head="HEAD", cat=None):
    """Commits in `base..head`, oldest first, each tagged with its update.

    Merge commits are followed with --first-parent so a merged branch appears
    as one step on the line rather than interleaving someone else's ordering
    into the queue.
    """
    if not base:
        raise QueueError("مبنای انتشار مشخص نیست.")
    sep = "\x1e"
    fmt = "%H%x1f%ct%x1f%s%x1f%B"
    raw = git("log", "--first-parent", "--reverse",
              "--format=%s%s" % (fmt, sep), "%s..%s" % (base, head))
    out = []
    claimed = None
    for chunk in raw.split(sep):
        chunk = chunk.strip("\n")
        if not chunk.strip():
            continue
        parts = chunk.split("\x1f")
        if len(parts) < 4:
            continue
        sha, at, subject, body = parts[0], parts[1], parts[2], "\x1f".join(parts[3:])
        ids = trailers(body, TRAILER)
        if len(ids) > 1:
            # The hook refuses this, so reaching it means history was written
            # by something that went around the hook. Surface it loudly rather
            # than picking one id and hoping.
            raise QueueError(
                "کامیت %s بیش از یک شناسهٔ آپدیت دارد (%s). تاریخچه دستکاری شده است."
                % (sha[:7], "، ".join(ids)))
        if not ids:
            if claimed is None:
                claimed = adopted(catalogue() if cat is None else cat)
            if sha in claimed:
                ids = [claimed[sha]]
        touches = True if ids else touches_ayar(commit_files(sha))
        out.append(Commit(
            sha=sha,
            subject=subject.strip(),
            update=ids[0] if ids else "",
            revert=bool(trailers(body, REVERT_TRAILER)),
            at=int(at or 0),
            touches_ayar=touches,
        ))
    return out


def build(base, head="HEAD", cat=None):
    """The queue: updates waiting between `base` and `head`, in commit order.

    Returns (updates, loose) where `loose` is every commit carrying no trailer.
    A loose commit is a hole in the accounting, so callers must refuse to
    publish past one — see `select`.
    """
    cat = catalogue() if cat is None else cat
    order = []
    byid = {}
    loose = []
    for c in commits(base, head, cat):
        if not c.update:
            if c.touches_ayar:
                loose.append(c)
            continue
        if c.update not in byid:
            byid[c.update] = Update(id=c.update, entry=cat.get(c.update, {}))
            order.append(c.update)
        byid[c.update].commits.append(c)
    return [byid[i] for i in order], loose


def select(base, head, ticked, cat=None):
    """Resolve a set of ticked update ids to the commit customers move to.

    The queue is a straight line. Ticking updates 1, 2, 4 and 5 while leaving 3
    behind is refused — and the refusal names 3, because the centre puts a
    «حذف ۳» button next to that name. That refusal is the whole design: it is
    what keeps this a line instead of a cherry-pick engine that conflicts.

    Returns (target_sha, selected_ids). Raises QueueError with the reason.
    """
    cat = catalogue() if cat is None else cat
    updates, loose = build(base, head, cat)
    ticked = [t for t in dict.fromkeys(ticked or [])]

    if not ticked:
        raise QueueError("هیچ آپدیتی انتخاب نشده است.")

    known_ids = {u.id for u in updates}
    unknown = [t for t in ticked if t not in known_ids]
    if unknown:
        raise QueueError("این شناسه‌ها در صف نیستند: %s" % "، ".join(unknown))

    # The ticked update whose LAST commit is furthest down the line fixes how
    # far it moves — not the one listed last. Updates are listed by their first
    # commit, so an update with a later second commit (a follow-up fix) used to
    # be cut in half: ticked, shown as shipped, its follow-up left behind.
    line = {c.sha: i for i, c in enumerate(commits(base, head, cat))}
    byid = {u.id: u for u in updates}
    target_update = max((byid[t] for t in ticked),
                        key=lambda u: line.get(u.last, -1))
    target = target_update.last
    if not target:
        raise QueueError("آپدیت «%s» هیچ کامیتی ندارد." % target_update.id)

    # Everything up to and including the target must be accounted for by a
    # ticked update. This is what catches both a gap in the middle and a
    # commit that belongs to no update at all.
    chosen = set(ticked)
    for c in commits(base, target, cat):
        if not c.update:
            if c.touches_ayar:
                raise QueueError(
                    "کامیت %s («%s») به هیچ آپدیتی نسبت داده نشده و سر راه است. "
                    "تا وقتی شناسنامه نداشته باشد، انتشار ممکن نیست."
                    % (c.short, c.subject[:60]))
            continue
        if c.update not in chosen:
            blocker = next((u for u in updates if u.id == c.update), None)
            name = blocker.title if blocker else c.update
            raise QueueError(
                "آپدیت «%s» بین انتخاب‌های توست. یا تیکش بزن، یا حذفش کن.|%s"
                % (name, c.update))

    for uid in ticked:
        u = next(x for x in updates if x.id == uid)
        if not u.known:
            raise QueueError(
                "آپدیت «%s» در کاتالوگ نیست، پس نمی‌دانیم به مشتری چه می‌گوید. "
                "تا شناسنامه نگیرد منتشر نمی‌شود." % uid)

    # `loose` before the target is already caught above; loose commits *after*
    # the target do not block this publish, but the caller shows them.
    shipped = {c.update for c in commits(base, target, cat) if c.update}
    return target, [u.id for u in updates if u.id in shipped]


def blocked_by(err):
    """Pull the blocking update id out of a QueueError raised by `select`."""
    text = str(err)
    return text.split("|", 1)[1] if "|" in text else ""


def message(err):
    return str(err).split("|", 1)[0]


def revert_plan(uid, base, head="HEAD", cat=None):
    """Which commits a removal of `uid` would undo, newest first."""
    updates, _ = build(base, head, cat)
    target = next((u for u in updates if u.id == uid), None)
    if target is None:
        raise QueueError("آپدیت «%s» در صف نیست." % uid)
    if target.removed:
        raise QueueError("آپدیت «%s» قبلاً حذف شده است." % uid)
    return list(reversed([c for c in target.commits if not c.revert]))


def files_touched(shas):
    out = set()
    for sha in shas:
        for f in commit_files(sha):
            out.add(f)
    return out


def remove(uid, base, head="HEAD", cat=None, author="ayar-release"):
    """Undo an update completely: its code leaves the test site too.

    This is the answer to «یک آپدیتی را کامل حذف بکنم». Half-finished work that
    an agent could not get right does not go into quarantine to rot — it comes
    out of the tree, and the only trace is the revert commit that says so.

    Refuses rather than half-applies. If a later update touched the same files
    the revert would conflict, and handing back a tree full of conflict markers
    to someone who did not ask for them is how a release system earns its
    reputation. Instead the refusal names the update that is in the way.
    """
    plan = revert_plan(uid, base, head, cat)
    if not plan:
        raise QueueError("آپدیت «%s» کامیتی برای برگرداندن ندارد." % uid)

    dirty = git("status", "--porcelain", "--untracked-files=no")
    if dirty:
        raise QueueError(
            "درخت کار تمیز نیست؛ اول تغییرات باز را تعیین تکلیف کن:\n%s"
            % dirty[:500])

    shas = [c.sha for c in plan]
    staged = []
    try:
        for sha in shas:
            proc = subprocess.run(
                ["git", "revert", "--no-commit", "--no-rerere-autoupdate", sha],
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True)
            if proc.returncode != 0:
                subprocess.run(["git", "revert", "--abort"], cwd=str(ROOT),
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
                subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=str(ROOT),
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
                blockers = conflict_blockers(uid, shas, base, head, cat)
                names = "، ".join("«%s»" % b.title for b in blockers)
                raise QueueError(
                    ("برگرداندن «%s» با %s تداخل دارد. اول %s را حذف کن، بعد این را."
                     % (uid, names, names)) if blockers else
                    ("برگرداندن «%s» تداخل دارد و نیمه‌کاره رها نشد:\n%s"
                     % (uid, (proc.stdout or "")[:600])))
            staged.append(sha)
        entry = (cat or catalogue()).get(uid) or {}
        title = (entry.get("title") or uid).strip()
        message = (
            "بازگرداندن «%s»\n\n"
            "این تغییر کامل برداشته شد: %d کامیت برگردانده شد.\n\n"
            "%s: %s\n%s: 1\n" % (title, len(shas), TRAILER, uid, REVERT_TRAILER))
        git("commit", "--no-verify", "-m", message)
        return git("rev-parse", "HEAD"), len(shas)
    except QueueError:
        raise
    except Exception as exc:
        subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=str(ROOT),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        raise QueueError("حذف آپدیت شکست خورد: %s" % exc)


def conflict_blockers(uid, shas, base, head="HEAD", cat=None):
    """Which later updates touch the same files — i.e. why a revert conflicts.

    Reverting is refused rather than half-applied, so this exists to tell the
    operator *which* update is in the way instead of handing them a tree full
    of conflict markers they did not ask for.
    """
    updates, _ = build(base, head, cat)
    mine = files_touched(shas)
    seen_self = False
    blockers = []
    for u in updates:
        if u.id == uid:
            seen_self = True
            continue
        if not seen_self or u.removed:
            continue
        if files_touched([c.sha for c in u.commits]) & mine:
            blockers.append(u)
    return blockers
