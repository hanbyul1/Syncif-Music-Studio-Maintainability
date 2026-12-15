"""Storage Manager GUI; delegates all media operations to verified CLI engine."""
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
import time
from datetime import datetime
from pathlib import Path
import storage_manager as sm
from youtube_auth import atomic

RUNS = sm.ROOT / 'jobs/storage_runs'
LOCK = RUNS / '.lock'
ACTIONS = {'Copy to Archive':'copy-to-archive','Move to Archive':'move-to-archive',
           'Remove local media (already archived)':'remove-local',
           'Copy to Local':'copy-to-local','Move to Local':'move-to-local'}

BUTTONS={'copy-to-archive':'Copy to Archive','move-to-archive':'Move to Archive','remove-local':'Remove Local Media','copy-to-local':'Restore Copy','move-to-local':'Restore and Remove Archive Media'}
MESSAGES={'copy-to-archive':'Archive Copy Complete','move-to-archive':'Archive Move Complete','remove-local':'Local Media Removal Complete','copy-to-local':'Local Restore Complete','move-to-local':'Restore and Archive Media Removal Complete'}

def eligible(inv,action):
    files=inv['files']; local=status(files,'local_bytes'); remote=status(files,'archive_bytes',inv['archive_connected'])
    if not inv['archive_connected']: return False
    if action=='remove-local': return local!='Not present' and remote=='Available'
    if action=='copy-to-archive': return local=='Available' and remote!='Available'
    if action=='move-to-archive': return local!='Not present' and (local=='Available' or remote=='Available')
    if action=='copy-to-local': return remote=='Available' and local!='Available'
    if action=='move-to-local': return remote!='Not present' and (remote=='Available' or local=='Available')
    return False

def hash_progress(log):
    for line in reversed(log.splitlines()):
        if line.startswith('HASH_PROGRESS '):
            try: return json.loads(line[14:])
            except (ValueError,TypeError): continue
        if line.startswith(('TRANSFER ','VERIFY:','REMOVING:','PRODUCTION:')): return None
    return None

def read(p): return json.loads(p.read_text(encoding='utf-8'))

def busy():
    RUNS.mkdir(parents=True, exist_ok=True)
    with LOCK.open('a') as f:
        try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return True
        return False

def status(files, key, online=True):
    if not online: return 'Disconnected'
    n=sum(f.get(key) is not None for f in files)
    return 'Available' if files and n==len(files) else ('Partial' if n else 'Not present')

def parse_progress(log):
    matches=list(re.finditer(r'^TRANSFER (\d+(?:\.\d+)?)% \| ([\d.]+) MiB/s \| ETA (\d+) s',log,re.M))
    last=matches[-1] if matches else None
    verify=list(re.finditer(r'^VERIFY: (.+)$',log,re.M))
    stage='Preparing / checking hashes'
    if last: stage='Transferring'
    if verify and (not last or verify[-1].start()>last.start()): stage='Verifying: '+verify[-1][1]
    if last and float(last[1])>=100 and stage=='Transferring': stage='Final verification / finishing'
    if 'TRANSFER COMPLETE:' in log: stage='Transfer recorded; finalizing'
    hp=hash_progress(log)
    if hp: return (min(1.,max(0.,hp['percent']/100)),f"{hp['speed']:.2f}",str(round(hp['eta'])),f"{hp['phase']}: {hp['file']} ({hp['index']}/{hp['count']}) — {hp['percent']:.1f}% of file")
    if log.rstrip().split('\n')[-1].startswith('REMOVING:'): stage=log.rstrip().split('\n')[-1].replace('REMOVING:','Removing:')
    return (min(1.0,float(last[1])/100) if last else 0.0, last[2] if last else '—',last[3] if last else '—',stage)

def destructive(action): return action.startswith('move') or action=='remove-local'

def progress_state(log, result=None, ids=()):
    frac,speed,eta,stage=parse_progress(log)
    if result is not None:
        if result['exit_code']==0 and result['completed']==list(ids): return 1.0,speed,'0','Completed'
        return float(frac),speed,eta,'Failed / stopped'
    return float(frac),speed,eta,stage

def launch(ids, action, confirmed=False):
    if action not in ACTIONS.values() or not ids or len(set(ids))!=len(ids) or any(not re.fullmatch('[0-9a-f]{32}',p) for p in ids): raise ValueError('Invalid transfer request')
    if destructive(action) and not confirmed: raise ValueError('Explicit move confirmation required')
    RUNS.mkdir(parents=True,exist_ok=True)
    with LOCK.open('a') as f:
        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        run=RUNS/uuid.uuid4().hex; run.mkdir()
        atomic(run/'request.json',{'ids':ids,'action':action,'confirmed':confirmed})
        with (run/'console.log').open('w') as log:
            subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'worker',str(run)],cwd=sm.ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True,pass_fds=(f.fileno(),))
    return run.name

