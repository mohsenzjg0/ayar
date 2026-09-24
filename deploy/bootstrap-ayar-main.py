#!/usr/bin/env python3
"""One-time shared-lock bootstrap with automatic container rollback.

Promotes an already tested immutable image, preserving the exact current
container configuration. Does not build a dirty worktree, delete a container,
or include unrelated user files in a git commit.
"""
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request


class Docker(http.client.HTTPConnection):
    def __init__(self):super().__init__('localhost',timeout=60)
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sock.connect('/var/run/docker.sock')


def api(method,path,data=None):
    conn=Docker()
    try:
        conn.request(method,path,json.dumps(data).encode() if data is not None else None,
                     {'Content-Type':'application/json'})
        res=conn.getresponse();body=res.read()
        if res.status>=400:raise RuntimeError('Docker operation failed: '+path+' HTTP '+str(res.status))
        return json.loads(body) if body else None
    finally:conn.close()


def healthy():
    for _ in range(45):
        try:
            with urllib.request.urlopen('http://127.0.0.1:3000/api/health',timeout=2) as res:
                if res.status==200:return True
        except Exception:pass
        time.sleep(1)
    return False


def main(aid):
    import re
    if not re.fullmatch(r'sha256:[0-9a-f]{64}',aid):raise SystemExit('immutable image ID required')
    root=Path('/var/lib/ayar-releases')
    if (root/'web-lane.json').exists():raise SystemExit('bootstrap is closed; plan a maintenance release')
    attestation=json.loads((root/(aid.split(':')[1]+'.tested.json')).read_text())
    if attestation.get('image')!=aid or not all(attestation['checks'].get(k,{}).get('passed') for k in ('ledger','releases','web')):
        raise SystemExit('complete image test attestation required')
    old=api('GET','/containers/mohsen-system/json')
    image=api('GET','/images/'+aid+'/json')
    if old['State']['Status']!='running':raise SystemExit('main is not running')
    stamp=time.strftime('%Y%m%d-%H%M%S',time.gmtime())
    backup=root/('main-before-'+stamp+'.json')
    fd=os.open(backup,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as f:json.dump(old,f)
    # Config and HostConfig are captured in memory, never printed (Env holds
    # credentials). Network aliases are retained through the default bridge.
    cfg={k:v for k,v in old['Config'].items() if k not in ('Hostname','Image')}
    cfg['Image']=aid;cfg['HostConfig']=old['HostConfig']
    baked=dict(x.split('=',1) for x in image['Config'].get('Env',[]) if '=' in x)
    cfg['Env']=[x for x in cfg.get('Env',[]) if not x.startswith('GIT_COMMIT=')]
    cfg['Env'].append('GIT_COMMIT='+baked.get('GIT_COMMIT','unknown'))
    temporary='mohsen-system-new-'+stamp
    prior='mohsen-system-before-ayar-'+stamp
    new=api('POST','/containers/create?name='+temporary,cfg)['Id']
    api('POST','/containers/'+old['Id']+'/stop?t=20')
    api('POST','/containers/'+old['Id']+'/rename?name='+prior)
    try:
        api('POST','/containers/'+new+'/rename?name=mohsen-system')
        api('POST','/containers/'+new+'/start')
        if not healthy():raise RuntimeError('new main health failed')
        actual=subprocess.check_output(['docker','exec','mohsen-system','python','-c',
                                       'import gold_shop; print(type(gold_shop._DB_LOCK).__name__)'],text=True).strip()
        if actual!='LedgerLock':raise RuntimeError('shared lock absent')
        # Keep stopped previous container for exact recovery, but prevent a
        # daemon restart from reviving a second bot with its old restart policy.
        api('POST','/containers/'+old['Id']+'/update',{'RestartPolicy':{'Name':'no'}})
        print('Shared-lock bootstrap healthy; prior container retained:',prior)
    except BaseException:
        try:api('POST','/containers/'+new+'/stop?t=10')
        except Exception:pass
        api('POST','/containers/'+new+'/rename?name='+temporary)
        api('POST','/containers/'+old['Id']+'/rename?name=mohsen-system')
        api('POST','/containers/'+old['Id']+'/start')
        print('Bootstrap rolled back; previous main restored. Healthy:',healthy())
        raise


if __name__=='__main__':main(sys.argv[1])
