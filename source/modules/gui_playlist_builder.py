"""Editable drafts and immutable production snapshots."""
import copy, uuid
from gui_production import job_id, busy, LABELS, tail
from pathlib import Path
import production_manager as m
from gui_common import duration

def rebuild(base, tracks):
    if not tracks or len({t['song_id'] for t in tracks}) != len(tracks): raise ValueError('Select unique tracks')
    r=copy.deepcopy(base); r['tracks']=copy.deepcopy(tracks); x=r['crossfade_seconds']; cursor=0
    for i,t in enumerate(r['tracks']):
        t.update(position=i+1,start_seconds=round(cursor,6),end_seconds=round(cursor+t['duration_seconds'],6),crossfade_in_seconds=x if i else 0,crossfade_out_seconds=x if i<len(tracks)-1 else 0)
        cursor+=t['duration_seconds']-x
    n=sum(bool(t['is_reference']) for t in tracks); total=r['tracks'][-1]['end_seconds']
    r.update(generation_id=uuid.uuid4().hex,created_at=m.now(),selection_mode='manual',ordering_status='manual',track_count=len(tracks),reference_count=n,new_track_count=len(tracks)-n,actual_reference_ratio=n/len(tracks),estimated_duration_seconds=total,duration_difference_seconds=round(total-r['target_duration_seconds'],6))
    for k in ('optimization','optimization_id','transition_optimization'): r.pop(k,None)
    return r

def edit_tracks(tracks, sid, action, replacement=None):
    new=list(tracks); i=next(i for i,t in enumerate(new) if t['song_id']==sid)
    if action=='up' and i>0: new[i-1],new[i]=new[i],new[i-1]
    elif action=='down' and i<len(new)-1: new[i+1],new[i]=new[i],new[i+1]
    elif action=='remove' and len(new)>1:
        new.pop(i); sid=new[min(i,len(new)-1)]['song_id']
    elif action in ('add','replace') and replacement and replacement['song_id'] not in {t['song_id'] for t in new}:
        if action=='add': new.append(replacement)
        else: new[i]=replacement
        sid=replacement['song_id']
    else: raise ValueError('Invalid edit')
    return new,sid

def candidates(base):
    import playlist_generator as g
    with g.connect() as c:
        run=g.load_recommendation_run(c,base['reference_playlist_id'],base['recommendation_mode'],base['recommendation_run_id'])
        rows,_=g.load_candidates(c,run,base['reference_playlist_id'],'all',0)
    return {t['song_id']:t for t in rows}

def validate_locked(r):
    import playlist_generator as g
    g.validate_manifest(r)
    pool=candidates(r)
    for t in r['tracks']:
        current=pool.get(t['song_id'])
        if not current: raise ValueError('Track no longer eligible: '+t['title'])
        for k in ('audio_path','image_path','audio_size','image_size','audio_modified_ns','image_modified_ns','duration_seconds'):
            if t[k]!=current[k]: raise ValueError('Source changed: '+t['title'])
    if r.get('exclude_previous',True) and set(m.previous_ids(r['reference_playlist_name'])) & {t['song_id'] for t in r['tracks']}: raise ValueError('Previously produced track included')

def run_progress(b, run_id, kind):
    run=b.RUNS/run_id
    result=m.read(run/'result.json') if (run/'result.json').exists() else None
    state={}
    if kind=='generate' and (run/'console.log').exists():
        with (run/'console.log').open('rb') as f: jid=job_id(f.read(65536).decode(errors='replace'))
        if jid and (m.JOBS/jid/'state.json').exists(): state=m.read(m.JOBS/jid/'state.json')
    stages=state.get('stages',{})
    total=2 if kind=='generate' else 1
    done=sum(v=='COMPLETED' for v in stages.values())
    current=next((LABELS.get(k,k) for k,v in stages.items() if v=='RUNNING'), 'Waiting for worker' if kind=='generate' else 'Optimize order')
    if result is None: return done,total,current,None,None
    if result['exit_code']!=0: return done,total,'Failed',None,state.get('error') or tail(run/'console.log') or 'Worker failed'
    try:
        record=state['outputs']['playlist'] if kind=='generate' else m.read(run/'output.json')
        p=Path(record['path'])
        if m.digest(p)!=record['sha256']: raise ValueError('Output hash mismatch')
        return total,total,'Completed',m.read(p),None
    except Exception as e: return done,total,'Failed',None,str(e)

