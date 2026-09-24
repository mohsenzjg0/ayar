"""Control plane for عیار releases: what customers run, and who may change it.

WHAT LIVES WHERE, AND WHY
-------------------------
Two independent records, on purpose:

* **git refs** (`refs/ayar/published`, `refs/ayar/previous`) are the truth about
  *which code* customers run. They survive a wiped database, a rebuilt
  container and a reinstalled host, and any shell can read them without this
  module's help.
* **this database** holds everything git cannot express — when a publish
  happened, who asked for it, which lane is serving, the pending approval, and
  the audit trail.

Losing either one does not lose the other. That redundancy is deliberate: the
previous system kept the pointer in a database alone, so the only record of
what customers were running lived in one file that was outside every backup
until someone noticed.

THE APPROVAL
------------
Publishing is the one action this box cannot authorise by itself. A request
produces a six-digit code that is sent out through Telegram and never written
anywhere an agent can read: not the repo, not the ledger, not a log. Telegram
does not hand a bot back the messages it sent, so even something holding the
bot token cannot read the code — it can only be read by the person holding the
phone.

The code carries no clock. It stays valid until the thing it describes changes
(a new commit, a different set of ticked updates, a different target), because
Mohsen may leave a bug undecided for days and a timer would only punish him for
that. Change invalidates; time does not.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

STATE = Path(os.environ.get("AYAR_STATE", "/var/lib/ayar-release"))
DB = STATE / "control.sqlite"

# Only this account may publish. It is checked against the *live* customer
# ledger, never the test copy — see the note in `identity`.
PUBLISHER_UID = 9

LANES = ("test", "stable", "previous")
CODE_DIGITS = 6


class ControlError(ValueError):
    """Operator-facing, in Persian."""


def now():
    return int(time.time())


# ------------------------------------------------------------------ versions
#
# Mohsen, 2026-09-24: «کامیت‌ها رو برای مشتری‌ها منتشر می‌کنم … به نظرم این
# اصولی نیست. این رو به شکل ورژن‌بندی دربیاریم … دست مشتری ورژن فلان هست، دست
# خودمون ورژن فلان.»
#
# A version is a NAME for a publish, and nothing else: the queue, the gate and
# the code still work on commits, exactly as before. MAJOR.MINOR.PATCH, and the
# only thing that ever makes one is `record_publish` — so a number always means
# «this exact commit reached customers at this moment», and no number is ever
# given to two different commits. A rollback does not mint a number; it goes
# back to the one the older commit already has.
#
# The notes are what customers read when their app opens on the new version.
# They are required (a publish without them is refused before a code is even
# sent) and they are part of what the code approves, so what customers read is
# exactly what Mohsen confirmed on his phone.

VERSION_RE = re.compile(r"^(\d{1,4})\.(\d{1,4})\.(\d{1,4})$")
BUMPS = ("minor", "patch", "major")
FIRST_VERSION = "1.0.0"

NOTES_MAX = 20            # bullets
NOTE_MAX = 300            # characters in one bullet
NOTES_TOTAL_MAX = 4000    # characters in all of them

# A bullet typed by hand arrives as «* »، «- »، «• » or «۱. »; the sheet draws
# its own dot, so the marker is taken off rather than drawn twice.
_BULLET = re.compile(
    r"^\s*(?:[-*•·▪◦●–—]+|[0-9۰-۹٠-٩]{1,2}\s*[.)\-،:])\s*")
# Controls and the bidi overrides a paste can carry. Never ZWNJ (U+200C): it
# is half of Persian spelling.
_UNSAFE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f‪-‮⁦-⁩]")


def parse_version(value):
    m = VERSION_RE.match(str(value or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def bump_version(current, kind="minor"):
    """The next number after `current`. `None` means nothing was ever named."""
    if kind not in BUMPS:
        raise ControlError("نوع نسخه نامعتبر است.")
    parts = parse_version(current)
    if parts is None:
        return FIRST_VERSION
    major, minor, patch = parts
    if kind == "major":
        return "%d.0.0" % (major + 1)
    if kind == "patch":
        return "%d.%d.%d" % (major, minor, patch + 1)
    return "%d.%d.0" % (major, minor + 1)


def clean_notes(raw):
    """The bullets customers will read, or a refusal that says what is wrong.

    Takes the textarea as typed (one bullet per line) or a list, and returns
    the list that is approved, stored and shown. Request and publish both pass
    through here, so the two always hash the same.
    """
    if raw is None:
        raw = []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ControlError("یادداشت نسخه نامعتبر است.")
    out = []
    for item in raw:
        for line in str(item if item is not None else "").splitlines():
            line = _UNSAFE.sub("", line)
            line = _BULLET.sub("", line, count=1)
            line = re.sub(r"\s+", " ", line).strip()
            if line:
                out.append(line)
    if not out:
        raise ControlError(
            "یادداشت این نسخه را بنویس — بدون آن انتشار ممکن نیست. مشتری‌ها "
            "بعد از به‌روزرسانی همین را می‌بینند.")
    if len(out) > NOTES_MAX:
        raise ControlError("یادداشت نسخه حداکثر %d مورد است؛ الان %d مورد است."
                           % (NOTES_MAX, len(out)))
    for line in out:
        if len(line) > NOTE_MAX:
            raise ControlError("هر مورد یادداشت حداکثر %d حرف است؛ این یکی "
                               "بلندتر است: «%s…»" % (NOTE_MAX, line[:40]))
    if sum(len(l) for l in out) > NOTES_TOTAL_MAX:
        raise ControlError("یادداشت نسخه روی هم حداکثر %d حرف است."
                           % NOTES_TOTAL_MAX)
    return out


def _release_row(row):
    out = dict(row)
    for key in ("notes", "updates"):
        try:
            value = json.loads(out.get(key) or "[]")
        except Exception:
            value = []
        out[key] = value if isinstance(value, list) else []
    return out


class Store:
    def __init__(self, path=None):
        self.path = Path(path or DB)

    def connect(self, readonly=False):
        if readonly:
            con = sqlite3.connect("file:%s?mode=ro" % self.path, uri=True, timeout=10)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(self.path), timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        return con

    @contextmanager
    def write(self):
        con = self.connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    # ---------------------------------------------------------------- schema

    def initialize(self, published_commit=None):
        """Create the schema, and seed the pointer from the live ref.

        Journal mode is left at DELETE so the directory can be mounted
        genuinely read-only elsewhere without a WAL sidecar going missing.
        """
        with self.write() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS control(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    revision INTEGER NOT NULL DEFAULT 0,
                    published_commit TEXT NOT NULL DEFAULT '',
                    previous_commit TEXT NOT NULL DEFAULT '',
                    published_at INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS lane(
                    name TEXT PRIMARY KEY,
                    commit_sha TEXT NOT NULL DEFAULT '',
                    image TEXT NOT NULL DEFAULT '',
                    container TEXT NOT NULL DEFAULT '',
                    port INTEGER NOT NULL DEFAULT 0,
                    started INTEGER NOT NULL DEFAULT 0,
                    healthy_at INTEGER NOT NULL DEFAULT 0,
                    note TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS approval(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    code_hash TEXT NOT NULL,
                    created INTEGER NOT NULL,
                    used_at INTEGER NOT NULL DEFAULT 0,
                    tries INTEGER NOT NULL DEFAULT 0,
                    voided TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS approval_open
                    ON approval(kind, used_at, voided);
                CREATE TABLE IF NOT EXISTS audit(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at INTEGER NOT NULL,
                    actor INTEGER NOT NULL DEFAULT 0,
                    action TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS audit_at ON audit(at DESC);
                CREATE TABLE IF NOT EXISTS update_log(
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    first_seen INTEGER NOT NULL DEFAULT 0,
                    published_at INTEGER NOT NULL DEFAULT 0,
                    removed_at INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS release(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    version TEXT NOT NULL UNIQUE,
                    commit_sha TEXT NOT NULL UNIQUE,
                    notes TEXT NOT NULL DEFAULT '[]',
                    updates TEXT NOT NULL DEFAULT '[]',
                    bump TEXT NOT NULL DEFAULT '',
                    published_at INTEGER NOT NULL DEFAULT 0,
                    actor INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            row = c.execute("SELECT singleton FROM control WHERE singleton=1").fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO control(singleton,revision,published_commit,"
                    "previous_commit,published_at) VALUES(1,0,?,'',?)",
                    (published_commit or "", now()),
                )
                self._audit(c, 0, "initialize",
                            {"published_commit": published_commit or ""})
            for name in LANES:
                c.execute("INSERT OR IGNORE INTO lane(name) VALUES(?)", (name,))
            self._name_past_releases(c)

    @staticmethod
    def _name_past_releases(c):
        """Give every publish that happened before versions existed a number.

        Runs once, on an empty table. Each forward publish in the audit (a
        rollback carries no updates and is skipped) becomes 1.N.0 in order, and
        whatever customers run now is included even if the audit never saw it
        published — so the customers' build and the rollback target always have
        a name from the first day. These carry no notes: nobody wrote any, and
        inventing some would be putting words in Mohsen's mouth.
        """
        if c.execute("SELECT COUNT(*) FROM release").fetchone()[0]:
            return
        past, seen = [], set()
        for r in c.execute(
                "SELECT at,actor,detail FROM audit WHERE action='publish' "
                "ORDER BY id"):
            try:
                detail = json.loads(r["detail"] or "{}")
            except Exception:
                continue
            target = str(detail.get("target") or "")
            updates = [str(u) for u in (detail.get("updates") or [])]
            if not target or not updates or target in seen:
                continue
            seen.add(target)
            past.append((target, r["at"], r["actor"], updates))
        ctl = c.execute("SELECT published_commit, published_at FROM control "
                        "WHERE singleton=1").fetchone()
        current = (ctl["published_commit"] if ctl else "") or ""
        if current and current not in seen:
            past.append((current, (ctl["published_at"] if ctl else 0) or now(),
                         0, []))
        for i, (target, at, actor, updates) in enumerate(past):
            c.execute(
                "INSERT INTO release(version,commit_sha,notes,updates,bump,"
                "published_at,actor) VALUES(?,?,'[]',?,'named-later',?,?)",
                ("1.%d.0" % i, target, json.dumps(updates, ensure_ascii=False),
                 int(at or 0), int(actor or 0)))
        if past:
            Store._audit(c, 0, "versions-named",
                         {"first": "1.0.0", "last": "1.%d.0" % (len(past) - 1)})

    # ----------------------------------------------------------------- state

    def state(self):
        con = self.connect(readonly=True)
        try:
            ctl = con.execute("SELECT * FROM control WHERE singleton=1").fetchone()
            lanes = {r["name"]: dict(r) for r in con.execute("SELECT * FROM lane")}
            return {
                "revision": ctl["revision"] if ctl else 0,
                "published_commit": ctl["published_commit"] if ctl else "",
                "previous_commit": ctl["previous_commit"] if ctl else "",
                "published_at": ctl["published_at"] if ctl else 0,
                "lanes": lanes,
            }
        finally:
            con.close()

    def bump(self, c):
        c.execute("UPDATE control SET revision=revision+1 WHERE singleton=1")
        return c.execute(
            "SELECT revision FROM control WHERE singleton=1").fetchone()["revision"]

    @staticmethod
    def _audit(c, actor, action, detail):
        c.execute(
            "INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
            (now(), int(actor or 0), action,
             json.dumps(detail or {}, ensure_ascii=False)),
        )

    def audit(self, actor, action, detail=None):
        with self.write() as c:
            self._audit(c, actor, action, detail or {})

    def history(self, limit=60):
        con = self.connect(readonly=True)
        try:
            rows = con.execute(
                "SELECT at,actor,action,detail FROM audit ORDER BY id DESC LIMIT ?",
                (int(limit),)).fetchall()
            out = []
            for r in rows:
                try:
                    detail = json.loads(r["detail"])
                except Exception:
                    detail = {}
                out.append({"at": r["at"], "actor": r["actor"],
                            "action": r["action"], "detail": detail})
            return out
        finally:
            con.close()

    # ----------------------------------------------------------------- lanes

    def set_lane(self, name, **fields):
        if name not in LANES:
            raise ControlError("خط نامعتبر: %s" % name)
        allowed = ("commit_sha", "image", "container", "port", "started",
                   "healthy_at", "note")
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                raise ControlError("ستون نامعتبر: %s" % key)
            sets.append("%s=?" % key)
            args.append(value)
        if not sets:
            return
        args.append(name)
        with self.write() as c:
            c.execute("UPDATE lane SET %s WHERE name=?" % ",".join(sets), args)

    def lane(self, name):
        con = self.connect(readonly=True)
        try:
            row = con.execute("SELECT * FROM lane WHERE name=?", (name,)).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    # ------------------------------------------------------------- approvals

    @staticmethod
    def payload_hash(payload):
        """A stable fingerprint of exactly what is being approved.

        Anything that would change what the operator agreed to — the target
        commit, the set of ticked updates, the lane image — changes this hash
        and therefore voids the outstanding code. That is the whole expiry
        policy: change invalidates, time does not.
        """
        blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    @staticmethod
    def _code_hash(code, salt):
        return hmac.new(salt.encode("utf-8"), code.encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def request_approval(self, kind, payload, actor=0):
        """Open an approval and return the plaintext code exactly once.

        The caller's only job is to hand the code to Telegram and forget it.
        It is stored as a keyed hash, so reading this database — which needs
        root — still does not reveal it.
        """
        code = "".join(secrets.choice("0123456789") for _ in range(CODE_DIGITS))
        phash = self.payload_hash(payload)
        salt = phash  # binds the stored hash to the payload as well
        with self.write() as c:
            # A new request supersedes any older open one of the same kind:
            # two live codes for the same act is how the wrong thing gets
            # approved.
            c.execute(
                "UPDATE approval SET voided='superseded' "
                "WHERE kind=? AND used_at=0 AND voided=''", (kind,))
            c.execute(
                "INSERT INTO approval(kind,payload,payload_hash,code_hash,created)"
                " VALUES(?,?,?,?,?)",
                (kind, json.dumps(payload, ensure_ascii=False), phash,
                 self._code_hash(code, salt), now()))
            self._audit(c, actor, "approval-requested",
                        {"kind": kind, "payload": payload})
        return code

    def open_approval(self, kind):
        con = self.connect(readonly=True)
        try:
            row = con.execute(
                "SELECT id,kind,payload,payload_hash,created,tries FROM approval "
                "WHERE kind=? AND used_at=0 AND voided='' ORDER BY id DESC LIMIT 1",
                (kind,)).fetchone()
            if not row:
                return None
            out = dict(row)
            try:
                out["payload"] = json.loads(out["payload"])
            except Exception:
                out["payload"] = {}
            return out
        finally:
            con.close()

    def consume_approval(self, kind, payload, code, actor=0):
        """Spend the open code for `kind`, or say precisely why it will not spend.

        Fails closed on every ambiguity, and counts attempts so a guessing loop
        burns the code rather than eventually finding it. Six digits with ten
        tries is a one-in-a-hundred-thousand guess, and the burn is audited and
        announced.
        """
        phash = self.payload_hash(payload)
        code = (code or "").strip()

        # The bookkeeping a refusal produces — voiding a code whose subject
        # moved, counting a wrong guess, burning a code that has been guessed
        # at too often — has to SURVIVE the refusal. Raising inside the
        # transaction would roll those writes back, which would make a guessing
        # loop free and a changed payload harmless. So the outcome is decided
        # and committed here, and the exception is raised after the commit.
        refusal = None
        with self.write() as c:
            row = c.execute(
                "SELECT * FROM approval WHERE kind=? AND used_at=0 AND voided=''"
                " ORDER BY id DESC LIMIT 1", (kind,)).fetchone()
            if row is None:
                refusal = "کد تأییدی در جریان نیست. اول درخواست انتشار بده."
            elif row["payload_hash"] != phash:
                c.execute("UPDATE approval SET voided='changed' WHERE id=?",
                          (row["id"],))
                self._audit(c, actor, "approval-void",
                            {"kind": kind, "why": "payload changed"})
                refusal = ("از وقتی کد صادر شد چیزی عوض شده است. کد باطل شد؛ "
                           "دوباره نگاه کن و درخواست تازه بده.")
            elif row["tries"] >= 10:
                c.execute("UPDATE approval SET voided='burned' WHERE id=?",
                          (row["id"],))
                self._audit(c, actor, "approval-burned", {"kind": kind})
                refusal = "این کد بیش از حد اشتباه وارد شد و سوخت."
            elif not hmac.compare_digest(
                    row["code_hash"], self._code_hash(code, row["payload_hash"])):
                c.execute("UPDATE approval SET tries=tries+1 WHERE id=?",
                          (row["id"],))
                self._audit(c, actor, "approval-wrong-code",
                            {"kind": kind, "try": row["tries"] + 1})
                refusal = "کد درست نیست."
            else:
                c.execute("UPDATE approval SET used_at=?, tries=tries+1 WHERE id=?",
                          (now(), row["id"]))
                self._audit(c, actor, "approval-used",
                            {"kind": kind, "payload": payload})
        if refusal:
            raise ControlError(refusal)
        return True

    def void_approvals(self, kind, why="changed"):
        with self.write() as c:
            n = c.execute(
                "UPDATE approval SET voided=? WHERE kind=? AND used_at=0 AND voided=''",
                (why, kind)).rowcount
            if n:
                self._audit(c, 0, "approval-void", {"kind": kind, "why": why, "n": n})
            return n

    # ------------------------------------------------------------- publishing

    def record_publish(self, actor, target, previous, update_ids, revision=None,
                       release=None):
        """Move the recorded pointer. The git ref is moved by the caller first.

        Order matters: the ref moves, the lane swaps, *then* this row is
        written. If the process dies midway the ref is still the truth and the
        next `ayar status` reconciles from it.

        `release` ({version, notes, bump}) names a forward publish. It lands in
        the same transaction as the pointer, so customers can never be on a
        commit whose number and notes were half written. A rollback passes
        none: the commit it returns to already has its name.
        """
        with self.write() as c:
            ctl = c.execute("SELECT * FROM control WHERE singleton=1").fetchone()
            if revision is not None and int(revision) != ctl["revision"]:
                raise ControlError(
                    "وضعیت از وقتی نگاه کردی عوض شده است. یک بار تازه کن و دوباره ببین.")
            c.execute(
                "UPDATE control SET published_commit=?, previous_commit=?,"
                " published_at=? WHERE singleton=1",
                (target, previous or "", now()))
            for uid in update_ids or []:
                c.execute(
                    "INSERT INTO update_log(id,published_at) VALUES(?,?) "
                    "ON CONFLICT(id) DO UPDATE SET published_at="
                    "CASE WHEN update_log.published_at=0 THEN excluded.published_at "
                    "ELSE update_log.published_at END",
                    (uid, now()))
            detail = {"target": target, "previous": previous,
                      "updates": list(update_ids or [])}
            if release:
                detail["version"] = self._name_release(
                    c, actor, target, list(update_ids or []), release)
            rev = self.bump(c)
            self._audit(c, actor, "publish", detail)
            return rev

    def _name_release(self, c, actor, target, update_ids, release):
        notes = clean_notes(release.get("notes"))
        have = c.execute("SELECT * FROM release WHERE commit_sha=?",
                         (target,)).fetchone()
        if have is not None:
            # The same commit published again (after a rollback) is the same
            # code, so it keeps its number; the notes are the ones just
            # approved.
            c.execute("UPDATE release SET notes=?, published_at=?, actor=? "
                      "WHERE seq=?",
                      (json.dumps(notes, ensure_ascii=False), now(),
                       int(actor or 0), have["seq"]))
            return have["version"]
        version = str(release.get("version") or "")
        if parse_version(version) is None:
            raise ControlError("شمارهٔ نسخه نامعتبر است: %s" % version)
        taken = [parse_version(r["version"]) for r in
                 c.execute("SELECT version FROM release")]
        if any(t is not None and t >= parse_version(version) for t in taken):
            raise ControlError(
                "نسخهٔ %s از نسخه‌های قبلی جلوتر نیست؛ یک بار تازه کن." % version)
        c.execute(
            "INSERT INTO release(version,commit_sha,notes,updates,bump,"
            "published_at,actor) VALUES(?,?,?,?,?,?,?)",
            (version, target, json.dumps(notes, ensure_ascii=False),
             json.dumps(update_ids, ensure_ascii=False),
             str(release.get("bump") or ""), now(), int(actor or 0)))
        return version

    # -------------------------------------------------------------- versions

    def releases(self, limit=12):
        """Named publishes, newest first. Empty before the table exists."""
        try:
            con = self.connect(readonly=True)
        except sqlite3.Error:
            return []
        try:
            rows = con.execute("SELECT * FROM release ORDER BY seq DESC LIMIT ?",
                               (int(limit),)).fetchall()
            return [_release_row(r) for r in rows]
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def release_for(self, commit):
        """The named publish of exactly this commit, or None."""
        if not commit:
            return None
        try:
            con = self.connect(readonly=True)
        except sqlite3.Error:
            return None
        try:
            row = con.execute("SELECT * FROM release WHERE commit_sha=?",
                              (commit,)).fetchone()
            return _release_row(row) if row else None
        except sqlite3.Error:
            return None
        finally:
            con.close()

    def latest_version(self):
        best = None
        for r in self.releases(limit=100000):
            v = parse_version(r["version"])
            if v is not None and (best is None or v > best[0]):
                best = (v, r["version"])
        return best[1] if best else None

    def next_version(self, bump="minor", target=None):
        """What publishing `target` would be called.

        A commit that already has a number keeps it (see `_name_release`);
        anything else counts on from the highest number ever given — not from
        what customers run now, because after a rollback that one is behind,
        and a number is never given twice.
        """
        have = self.release_for(target) if target else None
        if have:
            return have["version"]
        return bump_version(self.latest_version(), bump)

    def next_versions(self):
        latest = self.latest_version()
        return {kind: bump_version(latest, kind) for kind in BUMPS}

    def record_update_seen(self, uid, title=""):
        with self.write() as c:
            c.execute(
                "INSERT INTO update_log(id,title,first_seen) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET title="
                "CASE WHEN excluded.title<>'' THEN excluded.title "
                "ELSE update_log.title END",
                (uid, title, now()))

    def mark_removed(self, uid, actor=0):
        with self.write() as c:
            c.execute(
                "INSERT INTO update_log(id,removed_at) VALUES(?,?) "
                "ON CONFLICT(id) DO UPDATE SET removed_at=excluded.removed_at",
                (uid, now()))
            self._audit(c, actor, "update-removed", {"id": uid})

    def update_log(self):
        con = self.connect(readonly=True)
        try:
            return {r["id"]: dict(r) for r in con.execute("SELECT * FROM update_log")}
        finally:
            con.close()


# --------------------------------------------------------------------- identity

def identity(raw_cookie, ledger_path, secret, admins):
    """Who is making this request, read from the *customer* ledger.

    Deliberately takes the ledger path as an argument and is always pointed at
    the live one. With the test site on its own copy of the database, an
    identity read from that copy would be worth nothing: anyone who can write
    the copy could make themselves the publisher. Authority comes from the real
    book only.
    """
    import ayar_releases  # the existing, well-tested cookie verifier
    return ayar_releases.identity(raw_cookie, ledger_path, secret, admins)


def is_publisher(me):
    return bool(
        me and me.get("actor_id") == PUBLISHER_UID
        and me.get("admin") and not me.get("viewing"))
