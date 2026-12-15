"""Read-only monitoring of manager checkpoints and GUI worker results."""
import re, subprocess, fcntl
from datetime import datetime, timezone
from pathlib import Path
from gui_common import duration, local_date
LABELS=dict(scan='Scan library',metadata='Parse metadata',acoustic='Analyze audio',clap='Analyze CLAP embeddings',match='Match reference playlist',similarity='Build similarity matrices',recommend='Recommend tracks',playlist='Generate volume playlist',order='Optimize order',locked='Validate finalized volume playlist',adaptive='Analyze transitions',audio='Mix audio',video='Render video',publication='Generate publication',register='Organize and register output')

def tail(path, limit=24000):
    if not path.is_file(): return ''
    with path.open('rb') as f:
        f.seek(max(0,path.stat().st_size-limit)); return f.read().decode(errors='replace')

def busy(root):
    root.mkdir(parents=True,exist_ok=True)
    with (root/'.lock').open('a') as f:
        try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: return True
        return False

def job_id(log):
    matches=re.findall(r'^JOB ID: ([0-9a-f]{32})\s*$',log,re.M)
    return matches[-1] if matches else None

def status(state, active=False, result=None):
    values=list(state.get('stages',{}).values())
    if result is not None and result.get('exit_code')!=0: return 'Failed'
    if values and all(v=='COMPLETED' for v in values): return 'Completed'
    if 'FAILED' in values: return 'Failed'
    if 'INTERRUPTED' in values: return 'Interrupted'
    if 'RUNNING' in values: return 'Running' if active else 'Interrupted / stale checkpoint'
    return 'Pending'

def title(m, job):
    c=m.read(job/'configuration.json')
    if c.get('title'): return c['title']+(' · Selection' if c.get('selection_only') else '')
    if c.get('manifest'):
        p=Path(c['manifest']); p=m.ROOT/p
        if p.is_file(): return m.read(p).get('title',p.stem)
    return 'Library update · '+c.get('playlist','') if c.get('command')=='update' else c.get('command','Production')

def elapsed(start,end=None):
    try: return duration(((datetime.fromisoformat(end) if end else datetime.now(timezone.utc))-datetime.fromisoformat(start)).total_seconds())
    except (TypeError,ValueError): return '—'

def render(st,b,m,playlist,start):
    st.subheader('Production Studio')
    st.caption('Optional post-production duplicate cleanup is selected in Volume Playlist Builder before starting production.')
    active=busy(m.JOBS)
    if st.button('Update library and analysis',disabled=active): start(['update','--playlist',playlist])
    auto=st.checkbox('Auto-refresh every 2 seconds',True)
    @st.fragment(run_every=2 if auto else None)
    def panel():
        active=busy(m.JOBS)
        st.caption('Manager lock: '+('Busy' if active else 'Idle'))
        st.button('Refresh status')
        runs=sorted(b.RUNS.glob('*/request.json'),key=lambda p:p.stat().st_mtime,reverse=True)
        jobs=sorted(m.JOBS.glob('*/state.json'),key=lambda p:p.stat().st_mtime,reverse=True)
        options=[]; labels={}; linked=set(); records={}
        for p in runs:
            req=m.read(p); args=req['args']; run=p.parent; log=run/'console.log'
            # ID appears near the beginning, even for very long logs.
            head=''
            if log.exists():
                with log.open('rb') as f: head=f.read(65536).decode(errors='replace')
            jid=job_id(head); job=m.JOBS/jid if jid else None
            if job and (job/'state.json').exists(): linked.add(jid)
            else: job=None
            result=m.read(run/'result.json') if (run/'result.json').exists() else None
            state=m.read(job/'state.json') if job else {}
            name=title(m,job) if job else ('Recommendations' if args[0]=='recommend-only' else ' '.join(args[:2]))
            if '--title' in args: name=args[args.index('--title')+1]
            s=status(state,active,result) if job else ('Completed' if result and result['exit_code']==0 else 'Failed' if result else 'Awaiting result')
            k='run:'+run.name; options.append(k); labels[k]=f'{name} · {s} · {local_date(req.get("created_at"))} · {run.name[:8]}'; records[k]=(job,state,result,log,req)
        for p in jobs:
            job=p.parent
            if job.name in linked: continue
            state=m.read(p); k='job:'+job.name; options.append(k); labels[k]=f'{title(m,job)} · {status(state,active)} · {local_date(state.get("created_at"))} · {job.name[:8]}'; records[k]=(job,state,None,None,{})
        if not options: st.info('No jobs yet.'); return
        preferred='run:'+str(st.session_state.get('run',''))
        monitor_key='production_monitor_job'; logical_key='production_monitor_selection'
        if preferred in options and st.session_state.get('production_monitor_seen_run')!=preferred:
            st.session_state[logical_key]=preferred; st.session_state['production_monitor_seen_run']=preferred
        chosen=st.session_state.get(logical_key)
        if chosen not in options: chosen=preferred if preferred in options else options[0]
        st.session_state[monitor_key]=chosen
        def remember_job(): st.session_state[logical_key]=st.session_state[monitor_key]
        selected=st.selectbox('Production / analysis job',options,format_func=lambda k:labels[k],key=monitor_key,on_change=remember_job)
        job,state,result,log,req=records[selected]; stages=state.get('stages',{}); s=status(state,active,result) if job else ('Completed' if result and result['exit_code']==0 else 'Failed' if result else 'Awaiting result')
        done=sum(v=='COMPLETED' for v in stages.values()); current=next((LABELS.get(k,k) for k,v in stages.items() if v=='RUNNING'),'—')
        c=st.columns(3); c[0].metric('Status',s); c[1].metric('Completed stages',f'{done}/{len(stages)}' if stages else '—'); c[2].metric('Elapsed',elapsed(req.get('created_at') or state.get('created_at'),(result or {}).get('finished_at') or (state.get('updated_at') if s not in ('Running','Awaiting result','Pending') else None)))
        if stages:
            st.progress(done/len(stages),text='Completed stages (not estimated processing time)'); st.write('Current task: '+current)
            st.dataframe([{'Stage':LABELS.get(k,k),'Status':v.title()} for k,v in stages.items()],hide_index=True,width='stretch')
        if state.get('error'): st.error(state['error'])
        if job and (job/'post_cleanup.json').exists():
            cleanup=m.read(job/'post_cleanup.json'); cs=cleanup['state']
            if cs=='completed': st.success(f"Post-production cleanup: {cleanup['files_removed']} files · {cleanup['logical_bytes_removed']/1024**3:.3f} GiB logical")
            elif cs=='failed': st.warning('Production retained; cleanup failed: '+cleanup.get('error','Unknown error'))
            elif cs=='running': st.info('Post-production cleanup: verifying / removing duplicates. Check log for progress.')
            else: st.info('Post-production cleanup: '+cleanup.get('reason',cs))
        if job and done<len(stages) and st.button('Resume incomplete job',disabled=active): start(['resume',job.name]); st.rerun()
        if job and done==len(stages):
            out=state.get('outputs',{}).get('register',{}).get('path')
            if out and Path(out).exists() and st.button('Open output folder'): subprocess.run(['open',str(Path(out).parent.parent)],check=True)
        logs=sorted((job/'logs').glob('*.log')) if job else []
        choices=([log] if log else [])+logs
        if choices:
            chosen=st.selectbox('Production log',choices,format_func=lambda p:p.name,key='production_log_'+selected); st.code(tail(chosen) or 'Waiting for log output…',language=None)
        with st.expander('Technical details'): st.json({'request':req,'state':state,'result':result})
    panel()
