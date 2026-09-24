"""Publishing: the one act on this box that it cannot authorise by itself.

THE GATE
--------
Four things must all be true before customers move. None of them is a clock,
and none can be satisfied by asserting it:

1. **You have been running at least this much code.** The test lane's commit
   must be the target or a descendant of it. Publishing something that has
   never served a page is exactly the thing this system exists to prevent.
2. **The target works against the customers' own data.** A fresh copy of the
   live ledger is taken, the target image is started against it with
   migrations *enabled*, and it must answer a real health check — plus the
   acceptance suites, run inside that same image. This is the dress rehearsal:
   it is what catches a migration that is fine on the test lane's copy and
   wrong on the book customers actually own.
3. **The queue is a straight line up to the target.** Enforced in ayar_queue.
4. **Mohsen typed the code.** See ayar_control.

WHY THE REHEARSAL MATTERS MORE NOW, NOT LESS
--------------------------------------------
Giving the test site its own database removed one hole and opened another. The
old shared ledger meant a migration reached customers *early* — before any
publish, which is how the silver incident happened. A separate ledger means a
migration reaches them *late*: the test lane migrates its copy, looks perfect,
and the published build then meets a customer ledger that has never been
touched. The rehearsal closes that, and `mohsen-system` no longer migrates the
gold ledger at all, so the only place a migration can happen is here, after it
has been proven on a copy.

ORDER OF OPERATIONS
-------------------
Snapshot, then refs, then container, then record. Every step before the
container swap is reversible, and the swap itself does not drop a request. If
the process dies at any point the git refs are still the truth and `ayar
status` reconciles from them.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import ayar_control
import ayar_lanes
import ayar_notify
import ayar_queue

REHEARSAL = ayar_lanes.STATE / "rehearsal"
LEDGER_SNAPSHOTS = ayar_lanes.STATE / "ledger-snapshots"
KEEP_LEDGER_SNAPSHOTS = 12

# Two suites, run in two places, because they prove different things.
#
# The ledger suite tests the APPLICATION, so it runs inside the target image —
# that is the artifact customers will get.
#
# The release suite tests this tooling, which is host-side. Run inside the image
# it skipped 27 of its 46 tests (no git, and ayar_lanes/ayar_gate/ayar_publish
# are deliberately not shipped), so the gate it was supposed to be had a hole in
# it. It runs on the host instead, from a worktree at the target commit — the
# version being published, not whatever the checkout happens to hold.
IMAGE_SUITES = (
    ("ledger", "python scripts/test-gold-shop.py"),
)
HOST_SUITES = (
    ("release", ["python3", "scripts/test-ayar-release.py"]),
)


def _why(output):
    """A short, readable reason out of a test run's output.

    The first version sent the last 2000 characters of a traceback to Telegram,
    where it was cut mid-word at «FileNot» — a notice that says something broke
    and nothing about what. unittest's own summary lines are the useful part.
    """
    lines = [l.rstrip() for l in (output or "").splitlines() if l.strip()]
    summary = [l for l in lines if l.startswith(("FAILED", "OK", "Ran "))]
    named = [l for l in lines if l.startswith(("FAIL:", "ERROR:"))][:4]
    causes = [l.strip() for l in lines
              if "Error:" in l or "error:" in l][-3:]
    picked = named + causes + summary[-2:]
    return "\n".join(picked) if picked else "\n".join(lines[-8:])


class PublishError(RuntimeError):
    """Operator-facing, in Persian."""


def _titles(updates, ids):
    byid = {u.id: u for u in updates}
    return [byid[i].title for i in ids if i in byid]


# ------------------------------------------------------------------- the plan

def published_base(store):
    """What customers run, read from the authority — not from the git ref.

    The agent has to be able to write `.git` (it commits for a living), so it
    can also move any ref in there, `refs/ayar/published` included. Moving that
    ref would rewrite what the queue believes customers already have, which is
    a way to make an update invisible and ship it unnoticed.

    So the control database — root-owned, mode 0700, outside the repo and out
    of the agent's reach — is the authority, and the ref is a mirror kept for
    humans and for `git log ayar/published..HEAD`. `ayar doctor` reports any
    divergence between the two rather than silently trusting either.
    """
    state = store.state()
    base = state["published_commit"] or ayar_queue.rev(ayar_queue.PUBLISHED_REF)
    if not base:
        raise PublishError("مبنای انتشار مشخص نیست؛ اول bootstrap لازم است.")
    return base


def plan(store, ticked=None):
    """What publishing `ticked` would do, without doing any of it."""
    state = store.state()
    base = published_base(store)
    head = (store.lane("test") or {}).get("commit_sha") or ayar_queue.rev("HEAD")
    updates, loose = ayar_queue.build(base, head)
    out = {
        "base": base,
        "head": head,
        "revision": state["revision"],
        "updates": [
            {
                "id": u.id, "title": u.title, "detail": u.detail,
                "area": u.area, "risk": u.risk, "known": u.known,
                "removed": u.removed, "commits": len(u.commits),
                "last": u.last, "at": u.commits[-1].at if u.commits else 0,
            }
            for u in updates
        ],
        "loose": [{"sha": c.short, "subject": c.subject} for c in loose],
    }
    # Always present, so a caller reading `plan()["target"]` gets an empty
    # string and its own refusal rather than a KeyError that surfaces as
    # «مرکز انتشار موقتاً در دسترس نیست» — a 503 that says nothing about what
    # the operator actually did wrong.
    out["target"] = ""
    out["selected"] = []
    out["titles"] = []
    out["blocked"] = ""
    if ticked:
        try:
            target, selected = ayar_queue.select(base, head, ticked)
            out["target"] = target
            out["selected"] = selected
            out["titles"] = _titles(updates, selected)
            out["blocked"] = ""
        except ayar_queue.QueueError as exc:
            out["target"] = ""
            out["selected"] = []
            out["error"] = ayar_queue.message(exc)
            out["blocked"] = ayar_queue.blocked_by(exc)
    return out


def payload_for(target, selected, revision, version=None, notes=None):
    """Exactly what an approval code is bound to.

    Anything in here changing invalidates the outstanding code — which is why
    the revision is part of it: a rollback or a removal between asking and
    typing must not be able to slip past an approval Mohsen gave for something
    else. The version and the notes are in it for the same reason: the code on
    his phone approves the words customers will read, not only the commit.
    """
    payload = {"target": target, "updates": sorted(selected),
               "revision": revision}
    if version is not None:
        payload["version"] = version
    if notes is not None:
        payload["notes"] = list(notes)
    return payload


def release_for_publish(store, target, notes, bump):
    """(version, notes) for publishing `target`, or a refusal.

    Checked before anything else in both steps, so a missing note is said
    before a code is sent — never after the rehearsal has spent minutes.
    """
    notes = ayar_control.clean_notes(notes)
    bump = bump or "minor"
    if bump not in ayar_control.BUMPS:
        raise PublishError("نوع نسخه نامعتبر است.")
    return store.next_version(bump, target), notes, bump


# ------------------------------------------------------------------ the gate

def descends_from(candidate, ancestor):
    """True when `candidate` contains `ancestor` in its history."""
    if candidate == ancestor:
        return True
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, candidate],
        cwd=str(ayar_queue.ROOT), stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    return proc.returncode == 0


def check_seen_on_test(store, target):
    lane = store.lane("test") or {}
    running = lane.get("commit_sha") or ""
    if not running:
        raise PublishError("سایت تست هنوز هیچ نسخه‌ای را سرو نمی‌کند.")
    if not descends_from(running, target):
        raise PublishError(
            "این نسخه روی سایت تست نبوده است. اول همان را روی سایت تست "
            "بالا بیاور و ببین، بعد منتشر کن.")
    return running


def rehearse(store, target, run_tests=True):
    """Dress rehearsal against a copy of the customers' ledger.

    Returns (ok, detail). Leaves nothing behind: the copy and the container are
    removed either way, and the live ledger is never opened for writing.
    """
    ayar_lanes.require_host_netns()
    REHEARSAL.mkdir(parents=True, exist_ok=True)
    copy = REHEARSAL / "gold-shop.sqlite"
    for stale in REHEARSAL.glob("gold-shop.sqlite*"):
        stale.unlink(missing_ok=True)
    ayar_lanes.snapshot_ledger(ayar_lanes.LIVE_LEDGER, copy)

    tag, digest = ayar_lanes.build_image(
        target, prefix=ayar_lanes.REHEARSAL_PREFIX)

    if run_tests:
        logs = ayar_lanes.STATE / "test-logs"
        logs.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())

        for name, cmd in IMAGE_SUITES:
            proc = subprocess.run(
                ["docker", "run", "--rm", "--network", "none",
                 "--memory", "640m", "--cpus", "0.9", "--pids-limit", "192",
                 "-v", "%s/scripts:/app/scripts:ro" % ayar_queue.ROOT,
                 "--entrypoint", "sh", tag, "-c",
                 "mkdir -p /opt && ln -sfn /app /opt/mohsen-app && " + cmd],
                text=True, capture_output=True, timeout=1800)
            output = (proc.stdout or "") + (proc.stderr or "")
            path = logs / ("%s-%s.log" % (stamp, name))
            path.write_text(output, encoding="utf-8")
            if proc.returncode != 0:
                return False, "تست «%s» رد شد:\n%s\n\nلاگ کامل: %s" % (
                    name, _why(output), path)

        # On the host, from the target commit — see the note on HOST_SUITES.
        with ayar_lanes.worktree(target) as tree:
            for name, argv in HOST_SUITES:
                proc = subprocess.run(
                    argv, cwd=str(tree), text=True, capture_output=True,
                    timeout=1800,
                    env=dict(os.environ, AYAR_REPO=str(tree),
                             PYTHONPATH=str(tree)))
                output = (proc.stdout or "") + (proc.stderr or "")
                path = logs / ("%s-%s.log" % (stamp, name))
                path.write_text(output, encoding="utf-8")
                if proc.returncode != 0:
                    return False, "تست «%s» رد شد:\n%s\n\nلاگ کامل: %s" % (
                        name, _why(output), path)
                if "reduced suite" in output:
                    return False, (
                        "تست «%s» روی میزبان هم ناقص اجرا شد — یعنی دروازه "
                        "توخالی است.\n%s\n\nلاگ کامل: %s"
                        % (name, _why(output), path))

    # Migrations ENABLED on purpose: this is the only place we get to find out
    # what the target does to a real customer book before it does it.
    port = ayar_lanes.free_port(
        taken={int((store.lane(n) or {}).get("port") or 0)
               for n in ayar_control.LANES})
    name = "ayar-rehearsal-%s" % time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    env = ayar_lanes.lane_env("stable", target, REHEARSAL)
    env["AYAR_SKIP_MIGRATIONS"] = "0"
    env["AYAR_OUTBOX"] = "/outbox"          # a rehearsal reaches nobody
    env["GOLD_BOT_TOKEN"] = "rehearsal"
    env["RESEND_API_KEY"] = "rehearsal"
    env["AYAR_SCHEMA_DIGEST"] = ayar_lanes.schema_digest(copy)
    env_file = ayar_lanes.STATE / (".env-%s" % name)
    env_file.write_text("".join("%s=%s\n" % kv for kv in env.items()),
                        encoding="utf-8")
    env_file.chmod(0o600)
    outbox = REHEARSAL / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    try:
        ayar_lanes.docker(
            "run", "-d", "--name", name, "--restart", "no",
            "--memory", ayar_lanes.MEMORY, "--memory-swap", ayar_lanes.MEMORY,
            "--cpus", ayar_lanes.CPUS, "--pids-limit", "128",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
            "--env-file", str(env_file),
            "-p", "127.0.0.1:%d:3000" % port,
            "-v", "%s:/app/data" % REHEARSAL,
            "-v", "%s:/outbox" % outbox,
            "--entrypoint", "python", tag, "ayar_web.py", timeout=180)
    finally:
        env_file.unlink(missing_ok=True)
    try:
        ok, why = ayar_lanes.probe(port, expect_commit=target)
        if not ok:
            return False, "روی دادهٔ واقعی بالا نیامد: %s\n%s" % (
                why, ayar_lanes.container_logs(name))
        migrated = ayar_lanes.schema_digest(copy)
        # The tag travels back so publish deploys THIS image — the one just
        # proven — instead of rebuilding and shipping something that was never
        # rehearsed.
        return True, json.dumps({"image": digest, "tag": tag,
                                 "schema": migrated}, ensure_ascii=False)
    finally:
        ayar_lanes.stop_container(name)
        shutil.rmtree(outbox, ignore_errors=True)


def apply_migrations(tag, target):
    """Run the target build's migrations against the REAL ledger, once.

    A separate one-shot container rather than a flag on the lane, because
    `ayar_web.main` unconditionally forces `AYAR_SKIP_MIGRATIONS=1` before it
    opens the database — a serving process is never allowed to migrate. That is
    the right rule (it is what stopped the test site rewriting customers' rows),
    but it means migrating has to be its own deliberate step, and this is it.

    It runs only after the rehearsal proved the same migration on a copy, and
    only after a snapshot of the live ledger has been taken. Returns
    (ok, detail); on failure the caller aborts the publish and names the
    snapshot rather than trying to guess its way back.
    """
    proc = subprocess.run(
        ["docker", "run", "--rm", "--network", "none",
         "--memory", "640m", "--cpus", "0.9", "--pids-limit", "128",
         "-e", "AYAR_SKIP_MIGRATIONS=0", "-e", "MOHSEN_DISABLE_BOT=1",
         "-e", "GOLD_REMINDER_OFF=1",
         "-v", "%s:/app/data" % ayar_lanes.LIVE_DATA,
         "--entrypoint", "python", tag, "-c",
         "import gold_shop; gold_shop.db(); print('migrated')"],
        text=True, capture_output=True, timeout=1800)
    if proc.returncode != 0:
        return False, (proc.stdout or proc.stderr or "")[-2000:]
    return True, (proc.stdout or "").strip()


def snapshot_live_ledger(tag):
    LEDGER_SNAPSHOTS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    dest = LEDGER_SNAPSHOTS / ("%s-%s.sqlite" % (stamp, tag[:12]))
    ayar_lanes.snapshot_ledger(ayar_lanes.LIVE_LEDGER, dest)
    for stale in sorted(LEDGER_SNAPSHOTS.glob("*.sqlite"))[:-KEEP_LEDGER_SNAPSHOTS]:
        stale.unlink(missing_ok=True)
    return dest


# --------------------------------------------------------------- the two steps

def request(store, me, ticked, actor=0, notes=None, bump="minor"):
    """Step one: check everything checkable, then send a code to Telegram."""
    if not ayar_control.is_publisher(me):
        ayar_notify.alarm("تلاش برای انتشار بدون اجازه",
                          "actor=%s" % (me or {}).get("actor_id"))
        raise PublishError("اجازهٔ انتشار نداری.")
    if not ticked:
        raise PublishError("هیچ آپدیتی انتخاب نشده است.")
    info = plan(store, ticked)
    if info.get("error"):
        raise PublishError(info["error"])
    target = info["target"]
    if target == info["base"]:
        raise PublishError("همین نسخه الان دست مشتری‌هاست.")
    version, notes, bump = release_for_publish(store, target, notes, bump)
    check_seen_on_test(store, target)
    payload = payload_for(target, info["selected"], info["revision"],
                          version, notes)
    code = store.request_approval("publish", payload, actor=actor)
    ayar_notify.approval_code(
        code,
        "انتشار نسخهٔ %s برای مشتری‌ها — %d آپدیت (کامیت %s):"
        % (version, len(info["selected"]), target[:10]),
        info.get("titles") or [], notes=notes)
    return {"ok": True, "target": target, "selected": info["selected"],
            "titles": info.get("titles") or [], "revision": info["revision"],
            "version": version, "notes": notes, "bump": bump}


def publish(store, me, ticked, code, actor=0, notes=None, bump="minor"):
    """Step two: spend the code and move customers, or change nothing."""
    if not ayar_control.is_publisher(me):
        ayar_notify.alarm("تلاش برای انتشار بدون اجازه",
                          "actor=%s" % (me or {}).get("actor_id"))
        raise PublishError("اجازهٔ انتشار نداری.")
    if not ticked:
        raise PublishError("هیچ آپدیتی انتخاب نشده است.")
    info = plan(store, ticked)
    if info.get("error"):
        raise PublishError(info["error"])
    target, selected = info["target"], info["selected"]
    if target == info["base"]:
        raise PublishError("همین نسخه الان دست مشتری‌هاست.")
    version, notes, bump = release_for_publish(store, target, notes, bump)
    check_seen_on_test(store, target)

    # The code is spent BEFORE the long work, and bound to this exact payload.
    # Spending late would leave a window where the plan could move underneath
    # an approval already given.
    store.consume_approval(
        "publish",
        payload_for(target, selected, info["revision"], version, notes), code,
        actor=actor)

    ok, detail = rehearse(store, target)
    if not ok:
        store.audit(actor, "publish-rehearsal-failed",
                    {"target": target, "why": detail[:1000]})
        ayar_notify.alarm("پروِ انتشار رد شد — چیزی منتشر نشد", detail[:500])
        raise PublishError("پروِ انتشار روی دادهٔ واقعی رد شد:\n%s" % detail)

    snapshot = snapshot_live_ledger(target)
    previous = info["base"]

    # Snapshot first, THEN migrate. The rehearsal already ran this exact
    # migration against a copy of this exact ledger minutes ago, so a failure
    # here is unexpected — which is precisely why it stops everything and hands
    # over the snapshot path instead of improvising a repair.
    proven = json.loads(detail)
    tag, digest = proven["tag"], proven["image"]
    migrated, note = apply_migrations(tag, target)
    if not migrated:
        store.audit(actor, "publish-migration-failed",
                    {"target": target, "why": note[:1000],
                     "snapshot": str(snapshot)})
        ayar_notify.alarm(
            "مهاجرت داده در انتشار شکست خورد",
            "چیزی منتشر نشد. عکس دفتر درست قبلش: %s\n%s"
            % (snapshot, note[:300]))
        raise PublishError(
            "مهاجرت داده روی دفتر واقعی شکست خورد و انتشار متوقف شد.\n"
            "عکس دفتر درست پیش از این مرحله: %s\n%s" % (snapshot, note))

    # Refs first: if everything after this dies, git still says what customers
    # are meant to be running and `ayar status` repairs the rest.
    ayar_queue.set_ref(ayar_queue.PREVIOUS_REF, previous)
    ayar_queue.set_ref(ayar_queue.PUBLISHED_REF, target)

    old_stable = store.lane("stable") or {}
    swapped, note = ayar_lanes.swap(store, "stable", target,
                                    image=(tag, digest), keep_old=True)
    if not swapped:
        ayar_queue.set_ref(ayar_queue.PUBLISHED_REF, previous)
        store.audit(actor, "publish-failed", {"target": target, "why": note[:1000]})
        ayar_notify.alarm("انتشار ناموفق — مشتری‌ها دست نخوردند", note[:500])
        raise PublishError("نسخهٔ جدید بالا نیامد؛ هیچ‌چیز عوض نشد:\n%s" % note)

    if old_stable.get("container"):
        store.set_lane("previous", commit_sha=old_stable.get("commit_sha", ""),
                       image=old_stable.get("image", ""),
                       container=old_stable.get("container", ""),
                       port=int(old_stable.get("port") or 0),
                       started=old_stable.get("started") or 0,
                       healthy_at=old_stable.get("healthy_at") or 0,
                       note="rolled from stable")
    previous_version = (store.release_for(previous) or {}).get("version", "")
    store.record_publish(actor, target, previous, selected,
                         revision=info["revision"],
                         release={"version": version, "notes": notes,
                                  "bump": bump})
    store.audit(actor, "publish-snapshot", {"ledger": str(snapshot)})
    ayar_lanes.reap(store)
    ayar_notify.published(target, previous, selected, info.get("titles") or [],
                          version=version, previous_version=previous_version,
                          notes=notes)
    return {"ok": True, "target": target, "previous": previous,
            "updates": selected, "snapshot": str(snapshot),
            "version": version, "notes": notes}


def rollback(store, me, why="", actor=0):
    """Take customers back one step. No code required — see below.

    Rollback is the safe direction and the moment it is needed is the worst
    moment to be hunting for a phone. An agent cannot reach this: it has no
    session on the customers' domain and no access to the control plane. What
    it does get is a loud notice, every time.
    """
    if not ayar_control.is_publisher(me):
        ayar_notify.alarm("تلاش برای برگرداندن نسخه بدون اجازه",
                          "actor=%s" % (me or {}).get("actor_id"))
        raise PublishError("اجازه نداری.")
    state = store.state()
    # Same reasoning as published_base: the database is the authority here,
    # the ref only a mirror.
    previous = state["previous_commit"] or ayar_queue.rev(ayar_queue.PREVIOUS_REF)
    current = state["published_commit"]
    if not previous:
        raise PublishError("نسخهٔ قبلی‌ای برای برگشت ثبت نشده است.")
    if previous == current:
        raise PublishError("همین الان روی نسخهٔ قبلی هستی.")

    lane = store.lane("previous") or {}
    if lane.get("commit_sha") == previous and lane.get("port"):
        ok, _ = ayar_lanes.probe(int(lane["port"]), expect_commit=previous, tries=6)
        if ok:
            store.set_lane("stable", commit_sha=previous,
                           image=lane.get("image", ""),
                           container=lane.get("container", ""),
                           port=int(lane["port"]),
                           started=ayar_control.now(),
                           healthy_at=ayar_control.now(), note="rollback")
            store.set_lane("previous", commit_sha="", image="", container="",
                           port=0, note="consumed by rollback")
            ayar_queue.set_ref(ayar_queue.PUBLISHED_REF, previous)
            store.record_publish(actor, previous, current, [])
            _tell_rolled_back(store, previous, current, why)
            return {"ok": True, "target": previous, "instant": True}

    ok, note = ayar_lanes.swap(store, "stable", previous)
    if not ok:
        ayar_notify.alarm("برگشت به نسخهٔ قبل شکست خورد", note[:500])
        raise PublishError("برگشت ممکن نشد:\n%s" % note)
    ayar_queue.set_ref(ayar_queue.PUBLISHED_REF, previous)
    store.record_publish(actor, previous, current, [])
    _tell_rolled_back(store, previous, current, why)
    return {"ok": True, "target": previous, "instant": False}


def _tell_rolled_back(store, previous, current, why):
    ayar_notify.rolled_back(
        previous, current, why,
        version=(store.release_for(previous) or {}).get("version", ""),
        from_version=(store.release_for(current) or {}).get("version", ""))
