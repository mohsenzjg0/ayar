#!/usr/bin/env python3
"""`ayar` — the one command for the عیار release system.

    ayar status                    where everything stands
    ayar test                      build HEAD, prove it, put it on the test site
    ayar refresh-data              re-copy the customers' ledger onto the test site
    ayar queue                     what is waiting for customers
    ayar remove <id>               undo an update completely, test site included
    ayar outbox                    what the test site would have sent
    ayar reap                      remove containers and images no lane owns
    ayar bootstrap                 first install only
    ayar adopt                     bring the customers' lane up on what they already run
    ayar doctor                    check the whole machine and say what is wrong

Publishing is deliberately NOT here. It happens in the release centre on
ayardevelop.com, needs the code that arrives on Mohsen's Telegram, and is
reachable by nothing that runs on this box. A CLI subcommand for it would be a
door with the lock painted on.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ENV_FILE = Path("/etc/ayar-release.env")
CONTROL_INSTALLER = ROOT / "deploy" / "install-ayar-release.py"
RELEASE_TEST_SUITE = ROOT / "scripts" / "test-ayar-release.py"


def _load_env():
    """Read the gateway's root-only environment before anything imports.

    Without this the CLI has no Telegram credentials, so `ayar test` would
    report success while every notification it thinks it sent went nowhere —
    a silent failure in exactly the channel whose job is to stop failures
    being silent. Existing variables win, so a caller can still override.

    It must run before the ayar_* imports: several of them read AYAR_STATE and
    AYAR_REPO at module level.
    """
    try:
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())
    except OSError:
        pass                    # not installed yet; `doctor` will say so


# The CLI exits straight after sending, so notification threads would be killed
# mid-flight by process teardown unless we send synchronously.
os.environ.setdefault("AYAR_NOTIFY_SYNC", "1")
_load_env()

import ayar_control          # noqa: E402
import ayar_lanes            # noqa: E402
import ayar_notify           # noqa: E402
import ayar_outbox           # noqa: E402
import ayar_publish          # noqa: E402
import ayar_queue            # noqa: E402

ayar_notify.SYNC = True

TEHRAN = 12600              # +03:30, the only clock Mohsen reads


def when(ts):
    if not ts:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(int(ts) + TEHRAN))


def out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def store():
    return ayar_control.Store()


def gateway_check():
    """Compare the root-owned release gateway with this committed checkout."""
    return subprocess.run(
        [sys.executable, str(CONTROL_INSTALLER), "--check"],
        cwd=str(ROOT), text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT)


def sync_gateway_after_test():
    """Install gateway changes only after this HEAD has passed on the test lane.

    `ayar-test-deploy` is the agent's single root entry point.  Keeping the
    separately installed control plane current here means a gateway change
    cannot be committed and tested successfully while the browser continues to
    talk to old code.  Publishing authority is untouched: this only refreshes
    the service which implements the existing approval gate.
    """
    check = gateway_check()
    if check.returncode == 0:
        return True, ""
    if os.geteuid() != 0:
        return False, (
            "کنترل‌پلین نصب‌شده با این کامیت فرق دارد، اما همگام‌سازی آن "
            "فقط از مسیر sudo ayar-test-deploy مجاز است.\n%s"
            % check.stdout.strip())

    print("کنترل‌پلین عیار هم تغییر کرده؛ پیش از نصب، تست انتشار اجرا می‌شود.")
    tests = subprocess.run(
        [sys.executable, str(RELEASE_TEST_SUITE)], cwd=str(ROOT), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if tests.returncode != 0:
        return False, "تست کنترل‌پلین رد شد؛ نسخهٔ نصب‌شده دست نخورد:\n%s" % tests.stdout

    installed = subprocess.run(
        [sys.executable, str(CONTROL_INSTALLER), "--install"],
        cwd=str(ROOT), text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT)
    if installed.returncode != 0:
        return False, "نصب کنترل‌پلین شکست خورد:\n%s" % installed.stdout

    final = gateway_check()
    if final.returncode != 0:
        return False, "کنترل‌پلین بعد از نصب هنوز متفاوت است:\n%s" % final.stdout
    print("کنترل‌پلین عیار با همان کامیت سایت تست همگام شد.")
    return True, ""


# --------------------------------------------------------------------- status

def cmd_status(args):
    s = store()
    st = s.state()
    published = st["published_commit"] or ayar_queue.rev(ayar_queue.PUBLISHED_REF)
    head = ayar_queue.rev("HEAD")
    test_commit = st["lanes"].get("test", {}).get("commit_sha") or ""
    customers = (s.release_for(published) or {}).get("version", "")
    ahead = ""
    if published and test_commit and test_commit != published:
        try:
            waiting_on_test, _ = ayar_queue.build(published, test_commit)
            ahead = " + %d آپدیت" % len(
                [u for u in waiting_on_test if not u.removed])
        except ayar_queue.QueueError:
            pass
    print("مشتری‌ها       : نسخهٔ %s   %s   (%s)" % (
        customers or "—", (published or "—")[:10], when(st["published_at"])))
    print("سایت تست      : نسخهٔ %s%s   %s" % (
        customers or "—", ahead, (test_commit or "—")[:10]))
    print("آخرین کامیت   : %s" % (head or "—")[:10])
    print("نسخهٔ بعدی     : %s" % s.next_versions()["minor"])
    print("نسخهٔ کنترل    : %d" % st["revision"])
    print()
    for name in ayar_control.LANES:
        lane = st["lanes"].get(name) or {}
        alive = "—"
        if lane.get("port"):
            ok, _ = ayar_lanes.probe(int(lane["port"]), tries=1)
            alive = "سالم" if ok else "بی‌پاسخ"
        named = (s.release_for(lane.get("commit_sha") or "") or {}).get("version", "")
        print("خط %-9s: %-10s %-8s پورت %-5s %s" % (
            name, (lane.get("commit_sha") or "—")[:10], named or "",
            lane.get("port") or "—", alive))
    print()
    if not published:
        print("هنوز bootstrap نشده است.")
        return 0
    updates, loose = ayar_queue.build(published, head)
    waiting = [u for u in updates if not u.removed]
    print("در صف برای مشتری‌ها: %d آپدیت" % len(waiting))
    for u in updates:
        mark = "🗑" if u.removed else ("⚠️" if not u.known else "•")
        print("  %s %-22s %s" % (mark, u.id, u.title))
    if loose:
        print()
        print("⚠️ %d کامیت بدون شناسنامه — تا تعیین تکلیف نشوند، انتشار از "
              "آن‌ها رد نمی‌شود:" % len(loose))
        for c in loose:
            print("   %s %s" % (c.short, c.subject[:70]))
    return 0


# ----------------------------------------------------------------- test lane

def cmd_test(args):
    """Build HEAD, prove it answers, and only then put it on the test site."""
    s = store()
    ayar_lanes.require_host_netns()
    commit = ayar_queue.rev("HEAD")
    if not commit:
        print("HEAD خوانده نشد.", file=sys.stderr)
        return 2
    subject = ayar_queue.git("log", "-1", "--format=%s", commit)
    # Only TRACKED modifications block. The image is built from a detached
    # worktree at this commit, so an untracked file cannot reach it however
    # much it looks like clutter — refusing on one would just teach whoever
    # hits it to reach for --allow-dirty, which is the flag that matters.
    modified = ayar_queue.git("status", "--porcelain", "--untracked-files=no")
    if modified and not args.allow_dirty:
        print("فایل‌های ردیابی‌شده تغییر کرده‌اند و کامیت نشده‌اند. سایت تست "
              "فقط چیزی را نشان می‌دهد که کامیت شده باشد:\n%s" % modified[:800],
              file=sys.stderr)
        return 2
    untracked = ayar_queue.git("ls-files", "--others", "--exclude-standard")
    if untracked:
        print("(%d فایل ردیابی‌نشده هست؛ در بیلد نمی‌آید.)"
              % len(untracked.splitlines()))

    current = (s.lane("test") or {}).get("commit_sha") or ""
    if current == commit and not args.force:
        synced, why = sync_gateway_after_test()
        if not synced:
            print(why, file=sys.stderr)
            return 1
        print("سایت تست همین حالا روی %s است." % commit[:10])
        return 0

    updates, _ = ayar_queue.build(
        s.state()["published_commit"] or commit, commit)
    for u in updates:
        s.record_update_seen(u.id, u.title)

    ok, detail = ayar_lanes.swap(s, "test", commit)
    if not ok:
        kept = (s.lane("test") or {}).get("commit_sha") or ""
        s.audit(0, "test-failed", {"commit": commit, "why": detail[:1000]})
        ayar_notify.test_failed(commit, subject, detail.splitlines()[0][:200], kept)
        print("سایت تست بالا نیامد؛ نسخهٔ قبلی سر جایش ماند.\n%s" % detail,
              file=sys.stderr)
        return 1
    s.audit(0, "test-updated", {"commit": commit, "subject": subject})
    trailer = ayar_queue.trailers(
        ayar_queue.git("log", "-1", "--format=%B", commit))
    if not ayar_notify.test_updated(commit, subject, trailer):
        print("هشدار: پیام اطلاع‌رسانی تلگرام ارسال نشد.", file=sys.stderr)
    ayar_lanes.reap(s)
    synced, why = sync_gateway_after_test()
    if not synced:
        s.audit(0, "gateway-sync-failed", {"commit": commit, "why": why[:1000]})
        ayar_notify.alarm("کنترل‌پلین عیار تازه نشد", why[:500])
        print("سایت تست به‌روز شد، اما کنترل‌پلین تازه نشد:\n%s" % why,
              file=sys.stderr)
        return 1
    print("سایت تست روی %s است." % commit[:10])
    return 0


def cmd_refresh_data(args):
    s = store()
    path = ayar_lanes.refresh_test_data()
    billing = ayar_lanes.TEST_DATA / "ayar-billing.sqlite"
    s.audit(0, "test-data-refreshed",
            {"ledger": str(path), "billing": str(billing)})
    lane = s.lane("test") or {}
    if lane.get("commit_sha"):
        # The container holds the old file open; it has to be restarted to see
        # the new one. Same swap path, so the site never goes dark.
        ok, note = ayar_lanes.swap(s, "test", lane["commit_sha"])
        if not ok:
            print("داده تازه شد ولی کانتینر بالا نیامد:\n%s" % note,
                  file=sys.stderr)
            return 1
    print("دفتر و دادهٔ پرداخت سایت تست از نسخهٔ زنده تازه شدند: %s" % path.parent)
    return 0


# --------------------------------------------------------------------- queue

def cmd_queue(args):
    s = store()
    info = ayar_publish.plan(s, args.tick or None)
    out(info)
    return 0


def cmd_remove(args):
    s = store()
    base = ayar_publish.published_base(s)
    head = ayar_queue.rev("HEAD")
    cat = ayar_queue.catalogue()
    updates, _ = ayar_queue.build(base, head, cat)
    target = next((u for u in updates if u.id == args.id), None)
    if target is None:
        print("آپدیت «%s» در صف نیست." % args.id, file=sys.stderr)
        return 2
    plan = ayar_queue.revert_plan(args.id, base, head, cat)
    print("«%s» — %d کامیت برگردانده می‌شود:" % (target.title, len(plan)))
    for c in plan:
        print("   %s %s" % (c.short, c.subject[:70]))
    if not args.yes:
        print("\nبرای انجام: ayar remove %s --yes" % args.id)
        return 0
    sha, n = ayar_queue.remove(args.id, base, head, cat)
    s.mark_removed(args.id)
    ayar_notify.update_removed(args.id, target.title, n)
    print("حذف شد (%s). حالا «ayar test» بزن تا از سایت تست هم برود." % sha[:10])
    return 0


# -------------------------------------------------------------------- outbox

def cmd_outbox(args):
    os.environ.setdefault("AYAR_OUTBOX", str(ayar_lanes.OUTBOX))
    if args.clear:
        print("پاک شد: %d پیام" % ayar_outbox.clear())
        return 0
    messages = ayar_outbox.read(args.limit)
    if not messages:
        print("صندوق تست خالی است.")
        return 0
    for m in messages:
        print("── %s  %s" % (when(m.get("at")), m.get("kind")))
        print("   به     : %s" % m.get("to"))
        if m.get("subject"):
            print("   موضوع  : %s" % m.get("subject"))
        body = (m.get("body") or "").strip().replace("\n", "\n            ")
        print("   متن    : %s" % body[:600])
        print()
    return 0


# ---------------------------------------------------------------------- upkeep

def cmd_reap(args):
    s = store()
    removed = ayar_lanes.reap(s, dry_run=args.dry_run)
    out(removed)
    return 0


def cmd_bootstrap(args):
    """First install: adopt what is already serving customers, change nothing."""
    s = store()
    published = args.commit or ayar_queue.rev("HEAD")
    s.initialize(published_commit=published)
    if not ayar_queue.rev(ayar_queue.PUBLISHED_REF):
        ayar_queue.set_ref(ayar_queue.PUBLISHED_REF, published)
    print("مبنای انتشار: %s" % published[:10])
    print("ref: %s" % ayar_queue.PUBLISHED_REF)
    return 0


def cmd_adopt(args):
    """Bring up the customers' lane on the commit they are ALREADY running.

    Part of the cutover, and deliberately not a publish: the target is whatever
    `published_commit` already says, so nothing about what customers see
    changes. It only moves them from the old system's container to this one's,
    and the swap waits for a real health check before anything is repointed.
    """
    s = store()
    ayar_lanes.require_host_netns()
    commit = ayar_publish.published_base(s)
    current = (s.lane("stable") or {}).get("commit_sha") or ""
    if current == commit and not args.force:
        print("خط مشتری‌ها همین حالا روی %s است." % commit[:10])
        return 0
    print("ساخت و بالا آوردن نسخهٔ مشتری‌ها روی %s …" % commit[:10])
    ok, detail = ayar_lanes.swap(s, "stable", commit)
    if not ok:
        print("بالا نیامد؛ هیچ‌چیز عوض نشد:\n%s" % detail, file=sys.stderr)
        return 1
    s.audit(0, "stable-adopted", {"commit": commit})
    print("خط مشتری‌ها روی %s است (همان چیزی که از قبل داشتند)." % commit[:10])
    return 0


def cmd_doctor(args):
    """Say what is wrong, in the order it would bite."""
    problems, notes = [], []
    s = store()

    gateway = gateway_check()
    if gateway.returncode != 0:
        problems.append(
            "کنترل‌پلین نصب‌شده با مخزن یکی نیست؛ sudo ayar-test-deploy "
            "آن را بعد از تست همگام می‌کند. (%s)"
            % "; ".join(gateway.stdout.splitlines()[:3]))

    if not ayar_lanes.in_host_netns():
        problems.append("این شل داخل فضای شبکهٔ جداست؛ بررسی سلامت معتبر نیست.")

    if not Path(ayar_control.DB).exists():
        problems.append("پایگاه کنترل ساخته نشده (ayar bootstrap).")
        out({"problems": problems, "notes": notes})
        return 1

    st = s.state()
    ref = ayar_queue.rev(ayar_queue.PUBLISHED_REF)
    if not ref:
        problems.append("ref %s وجود ندارد." % ayar_queue.PUBLISHED_REF)
    elif ref != st["published_commit"]:
        problems.append(
            "ref گیت (%s) با پایگاه کنترل (%s) یکی نیست."
            % (ref[:10], (st["published_commit"] or "—")[:10]))

    for name in ayar_control.LANES:
        lane = st["lanes"].get(name) or {}
        if name == "previous" and not lane.get("container"):
            notes.append("خط previous خالی است (برگشت آنی ندارد).")
            continue
        if not lane.get("container"):
            problems.append("خط %s کانتینری ندارد." % name)
            continue
        alive = ayar_lanes.docker(
            "ps", "-q", "-f", "name=^%s$" % lane["container"], check=False)
        if not alive:
            problems.append("کانتینر خط %s (%s) بالا نیست."
                            % (name, lane["container"]))
            continue
        ok, why = ayar_lanes.probe(int(lane["port"] or 0), tries=3)
        if not ok:
            problems.append("خط %s جواب سلامت نمی‌دهد: %s" % (name, why))

    test_db = ayar_lanes.TEST_DATA / "gold-shop.sqlite"
    if not test_db.exists():
        problems.append("دیتابیس سایت تست وجود ندارد (ayar refresh-data).")
    elif test_db.resolve() == ayar_lanes.LIVE_LEDGER.resolve():
        problems.append("دیتابیس سایت تست همان دفتر مشتری‌هاست — خطر جدی.")

    if not ayar_notify.creds()[0]:
        problems.append("توکن تلگرام برای اطلاع‌رسانی تنظیم نشده است.")

    stale = [n for n in ayar_lanes.docker(
        "ps", "-a", "--format", "{{.Names}}", check=False).splitlines()
        if n.startswith("ayar-web-")]
    if stale:
        notes.append("%d کانتینر از سیستم قدیم هنوز هست." % len(stale))

    head = ayar_queue.rev("HEAD")
    if ref and head:
        _, loose = ayar_queue.build(ref, head)
        if loose:
            notes.append("%d کامیت بدون شناسنامه در صف." % len(loose))

    out({"ok": not problems, "problems": problems, "notes": notes})
    return 1 if problems else 0


def main(argv=None):
    if argv is None and os.getuid() == 0 and not ayar_lanes.in_host_netns():
        if shutil.which("nsenter"):
            try:
                os.execv("/usr/bin/nsenter", ["nsenter", "-t", "1", "-n", "--", sys.executable, *sys.argv])
            except Exception:
                pass

    p = argparse.ArgumentParser(prog="ayar", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status").set_defaults(fn=cmd_status)

    t = sub.add_parser("test")
    t.add_argument("--force", action="store_true")
    t.add_argument("--allow-dirty", action="store_true")
    t.set_defaults(fn=cmd_test)

    sub.add_parser("refresh-data").set_defaults(fn=cmd_refresh_data)

    q = sub.add_parser("queue")
    q.add_argument("--tick", action="append")
    q.set_defaults(fn=cmd_queue)

    r = sub.add_parser("remove")
    r.add_argument("id")
    r.add_argument("--yes", action="store_true")
    r.set_defaults(fn=cmd_remove)

    o = sub.add_parser("outbox")
    o.add_argument("--limit", type=int, default=20)
    o.add_argument("--clear", action="store_true")
    o.set_defaults(fn=cmd_outbox)

    k = sub.add_parser("reap")
    k.add_argument("--dry-run", action="store_true")
    k.set_defaults(fn=cmd_reap)

    b = sub.add_parser("bootstrap")
    b.add_argument("--commit", default="")
    b.set_defaults(fn=cmd_bootstrap)

    a = sub.add_parser("adopt")
    a.add_argument("--force", action="store_true")
    a.set_defaults(fn=cmd_adopt)

    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (ayar_queue.QueueError, ayar_control.ControlError,
            ayar_lanes.LaneError, ayar_publish.PublishError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