def worker(run):
    req=read(run/'request.json'); completed=[]; code=1
    try:
        for pid in req['ids']:
            print('PRODUCTION:',pid,flush=True)
            args=[sys.executable,'-u',str(sm.ROOT/'modules/storage_manager.py'),('move-to-archive' if req['action']=='remove-local' else req['action']),'--production-id',pid]
            if req['action']=='remove-local': args.append('--existing-only')
            if destructive(req['action']) and req['confirmed']: args.append('--confirm-move')
            if sys.platform=='darwin': args=['/usr/bin/caffeinate','-i']+args
            code=subprocess.call(args,cwd=sm.ROOT)
            if code: break
            completed.append(pid)
    finally: atomic(run/'result.json',{'exit_code':code,'completed':completed})

def select_monitor(state, options):
    """Set widget state before its creation; a new launch overrides old selection."""
    pending=state.pop('storage_monitor_pending',None)
    if pending in options:
        state['storage_monitor']=pending
    elif state.get('storage_monitor') not in options:
        state['storage_monitor']=options[0] if options else None
    return state.get('storage_monitor')

def run_title(req, history):
    return ', '.join(history.get(pid,{}).get('title',pid[:8]) for pid in req['ids'])

def run_label(path, req, history):
    stamp=datetime.fromtimestamp(path.stat().st_mtime).astimezone().strftime('%Y-%m-%d %H:%M:%S')
    return f"{run_title(req,history)} | {BUTTONS.get(req['action'],req['action'])} | {stamp} | {path.parent.name[:8]}"

