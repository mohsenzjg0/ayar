"""Operations toolkit for mohsen-system: admin Telegram alerts + health watchdog.

This module is deliberately tiny and dependency-free (stdlib urllib only) and
NEVER raises into its callers — an ops failure must not be able to take down
or slow the app. It is fully inert unless TELEGRAM_BOT_TOKEN and
TELEGRAM_ADMIN_ID are set (the isolated test harness sets neither, so tests
can never message the real admin).

What it provides:
  notify_admin(text, key=, min_interval=)   rate-limited fire-and-forget alert
  notify_startup(...)                       deploy/restart notice + crash-loop detection
  start_watchdog()                          background loop: disk space, SQLite
                                            quick_check, backup staleness, daily
                                            full-server offsite backup → Telegram

Rate limiting is per-`key`, persisted to <data>/ops-state.json so a
crash-looping container cannot spam Telegram across restarts.
"""
import faulthandler
import hashlib
import re
import json
import os
import secrets
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# Filled in by init(); everything degrades gracefully while unset.
_data_dir = None
_db_path = None
_backup_root = None
_git_commit = ""
_full_builder = None   # app.create_offsite_full_backup — daily full offsite backup

_state_lock = threading.Lock()
_mem_last_sent = {}   # key -> unix ts (fallback when state file unavailable)

SYNC = False  # tests set True so sends happen inline instead of in a thread


def init(data_dir=None, db_path=None, backup_root=None, git_commit="",
         full_backup_builder=None):
    global _data_dir, _db_path, _backup_root, _git_commit, _full_builder
    _data_dir = data_dir
    _db_path = db_path
    _backup_root = backup_root
    _git_commit = git_commit or os.environ.get("GIT_COMMIT", "").strip()
    _full_builder = full_backup_builder


def _bot_creds():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    admin = os.environ.get("TELEGRAM_ADMIN_ID", "").strip()
    if token and admin and admin != "0":
        return token, admin
    return None, None


def _state_path():
    if not _data_dir:
        return None
    return os.path.join(str(_data_dir), "ops-state.json")


def _read_state():
    path = _state_path()
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(state):
    path = _state_path()
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except Exception:
        pass


def _decorate(text):
    """Deploy and backup notices are bot messages too, so they get the same
    pack icons as everything else. Applied AFTER the 4000-char truncation
    below — decorating first could leave a <tg-emoji> tag sliced in half.
    Optional on purpose: ops.py has to keep working if bot_emoji is not there,
    because a failing deploy notice is how Mohsen finds out about a failure."""
    try:
        import bot_emoji
        return bot_emoji.decorate(text)
    except Exception:
        return text


def _send_transport(token, chat_id, text):
    """The actual Telegram API call. Kept separate so tests can monkeypatch it."""
    body = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": _decorate(text[:4000]),
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def _send_document_transport(token, chat_id, path, caption):
    """Upload a file to the admin chat via sendDocument (multipart, stdlib only).
    Kept separate so tests can monkeypatch it."""
    boundary = "----ops" + secrets.token_hex(16)
    with open(path, "rb") as f:
        file_bytes = f.read()
    fields = {"chat_id": str(chat_id), "caption": _decorate(caption[:1000]),
              "parse_mode": "HTML"}
    parts = []
    for name, value in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
            f"{value}\r\n".encode("utf-8"))
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; "
        f"filename=\"{os.path.basename(str(path))}\"\r\n"
        f"Content-Type: application/gzip\r\n\r\n".encode("utf-8"))
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        r.read()


def _set_state_key(key, value):
    with _state_lock:
        state = _read_state()
        state[key] = value
        _write_state(state)


def notify_admin(text, key=None, min_interval=0):
    """Send `text` to the admin's Telegram chat. Never raises, never blocks the
    caller (send runs in a daemon thread unless SYNC).

    key + min_interval: at most one message per `key` every `min_interval`
    seconds (persisted across restarts). Returns True if a send was dispatched,
    False if suppressed/disabled — callers may use this to avoid double-logging.
    """
    try:
        token, admin = _bot_creds()
        if not token:
            return False
        if key and min_interval > 0:
            now = time.time()
            with _state_lock:
                state = _read_state()
                sent_map = state.get("last_sent") or {}
                last = max(float(sent_map.get(key, 0) or 0), _mem_last_sent.get(key, 0))
                if now - last < min_interval:
                    return False
                _mem_last_sent[key] = now
                sent_map[key] = now
                state["last_sent"] = sent_map
                _write_state(state)

        def _go():
            try:
                _send_transport(token, admin, text)
            except Exception as e:
                print(f"ops: telegram notify failed ({e})", flush=True)

        if SYNC:
            _go()
        else:
            threading.Thread(target=_go, daemon=True).start()
        return True
    except Exception as e:
        print(f"ops: notify_admin error ({e})", flush=True)
        return False


