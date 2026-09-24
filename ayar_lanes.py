"""Container lanes for عیار: exactly three, never twenty-six.

THE SHAPE
---------
    test      always the newest commit that proved it can serve. Its own copy
              of the ledger, placeholder credentials, everything it would send
              caught in the outbox. This is what app.adaniamzo.com shows.
    stable    the commit customers run, against the real ledger. This is what
              ayardevelop.com shows.
    previous  the commit customers ran before that, kept alive so a rollback
              is a pointer move and not a build.

The old system started a container per prepared build and reaped none: 26 were
running on a two-core box, 913 MB of image each, and the load average sat above
the core count. Here a lane owns at most one container, and anything not owned
by a lane is removed.

WHY A WORKTREE
--------------
Images are built from a detached worktree at an exact commit, never from the
live checkout. An agent editing files while a build runs cannot change what
gets built, and the image therefore always corresponds to something git can
name — which is the assumption the whole queue rests on.

ZERO DOWNTIME
-------------
A swap starts the new container, waits for it to answer a real health check on
its own port, and only then writes the lane row. The gateway reads that row per
request, so the switch happens between two requests. The old container is
stopped afterwards, never before.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import ayar_control
import ayar_outbox
import ayar_queue

ROOT = Path(os.environ.get("AYAR_REPO", "/opt/mohsen-app"))
STATE = Path(os.environ.get("AYAR_STATE", "/var/lib/ayar-release"))
TEST_DATA = STATE / "test-data"
OUTBOX = STATE / "outbox"
SNAPSHOTS = STATE / "snapshots"

LIVE_DATA = ROOT / "data"
LIVE_LEDGER = LIVE_DATA / "gold-shop.sqlite"
LIVE_BILLING = LIVE_DATA / "ayar-billing.sqlite"

PORT_LOW, PORT_HIGH = 3140, 3179
MAIN_CONTAINER = "mohsen-system"
IMAGE_PREFIX = "ayar-lane"
REHEARSAL_PREFIX = "ayar-rehearsal"
CONTAINER_PREFIX = "ayar-lane-"

HEALTH_PATH = "/api/gold/release-health"
HEALTH_TRIES = 60           # 60 x 0.5s = 30s, the same budget deploy.sh gives
HEALTH_SLEEP = 0.5

# Resources. The box has two cores and under 4 GB; three lanes must leave room
# for the main container, the gateway and a build.
MEMORY = "512m"
CPUS = "0.5"


class LaneError(RuntimeError):
    """Operator-facing, in Persian."""


def run(args, check=True, capture=True, timeout=None, cwd=None, env=None):
    proc = subprocess.run(
        args, cwd=str(cwd) if cwd else None, env=env, text=True, timeout=timeout,
        stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE)
    if check and proc.returncode != 0:
        raise LaneError("%s\n%s" % (" ".join(str(a) for a in args),
                                    (proc.stderr or proc.stdout or "").strip()[:2000]))
    return (proc.stdout or "").strip() if capture else ""


def docker(*args, **kw):
    return run(["docker", *args], **kw)


# ----------------------------------------------------------------- the network

def in_host_netns():
    """True when this process shares PID 1's network namespace.

    An agent runs inside its own namespace (`ip netns exec agy-proxy …`), where
    127.0.0.1 is a *different* loopback: a health probe there cannot see the
    container it just started and reports a perfectly good build as dead. That
    exact confusion has already cost a session once. The wrapper re-enters the
    host namespace before calling us; this is the assertion that it did.
    """
    try:
        return os.readlink("/proc/self/ns/net") == os.readlink("/proc/1/ns/net")
    except OSError:
        return True


def require_host_netns():
    if not in_host_netns():
        raise LaneError(
            "این دستور داخل فضای شبکهٔ جدا اجرا شده و نمی‌تواند سلامت کانتینر را "
            "ببیند. از طریق ayar-test-deploy اجرا کن، نه مستقیم.")


# ------------------------------------------------------------------ worktrees

@contextmanager
def worktree(commit):
    """A detached checkout of `commit`, removed afterwards whatever happens."""
    path = Path(tempfile.mkdtemp(prefix="ayar-build-", dir="/var/tmp"))
    added = False
    try:
        ayar_queue.git("worktree", "add", "--detach", str(path), commit)
        added = True
        yield path
    finally:
        if added:
            subprocess.run(["git", "worktree", "remove", "--force", str(path)],
                           cwd=str(ROOT), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        shutil.rmtree(path, ignore_errors=True)
        subprocess.run(["git", "worktree", "prune"], cwd=str(ROOT),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def build_image(commit, prefix=None):
    """Build the image for `commit` and return (tag, content digest).

    `prefix` exists so the publish rehearsal can build under a tag of its own.
    Reusing the lane's tag made the rehearsal retag it to a fresh build — docker
    builds are not bit-reproducible — which orphaned the running lane's image
    from its name and then had `reap` delete the name out from under it.
    """
    short = commit[:12]
    tag = "%s:%s" % (prefix or IMAGE_PREFIX, short)
    with worktree(commit) as tree:
        docker("build", "--quiet", "-t", tag,
               "--build-arg", "GIT_COMMIT=%s" % commit,
               str(tree), timeout=1800)
    digest = docker("image", "inspect", "-f", "{{.Id}}", tag)
    if not digest.startswith("sha256:"):
        raise LaneError("شناسهٔ ایمیج خوانده نشد.")
    return tag, digest


# ------------------------------------------------------------------ test data

def snapshot_ledger(source, dest):
    """A consistent copy of a live SQLite ledger.

    `VACUUM INTO` and not `cp`: the live database is in WAL mode, so copying
    the main file alone gives a torn book missing everything still in the -wal.
    An in-process raw read has also been shown on this box to drop POSIX locks
    the writer was holding, so the copy is taken by the sqlite3 binary in its
    own process.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    run(["sqlite3", "-readonly", str(source), "VACUUM INTO '%s'" % dest],
        timeout=300)
    return dest


