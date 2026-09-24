#!/usr/bin/env python3
"""One-time control-plane installation. Does not alter Caddy or publish code."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('ayar_release',ROOT/'deploy/ayar_release.py')
release=importlib.util.module_from_spec(spec);spec.loader.exec_module(release)


def main():
    if os.geteuid()!=0:raise SystemExit('root required')
    env=release.runtime_env()
    target=Path('/usr/local/lib/ayar-release-control')
    target.mkdir(parents=True,exist_ok=True)
    for name in ('ayar_releases.py','ayar_gateway.py','ayar_features.json'):
        shutil.copy2(ROOT/name,target/name)
    (target/'public').mkdir(exist_ok=True)
    for name in ('ayar-releases.html','ayar-service-worker.js'):
        shutil.copy2(ROOT/'public'/name,target/'public'/name)
    safe={'SESSION_SECRET':env['SESSION_SECRET'],'GOLD_ADMINS':env['GOLD_ADMINS'],
          'AYAR_LEDGER_DB':str(ROOT/'data/gold-shop.sqlite'),
          'AYAR_RELEASE_DB':'/var/lib/ayar-releases/control.sqlite','PORT':'3080',
          # The test site: answered from the prepared candidate while it is
          # healthy. Caddy routes only its /apps/gold and /api/gold paths here.
          'AYAR_PREVIEW_HOSTS':'app.adaniamzo.com'}
    path=Path('/etc/ayar-release-gateway.env')
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(fd,'w') as f:
        for k,v in safe.items():f.write(k+'='+json.dumps(v)+'\n')
    os.chmod(path,0o600)
    shutil.copy2(ROOT/'deploy/ayar-release-gateway.service',
                 '/etc/systemd/system/ayar-release-gateway.service')
    subprocess.run(['systemctl','daemon-reload'],check=True)
    subprocess.run(['systemctl','enable','ayar-release-gateway.service'],check=True)
    # RESTART, not «enable --now». The gateway runs from the COPIES made
    # above, so an already-running unit keeps serving the previous ones —
    # `--now` starts a stopped service and does nothing at all to a live one.
    # Installing over a running gateway therefore looked like it had worked
    # while every request was still answered by the old code.
    subprocess.run(['systemctl','restart','ayar-release-gateway.service'],check=True)
    print('Gateway installed and restarted on loopback 3080; edge routing is not changed by this installer.')


if __name__=='__main__':main()