def notify_startup(schema_version=None, bot_started=None):
    """Deploy/restart notice. If the previous start was < 10 minutes ago this is
    probably a crash loop, so say that instead (and no more than once per hour)."""
    try:
        now = time.time()
        commit = _git_commit or "unknown"
        with _state_lock:
            state = _read_state()
            prev = float(state.get("last_startup", 0) or 0)
            prev_commit = state.get("last_startup_commit") or ""
            state["last_startup"] = now
            state["last_startup_commit"] = commit
            _write_state(state)
        if prev_commit and prev_commit != commit:
            prev = 0  # new code = a deploy, never a crash loop
        parts = [f"commit <code>{commit}</code>"]
        if schema_version is not None:
            parts.append(f"schema v{schema_version}")
        if bot_started is not None:
            parts.append("bot ✅" if bot_started else "bot ❌")
        detail = " · ".join(parts)

        if prev and now - prev < 600:
            notify_admin(
                f"⚠️ <b>mohsen-system restarted again</b> ({int(now - prev)}s after last "
                f"start — possible crash loop)\n{detail}",
                key="crash-loop", min_interval=3600)
        else:
            # Keyed by commit: a new deploy always announces itself, while
            # same-commit restarts (docker restart, OOM kill) throttle to
            # one notice per 5 minutes.
            notify_admin(
                f"🚀 <b>mohsen-system started</b>\n{detail}",
                key=f"startup:{commit}", min_interval=300)
    except Exception as e:
        print(f"ops: notify_startup error ({e})", flush=True)


# --------------------------------------------------------------------------
# Watchdog: cheap health checks every 30 minutes. Each alert has its own key
# so one bad condition re-alerts at most every 12–24h instead of every pass.
# --------------------------------------------------------------------------
DISK_ALERT_FREE_BYTES = 2 * 1024 * 1024 * 1024        # warn below 2GB free
ANALYSIS_STALE_SECONDS = 18 * 3600                     # timer runs every 8h → 2 missed runs
STANDARD_STALE_SECONDS = 30 * 3600                     # timer runs daily at 03:30
WATCHDOG_INTERVAL = 30 * 60
OFFSITE_MIN_AGE_SECONDS = 120                          # don't ship a tar still being written
OFFSITE_MAX_BYTES = 45 * 1024 * 1024                   # Telegram bot upload cap is 50MB
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
FULL_OFFSITE_START_HOUR = 4                            # Tehran; after the 03:30 local tar timer
FULL_OFFSITE_MAX_ATTEMPTS = 4                          # per day; then fall back to the small tar
RESTORE_DRILL_INTERVAL = 7 * 24 * 3600                 # weekly proof backups actually restore
RESTORE_DRILL_TABLES = ("transactions", "accounts", "wins", "work_sessions")
RESTORE_DRILL_LABELS = {"transactions": "تراکنش", "accounts": "حساب",
                        "wins": "برد", "work_sessions": "سشن کاری"}


def _gb(n):
    return f"{n / (1024**3):.1f}GB"