def refresh_test_data(keep_snapshot=True):
    """Replace the test ledger AND billing book with fresh live snapshots.

    Never automatic. Mohsen asked for the test site to hold the real data so a
    customer's bug can be reproduced on it, but a copy that refreshed itself
    would wipe whatever he was in the middle of testing.

    Ayar Pro keeps prices, credit, offers and invoices in ayar-billing.sqlite,
    deliberately separate from the shop ledger.  Copying only gold-shop.sqlite
    leaves a convincing-looking test account with no prices or credit and makes
    every checkout refuse.  Both snapshots are staged successfully before
    either live test file is replaced, so a failed snapshot leaves the current
    test pair untouched.
    Receipt images are deliberately not copied: the database is enough to test
    pricing and checkout, while customers' uploaded documents stay private.
    """
    TEST_DATA.mkdir(parents=True, exist_ok=True)
    sources = ((LIVE_LEDGER, TEST_DATA / "gold-shop.sqlite", "ledger"),
               (LIVE_BILLING, TEST_DATA / "ayar-billing.sqlite", "billing"))
    missing = [str(source) for source, _, _ in sources if not source.exists()]
    if missing:
        raise LaneError("دادهٔ زنده برای تازه‌سازی کامل نیست: %s" % ", ".join(missing))

    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    if keep_snapshot:
        SNAPSHOTS.mkdir(parents=True, exist_ok=True)
        for _, target, label in sources:
            if target.exists():
                snapshot_ledger(
                    target, SNAPSHOTS / ("test-%s-before-%s.sqlite" % (label, stamp)))
            for stale in sorted(SNAPSHOTS.glob("test-%s-before-*.sqlite" % label))[:-5]:
                stale.unlink(missing_ok=True)

    staged = []
    try:
        for source, target, label in sources:
            tmp = TEST_DATA / (".refresh-%s-%s.sqlite" % (label, os.getpid()))
            snapshot_ledger(source, tmp)
            staged.append((tmp, target))
        for tmp, target in staged:
            os.replace(tmp, target)
        # The new main files are complete snapshots; no sidecar from the old
        # test process may be paired with them when the replacement starts.
        for _, target, _ in sources:
            for suffix in ("-wal", "-shm"):
                Path(str(target) + suffix).unlink(missing_ok=True)
    finally:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
    return TEST_DATA / "gold-shop.sqlite"


