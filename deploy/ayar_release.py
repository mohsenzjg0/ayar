#!/usr/bin/env python3
"""RETIRED on 2026-09-16. Superseded by deploy/ayar.py.

This drove the old artifact-based release system: `prepare`, `maintain`,
`bootstrap`, the frozen lane and `web-lane.json`. None of it is wired to
anything any more — the gateway it fed (`ayar-release-gateway.service`) is
disabled and its control database is no longer read.

It is kept only so the old store in /var/lib/ayar-releases stays readable while
its last backups age out. Running it would write records nothing consults and
build images nothing serves, which is worse than an error because it looks like
it worked.

Use instead:
    ayar status | queue | outbox | remove | doctor
    sudo ayar-test-deploy        # put HEAD on the test site
    «مرکز انتشار» on ayardevelop.com   # publish (needs the Telegram code)
See the release section of CLAUDE.md.
"""
import sys as _sys

if __name__ == "__main__":
    _sys.stderr.write(
        "\nاین ابزار بازنشسته شده است (۱۶ سپتامبر ۲۰۲۶).\n"
        "  سایت تست : sudo ayar-test-deploy\n"
        "  وضعیت    : ayar status\n"
        "  انتشار   : «مرکز انتشار» روی ayardevelop.com — از خط فرمان ممکن نیست.\n\n")
    raise SystemExit(2)


import argparse
import ast
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ayar_releases import Store, registry, ReleaseError
from ayar_web import schema_digest

CONTROL = Path('/var/lib/ayar-releases')
# The release centre (ayar-release-gateway.service) runs from COPIES here, not
# from the checkout. See `sync_gateway_catalogue`.
GATEWAY = Path('/usr/local/lib/ayar-release-control')
MUTABLE_FUNCTIONS = {'route_get', 'route_post', '_state_snapshot', '_serve_file'}
# app.py is deliberately NOT here. The web lane's entrypoint is ayar_web.py and
# nothing it loads imports app.py — `ps` inside a running artifact shows one
# process, `python ayar_web.py`. Freezing a file the lane never executes only
# bought false alarms: app.py changes constantly for مالی/فایل‌ها/کامنت, and
# each change silently closed the ordinary release path for عیار until someone
# noticed. It stalled this way from 2026-09-09 to 2026-09-12 and the visible
# symptom was «زدم روی انتشار، منتشر نشد» — the opposite end of the system.
FROZEN_FILES = ['gold_bot.py', 'gold_ai.py', 'gold_import.py',
                'gold_push.py', 'ayar_lock.py', 'ayar_web.py', 'ayar_releases.py',
                'Dockerfile']


def source_digest():
    """Cover every Docker COPY input and the actual acceptance tests."""
    paths={ROOT/'Dockerfile'}
    for line in (ROOT/'Dockerfile').read_text().splitlines():
        if line.startswith('COPY '):
            for name in shlex.split(line)[1:-1]:
                path=ROOT/name
                paths.update(p for p in path.rglob('*') if p.is_file()) if path.is_dir() else paths.add(path)
    paths.update(p for p in (ROOT/'scripts').glob('*.py') if p.is_file())
    digest=hashlib.sha256()
    for path in sorted(paths):
        digest.update(str(path.relative_to(ROOT)).encode()+b'\0')
        digest.update(path.read_bytes())
    return digest.hexdigest()


