"""Playlist-level management workspace."""
import hashlib,json
from youtube_auth import connect,lock,playlists
import youtube_uploader as u
import youtube_volume_management as vm
import youtube_playlist_management as pm
import youtube_publication_history as ph
from gui_publication_display import label,time_label
from gui_youtube_controls import PLAYLIST


def render(st,history):
    st.subheader('Manage YouTube Playlists')
    st.caption('Manage playlist details and membership. Removing a volume from a playlist never deletes the video.')
    ss=st.session_state
    if st.button('Refresh YouTube playlists',key='pl_refresh'):
        try:
            with lock(u.STATE/'.upload.lock'):
                _,api,_=connect(); ss.pl_list=list(playlists(api))
            ss.pop('pl_snapshot',None)
        except Exception as e: st.error('Refresh failed: '+str(e)); return
    choices={p['id']:p for p in ss.get('pl_list',[])}
    if not choices: st.info('Refresh YouTube playlists to begin.'); return
    st.dataframe([{'Playlist':p['title'],'Visibility':label(p['visibility'])} for p in choices.values()],hide_index=True,width='stretch')
    pid=st.selectbox('YouTube playlist',list(choices),format_func=lambda p: choices[p]['title'] if sum(x['title']==choices[p]['title'] for x in choices.values())==1 else choices[p]['title']+' · '+p,key='pl_choice')
    if st.button('Load playlist details',key='pl_load'):
        try:
            with lock(u.STATE/'.upload.lock'):
                _,api,_=connect(); ss.pl_snapshot=pm.inspect(api,pid)
            ss.pl_revision=ss.get('pl_revision',0)+1
        except Exception as e: ss.pop('pl_snapshot',None); st.error('Load failed: '+str(e))
    snapshot=ss.get('pl_snapshot')
    if not snapshot or snapshot[0]['id']!=pid: st.info('Load the selected playlist details first.'); return
    d,items=snapshot; rev=str(ss.get('pl_revision',0))
    st.write('Visibility: '+label(d['visibility'])); st.write('Videos: '+str(len(items))); st.write(d['description'] or 'No description')
    st.dataframe([{'Position':i['snippet']['position']+1,'Video':i['snippet'].get('title','Unknown')} for i in items],hide_index=True,width='stretch')
    action=st.radio('Operation',['Edit title and description','Change playlist visibility','Remove volume from playlist','Verify previous creation record'],key='pl_action')
    args={}; reason=None
    if action=='Edit title and description':
        op='edit'; args={'title':st.text_input('Playlist title',value=d['title'],max_chars=150,key='pl_title_'+rev),'description':st.text_area('Playlist description',value=d['description'],max_chars=5000,key='pl_desc_'+rev)}
        if not args['title'].strip(): reason='Enter a playlist title.'
    elif action=='Change playlist visibility':
        op='visibility'; opts=['public','private','unlisted']; args={'visibility':st.selectbox('Playlist visibility',opts,index=opts.index(d['visibility']),format_func=label,key='pl_vis_'+rev)}
        st.info('This changes the playlist only, not individual video visibility.')
    elif action=='Remove volume from playlist':
        op='remove'; known={}
        for p in history:
            a,b,_=ph.records(p)
            if a.get('state')=='uploaded' and b.get('completed') and a.get('video_id'): known[a['video_id']]=p
        candidates={i['id']:i for i in items if vm.item_video(i) in known}
        if candidates:
            item=st.selectbox('Volume to remove',list(candidates),format_func=lambda k: str(candidates[k]['snippet']['position']+1)+'. '+candidates[k]['snippet'].get('title','Volume'),key='pl_remove_'+rev)
            args={'item':item,'production_id':known[vm.item_video(candidates[item])]}
        else: reason='No registered volumes in this playlist.'
        st.warning('Only the selected playlist membership is removed. The YouTube video remains available.')
    else:
        op='reconcile'; records=[]
        all_records=[(p,ph.read(p)) for p in vm.HISTORY.glob('*.json')]
        resolved={r.get('reconciles') for _,r in all_records if r.get('state')=='completed'}
        for p,r in all_records:
            if p.name not in resolved and r.get('action')=='create' and r.get('state')=='review_required' and r.get('playlist_id')==pid: records.append(p)
        if records: args={'old_record':st.selectbox('Creation record',records,format_func=lambda p:time_label(ph.read(p).get('started_at')),key='pl_reconcile_'+rev)}
        else: reason='No unresolved creation records for this playlist.'
        st.caption('Adds a verification record without changing YouTube or deleting history.')
    fingerprint=hashlib.sha256(json.dumps([d,op,args,rev],sort_keys=True,default=str).encode()).hexdigest()[:24]
    button, authorization, _ = PLAYLIST[op]
    confirmed = st.checkbox(authorization,key='pl_confirm_'+fingerprint) if authorization else True
    if reason or not confirmed: st.info(reason or 'Authorize the selected operation.')
    if st.button(button,disabled=bool(reason or not confirmed),key='pl_apply'):
        try:
            with st.spinner('Verifying creation record…' if op=='reconcile' else 'Applying and verifying…'):
                with lock(u.STATE/'.upload.lock'):
                    _,api,_=connect(); ss.pl_result=pm.apply(api,d,op,confirmed=confirmed,**args); ss.pl_snapshot=pm.inspect(api,pid); ss.pl_list=list(playlists(api))
            ss.pl_revision=ss.get('pl_revision',0)+1; st.rerun()
        except Exception as e:
            ss.pop('pl_snapshot',None); ss.pop('pl_result',None); st.error('Operation stopped. Reload playlist details before retrying: '+str(e))
    if ss.get('pl_result',{}).get('playlist_id')==pid: st.success(PLAYLIST[ss.pl_result['action']][2])
    with st.expander('Playlist management history'):
        rows=[]
        for p in sorted(vm.HISTORY.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True):
            r=ph.read(p)
            if r.get('playlist_id')==pid: rows.append({'Date':time_label(r.get('started_at')),'Operation':{'reconcile':'Verify Creation Record'}.get(r.get('action'),label(r.get('action'))),'Status':label(r.get('state')),'Error':r.get('error') or ''})
        if rows: st.dataframe(rows,hide_index=True,width='stretch')
        else: st.info('No management history.')
    with st.expander('Technical details'):
        st.json({'playlist':d,'items':items})