# ---------------------------------------------------------------------- ports

def port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def free_port(taken=()):
    for port in range(PORT_LOW, PORT_HIGH + 1):
        if port in taken:
            continue
        if not port_in_use(port):
            return port
    raise LaneError("پورت آزادی در بازهٔ خط‌ها نماند.")


# ------------------------------------------------------------------ container

def base_env():
    """The allow-listed slice of the main container's environment.

    An allow-list and not a filter: the previous version copied anything
    starting with `GOLD_`, which is how the real bot token and the real email
    key ended up inside every test container.
    """
    info = json.loads(docker("inspect", MAIN_CONTAINER))[0]
    values = dict(item.split("=", 1) for item in info["Config"]["Env"] if "=" in item)
    keep = {
        "SESSION_SECRET", "APP_TOKEN", "GOLD_ADMINS", "GOLD_MANAGERS",
        "GOLD_HOSTS", "GOLD_COOKIE_SECURE", "GOLD_RATE_ONLINE",
        "GOLD_BOT_USERNAME", "GOLD_VAPID_SUBJECT", "AYAR_EMAIL_FROM",
    }
    env = {k: v for k, v in values.items() if k in keep}
    env["SESSION_SECRET"] = values.get("SESSION_SECRET") or values.get("APP_TOKEN", "")
    if not env["SESSION_SECRET"]:
        raise LaneError("کلید نشست از محیط اصلی خوانده نشد.")
    if "mohsenadmin" not in (env.get("GOLD_ADMINS") or "").split(","):
        raise LaneError("فهرست مدیران محیط اصلی معتبر نیست.")
    return env, values


def lane_env(lane, commit, data_dir):
    env, live = base_env()
    env["AYAR_ARTIFACT"] = commit
    env["AYAR_BIND"] = "0.0.0.0"
    env["AYAR_SKIP_MIGRATIONS"] = "1"
    env["GOLD_REMINDER_OFF"] = "1"
    env["MOHSEN_DISABLE_BOT"] = "1"
    env["AYAR_LANE"] = lane
    # The rebuilt release system publishes whole commits: if a feature and its
    # catalogue entry exist in this image, that feature ships with the image.
    # Forty-seven older UI/server call sites still ask ayar_releases.feature_state
    # through the legacy AYAR_PREVIEW_ALL switch.  Without it both the test and
    # stable lanes fail closed and silently hide everything behind F(), including
    # the complete Ayar Pro and plans screens.  Set it on every serving lane;
    # an older image then enables only the catalogue entries it actually carries,
    # while a newer image cannot leak code that is absent from itself.
    env["AYAR_PREVIEW_ALL"] = "1"
    if lane == "test":
        # Nothing that can reach a customer. The placeholders keep the real
        # code path alive all the way to the transport, where ayar_outbox
        # files the message instead of sending it.
        env["AYAR_OUTBOX"] = "/outbox"
        env["GOLD_BOT_TOKEN"] = ayar_outbox.PLACEHOLDER
        env["RESEND_API_KEY"] = ayar_outbox.PLACEHOLDER
        # No VAPID keypair: gold_push.send files the notification before it
        # signs, so the test lane never needs one — and cannot leak one.
    else:
        for name in ("GOLD_BOT_TOKEN", "RESEND_API_KEY",
                     "GOLD_VAPID_PUBLIC_KEY", "GOLD_VAPID_PRIVATE_KEY"):
            if live.get(name):
                env[name] = live[name]
        for name in live:
            if name.startswith(("SMTP_", "RESEND_")) and name not in env:
                env[name] = live[name]
    env["AYAR_SCHEMA_DIGEST"] = schema_digest(Path(data_dir) / "gold-shop.sqlite")
    return env



