import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from single_song_publishing import plan, paths, publish, resume_settings
from single_song_outputs import valid_output
from youtube_auth import connect, playlists, atomic
import single_song_management as management
from youtube_publishing_options import verify_thumbnail
from single_song_duplicate_guard import check

def video_kind(r):
    kind = r.get('kind')
    if kind in ('full', 'short'):
        return kind
    # Phase 12.2 records predate Shorts and have no kind field.
    if kind is None and Path(r.get('output', '')).stem.endswith(' - YouTube'):
        return 'full'
    raise ValueError('Unknown production video type; review production record')

def read_state(path):
    return json.loads(path.read_text()) if path.exists() else {}

def publication_visibility(record, vid):
    if record is None or not vid:
        return None
    actual = read_state(record.parent / ('actual-' + vid + '.json'))
    if (record.parent / ('deleted-' + vid + '.json')).exists():
        return 'Deleted'
    return actual.get('visibility')


def is_publishable(root, title, record):
    """Keep unfinished uploads resumable; exclude active completed publications."""
    sha = record.get('sha256', '')
    if len(sha) != 64:
        return False
    a, b = paths(root, title, sha)
    state, options = read_state(a), read_state(b)
    vid = state.get('video_id') or options.get('video_id')
    if vid and publication_visibility(b, vid) in ('Deleted', 'Deleted / unavailable'):
        return True
    return not vid and not options.get('completed')


def show_result(st, state, options, record=None):
    vid=state.get('video_id') or options.get('video_id')
    if vid:
        if publication_visibility(record, vid) in ('Deleted', 'Deleted / unavailable'):
            st.caption(publication_visibility(record, vid)+': '+vid); return False
        from publication_refresh import publication_label
        label=publication_label(options)+': '+vid
        st.success(label) if options.get('completed') else st.warning(label)
        st.markdown('[Open on YouTube](https://www.youtube.com/watch?v='+vid+')')
        st.caption('Uploaded: '+management.local_time(state.get('uploaded_at'))+' · Requested visibility: '+options.get('options',{}).get('visibility','Unknown'))
        if record is not None:
            actual=read_state(record.parent / ('actual-' + vid + '.json'))
            st.caption('Last verified visibility: '+actual.get('visibility','Not checked'))
        verification=options.get('refresh_verification',{})
        if verification and not options.get('completed'):
            for name, check in verification.get('checks',{}).items():
                if check['result']!='match': st.warning(f"{name}: {check['result']} · requested={check['requested']!r} · observed={check['observed']!r}")
            if verification.get('paid_error'): st.caption(verification['paid_error'])
        for warning in options.get('metadata_warnings',[]): st.warning(warning)
        if options.get('thumbnail_warning'): st.warning(options['thumbnail_warning'])
        metrics=options.get("transfer_summary")
        if metrics:
            st.progress(1.0)
            st.caption(f"Verified · {metrics['size']/1048576:.1f} MiB · Total time {metrics['elapsed']:.1f} s · Effective rate {metrics['rate']/1048576:.2f} MiB/s · ETA 0 s")
        return True
    return False

def run_with_progress(st,root,title,pp,o,index,count):
    a,b=paths(root,title,pp['sha256'])
    bar=st.progress(0.0); detail=st.empty()
    started=time.monotonic(); initial=read_state(a).get('offset',0)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(publish,root,title,pp,o)
        while not future.done():
            state=read_state(a); opts=read_state(b)
            n=state.get('offset',0); total=pp['size']; fraction=min(1.0,n/max(total,1))
            rate=max(0,n-initial)/max(time.monotonic()-started,0.001)
            eta=str(round((total-n)/rate))+' s' if rate else 'calculating'
            stage='Uploading'
            if state.get('video_id'):
                stage='Applying audience, AI use and language' if not opts.get('metadata_done') else 'Setting thumbnail' if o.get('thumbnail') and not opts.get('thumbnail_done') else 'Applying playlists and visibility / verifying'
            bar.progress(fraction)
            detail.caption(f'Video {index}/{count} · {stage} · {fraction:.1%} · {n/1048576:.1f}/{total/1048576:.1f} MiB · {rate/1048576:.2f} MiB/s · ETA {eta}')
            time.sleep(0.35)
        vid=future.result()
    elapsed=max(time.monotonic()-started,0.001)
    opts=read_state(b); opts['transfer_summary']={'size':pp['size'],'elapsed':elapsed,'rate':max(0,pp['size']-initial)/elapsed}; atomic(b,opts)
    bar.progress(1.0); detail.caption(f'Video {index}/{count} · Publication completed · 100%')
    return vid

