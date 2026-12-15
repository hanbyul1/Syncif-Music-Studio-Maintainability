"""Per-user macOS scheduling; no changes to the legacy Localizer."""
import json, os, plistlib, subprocess, sys, fcntl
from datetime import datetime, timedelta
from pathlib import Path
from trending_manager import STATE
from youtube_auth import atomic
ROOT = Path(__file__).resolve().parents[1]
LABEL = 'com.syncif.studio.trending'
PLIST = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
DOMAIN = f'gui/{os.getuid()}'
CONFIG = STATE / 'schedule.json'
LOG = STATE / 'scheduler.log'

def config():
    if CONFIG.exists(): return json.loads(CONFIG.read_text())
    return {'enabled': False, 'hour': 3, 'minute': 0}

def ctl(*args):
    return subprocess.run(['/bin/launchctl', *args], capture_output=True, text=True, timeout=15)

def loaded():
    return ctl('print', DOMAIN+'/'+LABEL).returncode == 0

def next_due(c, now=None):
    now = now or datetime.now()
    due = now.replace(hour=c['hour'], minute=c['minute'], second=0, microsecond=0)
    return due if due > now else due + timedelta(days=1)

def save(enabled, hour, minute):
    if not 0 <= hour < 24 or not 0 <= minute < 60: raise ValueError('Invalid schedule')
    if sys.platform != 'darwin': raise RuntimeError('macOS required')
    if enabled and ctl('print', DOMAIN+'/com.syncif.trending').returncode == 0:
        raise RuntimeError('Legacy Trending job still loaded. Disable it before enabling Studio automation.')
    STATE.mkdir(parents=True, exist_ok=True)
    if loaded():
        r = ctl('bootout', DOMAIN+'/'+LABEL)
        if r.returncode: raise RuntimeError(r.stderr)
    atomic(CONFIG, {'enabled':False,'hour':hour,'minute':minute})
    if not enabled:
        PLIST.unlink(missing_ok=True)
        return
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    payload = {'Label':LABEL,'ProgramArguments':[sys.executable,str(Path(__file__).resolve()),'tick'], 'WorkingDirectory':str(ROOT),'StartCalendarInterval':{'Hour':hour,'Minute':minute},'StartInterval':900,'RunAtLoad':True,'StandardOutPath':str(LOG),'StandardErrorPath':str(LOG)}
    PLIST.write_bytes(plistlib.dumps(payload))
    atomic(CONFIG, {'enabled':True,'hour':hour,'minute':minute})
    r = ctl('bootstrap',DOMAIN,str(PLIST))
    if r.returncode:
        atomic(CONFIG, {'enabled':False,'hour':hour,'minute':minute})
        raise RuntimeError(r.stderr)

def tick(force=False):
    c=config()
    if not force and not c['enabled']: return
    STATE.mkdir(parents=True,exist_ok=True)
    with open(STATE/'scheduler.lock','a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: return
        now=datetime.now(); due=now.replace(hour=c['hour'],minute=c['minute'],second=0,microsecond=0)
        if now<due: due-=timedelta(days=1)
        marker=STATE/'scheduler_attempt.json'
        previous=json.loads(marker.read_text()) if marker.exists() else {}
        slot=due.isoformat()
        if not force and previous.get('slot')==slot: return
        last=STATE/'last_success.json'
        if not force and last.exists() and datetime.fromisoformat(json.loads(last.read_text())['time']).astimezone().replace(tzinfo=None)>=due: return
        record={'slot':slot,'time':now.astimezone().isoformat(),'status':'running'}
        atomic(marker,record)
        try:
            print('Scheduled Trending update',flush=True)
            r=subprocess.run([sys.executable,'-u',str(ROOT/'modules/trending_manager.py'),'--apply'],cwd=ROOT,timeout=600)
            record.update(status='success' if r.returncode==0 else 'error',error='' if r.returncode==0 else f'Exit {r.returncode}; inspect history/log')
        except Exception as e: record.update(status='error',error=str(e))
        finally: atomic(marker,record)
        print(record,flush=True)

if __name__=='__main__':
    tick(force='--test' in sys.argv)
