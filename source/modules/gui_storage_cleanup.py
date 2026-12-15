"""Phase 9.2: explicit snapshot-based cleanup, using the Phase 9.1 engine."""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
import storage_cleanup as engine
import storage_manager as sm
import gui_storage as storage
from youtube_auth import atomic

RUNS = sm.ROOT / 'jobs/cleanup_runs'


def selection_key(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def choose(report, kind, production, ids=None):
    rows = report['candidates']
    rows = [r for r in rows if (kind == 'All' or r['kind'] == kind)
            and (production == 'All' or r['title'] == production)]
    if ids is None:
        return rows
    return engine.select({'candidates': rows}, ids=ids) if ids else []


def launch(rows, confirmed=False):
    if not confirmed or not rows or len({r['id'] for r in rows}) != len(rows):
        raise ValueError('Explicit confirmation and unique selection required')
    storage.RUNS.mkdir(parents=True, exist_ok=True)
    RUNS.mkdir(parents=True, exist_ok=True)
    # Same GUI lock as archive/restore; engine additionally acquires its own locks.
    with storage.LOCK.open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run = RUNS / uuid.uuid4().hex
        run.mkdir()
        atomic(run/'request.json', {'selected': rows, 'confirmed': True})
        args = [sys.executable, '-u', str(Path(__file__).resolve()), 'worker', str(run)]
        with (run/'console.log').open('w') as log:
            subprocess.Popen(args, cwd=sm.ROOT, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, pass_fds=(f.fileno(),))
    return run.name


def worker(run):
    awake = None
    try:
        if sys.platform == 'darwin':
            awake = subprocess.Popen(['/usr/bin/caffeinate', '-i', '-w', str(os.getpid())])
        req = storage.read(run/'request.json')
        result = engine.execute(req['selected'], confirm=req['confirmed'] is True)
        atomic(run/'result.json', result)
    except Exception as e:
        atomic(run/'result.json', {'state': 'failed', 'error': str(e)})
        raise
    finally:
        if awake is not None:
            awake.terminate()
            awake.wait()


def progress(log, result=None):
    if result is not None:
        return (1.0, 'Completed') if result.get('state') == 'completed' else (0.0, 'Failed / stopped')
    for line in reversed(log.splitlines()):
        match = re.match(r'^CLEANUP (\d+)/(\d+): (.+)$', line)
        if match:
            return int(match[1])/max(1,int(match[2])), 'Removing: '+match[3]
        if line.startswith('HASH_PROGRESS '):
            try:
                h = json.loads(line[14:])
                return min(1.,max(0.,h['percent']/100)), (f"{h['phase']}: {h['file']} ({h['index']}/{h['count']}) · "
                    f"{h['speed']:.2f} MiB/s · current file ETA {h['eta']:.0f} s")
            except (ValueError, KeyError, TypeError):
                continue
    return 0.0, 'Preparing / checking selection'


def history_rows():
    rows=[]
    for p in (sm.ROOT/'database/cleanup_history').glob('*.json'):
        try:
            r=storage.read(p)
            rows.append({'Started':r.get('started_at'), 'Finished':r.get('finished_at'),
                         'State':r.get('state'), 'Files removed':len(r.get('removed',[])),
                         'Logical GiB removed':round(r.get('logical_bytes_removed',0)/1024**3,3),
                         'Pending removal':r.get('pending_removal'), 'Error':r.get('error'), 'Record':p.name})
        except (OSError, ValueError, TypeError) as e:
            rows.append({'Record':p.name,'State':'Unreadable','Error':str(e)})
    return sorted(rows,key=lambda r:r.get('Started') or '',reverse=True)


def render(st):
    st.subheader('Storage Cleanup')
    st.caption('Phase 9.2 · Remove redundant renderer media or explicitly selected previews. Organized deliveries, archives and production records are protected by the cleanup engine.')
    active=storage.busy()
    runs=sorted(RUNS.glob('*/request.json'),key=lambda p:p.stat().st_mtime,reverse=True)
    latest=runs[0].parent if runs else None
    state=st.session_state
    if latest and (latest/'result.json').exists() and state.get('cleanup_seen')!=latest.name:
        state['cleanup_seen']=latest.name
        state.pop('cleanup_report',None)
    if st.button('Scan cleanup candidates',disabled=active):
        state.pop('cleanup_report',None)
        try:
            state['cleanup_report']=engine.scan()
            state['cleanup_scan_id']=uuid.uuid4().hex
        except Exception as e: st.error(str(e))
    report=state.get('cleanup_report')
    if report is not None:
        candidates=report['candidates']
        st.metric('Potential logical space (GiB)',f"{report['bytes']/1024**3:.3f}")
        if report['skipped']:
            st.warning('Some outputs were skipped; reconnect the archive or review reasons and scan again.')
            st.dataframe(report['skipped'],hide_index=True,width='stretch')
        if not candidates: st.info('No eligible cleanup candidates.')
        else:
            kind=st.radio('File group',['duplicate','preview','All'],format_func=lambda x:{'duplicate':'Duplicate files','preview':'Preview files','All':'All files'}[x],horizontal=True,disabled=active,key='cleanup_kind')
            titles=['All']+sorted({r['title'] for r in candidates if kind=='All' or r['kind']==kind})
            prod=st.selectbox('Production / title',titles,disabled=active,key='cleanup_title_'+kind)
            pool=choose(report,kind,prod)
            byid={r['id']:r for r in pool}
            st.dataframe([{'File':r['id'],'Title':r['title'],'Kind':str(r['kind']).replace('_',' ').title(),'MiB':round(r['bytes']/1024**2,2),'Retained copy':r['retained'],'Status':str(r['status']).replace('_',' ').title()} for r in pool],hide_index=True,width='stretch')
            scope=state['cleanup_scan_id']+'_'+selection_key(pool)
            mode=st.radio('Selection',['Individual files','All filtered files'],horizontal=True,key='cleanup_mode_'+scope,disabled=active)
            ids=st.multiselect('Files to remove',list(byid),key='cleanup_ids_'+scope,disabled=active) if mode=='Individual files' else list(byid)
            selected=choose(report,kind,prod,ids)
            st.metric('Selected logical space (GiB)',f"{sum(r['bytes'] for r in selected)/1024**3:.3f}")
            if any(r['archive'] for r in selected): st.warning('Archive-backed duplicates require a connected Time Capsule and matching SHA-256. The archive may be the only retained media copy.')
            if any(r['kind']=='preview' for r in selected): st.warning('Selected previews have no retained-copy requirement and will be permanently removed.')
            st.caption('Logical bytes removed may differ from actual Mac free space. Stop other production and upload work before cleanup.')
            ck='cleanup_confirm_'+scope+'_'+selection_key(selected)
            confirmed=st.checkbox('I authorize permanent removal of exactly the selected files after verification',key=ck,disabled=active or not selected)
            if st.button('Clean selected files',disabled=active or not selected or not confirmed,type='primary'):
                try:
                    launch(selected,confirmed)
                    state.pop('cleanup_report',None)
                    st.rerun()
                except Exception as e: st.error(str(e))
    if runs:
        options=[p.parent.name for p in runs]
        # Always monitor newest run while any cleanup worker is active.
        if active: state['cleanup_monitor']=options[0]
        elif state.get('cleanup_monitor') not in options or state.get('cleanup_latest')!=options[0]: state['cleanup_monitor']=options[0]
        state['cleanup_latest']=options[0]
        chosen=st.selectbox('Cleanup run',options,key='cleanup_monitor',disabled=active,format_func=lambda x:x[:8])
        run=RUNS/chosen
        initial_done=(run/'result.json').exists()
        @st.fragment(run_every=2)
        def monitor():
            done=(run/'result.json').exists()
            if done!=initial_done or storage.busy()!=active: st.rerun(scope='app')
            log=(run/'console.log').read_text(errors='replace') if (run/'console.log').exists() else ''
            result=storage.read(run/'result.json') if done else None
            frac,label=progress(log,result)
            st.progress(float(frac),text=label)
            if done:
                if result.get('state')=='completed':
                    st.success(f"Cleanup complete · {len(result['removed'])} files · {result['logical_bytes_removed']/1024**3:.3f} GiB logical")
                else: st.error('Cleanup failed: '+str(result.get('error','Unknown error'))+'. Review cleanup history before retrying.')
            elif not active: st.warning('Worker stopped without a completion record. Review cleanup history and rescan.')
            with st.expander('Cleanup log',expanded=not done): st.code(log[-12000:])
        monitor()
    with st.expander('Cleanup history (including terminal operations)'):
        rows=history_rows()
        if rows: st.dataframe(rows,hide_index=True,width='stretch')
        else: st.info('No cleanup records.')


if __name__=='__main__' and len(sys.argv)==3 and sys.argv[1]=='worker':
    worker(Path(sys.argv[2]))