def render(st,root,row,rows):
    st.divider(); st.subheader('Publish Single Song to YouTube')
    candidates=[]
    key='single_pub_'+str(row['folder'])
    if st.button('Connect to SYNCIF / Refresh playlists',key=key+'connect'):
        try:
            _,api,name=connect(); st.session_state[key+'lists']=list(playlists(api)); st.session_state[key+'channel']=name
        except Exception as e: st.error('Connection failed: '+type(e).__name__)
    if key+'lists' not in st.session_state: return
    if key+'channel' in st.session_state: st.success('Verified channel: '+st.session_state[key+'channel'])
    try:
        _,api,_=connect()
        for p,r in rows:
            if r['state']!='completed' or not valid_output(root,row['title'],p,Path(r['output'])): continue
            reason=check(api,root,row['title'],r,rows,paths)
            if reason: st.caption(Path(r['output']).name+' · '+reason)
            elif is_publishable(root,row['title'],r): candidates.append((p,r))
    except Exception as e:
        candidates=[]
        st.error('Publication safety check failed; uploads blocked: '+management.describe_error(e))
    selection_key=key+'selection_'+__import__('hashlib').sha256(str([(str(p),r.get('sha256')) for p,r in candidates]).encode()).hexdigest()
    if st.session_state.pop(key+'reset',False):
        for old_key in list(st.session_state):
            if old_key.startswith(key+'approve_'): del st.session_state[old_key]
        st.session_state[selection_key]=[]
    if not candidates:
        st.info('No unpublished videos available.')
    selected=st.multiselect('Videos to publish',list(range(len(candidates))),format_func=lambda i:Path(candidates[i][1]['output']).name,key=selection_key,disabled=not candidates)
    lists=st.session_state[key+'lists']; ids=st.multiselect('YouTube playlists',[x['id'] for x in lists],format_func=lambda i:next(x['title'] for x in lists if x['id']==i),key=key+'listsel')
    jobs=[]
    for i in selected:
        p,r=candidates[i]; k=key+str(p)
        try: short=video_kind(r)=='short'
        except ValueError as e:
            st.error(str(e)); continue
        st.markdown('**'+Path(r['output']).name+'**')
        title=st.text_input('Video title',row['title']+' | SYNCIF'+(' #Shorts' if short else ''),key=k+'title')
        f=row['files'].get('description'); desc=st.text_area('Description',f.read_text(encoding='utf-8-sig') if f else '',key=k+'desc')
        visibility=st.selectbox('Visibility',['private','unlisted','public'],index=2,key=k+'vis')
        kids=st.checkbox('Made for kids',key=k+'kids'); synthetic=st.checkbox('Contains synthetic media',value=True,key=k+'synthetic'); notify=st.checkbox('Notify subscribers',key=k+'notify')
        paid=st.checkbox('Contains paid promotion',value=False,key=k+'paid')
        audio=st.selectbox('Video language',['en','ko'],format_func=lambda x: {'en':'English','ko':'Korean'}[x],key=k+'audio_language')
        text=st.selectbox('Title and description language',['en','ko'],format_func=lambda x: {'en':'English','ko':'Korean'}[x],key=k+'text_language')
        st.caption('Comments: Off recommended; verify in YouTube Studio. Caption certification: None; no brand partnership requested.')
        thumb=row['files'].get('reel' if short else 'video')
        try:
            o=dict(audio_language=audio,text_language=text,paid_promotion=paid,visibility=visibility,kids=kids,synthetic=synthetic,notify=notify,playlists=ids,new_title='',new_visibility='private',thumbnail=str(thumb) if thumb else '',thumbnail_hash=verify_thumbnail(thumb,allow_large=True) if thumb else '')
            if thumb and thumb.stat().st_size>2_000_000: o['optimize_thumbnail']=True
            pp=plan(root,row['title'],p,title,desc,notify); a,b=paths(root,row['title'],pp['sha256'])
            if a.exists():
                s=json.loads(a.read_text()); st.caption('Upload status: '+s['state']+' · '+s.get('video_id',''))
            if show_result(st,read_state(a),read_state(b),b): continue
            if read_state(a).get('video_id') and not read_state(b).get('completed'):
                st.info('Existing upload will be resumed using the saved video ID. Keep the original publication settings.')
            jobs.append((pp,o))
        except Exception as e: st.warning(str(e) if isinstance(e,ValueError) else type(e).__name__)
    ready=bool(jobs) and len(jobs)==len(selected)
    if not ready: st.info('Select unpublished videos and resolve any validation messages above to enable publishing.')
    fingerprint=__import__('hashlib').sha256(json.dumps(jobs,sort_keys=True,default=str).encode()).hexdigest()
    approval_key=key+'approve_'+fingerprint
    approved=st.checkbox('I authorize these exact uploads and publication settings to SYNCIF',key=approval_key,disabled=not ready)
    if st.button('Start Publishing',disabled=not approved or not jobs or len(jobs)!=len(selected),key=key+'publish'):
        failed=False
        for index,(pp,o) in enumerate(jobs,1):
            try:
                run_with_progress(st,root,row['title'],pp,o,index,len(jobs))
            except Exception as e:
                failed=True
                a,b=paths(root,row['title'],pp['sha256'])
                state=read_state(a); opts=read_state(b)
                status=getattr(getattr(e,'resp',None),'status',None)
                reason=getattr(e,'reason',None)
                message=management.describe_error(e)
                st.error('Publication stopped: '+message)
                if state.get('video_id'):
                    st.warning('Upload recorded successfully: '+state['video_id']+'. Settings incomplete. Use Complete pending settings; no new upload is needed.')
                st.session_state[key+'reset']=True
                if not state.get('video_id'): break
                continue
        else:
            st.session_state[key+'reset']=True
            if not failed: st.rerun()
    with st.expander('Publication history',expanded=True):
        for p,r in rows:
            if r['state'] not in ('completed','superseded','missing'): continue
            sha=r.get('sha256','')
            if len(sha)!=64: continue
            a,b=paths(root,row['title'],sha)
            state,opts=read_state(a),read_state(b)
            if state or opts:
                st.markdown('**'+Path(r['output']).name+'**')
                if not show_result(st,state,opts,b):
                    visibility = publication_visibility(b, state.get('video_id') or opts.get('video_id'))
                    st.caption('Status: '+(visibility if visibility in ('Deleted', 'Deleted / unavailable') else state.get('state','Pending')))
    managed=set()
    for p,r in rows:
        if r['state'] not in ('completed','superseded','missing'): continue
        sha=r.get('sha256','')
        if len(sha)!=64: continue
        a,b=paths(root,row['title'],sha); state,opts=read_state(a),read_state(b)
        if state.get('video_id') or opts.get('video_id'):
            vid = state.get('video_id') or opts['video_id']
            if publication_visibility(b, vid) in ('Deleted', 'Deleted / unavailable'):
                continue
            try:
                kind = video_kind(r)
            except ValueError as e:
                st.warning(str(e)); continue
            if vid in managed: continue
            if state.get('video_id') and opts.get('video_id') and state['video_id']!=opts['video_id']:
                st.warning('Conflicting upload IDs; review required'); continue
            managed.add(vid)
            if not opts.get('completed') and state.get('state')=='uploaded' and state.get('video_id')==opts.get('video_id'):
                with st.expander('Complete pending settings · '+Path(r['output']).name):
                    st.caption('Existing video ID: '+vid+' · No new upload will be made.')
                    st.json(opts.get('options',{}))
                    if st.button('Retry saved publication settings',key=key+'resume_'+vid):
                        try:
                            with st.spinner('Applying and verifying saved settings...'):
                                resume_settings(root,row['title'],sha,vid)
                            st.rerun()
                        except Exception as e: st.error(management.describe_error(e))
            management.render(st,b,vid,key,kind=kind,filename=Path(r['output']).name)