def fingerprint(root):
    """Conservative web-only lane: shared schema/auth/math/workers immutable.

    New local functions may be added; existing shared functions cannot change.
    This is a safety guard, NOT a claim to statically prove arbitrary code safe.
    """
    root = Path(root)
    tree = ast.parse((root / 'gold_shop.py').read_text())
    functions = {n.name: hashlib.sha256(ast.dump(n, include_attributes=False).encode()).hexdigest()
                 for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name not in MUTABLE_FUNCTIONS}
    globals_ = [ast.dump(n, include_attributes=False) for n in tree.body
                if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return {'functions': functions, 'globals': hashlib.sha256(json.dumps(globals_).encode()).hexdigest(),
            'files': {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                      for name in FROZEN_FILES if (root / name).exists()}}


def verify_lane(base, current):
    # Only files that are frozen TODAY are compared. A baseline recorded when
    # the list was longer would otherwise report every dropped entry as a
    # change forever — which is exactly how app.py kept the lane shut after
    # it was taken off the list.
    changed = [name for name, value in base['files'].items()
               if name in FROZEN_FILES and current['files'].get(name) != value]
    changed += ['gold_shop.' + name for name, value in base['functions'].items()
                if current['functions'].get(name) != value]
    if base['globals'] != current['globals']:
        changed.append('gold_shop globals/auth/schema configuration')
    if changed:
        raise ReleaseError('نیاز به انتشار نگهداری؛ مسیر عادی بسته است: ' + ', '.join(changed))


def run(args, *, capture=False, env=None):
    result = subprocess.run([str(x) for x in args], cwd=ROOT, check=True,
                            stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.PIPE if capture else None, text=True, env=env)
    return result.stdout.strip() if capture else ''


def image_info(image):
    # This container has no production volumes, credentials or network.
    cmd = "import json; from ayar_releases import registry; print(json.dumps(registry(),ensure_ascii=False))"
    return json.loads(run(['docker','run','--rm','--network','none','--entrypoint','python',image,'-c',cmd], capture=True))


def runtime_env():
    # Read from the active container's environment, filter BEFORE storing or
    # printing. Do not give a web worker the personal application's bot keys.
    info = json.loads(run(['docker','inspect','mohsen-system'], capture=True))[0]
    values = dict(item.split('=',1) for item in info['Config']['Env'] if '=' in item)
    keep = {'SESSION_SECRET','APP_TOKEN','GOLD_ADMINS','GOLD_MANAGERS','GOLD_HOSTS',
            'GOLD_COOKIE_SECURE','GOLD_RATE_ONLINE','GOLD_BOT_TOKEN',
            'GOLD_BOT_USERNAME','GOLD_VAPID_PUBLIC_KEY','GOLD_VAPID_PRIVATE_KEY',
            'GOLD_VAPID_SUBJECT','AYAR_EMAIL_FROM'}
    # Gold mail/AI integrations are invoked by web requests; share only named
    # Ayar/mail keys, never TELEGRAM_BOT_TOKEN or personal APP_PASSWORD.
    keep |= {k for k in values if k.startswith(('GOLD_', 'SMTP_', 'RESEND_'))}
    env = {k:v for k,v in values.items() if k in keep}
    env['SESSION_SECRET'] = values.get('SESSION_SECRET') or values.get('APP_TOKEN','')
    if not env['SESSION_SECRET'] or 'mohsenadmin' not in env.get('GOLD_ADMINS','').split(','):
        raise ReleaseError('هویت و کلید نشست محیط اصلی معتبر نیست.')
    env.update({'AYAR_SKIP_MIGRATIONS':'1','GOLD_REMINDER_OFF':'1',
                'MOHSEN_DISABLE_BOT':'1','AYAR_BIND':'0.0.0.0',
                'AYAR_RELEASE_DB':'/releases/control.sqlite',
                'AYAR_SCHEMA_DIGEST':schema_digest(ROOT/'data/gold-shop.sqlite')})
    return env


def wait_health(port, aid):
    for _ in range(30):
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/gold/release-health',timeout=2) as resp:
                out=json.load(resp)
                if out.get('ok') and out.get('artifact') == aid:
                    return
        except Exception:
            pass
        time.sleep(.5)
    raise ReleaseError('نسخهٔ جدید سالم بالا نیامد؛ نسخهٔ کاربران دست‌نخورده ماند.')


def prepare(args):
    CONTROL.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (CONTROL/'prepare.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _prepare(args)


def _prepare(args):
    store=Store(CONTROL/'control.sqlite')
    store.initialize()
    bootstrap=args.command=='bootstrap'
    # A MAINTENANCE release: shared code changed on purpose, it has been
    # tested, and the baseline moves to here. Everything else about the build
    # is identical — same acceptance tests in the image, same health check
    # before anything is registered, same «nothing is live until you publish».
    # The only thing it skips is the question «did shared code change», whose
    # answer is deliberately yes. Without this there was no way at all to move
    # the baseline forward, so the first intentional change to the shared
    # files closed the ordinary path permanently.
    maintain=args.command=='maintain'
    baseline=CONTROL/'web-lane.json'
    current=fingerprint(ROOT)
    sources=source_digest()
    if not bootstrap and not maintain:
        if not baseline.exists():
            raise ReleaseError('ابتدا راه‌اندازی پایه لازم است.')
        verify_lane(json.loads(baseline.read_text()),current)
    elif bootstrap and baseline.exists():
        raise ReleaseError('راه‌اندازی پایه قبلاً انجام شده است.')
    elif maintain and not baseline.exists():
        raise ReleaseError('پایه‌ای برای جابه‌جایی نیست؛ اول راه‌اندازی پایه.')
    if shutil.disk_usage(ROOT).free < 4*1024**3:
        raise ReleaseError('کمتر از ۴ گیگابایت فضای آزاد؛ ساخت متوقف شد.')
    registry()  # Validate dependencies/defaults before spending build time.
    stamp=time.strftime('%Y%m%d-%H%M%S',time.gmtime())
    tag='ayar-web:prepared-'+stamp
    commit=run(['git','rev-parse','HEAD'],capture=True)
    run(['docker','build','--build-arg','GIT_COMMIT='+commit,'-t',tag,'.'])
    aid=run(['docker','image','inspect','-f','{{.Id}}',tag],capture=True)
    # Every acceptance test executes the files IN THE IMAGE. The source-only
    # tests directory is mounted read-only, not the application's host source.
    checks=[
        ('ledger','python scripts/test-gold-shop.py'),
        ('releases','python scripts/test-ayar-releases.py'),
        ('web','python scripts/test-ayar-web.py')]
    results={}
    for name, command in checks:
        print('Isolated image test:',name,flush=True)
        result=subprocess.run(['docker','run','--rm','--network','none','--memory','640m',
            '--cpus','0.75','--pids-limit','128','-v',str(ROOT/'scripts')+':/app/scripts:ro',
            '--entrypoint','sh',aid,'-c','mkdir -p /opt && ln -s /app /opt/mohsen-app && '+command],
            cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        log=CONTROL/(stamp+'-'+name+'.log')
        log.write_text(result.stdout)
        if result.returncode:
            raise ReleaseError('تست ناموفق؛ کاربران تغییر نکردند. گزارش: '+str(log))
        results[name]={'passed':True,'sha256':hashlib.sha256(result.stdout.encode()).hexdigest(), 'log':str(log)}
    if fingerprint(ROOT) != current or source_digest() != sources:
        raise ReleaseError('کد حین ساخت تغییر کرد؛ دوباره آماده‌سازی کنید.')
    (CONTROL/(aid.split(':')[1]+'.tested.json')).write_text(json.dumps(
        {'image':aid,'checks':results,'commit':commit,'source_digest':sources,'at':int(time.time())},indent=2))
    # Shared writer coordination is a mandatory bootstrap prerequisite.
    has_lock=run(['docker','exec','mohsen-system','python','-c',
                  'import gold_shop; print(type(gold_shop._DB_LOCK).__name__)'],capture=True)
    if has_lock != 'LedgerLock':
        raise ReleaseError('ساخت و تست کامل شد؛ ابتدا زیرساخت قفل مشترک در پردازش اصلی باید نصب شود. تصویر: '+aid)
    used=set()
    try:
        used={a['port'] for a in store.snapshot()['artifacts'].values()}
    except ReleaseError:
        pass
    port=None
    for number in range(3101,3200):
        if number in used:continue
        with socket.socket() as s:
            try:s.bind(('127.0.0.1',number));port=number;break
            except OSError:pass
    if port is None:raise ReleaseError('پورت آزاد برای نسخه موجود نیست.')
    env=runtime_env();env['AYAR_ARTIFACT']=aid
    name='ayar-web-'+stamp
    # Protected host staging file, no credentials in command line or stdout.
    with tempfile.NamedTemporaryFile(mode='w',prefix='ayar-web-env-',dir=CONTROL) as envfile:
        for key,value in env.items():
            if '\n' in value:raise ReleaseError('مقدار محیطی چندخطی قابل انتقال نیست.')
            envfile.write(key+'='+value+'\n')
        envfile.flush()
        run(['docker','run','-d','--name',name,'--restart','unless-stopped',
             '--memory','640m','--memory-swap','640m','--cpus','0.6','--pids-limit','128',
             '--cap-drop','ALL','--security-opt','no-new-privileges:true',
             '--log-opt','max-size=10m','--log-opt','max-file=2',
             '--env-file',envfile.name,'-p',f'127.0.0.1:{port}:3000',
             '-v',str(ROOT/'data')+':/app/data',
             '-v',str(CONTROL)+':/releases:ro','--entrypoint','python',aid,'ayar_web.py'])
    try:
        wait_health(port,aid)
        store.register(aid,port,args.title,image_info(aid),{'passed':True,'checks':results,
                       'image':aid,'commit':commit,
                       'scope':'maintenance' if maintain else 'compatible-web'},bootstrap)
    except BaseException:
        run(['docker','stop',name])  # Retain failed container/logs for diagnosis.
        raise
    if bootstrap or maintain:
        baseline.write_text(json.dumps(current,sort_keys=True,indent=2))
    print(json.dumps({'status':'stable-bootstrap' if bootstrap else 'prepared',
                      'artifact':aid,'container':name,'port':port,
                      'gateway_catalogue':sync_gateway_catalogue()},ensure_ascii=False))


def sync_gateway_catalogue(target_dir=GATEWAY):
    """Give the release centre the catalogue this checkout has.

    The gateway reads `ayar_features.json` from its own copy, and
    `set_update_state` silently drops every id that copy does not know. So an
    update recorded here but missing there was LISTED in the centre (from the
    database row) and could not be ticked: «هیچ آپدیتی انتخاب نشده است» —
    exactly what happened to demo_data_removed on 2026-09-12. `registry()`
    re-reads the file on every request, so an atomic replace is live at once;
    the gateway is never restarted for this.
    """
    target_dir = Path(target_dir)
    if not target_dir.is_dir():
        return 'no-gateway'
    source = ROOT/'ayar_features.json'
    target = target_dir/'ayar_features.json'
    if target.exists() and target.read_bytes() == source.read_bytes():
        return 'current'
    staged = target_dir/'.ayar_features.json.new'
    shutil.copyfile(source, staged)
    os.chmod(staged, 0o644)
    try:
        registry(staged)  # never hand the centre a catalogue it cannot read
    except BaseException:
        staged.unlink()
        raise
    os.replace(staged, target)
    return 'synced'


def record(args):
    """Write an update into the durable ledger the moment it is made.

    Deliberately independent of building, publishing and even committing:
    the point is that the record cannot be lost by forgetting a later step.
    Run it right after the change, from the same commit.
    """
    store=Store(CONTROL/'control.sqlite')
    store.initialize()
    cat=registry()
    if args.id not in cat:
        raise ReleaseError('«%s» در ayar_features.json نیست؛ اول آن‌جا ثبتش کن.'%args.id)
    commit=run(['git','rev-parse','HEAD'],capture=True)
    store.record_update(args.id,cat[args.id]['title'],commit)
    row=[u for u in store.updates() if u['id']==args.id][0]
    print(json.dumps({'id':row['id'],'title':row['title'],'state':row['state'],
                      'created':row['created'],
                      'gateway_catalogue':sync_gateway_catalogue()},ensure_ascii=False))


def show(_args):
    """What is live, what is waiting, and since when — for a terminal."""
    store=Store(CONTROL/'control.sqlite')
    snap=store.snapshot()
    fa={'public':'منتشرشده','pending':'در انتظار','held':'نگه‌داشته'}
    print('نسخهٔ مشتری‌ها:',snap['artifacts'][snap['stable']]['title'])
    print('نسخه‌های آمادهٔ انتشار:',len(snap['pending']))
    for u in snap['updates']:
        stamp=time.strftime('%Y-%m-%d %H:%M',time.gmtime((u['created'] or 0)+12600))
        print('  [%s] %-22s %s  (%s)'%(fa.get(u['state'],u['state']),u['id'],u['title'],stamp))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['prepare','maintain','bootstrap','fingerprint','update','status'])
    parser.add_argument('--title',default='')
    parser.add_argument('--id',default='')
    args=parser.parse_args()
    if args.command=='fingerprint':
        print(json.dumps(fingerprint(ROOT),sort_keys=True))
    elif args.command=='status':
        show(args)
    elif args.command=='update':
        if not args.id:
            parser.error('--id is required')
        record(args)
    elif not args.title:
        parser.error('--title is required')
    else:
        prepare(args)
