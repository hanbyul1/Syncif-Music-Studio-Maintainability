"""Phase 7.5: review and launch staged publishing, without changing production records."""
import json, re, sys, subprocess, uuid
from pathlib import Path
import youtube_uploader as u
import youtube_publishing_options as opt
import youtube_publication_history as ph
from gui_publication_display import display_status, options_rows, stage_rows, label
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import hashlib
from youtube_auth import ROOT, atomic, lock, connect, playlists

RUNS = ROOT / 'jobs/youtube_runs'

def read(path):
    return json.loads(path.read_text())

def edited_plan(plan, title, description):
    title, description = title.strip(), description.strip()
    if not title or len(title)>100 or len(description.encode('utf-8'))>5000 or any(c in title+description for c in '<>'):
        raise ValueError('Invalid title or description (100 characters / 5000 UTF-8 bytes; no angle brackets).')
    if re.search(r'(?<!\w)#(?:ai|suno)\b', description, re.I):
        raise ValueError('Remove #AI and #Suno from description.')
    return {**plan, 'body':{'snippet':{'title':title,'description':description,'categoryId':'10'},'status':{'privacyStatus':'private'}}}

def saved_state(pid):
    path=u.STATE/(pid+'.json')
    return read(path) if path.exists() else {}

def launch(pid, title, description, resume=False, options=None, thumbnail_bytes=None):
    run=RUNS/uuid.uuid4().hex
    run.mkdir(mode=0o700,parents=True)
    if thumbnail_bytes is not None:
        p=run/'custom_thumbnail.png'; p.write_bytes(thumbnail_bytes); options={**options,'thumbnail':str(p),'thumbnail_hash':opt.verify_thumbnail(p,allow_large=True),'optimize_thumbnail':True}
    atomic(run/'request.json',{'pid':pid,'title':title,'description':description,'resume':resume,'options':options})
    with (run/'console.log').open('wb') as log:
        subprocess.Popen([sys.executable,'-u',str(Path(__file__).resolve()),'worker',str(run)],cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    return run.name

def worker(run):
    code=1
    try:
        req=read(run/'request.json'); pid=req['pid']
        with lock(u.STATE/'.upload.lock'):
            path=u.STATE/(pid+'.json'); opath=opt.OPTIONS/(pid+'.json')
            current=saved_state(pid); stage=read(opath) if opath.exists() else None
            if not re.fullmatch('[0-9a-f]{32}',pid): raise ValueError('Invalid production ID')
            if stage is not None and not req['resume']: raise ValueError('Existing publication; use Resume')
            if stage is None:
                options=req.get('options')
                if options is None: raise ValueError('Publishing options required')
                opt.validate(options)
                stage={'options':options,'title':req['title'],'description':req['description']}
                if current: raise ValueError('Legacy upload requires manual review')
            options=stage['options']; opt.validate(options,not bool(current))
            creds,api,title=connect(); print('CHANNEL VERIFIED:',title,flush=True)
            if not opath.exists():
                if options['thumbnail'] and opt.verify_thumbnail(Path(options['thumbnail']),allow_large=options.get('optimize_thumbnail',False))!=options['thumbnail_hash']: raise ValueError('Thumbnail changed')
                if not set(options['playlists']) <= {p['id'] for p in playlists(api)}: raise ValueError('Selected playlists no longer available')
                atomic(opath,stage)
            if not current.get('video_id'):
                plan=edited_plan(u.prepare(pid),stage['title'],stage['description'])
                plan['notify']=options['notify']
                plan['body']['status'].update(selfDeclaredMadeForKids=options['kids'],containsSyntheticMedia=options['synthetic'])
                for other in u.STATE.glob('*.json'):
                    if other!=path and read(other).get('plan',{}).get('sha256')==plan['sha256']: raise ValueError('Same MP4 already has an upload attempt')
                from google.auth.transport.requests import AuthorizedSession
                with AuthorizedSession(creds) as http:
                    current=u.upload(http,plan,path,bool(current))
            if current.get('state')!='uploaded': raise ValueError('Upload requires channel review')
            opt.finish(api,opath,stage,current['video_id'])
        code=0
    except Exception as e:
        print('ERROR:',str(e) if isinstance(e,ValueError) else type(e).__name__,flush=True)
    finally: atomic(run/'result.json',{'exit_code':code})

def progress(state):
    total=state.get('plan',{}).get('size',0)
    return min(1.,max(0.,state.get('offset',0)/total)) if total else 0.

def busy():
    try:
        with lock(u.STATE/'.upload.lock'): return False
    except BlockingIOError: return True

def status_signature(upload, publication, active):
    return (upload.get('state','not_started'), upload.get('video_id'),
            bool(publication.get('completed')), bool(active))

def render(st,history):
    st.subheader('YouTube Publishing')
    st.caption('Phase 8.4.1 · Upload privately, then apply selected publishing options.')
    if st.button('Check YouTube connection'):
        try:
            with st.spinner('Verifying SYNCIF channel…'):
                _,api,title=connect(); st.session_state.yt_connection={'title':title,'playlists':list(playlists(api))}
        except Exception as e:
            st.session_state.pop('yt_connection',None); st.error('Connection failed: '+type(e).__name__)
    connection=st.session_state.get('yt_connection')
    if connection:
        st.success('Last verified channel: '+connection['title'])
        with st.expander('Available YouTube playlists (read-only)'):
            st.dataframe(connection['playlists'],hide_index=True,width='stretch')
    if not history: st.info('No registered productions.'); return
    ids=sorted(history,key=lambda k:history[k].get('registered_at',''),reverse=True)
    pid=st.selectbox('Production',ids,format_func=lambda k:history[k]['title']+' · '+k[:8],key='yt_pid')
    from gui_storage_status import display
    display(st,pid)
    state=saved_state(pid)
    initial_publication=ph.records(pid)[1]
    initial_active=busy()
    initial_signature=status_signature(state,initial_publication,initial_active)
    if initial_publication.get('completed') and state.get('state')=='uploaded':
        st.success('UPLOAD AND PUBLISHING COMPLETE — '+history[pid]['title']+'. YouTube processing is separate; refresh below to check it.')
    elif state.get('state')=='uploaded':
        st.info('Video upload complete. Publishing settings may still be pending.')
    st.markdown('#### Recorded YouTube status')
    display_status(st,ph.row(pid))
    if st.button('Refresh actual YouTube status', disabled=not state.get('video_id') or initial_active):
        try:
            _,api,_=connect(); ph.refresh(api,pid); st.rerun()
        except Exception as e: st.error('Status refresh failed: '+type(e).__name__)
    record=Path(history[pid]['publication'])
    if not record.is_file(): st.warning('Publication record unavailable locally.'); return
    pub=read(record); video=Path(pub['video_path']); thumb=record.parent/'thumbnail.jpg'
    if thumb.is_file(): st.image(str(thumb),width=480)
    if st.button('Open video in macOS player',disabled=not video.is_file()): subprocess.run(['open',str(video)],check=True)
    st.caption(f"Video: {video.name} · {video.stat().st_size/1024**2:.1f} MiB" if video.is_file() else 'Local video unavailable — restore it using Storage Manager before uploading or resuming.')
    defaults=state.get('plan',{}).get('body',{}).get('snippet',{})
    title=st.text_input('YouTube title',value=defaults.get('title',(record.parent/'youtube_title.txt').read_text().strip()),key='yt_title'+pid,disabled=bool(state))
    description=st.text_area('YouTube description and chapters',value=defaults.get('description',(record.parent/'youtube_description.txt').read_text().strip()),height=320,key='yt_desc'+pid,disabled=bool(state))
    opath=opt.OPTIONS/(pid+'.json')
    stage=read(opath) if opath.exists() else None
    options=None; custom_bytes=None
    if stage:
        st.markdown('#### Original upload and publishing options')
        st.caption('Historical settings at upload. See recorded YouTube status for later changes.')
        st.table(options_rows(stage['options'], (connection or {}).get('playlists',[])))
        with st.expander('Technical details — saved options'):
            st.json(stage['options'])
    elif not state:
        visibility=st.selectbox('Visibility',['private','unlisted','public','scheduled'],key='yt_vis'+pid)
        publish_at=None
        if visibility=='scheduled':
            tz=ZoneInfo('America/Detroit'); now=datetime.now(tz)
            day=st.date_input('Publication date (Detroit)',value=now.date()+timedelta(days=1),key='yt_date'+pid)
            clock=st.time_input('Publication time (Detroit)',key='yt_time'+pid)
            dt=datetime.combine(day,clock,tzinfo=tz)
            publish_at=dt.astimezone(timezone.utc).isoformat()
        if not connection: st.info('Check YouTube connection to load existing playlists.')
        choices={p['id']:p['title'] for p in (connection or {}).get('playlists',[])}
        selected=st.multiselect('Existing playlists (optional)',list(choices),format_func=lambda k:choices[k],key='yt_pl'+pid)
        new_title=st.text_input('New playlist name (optional)',key='yt_new'+pid).strip()
        new_vis=st.selectbox('New playlist visibility',['private','unlisted','public'],key='yt_newvis'+pid) if new_title else 'private'
        kids=st.radio('Made for kids?',['Select','No','Yes'],key='yt_kids'+pid)
        synthetic=st.radio('Synthetic content disclosure?',['Select','Yes','No'],key='yt_synthetic'+pid,help='Disclose AI-generated music as required by YouTube.')
        notify=st.checkbox('Notify subscribers (requested at upload)',value=False,key='yt_notify'+pid,help='YouTube controls actual notification delivery; the request is sent during private upload.')
        thumb_mode=st.radio('Thumbnail',['Generated','Custom','None'],key='yt_thumb'+pid)
        thumb_path=str(thumb) if thumb_mode=='Generated' else None
        thumb_hash=u.digest(thumb) if thumb_path and thumb.is_file() else None
        if thumb_mode=='Custom':
            f=st.file_uploader('Custom JPG or PNG',type=['jpg','jpeg','png'],key='yt_file'+pid)
            if f:
                custom_bytes=f.getvalue(); st.image(custom_bytes,width=480)
                if len(custom_bytes)>2_000_000: st.caption("Thumbnail will be automatically optimized for YouTube during publishing.")
        options={'visibility':visibility,'publish_at':publish_at,'playlists':selected,'new_title':new_title,'new_visibility':new_vis,'kids':None if kids=='Select' else kids=='Yes','synthetic':None if synthetic=='Select' else synthetic=='Yes','notify':notify,'thumbnail':thumb_path,'thumbnail_hash':thumb_hash,'optimize_thumbnail':True}
        if thumb_mode=='Custom' and custom_bytes is None: options=None
        if thumb_path and not thumb_hash: options=None
    with st.expander('Original chapters'):
        st.text((record.parent/'youtube_chapters.txt').read_text())
    fingerprint=(pid,title,description,json.dumps(options,sort_keys=True),hashlib.sha256(custom_bytes).hexdigest() if custom_bytes else None)
    if st.button('Validate upload files',disabled=not video.is_file() or bool(state) or bool(stage) or busy()):
        st.session_state.pop('yt_validated',None)
        try:
            with st.spinner('Verifying MP4 SHA-256 and metadata…'):
                plan=edited_plan(u.prepare(pid),title,description)
                if not connection: raise ValueError('Check YouTube connection first')
                if options is None: raise ValueError('Complete publishing options')
                opt.validate(options)
                if options['thumbnail']: opt.verify_thumbnail(Path(options['thumbnail']),allow_large=options.get('optimize_thumbnail',False))
                if custom_bytes is not None:
                    import io
                    from PIL import Image
                    with Image.open(io.BytesIO(custom_bytes)) as im:
                        if im.format not in ('JPEG','PNG'): raise ValueError('Invalid thumbnail format')
                        im.verify()
            st.session_state.yt_validated=fingerprint; st.success('Validation passed. No upload performed.')
        except Exception as e: st.error(str(e))
    @st.fragment(run_every=2)
    def panel():
        current=saved_state(pid)
        runs=[]
        for req in sorted(RUNS.glob('*/request.json'),key=lambda p:p.stat().st_mtime,reverse=True):
            if read(req).get('pid')==pid: runs.append(req.parent)
        latest=runs[0] if runs else None
        result=read(latest/'result.json') if latest and (latest/'result.json').exists() else None
        active=busy()
        publication=read(opath) if opath.exists() else None
        # A fragment refresh cannot update widgets outside the fragment.
        # Refresh the full page once the worker stops or completes publishing.
        if not active and status_signature(current,publication or {},active)!=initial_signature:
            st.rerun(scope='app')
        st.progress(1.0 if current.get('state')=='uploaded' else progress(current),text='Upload: '+('Completed' if current.get('state')=='uploaded' else label(current.get('state','not_started'))))
        if latest:
            log=latest/'console.log'
            if log.exists():
                with st.expander('Upload log',expanded=active):
                    with log.open('rb') as f:
                        f.seek(max(0,log.stat().st_size-6000)); st.code(f.read().decode(errors='replace'))
                    if result is not None: st.caption('Worker exit code: '+str(result['exit_code']))
            if result is None and not active: st.warning('Worker has no final result; check status before retrying.')
        publication=read(opath) if opath.exists() else None
        if publication:
            stages=stage_rows(current,publication)
            st.markdown('#### Publishing stages')
            st.table(stages)
            if publication.get('creating') and not publication.get('new_id'): st.warning('Playlist creation uncertain. Inspect YouTube Studio before retrying; automatic creation blocked.')
            if not publication.get('completed') and result is not None and result['exit_code']!=0: st.error('Publishing did not complete. Review the log before resuming.')
        confirmed=False
        if not (publication or {}).get('completed'):
            confirmed=st.checkbox('I authorize the selected upload and publishing changes to SYNCIF',key='yt_confirm'+pid)
        if not current and not publication:
            reasons=[]
            if not connection: reasons.append('Check YouTube connection.')
            if not video.is_file(): reasons.append('Restore local media first.')
            if active: reasons.append('Another YouTube operation is active.')
            if options is None: reasons.append('Complete publishing options.')
            if st.session_state.get('yt_validated')!=fingerprint: reasons.append('Validate upload files after choosing publishing settings.')
            if not confirmed: reasons.append('Authorize the selected upload and publishing changes.')
            if reasons: st.info(' '.join(reasons))
            if st.button('Start publishing',disabled=bool(reasons)):
                launch(pid,title,description,options=options,thumbnail_bytes=custom_bytes); st.session_state.pop('yt_validated',None); st.rerun()
        elif publication and not publication.get('completed') and (not current or current.get('session') or current.get('state')=='uploaded') and not (publication.get('creating') and not publication.get('new_id')):
            if st.button('Resume publishing',disabled=not video.is_file() or active or not confirmed):
                launch(pid,publication['title'],publication['description'],True); st.rerun()
        elif not current.get('video_id') and current:
            st.warning('Ambiguous upload attempt. New upload blocked; manual review required.')
    panel()
    with st.expander('Local upload history'):
        rows=[{'Production':entry['title'],**{field:label(value) if field in ('Upload','Publishing','Processing','Visibility') else value for field,value in ph.row(k).items()}} for k,entry in history.items()]
        if rows: st.dataframe(rows,hide_index=True,width='stretch')
        else: st.info('No upload attempts recorded.')

if __name__=='__main__' and len(sys.argv)==3 and sys.argv[1]=='worker': worker(Path(sys.argv[2]))