def render(st,b,playlist,ref,byid,history,listen,start):
    st.subheader('Volume Playlist Builder')
    title=st.text_input('Production title',playlist+' — Volume '+str(1+sum(r['playlist']==playlist for r in history.values())))
    minutes=st.number_input('Target minutes',1,180,60); selection=st.selectbox('Selection',['hybrid','automatic','reference','manual']); mode=st.selectbox('Recommendation mode',['sound','balanced','theme','best']); ratio=st.slider('Reference ratio',0.,1.,.7); language=st.selectbox('Language',['all','english','korean','instrumental']); exclude=st.checkbox('Exclude previously produced songs',True)
    manual=st.multiselect('Manual tracks',[k for k,v in byid.items() if v['status']=='video_ready'],format_func=lambda k:byid[k]['title']) if selection=='manual' else []
    key='draft_'+ref['playlist_id']; task_key=key+'_task'
    pending=st.session_state.get(task_key)
    active=bool(pending and not pending.get('finished'))
    if st.button('Generate volume playlist',disabled=active or busy(m.JOBS) or not title.strip() or (selection=='manual' and not manual)):
        args=['produce','--playlist',playlist,'--title',title,'--minutes',str(minutes),'--selection',selection,'--mode',mode,'--reference-ratio',str(ratio),'--language',language,'--duplicates','exclude' if exclude else 'allow','--selection-only']
        for k in manual: args+=['--song',byid[k]['title']]
        rid=b.launch(args); st.session_state.run=rid
        st.session_state[task_key]={'id':rid,'kind':'generate'}; st.rerun()
    if pending:
        @st.fragment(run_every=1 if active else None)
        def progress_panel():
            task=st.session_state[task_key]
            done,total,current,output,error=run_progress(b,task['id'],task['kind'])
            st.progress(done/total,text=f"{task['kind'].title()}: {current} ({done}/{total} stages)")
            if error: st.error(error)
            if output is not None: st.success('Volume playlist ready')
            if not task.get('finished') and (output is not None or error):
                task['finished']=True
                if output is not None:
                    st.session_state[key]=output
                    if task['kind']=='generate': st.session_state.pop(key+'_selected',None)
                st.rerun()
        progress_panel()
    st.button('Refresh generated volume playlists')
    root=m.ROOT/'playlists'; drafts=root/'drafts'; locked=root/'locked'
    paths=[]
    for folder in (root/'generated',drafts):
        for p in folder.glob('*.json'):
            r=m.read(p)
            if r.get('reference_playlist_id')==ref['playlist_id']: paths.append(p)
    paths.sort(key=lambda p:p.stat().st_mtime,reverse=True)
    key='draft_'+ref['playlist_id']
    if paths:
        p=st.selectbox('Load volume playlist or draft',paths,format_func=lambda p:m.read(p)['title']+' · '+p.parent.name+' · '+p.stem[-8:])
        if st.button('Load for editing',disabled=active):
            st.session_state[key]=m.read(p); st.session_state.pop(key+'_selected',None); st.rerun()
    if key in st.session_state:
        r=st.session_state[key]; tracks=r['tracks']; pool=candidates(r)
        st.write(r['title']); cols=st.columns(3); cols[0].metric('Tracks',len(tracks)); cols[1].metric('Estimated duration',duration(r['estimated_duration_seconds'])); cols[2].metric('Reference ratio',f"{r['actual_reference_ratio']:.1%}")
        st.caption('Estimate uses fixed overlap; adaptive mixing may shorten the final duration.')
        st.dataframe([{'Position':i+1,'Title':t['title'],'Duration':duration(t['duration_seconds']),'Type':'Reference' if t['is_reference'] else 'New'} for i,t in enumerate(tracks)],hide_index=True,width='stretch')
        ids=[t['song_id'] for t in tracks]; selected_key=key+'_selected'; widget_key=key+'_track_widget'
        selected=st.session_state.get(selected_key)
        if selected not in ids: selected=ids[0]
        # Restore the logical selection before constructing the widget, even if its options changed.
        st.session_state[widget_key]=selected
        def remember_track(): st.session_state[selected_key]=st.session_state[widget_key]
        titles={t['song_id']:t['title'] for t in tracks}
        sid=st.selectbox('Listen / edit track',ids,format_func=lambda k:titles[k],key=widget_key,on_change=remember_track)
        i=ids.index(sid); st.caption(f'Selected position: {i+1}/{len(ids)}'); listen(tracks[i]['audio_path'])
        previous=set(m.previous_ids(playlist)) if exclude else set()
        options=[k for k in pool if k not in ids and k not in previous]
        add=st.selectbox('Add / replacement track',options,index=None,format_func=lambda k:pool[k]['title'])
        c=st.columns(5); action=None
        if c[0].button('Move up',disabled=active or i==0): action='up'
        if c[1].button('Move down',disabled=active or i==len(tracks)-1): action='down'
        if c[2].button('Remove',disabled=active or len(tracks)==1): action='remove'
        if c[3].button('Add',disabled=active or add is None): action='add'
        if c[4].button('Replace',disabled=active or add is None): action='replace'
        if action:
            new,selected=edit_tracks(tracks,sid,action,pool.get(add))
            st.session_state[key]=rebuild(r,new); st.session_state[selected_key]=selected; st.rerun()
        if st.button('Optimize order',disabled=active or busy(m.JOBS)):
            drafts.mkdir(parents=True,exist_ok=True); temp=drafts/(uuid.uuid4().hex+'.json'); m.save(temp,rebuild(r,tracks))
            rid=b.launch(['optimize-only',str(temp)]); st.session_state.run=rid
            st.session_state[task_key]={'id':rid,'kind':'optimize'}; st.rerun()
        if st.button('Save draft',disabled=active):
            drafts.mkdir(parents=True,exist_ok=True); m.save(drafts/(uuid.uuid4().hex+'.json'),r); st.success('Draft saved')
        if st.button('Finalize volume playlist',disabled=active):
            snapshot=rebuild(r,tracks); snapshot['exclude_previous']=exclude; validate_locked(snapshot); locked.mkdir(parents=True,exist_ok=True); p=locked/(snapshot['generation_id']+'.json'); m.save(p,snapshot); st.success('Finalized: '+snapshot['title'])
    st.subheader('Produce volume')
    st.caption('Select a finalized volume playlist to create one continuous audio and video production.')
    files=[p for p in locked.glob('*.json') if m.read(p)['reference_playlist_id']==ref['playlist_id']]
    if files:
        files.sort(key=lambda p:p.stat().st_mtime,reverse=True); p=st.selectbox('Finalized volume playlist',files,format_func=lambda p:m.read(p)['title']+' · '+p.stem[:8]); r=m.read(p)
        st.write(' → '.join(t['title'] for t in r['tracks']))
        method=st.selectbox('Crossfade',['adaptive','fixed','trimmed-fixed']); encoder=st.selectbox('Encoder',['h264_videotoolbox','libx264']); dissolve=st.slider('Image dissolve seconds',0.,10.,2.); category=st.text_input('YouTube category','Relaxing Music')
        cleanup = st.checkbox('Clean duplicate files after successful production', value=False, key='post_cleanup_'+p.stem, help='Permanently remove only verified redundant renderer media. Final deliverables and previews remain.')
        if st.button('Produce volume',disabled=active or busy(m.JOBS)):
            validate_locked(r); start(['produce-locked',str(p),'--sha256',m.digest(p),'--method',method,'--encoder',encoder,'--dissolve',str(dissolve),'--category',category]+(['--cleanup-duplicates'] if cleanup else []))

    else:
        st.info('No finalized volume playlist. Load or generate a volume playlist, then select Finalize volume playlist.')