def schema_digest(db_path):
    """Byte-for-byte the same computation as `ayar_web.schema_digest`.

    It has to be: ayar_web refuses to start when the digest it computes differs
    from the one handed to it, so a *differently correct* implementation here
    means every container exits at boot with «Ayar schema mismatch» and looks
    like a broken build. Column list, WHERE clause, ordering and JSON
    separators all matter. If ayar_web's version ever changes, this one must
    change with it.
    """
    import hashlib
    import sqlite3
    try:
        con = sqlite3.connect(
            Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return ""
    try:
        rows = con.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE sql IS NOT NULL ORDER BY type,name").fetchall()
        return hashlib.sha256(
            json.dumps(rows, separators=(",", ":")).encode()).hexdigest()
    finally:
        con.close()


def start_container(lane, image, commit, port, data_dir):
    name = "%s%s-%s" % (CONTAINER_PREFIX, lane, time.strftime("%Y%m%d-%H%M%S",
                                                              time.gmtime()))
    env = lane_env(lane, commit, data_dir)
    env_file = STATE / (".env-%s" % name)
    STATE.mkdir(parents=True, exist_ok=True)
    env_file.write_text(
        "".join("%s=%s\n" % (k, v) for k, v in env.items()), encoding="utf-8")
    env_file.chmod(0o600)
    args = [
        "run", "-d", "--name", name,
        "--restart", "unless-stopped",
        "--memory", MEMORY, "--memory-swap", MEMORY, "--cpus", CPUS,
        "--pids-limit", "128", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--log-driver", "json-file", "--log-opt", "max-size=10m",
        "--log-opt", "max-file=2",
        "--label", "ayar.lane=%s" % lane,
        "--label", "ayar.commit=%s" % commit,
        "--env-file", str(env_file),
        "-p", "127.0.0.1:%d:3000" % port,
        "-v", "%s:/app/data" % data_dir,
    ]
    if lane == "test":
        OUTBOX.mkdir(parents=True, exist_ok=True)
        args += ["-v", "%s:/outbox" % OUTBOX]
    args += ["--entrypoint", "python", image, "ayar_web.py"]
    try:
        docker(*args, timeout=180)
    finally:
        env_file.unlink(missing_ok=True)
    return name, port


def probe(port, expect_commit="", tries=HEALTH_TRIES):
    """Ask the container, on its own port, whether it can actually serve.

    Identity is checked as well as liveness: a container answering on a port we
    think belongs to something else is worse than one that does not answer.
    """
    url = "http://127.0.0.1:%d%s" % (port, HEALTH_PATH)
    last = ""
    for _ in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                body = json.loads(r.read(4096).decode("utf-8", "replace"))
            if not body.get("ok"):
                last = "پاسخ سالم نبود"
            elif expect_commit and body.get("artifact") != expect_commit:
                last = "کانتینر خودش را %s معرفی کرد" % str(body.get("artifact"))[:16]
            else:
                return True, ""
        except urllib.error.HTTPError as exc:
            last = "HTTP %s" % exc.code
        except Exception as exc:
            last = "%s" % type(exc).__name__
        time.sleep(HEALTH_SLEEP)
    return False, last or "پاسخی نداد"


def container_logs(name, lines=60):
    """Both streams. A Python traceback arrives on stderr, which is exactly the
    case this is needed for — capturing stdout alone reports an empty log for
    every crash worth reading."""
    try:
        proc = subprocess.run(
            ["docker", "logs", "--tail", str(lines), name],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=30)
        return (proc.stdout or "").strip()[-4000:]
    except Exception as exc:
        return "(خواندن لاگ نشد: %s)" % type(exc).__name__


def stop_container(name):
    if not name:
        return
    subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=120)