def _sha256_file(path):
    """Streaming sha256 — the full archive is ~100MB+ on a 1GB-RAM box."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _send_full_transport(admin, path, caption):
    """Ship the full archive over MTProto (no 50MB bot cap). Returns (ok, err).
    Kept separate so tests can monkeypatch it."""
    try:
        import mtproto
    except Exception as e:
        return False, f"mtproto import failed: {e}"
    if not mtproto.available():
        return False, "MTProto side-car unavailable (TG_API_ID/HASH unset or telethon missing)"
    return mtproto.send_big_file(int(admin), str(path), caption, kind="document")


def _ship_full_backup(admin, title):
    """Build one full archive, send it to the admin's PV, delete the local copy.

    Returns {"name", "size_bytes", "sha256"} or raises. Shared by the nightly
    pass and the on-demand «/backup» command so the two can never drift into
    shipping different things — an on-demand backup exists precisely to prove
    what the nightly one will contain.
    """
    path = None
    try:
        result = _full_builder()
        path = result["path"]
        size = result.get("size_bytes") or os.path.getsize(path)
        sha = _sha256_file(path)
        skipped = result.get("skipped") or []
        r2_n = int(result.get("r2_mirrored") or 0)
        r2_mb = (result.get("r2_mirrored_bytes") or 0) / (1024 * 1024)
        r2_missed = result.get("r2_skipped") or []
        missing_critical = result.get("missing_critical") or []
        caption = (
            f"🗄 <b>{title}</b> — نسخهٔ خارج از سرور\n"
            f"<code>{result['name']}</code>\n"
            f"حجم: {size / (1024*1024):.1f}MB · کامیت: <code>{_git_commit or '?'}</code>\n"
            f"SHA256: <code>{sha}</code>\n"
            f"شامل: کد + تاریخچهٔ گیت، دیتابیس (+نسخهٔ سازگار db-consistent)، "
            f"همهٔ فایل‌ها و آپلودها، .env و کلیدها، کلید R2، سشن تلگرام، "
            f"Caddy (+گواهی‌ها)، x-ui، سرویس‌ها و کرون.\n"
            f"☁️ فایل‌های ابری (آپلودها + گاوصندوق رمزنگاری‌شده): "
            f"<b>{r2_n}</b> فایل، {r2_mb:.1f}MB — داخل همین آرشیو.\n"
            f"راهنمای بازیابی از صفر: MANIFEST.txt داخل آرشیو.")
        if skipped:
            caption += "\n⚠️ مسیرهای در دسترس نبوده: " + "، ".join(skipped)
        # A cloud object that did not make it in is the one thing the admin must
        # not learn about only when he tries to restore.
        if r2_missed:
            caption += ("\n⚠️ <b>%d فایل ابری در بکاپ نیست</b>: %s"
                        % (len(r2_missed),
                           "، ".join("%s (%s)" % (o.get("key"), o.get("reason"))
                                     for o in r2_missed[:3])))
            if len(r2_missed) > 3:
                caption += " و %d مورد دیگر" % (len(r2_missed) - 3)
        # Files that disappeared between listing and reading. Harmless in the
        # usual case (SQLite's own -wal/-shm), but never hidden.
        vanished = result.get("vanished") or []
        if vanished:
            caption += ("\n⚠️ <b>%d فایل حین ساخت آرشیو ناپدید شد</b> "
                        "(فهرست کامل: VANISHED-FILES.txt داخل آرشیو): %s"
                        % (len(vanished), "، ".join(vanished[:3])))
        # A missing critical member never blocks the ship any more (that is
        # what turned one removed VPN panel into four backup-less nights,
        # 2026-09-10..13) — but it must be impossible to miss when it happens.
        if missing_critical:
            caption = ("⛔ <b>این بکاپ ناقص است</b> — موارد زیر داخلش نیست: "
                       + "، ".join(missing_critical) + "\n\n") + caption
        ok, err = _send_full_transport(admin, path, caption)
        if not ok:
            raise RuntimeError(err or "ارسال MTProto ناموفق بود")
        if missing_critical:
            notify_admin(
                "⚠️ بکاپ کامل امشب ارسال شد اما ناقص بود.\n"
                "موارد غایب: " + "، ".join(missing_critical) + "\n"
                "اگر این مورد را عمداً از سرور حذف کرده‌ای، این هشدار "
                "بی‌خطر است؛ در غیر این صورت بررسی کن چرا آن فایل به آرشیو نرسیده.",
                key="full-backup-incomplete", min_interval=20 * 3600)
        return {"name": result["name"], "size_bytes": size, "sha256": sha,
                "r2_mirrored": r2_n, "r2_skipped": r2_missed,
                "missing_critical": missing_critical}
    finally:
        # Never leave a ~400MB archive behind on the 20GB disk — a failed
        # attempt rebuilds from scratch anyway.
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def run_full_backup_now(title="بکاپ کامل سرور (دستی)"):
    """Build and ship the full offsite archive right now, on request.

    The nightly pass is deliberately full of doubts — one window, an attempt
    budget, "already sent today" — because it runs unattended. An explicit
    request has none of them: it builds and sends regardless of the clock, and
    then records the send so the nightly pass does not repeat it hours later.
    Returns (ok, text_fa).
    """
    if _full_builder is None:
        return False, "سازندهٔ بکاپ کامل ثبت نشده — اپ هنوز بالا نیامده؟"
    _token, admin = _bot_creds()
    if not admin:
        return False, "شناسهٔ ادمین تلگرام تنظیم نشده."
    now = time.time()
    today = datetime.fromtimestamp(now, TEHRAN_TZ).strftime("%Y-%m-%d")
    st = _read_state().get("full_offsite") or {}
    try:
        info = _ship_full_backup(admin, title)
    except Exception as e:
        print(f"ops: manual full backup failed ({e})", flush=True)
        _set_state_key("full_offsite", {
            **st, "last_error": str(e)[:300], "last_error_at": now})
        return False, str(e)[:400]
    # A successful send — manual or nightly — is proof the pipeline works;
    # clear any failure streak so a stale count never lingers past the fix.
    _set_state_key("full_offsite", {
        **st, "date": today, "attempts": 0, "sent_date": today,
        "name": info["name"], "size_bytes": info["size_bytes"],
        "sha256": info["sha256"], "sent_at": now, "manual": True,
        "consecutive_fail_days": 0, "last_error": None, "last_error_at": None})
    return True, ("✅ بکاپ کامل ساخته و ارسال شد.\n"
                  "<code>%s</code>\nحجم: %.1fMB · %d فایل ابری داخل آرشیو."
                  % (info["name"], info["size_bytes"] / (1024 * 1024),
                     info["r2_mirrored"]))


def _full_offsite_pass(now, token, admin):
    """Daily full-server offsite backup: build the migration archive (code+git,
    all data/uploads, every R2 object incl. the encrypted vault, .env + the R2
    key, consistent DB snapshot, Caddy/x-ui/systemd/cron), send it to the
    admin's PV over MTProto, then delete the local file.

    Returns (fired_keys, fallback_small): fallback_small=True means today's
    full backup cannot be delivered and the legacy small-tar ship should cover
    the day instead."""
    if _full_builder is None:
        return [], True   # app never registered a builder → legacy behavior

    teh = datetime.fromtimestamp(now, TEHRAN_TZ)
    today = teh.strftime("%Y-%m-%d")
    st = _read_state().get("full_offsite") or {}
    if st.get("sent_date") == today:
        return [], False                       # already delivered today
    if teh.hour < FULL_OFFSITE_START_HOUR:
        return [], False                       # wait for the daily window

    attempts = int(st.get("attempts", 0)) if st.get("date") == today else 0
    if attempts >= FULL_OFFSITE_MAX_ATTEMPTS:
        # Exhausted for today — alert once and let the small tar cover the day.
        # Count this as one more failed NIGHT (at most once per calendar day,
        # guarded by last_giveup_date) so a real recurrence is visible as a
        # streak instead of four indistinguishable per-attempt alerts — this
        # is exactly the signal that would have caught the 2026-09-10..13
        # outage on night one instead of night four.
        fail_days = int(st.get("consecutive_fail_days", 0))
        if st.get("last_giveup_date") != today:
            fail_days += 1
            _set_state_key("full_offsite", {
                **st, "consecutive_fail_days": fail_days,
                "last_giveup_date": today})
        last_ok = st.get("sent_date") or "هرگز"
        notify_admin(
            f"⚠️ <b>بکاپ کامل روزانه امروز ارسال نشد</b> "
            f"({attempts} تلاش ناموفق) — {fail_days} شب پیاپی بدون بکاپ کامل.\n"
            f"آخرین بکاپ کامل موفق: {last_ok}.\n"
            f"آخرین خطا: <code>{(st.get('last_error') or '?')[:300]}</code>\n"
            f"نسخهٔ سبک به‌جای آن ارسال می‌شود؛ فردا دوباره تلاش خودکار انجام می‌شود.",
            key="full-offsite-gave-up", min_interval=20 * 3600)
        return [], True

    _set_state_key("full_offsite", {**st, "date": today, "attempts": attempts + 1})
    fired = []
    try:
        info = _ship_full_backup(admin, "بکاپ کامل روزانه سرور")
        _set_state_key("full_offsite", {
            **st, "date": today, "attempts": attempts + 1, "sent_date": today,
            "name": info["name"], "size_bytes": info["size_bytes"],
            "sha256": info["sha256"], "sent_at": now, "manual": False,
            "consecutive_fail_days": 0, "last_error": None, "last_error_at": None})
        fired.append("offsite-full")
    except Exception as e:
        print(f"ops: full offsite backup failed ({e})", flush=True)
        _set_state_key("full_offsite", {
            **st, "date": today, "attempts": attempts + 1,
            "last_error": str(e)[:300], "last_error_at": now})
        notify_admin(
            f"⚠️ ارسال بکاپ کامل روزانه ناموفق بود "
            f"(تلاش {attempts + 1}/{FULL_OFFSITE_MAX_ATTEMPTS}):\n"
            f"<code>{str(e)[:300]}</code>\n"
            f"در پاس بعدی واچ‌داگ دوباره تلاش می‌شه.",
            key="full-offsite-failed", min_interval=2 * 3600)
    return fired, False


def _newest_mtime(directory, pattern):
    try:
        files = list(directory.glob(pattern))
        if not files:
            return None
        return max(f.stat().st_mtime for f in files)
    except Exception:
        return None


def watchdog_pass(now=None):
    """One round of health checks. Split out from the loop for testability.
    Returns a list of alert keys that fired (after rate limiting)."""
    now = now or time.time()
    fired = []

    # 1. Disk space — this box has died from a full 20GB disk before.
    try:
        target = str(_data_dir) if _data_dir else "/"
        free = shutil.disk_usage(target).free
        if free < DISK_ALERT_FREE_BYTES:
            if notify_admin(
                    f"💾 <b>disk low</b>: only {_gb(free)} free on the server.\n"
                    f"Run <code>scripts/disk-maintenance.sh</code> (journald/apt maintenance; Docker images use canonical protected cleanup) "
                    f"or check /root/mohsen-backups.",
                    key="disk-low", min_interval=12 * 3600):
                fired.append("disk-low")
    except Exception:
        pass

    # 2. SQLite integrity — quick_check on the live DB (read-only, ~ms at this size).
    try:
        if _db_path and os.path.exists(str(_db_path)):
            state = _read_state()
            last = float(state.get("last_quick_check", 0) or 0)
            if now - last >= 24 * 3600:
                conn = sqlite3.connect(str(_db_path), timeout=10)
                try:
                    row = conn.execute("PRAGMA quick_check").fetchone()
                finally:
                    conn.close()
                result = (row[0] if row else "no result")
                with _state_lock:
                    state = _read_state()
                    state["last_quick_check"] = now
                    _write_state(state)
                if str(result).lower() != "ok":
                    if notify_admin(
                            f"🧨 <b>SQLite quick_check failed</b> on mohsen.sqlite:\n"
                            f"<code>{str(result)[:500]}</code>\n"
                            f"Restore candidates are in /root/mohsen-backups.",
                            key="db-integrity", min_interval=12 * 3600):
                        fired.append("db-integrity")
    except Exception as e:
        print(f"ops: quick_check error ({e})", flush=True)

    # 3. Backup staleness — the systemd timers on the host are invisible to the
    # app except through the files they produce; if they silently die, nothing
    # else would ever notice.
    try:
        if _backup_root and _backup_root.is_dir():
            checks = (
                ("analysis backup (8h timer)", _backup_root / "analysis",
                 "mohsen-analysis-*.tar.gz", ANALYSIS_STALE_SECONDS, "backup-analysis-stale"),
                ("app backup (daily timer)", _backup_root,
                 "mohsen-app-*.tar.gz", STANDARD_STALE_SECONDS, "backup-standard-stale"),
            )
            for label, directory, pattern, max_age, key in checks:
                newest = _newest_mtime(directory, pattern)
                if newest is None:
                    continue  # never ran / dir empty: not a regression signal
                age = now - newest
                if age > max_age:
                    if notify_admin(
                            f"🗄 <b>{label} is stale</b>: newest archive is "
                            f"{age / 3600:.0f}h old.\nCheck <code>systemctl list-timers | grep mohsen</code> "
                            f"on the host.",
                            key=key, min_interval=24 * 3600):
                        fired.append(key)
    except Exception:
        pass

    # 4. Offsite copies to the admin's Telegram PV. All other backups live on
    # this same VPS — if the disk dies they die with it.
    #   4a. Daily FULL server archive over MTProto (no 50MB cap): the real
    #       disaster-recovery copy — everything needed to rebuild on a fresh
    #       VPS. Built on demand, deleted from disk right after the send.
    #   4b. The legacy small daily tarball — now only a fallback for days when
    #       4a cannot deliver (no builder/MTProto, or every attempt failed).
    small_fallback = _full_builder is None
    try:
        token, admin = _bot_creds()
        if token and admin:
            full_fired, fb = _full_offsite_pass(now, token, admin)
            fired.extend(full_fired)
            small_fallback = small_fallback or fb
    except Exception as e:
        print(f"ops: full offsite pass error ({e})", flush=True)

    try:
        token, admin = _bot_creds()
        if small_fallback and token and _backup_root and _backup_root.is_dir():
            tars = sorted(_backup_root.glob("mohsen-app-*.tar.gz"),
                          key=lambda p: p.stat().st_mtime, reverse=True)
            if tars:
                newest = tars[0]
                st = newest.stat()
                already = _read_state().get("last_offsite_backup")
                if newest.name != already and now - st.st_mtime >= OFFSITE_MIN_AGE_SECONDS:
                    if st.st_size > OFFSITE_MAX_BYTES:
                        # mark it handled so one oversize file can't retry forever
                        _set_state_key("last_offsite_backup", newest.name)
                        notify_admin(
                            f"⚠️ بکاپ روزانه <code>{newest.name}</code> برای ارسال به تلگرام "
                            f"خیلی بزرگه ({_gb(st.st_size)}) — نسخهٔ خارج از سرور ارسال نشد.",
                            key="offsite-too-big", min_interval=24 * 3600)
                        fired.append("offsite-too-big")
                    else:
                        sha = hashlib.sha256(newest.read_bytes()).hexdigest()
                        caption = (
                            f"📦 <b>بکاپ روزانه — نسخهٔ خارج از سرور</b>\n"
                            f"<code>{newest.name}</code>\n"
                            f"حجم: {st.st_size / (1024*1024):.1f}MB\n"
                            f"SHA256: <code>{sha}</code>")
                        try:
                            _send_document_transport(token, admin, newest, caption)
                            _set_state_key("last_offsite_backup", newest.name)
                            fired.append("offsite-backup")
                        except Exception as e:
                            print(f"ops: offsite backup send failed ({e})", flush=True)
                            notify_admin(
                                f"⚠️ ارسال بکاپ روزانه به تلگرام ناموفق بود: "
                                f"<code>{str(e)[:200]}</code> — در پاس بعدی دوباره تلاش می‌شه.",
                                key="offsite-backup-failed", min_interval=6 * 3600)
    except Exception as e:
        print(f"ops: offsite backup error ({e})", flush=True)

    # 5. Weekly restore drill — actually restore the newest tarball and verify
    # it, so a corrupt backup gets caught within a week instead of never.
    try:
        if _backup_root and _backup_root.is_dir():
            last = float(_read_state().get("last_restore_drill", 0) or 0)
            if now - last >= RESTORE_DRILL_INTERVAL:
                report = restore_drill()
                if report is not None:
                    _set_state_key("last_restore_drill", now)
                    if notify_admin(report):
                        fired.append("restore-drill")
    except Exception as e:
        print(f"ops: restore drill error ({e})", flush=True)

    return fired


def restore_drill():
    """Prove the newest daily tarball actually restores: extract its
    mohsen.sqlite into a temp dir, run PRAGMA integrity_check on it, and count
    the critical tables against the live database. Returns a report string
    (success or failure) or None when there is nothing to drill against.
    A backup that has never been restored is just a file — this makes sure
    we'd find out about a corrupt/incomplete archive the same week, not the
    day we desperately need it."""
    try:
        tars = sorted(_backup_root.glob("mohsen-app-*.tar.gz"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
        if not tars:
            return None
        newest = tars[0]
        with tempfile.TemporaryDirectory(prefix="restore-drill-") as tmp:
            with tarfile.open(newest, "r:gz") as tar:
                member = next((m for m in tar.getmembers()
                               if m.name.endswith("data/mohsen.sqlite") and m.isfile()), None)
                if member is None:
                    return (f"🧪 <b>تمرین بازیابی بکاپ ناموفق</b> ⛔️\n"
                            f"<code>{newest.name}</code>\n"
                            f"فایل data/mohsen.sqlite داخل آرشیو پیدا نشد!")
                src = tar.extractfile(member)
                restored = os.path.join(tmp, "restored.sqlite")
                with open(restored, "wb") as out:
                    shutil.copyfileobj(src, out)
                # عیار's ledger, its sales database and the notes: every
                # database in the archive has to open cleanly, not just one.
                others = {}
                for m in tar.getmembers():
                    if (m.isfile() and m is not member
                            and (m.name.endswith((".sqlite", "notes.db")))):
                        path = os.path.join(tmp, "other-%d.sqlite" % len(others))
                        with open(path, "wb") as out:
                            shutil.copyfileobj(tar.extractfile(m), out)
                        oc = sqlite3.connect(path)
                        try:
                            others[m.name.split("/")[-1]] = str(
                                oc.execute("PRAGMA integrity_check").fetchone()[0])
                        except sqlite3.DatabaseError as exc:
                            others[m.name.split("/")[-1]] = str(exc)
                        finally:
                            oc.close()

            conn = sqlite3.connect(restored)
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                backup_counts = {}
                for t in RESTORE_DRILL_TABLES:
                    try:
                        backup_counts[t] = conn.execute(
                            f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    except sqlite3.OperationalError:
                        backup_counts[t] = None
            finally:
                conn.close()

        live_counts = {}
        if _db_path and os.path.exists(str(_db_path)):
            conn = sqlite3.connect(str(_db_path), timeout=10)
            try:
                for t in RESTORE_DRILL_TABLES:
                    try:
                        live_counts[t] = conn.execute(
                            f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    except sqlite3.OperationalError:
                        live_counts[t] = None
            finally:
                conn.close()

        others_bad = {k: v for k, v in others.items() if v.lower() != "ok"}
        ok = str(integrity).lower() == "ok" and not others_bad and all(
            v is not None for v in backup_counts.values())
        others_line = ("\nدیتابیس‌های دیگر: " + " · ".join(
            "%s %s" % (k, "ok" if v.lower() == "ok" else v[:80]) for k, v in sorted(others.items()))
            if others else "")
        rows = " · ".join(
            "%s %s/%s" % (RESTORE_DRILL_LABELS[t],
                          backup_counts.get(t) if backup_counts.get(t) is not None else "؟",
                          live_counts.get(t) if live_counts.get(t) is not None else "؟")
            for t in RESTORE_DRILL_TABLES)
        if ok:
            return (f"🧪 <b>تمرین بازیابی بکاپ موفق</b> ✅\n"
                    f"<code>{newest.name}</code>\n"
                    f"integrity_check: ok\n"
                    f"جدول‌ها (بکاپ/زنده): {rows}{others_line}")
        return (f"🧪 <b>تمرین بازیابی بکاپ ناموفق</b> ⛔️\n"
                f"<code>{newest.name}</code>\n"
                f"integrity_check: <code>{str(integrity)[:200]}</code>\n"
                f"جدول‌ها (بکاپ/زنده): {rows}{others_line}\n"
                f"بکاپ‌های قبلی رو دستی چک کن.")
    except Exception as e:
        return (f"🧪 <b>تمرین بازیابی بکاپ ناموفق</b> ⛔️\n"
                f"خطا هنگام باز کردن آرشیو: <code>{str(e)[:200]}</code>")


WRITE_LOCK_PROBE_INTERVAL = 15     # seconds between probes
WRITE_LOCK_ALERT_AFTER = 90        # seconds of solid refusal before shouting


def write_lock_stuck_for(now=None):
    """Seconds the SQLite writer slot has been unavailable, 0 when it is free.

    SQLite lets exactly one connection write at a time. That is fine — writes
    here take milliseconds — until some thread opens a write and then goes to
    sleep, or waits on the network, or calls something that opens a SECOND
    connection and waits for the first to finish. Then every other write in the
    process fails with «database is locked» and the whole system looks dead
    while nothing is obviously wrong with it.

    This has happened. It cost a bot, a files app and an afternoon. The probe
    is cheap, so run it often and say so loudly.
    """
    global _write_lock_since
    now = now or time.time()
    if not _db_path or not os.path.exists(str(_db_path)):
        return 0.0
    free = True
    try:
        conn = sqlite3.connect(str(_db_path), timeout=2)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        finally:
            conn.close()
    except sqlite3.OperationalError:
        free = False
    except Exception:
        return 0.0
    if free:
        _write_lock_since = 0.0
        return 0.0
    if not _write_lock_since:
        _write_lock_since = now
        return 0.0
    return now - _write_lock_since


_write_lock_since = 0.0


# ── a database this process is writing into a DELETED file ──────────────────
# 2026-09-14: the full backup's raw read of a live SQLite file cost this
# process its POSIX locks; a customer build then closed «the last connection»,
# SQLite deleted -wal/-shm, and this process carried on writing into the
# unlinked copies — the payment worker's heartbeat reached nobody for 40
# minutes and nothing said so. A descriptor to a deleted -wal/-shm of a live
# database is the unmistakable sign, and /proc/self/fd shows it for free.
#
# …but only if it STAYS. 2026-09-19 this alarm fired once for mohsen.sqlite and
# was gone by the next probe: nothing had split. When the LAST connection a
# healthy process holds closes, SQLite checkpoints, unlinks -shm (and -wal),
# and only then closes the descriptors — so for a few microseconds every
# healthy close looks exactly like a split. mohsen.sqlite is opened and closed
# per request, so a probe every 15 seconds was bound to land in that window
# eventually. Measured with the container's SQLite 3.53.4: 508 such sightings
# in 1,762 ordinary closes, none of them lasting. A real split lasts as long
# as the connection does; a close is over in microseconds. So a sighting only
# counts when the very same descriptor, on the very same unlinked file, is
# still there a few seconds later.
_DELETED_SIDECAR = re.compile(r"/([^/]+\.(?:sqlite3?|db))-(?:wal|shm) \(deleted\)$")
SIDECAR_CONFIRM_SECONDS = 3.0


def _deleted_sidecar_fds():
    """{(fd, st_dev, st_ino): database name} for every descriptor this process
    holds on a -wal/-shm that no longer has a name on disk."""
    found = {}
    try:
        fds = os.listdir("/proc/self/fd")
    except OSError:
        return found
    for fd in fds:
        path = "/proc/self/fd/" + fd
        try:
            target = os.readlink(path)
        except OSError:
            continue
        m = _DELETED_SIDECAR.search(target)
        if not m:
            continue
        # stat(), never open(): opening and closing the file here would drop
        # this process's SQLite locks — the very accident this watches for.
        try:
            st = os.stat(path)
        except OSError:
            continue            # closed while we looked: the healthy case
        if st.st_nlink:
            continue
        found[(fd, st.st_dev, st.st_ino)] = m.group(1)
    return found


def deleted_db_sidecars(confirm_after=None, _sleep=time.sleep):
    """Names of the databases this process is still reading through a deleted
    -wal/-shm, e.g. ["ayar-billing.sqlite"] — only those whose descriptor is
    still on the same unlinked file `confirm_after` seconds after it was first
    seen. Call it with no connection open: it sleeps."""
    wait = SIDECAR_CONFIRM_SECONDS if confirm_after is None else confirm_after
    first = _deleted_sidecar_fds()
    if not first or wait <= 0:
        return sorted(set(first.values()))
    _sleep(wait)
    later = _deleted_sidecar_fds()
    return sorted({name for key, name in later.items() if key in first})


def start_write_lock_watchdog():
    """Name the thread that is sitting on the writer slot, within the minute.

    Whoever holds it cannot be interrupted safely from the outside, so this
    does the next best thing: it prints every thread's stack to the log, which
    puts the guilty frame in `docker logs` instead of leaving the next person
    to reproduce it.
    """
    def _loop():
        time.sleep(60)
        while True:
            try:
                stuck = write_lock_stuck_for()
                if stuck >= WRITE_LOCK_ALERT_AFTER:
                    print("ops: SQLite writer slot held for %ds — dumping "
                          "thread stacks" % int(stuck), flush=True)
                    try:
                        faulthandler.dump_traceback(all_threads=True)
                    except Exception:
                        pass
                    notify_admin(
                        "🔒 <b>دیتابیس قفل شده</b>\n"
                        "یک نخ %d ثانیه است جای نوشتن را نگه داشته و بقیهٔ "
                        "سیستم نمی‌تواند بنویسد.\n"
                        "استک همهٔ نخ‌ها در لاگ کانتینر چاپ شد."
                        % int(stuck),
                        key="db-write-lock", min_interval=1800)
            except Exception as e:
                print(f"ops: write-lock watchdog error ({e})", flush=True)
            try:
                split = deleted_db_sidecars()
                if split:
                    print("ops: writing into DELETED sidecars of %s" % ", ".join(split), flush=True)
                    notify_admin(
                        "🧯 <b>اتصال دیتابیس از فایل واقعی جدا شده</b>\n"
                        "برنامهٔ اصلی هنوز در فایل حذف‌شدهٔ <code>%s</code> می‌نویسد؛ "
                        "نوشته‌های تازه به بقیهٔ سرویس‌ها نمی‌رسد.\n"
                        "(لحظهٔ گذرا نیست: %s ثانیه بعد هم همان‌جا بود.)\n"
                        "راه حل: یک بار ری‌استارت کانتینر mohsen-system."
                        % ("، ".join(split), str(int(SIDECAR_CONFIRM_SECONDS))
                           .translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))),
                        key="db-deleted-sidecar", min_interval=3600)
            except Exception as e:
                print(f"ops: sidecar watchdog error ({e})", flush=True)
            time.sleep(WRITE_LOCK_PROBE_INTERVAL)

    threading.Thread(target=_loop, daemon=True).start()


def start_watchdog():
    """Run watchdog_pass every 30 minutes in a daemon thread. Never raises."""
    def _loop():
        time.sleep(120)  # let the app settle before the first pass
        while True:
            try:
                watchdog_pass()
            except Exception as e:
                print(f"ops: watchdog error ({e})", flush=True)
            time.sleep(WATCHDOG_INTERVAL)

    threading.Thread(target=_loop, daemon=True).start()