def render(st, history):
    st.subheader('Storage Manager'); st.caption('Phase 8.3.3 · Verified archive and restore. Local metadata is retained.')
    active=busy()
    if not active and st.session_state.get('storage_run'):
        finished=st.session_state.storage_run
        if (RUNS/finished/'result.json').exists() and st.session_state.get('storage_confirmation_reset')!=finished:
            for key in list(st.session_state):
                if key.startswith('storage_confirm_'): del st.session_state[key]
            st.session_state.storage_confirmation_reset=finished
    try:
        sm.connection(); online=True; error=''; free=shutil.disk_usage(sm.ARCHIVE).free/1024**3
    except Exception as e: online=False; error=str(e); free=None
    c1,c2=st.columns(2); c1.metric('Mac free GiB',f'{shutil.disk_usage(sm.ROOT).free/1024**3:.2f}'); c2.metric('Time Capsule free GiB',f'{free:.2f}' if online else 'Unavailable')
    if online: st.success('Time Capsule connected: '+str(sm.ARCHIVE))
    else: st.warning(error)
    st.button('Refresh storage status',disabled=active)
    inventories={}; rows=[]
    for pid,entry in history.items():
        try:
            inv=sm.inventory(pid); inventories[pid]=inv; files=inv['files']; connected=inv['archive_connected']
            rows.append({'Production':entry['title'],'Local':status(files,'local_bytes'),'Archive':status(files,'archive_bytes',connected),'Local GiB':round(sum(f['local_bytes'] or 0 for f in files)/1024**3,2),'Archive GiB':round(sum(f['archive_bytes'] or 0 for f in files)/1024**3,2) if connected else None})
        except Exception as e: rows.append({'Production':entry['title'],'Local':'Unavailable','Archive':'Unknown','Error':str(e)})
    if rows: st.dataframe(rows,hide_index=True,width='stretch')
    ids=st.multiselect('Productions',list(inventories),format_func=lambda p:history[p]['title'],disabled=active)
    label=st.selectbox('Operation',list(ACTIONS),disabled=active); action=ACTIONS[label]
    if len(ids)==1:
        inv=inventories[ids[0]]; st.dataframe([{'File':f['name'],'Local Size (MiB)':round(f['local_bytes']/1024**2,2) if f['local_bytes'] is not None else None,'Archive Size (MiB)':round(f['archive_bytes']/1024**2,2) if f['archive_bytes'] is not None else None} for f in inv['files']],hide_index=True,width='stretch')
        for key,title in [('local_path','Open local folder'),('archive_path','Open Archive folder')]:
            p=Path(inv[key]); available=(key=='local_path' or online) and p.is_dir()
            if st.button(title,disabled=not available): subprocess.Popen(['open',str(p)])
    confirmed=False
    actionable=bool(ids) and all(eligible(inventories[p],action) for p in ids)
    if ids and not actionable: st.info('The selected operation is not needed or the required source files are unavailable for at least one selection.')
    removal_ready=action!='remove-local' or all(status(inventories[p]['files'],'archive_bytes',inventories[p]['archive_connected'])=='Available' for p in ids)
    if action=='remove-local':
        st.info('Remove only local MP4/WAV/MP3 after re-verifying the existing archive. No media is copied again; metadata stays local.')
        if not removal_ready: st.warning('A complete archive is required for each selected production.')
    if destructive(action):
        st.warning('Move deletes source media only after verification. Local production metadata remains. Stop other production/upload work first.')
        confirmed=st.checkbox('I authorize removal of verified source media',key='storage_confirm_'+action+'_'+','.join(ids),disabled=active or not actionable)
    if st.button(BUTTONS[action],disabled=active or not online or not actionable or not removal_ready or (destructive(action) and not confirmed)):
        try:
            new_run=launch(ids,action,confirmed)
            st.session_state.storage_run=new_run
            st.session_state.storage_monitor_pending=new_run
            st.rerun()
        except Exception as e: st.error(str(e))
    runs=sorted(RUNS.glob('*/request.json'),key=lambda p:p.stat().st_mtime,reverse=True)
    if runs:
        requests={p.parent.name:read(p) for p in runs}
        labels={p.parent.name:run_label(p,requests[p.parent.name],history) for p in runs}
        options=list(requests)
        # A running job must remain selected until its result is recorded.
        if active:
            running=next((p for p in options if not (RUNS/p/'result.json').exists()),None)
            if running: st.session_state.storage_monitor_pending=running
        select_monitor(st.session_state,options)
        selected=st.selectbox('Operation run',options,key='storage_monitor',format_func=lambda p:labels[p],disabled=active)
        run=RUNS/selected; req=requests[selected]; initial_done=(run/'result.json').exists()
        st.caption(('Latest operation' if selected==options[0] else 'Historical operation')+' · '+labels[selected])
        @st.fragment(run_every=2)
        def panel():
            done=(run/'result.json').exists(); log=(run/'console.log').read_text(errors='replace') if (run/'console.log').exists() else ''
            if done!=initial_done or busy()!=active: st.rerun(scope='app')
            current=log.rsplit('PRODUCTION:',1)[-1]; result=read(run/'result.json') if done else None
            frac,speed,eta,stage=progress_state(current,result,req['ids'])
            st.progress(float(frac),text=stage)
            if not done:
                hp=hash_progress(current)
                if hp: st.caption(f'Hash read speed: {speed} MiB/s · Current file ETA: {eta} s (not whole operation)')
                elif stage.startswith('Removing:'): st.caption('Removing verified source media')
                else: st.caption(f'Speed: {speed} MiB/s · Transfer ETA: {eta} s (verification may take longer)')
                st.caption(f'Elapsed: {max(0,int(time.time()-(run/"request.json").stat().st_mtime))} s · Last log activity: {max(0,int(time.time()-(run/"console.log").stat().st_mtime)) if (run/"console.log").exists() else 0} s ago')
            if done:
                if result['exit_code']==0 and result['completed']==req['ids']:
                    st.success(MESSAGES[req['action']]+' — '+run_title(req,history))
                    # Match durable transfer records to this run, not historical successes.
                    from datetime import timezone
                    started=(run/'request.json').stat().st_mtime
                    actual_action='move-to-archive' if req['action']=='remove-local' else req['action']
                    records=[]
                    for path in sm.HISTORY.glob('*.json'):
                        try:
                            r=read(path)
                            if r.get('production_id') in req['ids'] and r.get('action')==actual_action and r.get('state')=='completed' and started-1<=datetime.fromisoformat(r['started_at']).timestamp()<=(run/'result.json').stat().st_mtime+1: records.append(r)
                        except (ValueError,KeyError,TypeError,OSError): continue
                    if {r['production_id'] for r in records}==set(req['ids']) and all(r.get('verified') for r in records):
                        st.success(f"SHA-256 Verification Passed — {sum(len(r['verified']) for r in records)} files · Local metadata retained")
                    else: st.info('See operation log for file verification details.')
                else: st.error('Transfer failed or stopped. Review history and inventory before retrying.')
                st.write(f"Completed productions: {len(result['completed'])}/{len(req['ids'])}")
            elif not busy(): st.warning('Worker stopped without a completion record. Review inventory before retrying.')
            with st.expander('Operation log',expanded=not done): st.code(log[-12000:])
        panel()
    with st.expander('Transfer history'):
        records=[]
        for p in sm.HISTORY.glob('*.json'):
            try:
                r=read(p); records.append({k:r.get(k) for k in ('title','action','state','started_at','finished_at','archive_path')})
            except Exception: continue
        st.dataframe([{'Volume':r['title'],'Operation':str(r['action']).replace('-',' ').title(),'Status':str(r['state']).replace('_',' ').title(),'Started':r['started_at'],'Finished':r['finished_at'],'Archive Folder':r['archive_path']} for r in sorted(records,key=lambda r:r['started_at'] or '',reverse=True)],hide_index=True,width='stretch')

if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='worker': worker(Path(sys.argv[2]))