# ----------------------------------------------------------------- the swap

def swap(store, lane, commit, image=None, data_dir=None, keep_old=False):
    """Put `commit` on `lane` without a gap in service.

    Returns (ok, detail). On failure NOTHING changes: the old container keeps
    serving and the lane row still points at it. That is the promise that makes
    it safe to let an agent deploy to the test site unattended.
    """
    require_host_netns()
    lane_row = store.lane(lane) or {}
    old_container = lane_row.get("container") or ""
    old_port = int(lane_row.get("port") or 0)

    if data_dir is None:
        data_dir = TEST_DATA if lane == "test" else LIVE_DATA
    if lane == "test":
        TEST_DATA.mkdir(parents=True, exist_ok=True)
        if not (TEST_DATA / "gold-shop.sqlite").exists():
            refresh_test_data(keep_snapshot=False)

    tag, digest = (image if image else build_image(commit))
    taken = {old_port} | {int((store.lane(n) or {}).get("port") or 0)
                          for n in ayar_control.LANES}
    port = free_port(taken={p for p in taken if p})

    name, port = start_container(lane, tag, commit, port, data_dir)
    ok, why = probe(port, expect_commit=commit)
    if not ok:
        logs = container_logs(name)
        stop_container(name)
        return False, "%s\n%s" % (why, logs)

    # The container is proven. Publishing the row is the moment of the switch;
    # the gateway picks it up on its next request.
    store.set_lane(lane, commit_sha=commit, image=digest, container=name,
                   port=port, started=ayar_control.now(),
                   healthy_at=ayar_control.now(), note="")
    if old_container and old_container != name and not keep_old:
        stop_container(old_container)
    return True, name


def reap(store, dry_run=False):
    """Remove every ayar container and image no lane refers to.

    The reason 26 containers piled up is that nothing ever did this. It runs
    after each swap, so the pile cannot form again.
    """
    keep_containers, keep_images = set(), set()
    for lane in ayar_control.LANES:
        row = store.lane(lane) or {}
        if row.get("container"):
            keep_containers.add(row["container"])
        if row.get("image"):
            keep_images.add(row["image"])

    # Also keep anything a live container is actually running. The lane rows
    # are the intent; this is the reality, and when they disagree the running
    # container wins — deleting the image under a serving process is not a
    # tidy-up, it is an outage waiting for the next restart.
    for line in docker("ps", "-a", "--format", "{{.Image}}",
                       check=False).splitlines():
        ref = line.strip()
        if not ref:
            continue
        try:
            keep_images.add(docker("image", "inspect", "-f", "{{.Id}}", ref))
        except LaneError:
            pass

    removed = {"containers": [], "images": []}
    listing = docker("ps", "-a", "--format", "{{.Names}}", check=False)
    for name in [n.strip() for n in listing.splitlines() if n.strip()]:
        if not name.startswith(CONTAINER_PREFIX) or name in keep_containers:
            continue
        removed["containers"].append(name)
        if not dry_run:
            stop_container(name)

    images = docker("images", "--format", "{{.ID}}\t{{.Repository}}:{{.Tag}}",
                    check=False)
    for line in images.splitlines():
        if "\t" not in line:
            continue
        short, ref = line.split("\t", 1)
        if not ref.startswith((IMAGE_PREFIX + ":", REHEARSAL_PREFIX + ":")):
            continue
        try:
            full = docker("image", "inspect", "-f", "{{.Id}}", short)
        except LaneError:
            continue
        if full in keep_images:
            continue
        removed["images"].append(ref)
        if not dry_run:
            subprocess.run(["docker", "rmi", "-f", ref], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120)
    return removed
