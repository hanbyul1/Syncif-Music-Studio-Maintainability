"""Explicitly authorized management of already uploaded volumes."""
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from youtube_auth import connect, lock, playlists
import youtube_uploader as u
import youtube_publication_history as ph
import youtube_volume_management as vm
from gui_publication_display import label
from gui_youtube_controls import volume_controls

def render(st,history):
    st.subheader('Manage Published Volumes')
    st.caption('Manage existing YouTube videos without restoring media or uploading again. Changes are verified against SYNCIF.')
    available={}
    for pid in history:
        a,b,_=ph.records(pid)
        if a.get('state')=='uploaded' and a.get('video_id') and b.get('completed'): available[pid]=history[pid]['title']
    ids=st.multiselect('Volumes (select in desired playlist order)',sorted(available,key=lambda p:available[p]),format_func=available.get,key='manage_ids')
    st.dataframe([{'Volume':available[p],**{k:label(v) if k in ('Visibility','Processing') else v for k,v in ph.row(p).items() if k in ('Video ID','Visibility','Processing','Checked')}} for p in ids],hide_index=True,width='stretch')
    if st.button('Refresh YouTube status and playlists',key='manage_refresh'):
        try:
            with lock(u.STATE/'.upload.lock'):
                _,api,name=connect(); st.session_state.manage_playlists=list(playlists(api))
                for pid in ids: ph.refresh(api,pid)
            st.rerun()
        except Exception as e: st.error('Refresh failed: '+(str(e) if isinstance(e,ValueError) else type(e).__name__))
    loaded=st.session_state.get('manage_playlists')
    choices={p['id']:p for p in loaded or []}
    action=st.radio('Operation',['Create playlist','Add volumes to playlist','Set playlist order','Change visibility'],key='manage_action')
    title=None; target=None; vis=None; when=None; description=None
    if action=='Create playlist':
        title=st.text_input('New playlist title',value='Gentle Flow — Volumes',key='manage_title').strip()
        description=st.text_area('New playlist description',max_chars=5000,key='manage_description')
        vis=st.selectbox('Playlist visibility',['public','private','unlisted'],format_func=label,key='manage_new_vis')
    elif action in ('Add volumes to playlist','Set playlist order'):
        target=st.selectbox('YouTube playlist',list(choices),format_func=lambda p:choices[p]['title'] if sum(x['title']==choices[p]['title'] for x in choices.values())==1 else choices[p]['title']+' · '+p,key='manage_target') if choices else None
        if action=='Set playlist order': st.info('Select every video in the target playlist in the desired order. YouTube playlist ordering must be Manual. No videos are removed.')
    else:
        vis=st.selectbox('New video visibility',['public','private','unlisted','scheduled'],format_func=label,key='manage_vis')
        if vis=='scheduled':
            tz=ZoneInfo('America/Detroit'); day=st.date_input('Date (Detroit)',value=datetime.now(tz).date()+timedelta(days=1),key='manage_day'); clock=st.time_input('Time (Detroit)',key='manage_time'); when=datetime.combine(day,clock,tzinfo=tz).astimezone(timezone.utc).isoformat()
    op={'Create playlist':'create','Add volumes to playlist':'add','Set playlist order':'order','Change visibility':'visibility'}[action]
    import hashlib, json
    fingerprint=hashlib.sha256(json.dumps([ids,op,title,target,vis,when,description]).encode()).hexdigest()[:20]
    button, authorization, _ = volume_controls(op,vis)
    confirm=st.checkbox(authorization,key='manage_confirm_'+fingerprint+'_'+str(st.session_state.get('manage_nonce',0)))
    reasons=[]
    if loaded is None: reasons.append('Refresh YouTube status and playlists first.')
    if op!='create' and not ids: reasons.append('Select one or more volumes.')
    if op in ('add','order') and not target: reasons.append('Select a playlist.')
    if op=='create' and not title: reasons.append('Enter a playlist title.')
    if not confirm: reasons.append('Authorize the selected changes.')
    if reasons: st.info(' '.join(reasons))
    if st.button(button,disabled=bool(reasons),key='manage_apply'):
        try:
            with st.spinner('Applying and verifying YouTube changes…'):
                with lock(u.STATE/'.upload.lock'):
                    _,api,_=connect(); result=vm.apply(api,ids,op,playlist_id=target,title=title,visibility=vis,publish_at=when,description=description,confirmed=confirm)
                    st.session_state.manage_playlists=list(playlists(api))
            st.session_state.manage_result=result; st.session_state.manage_result_visibility=vis; st.session_state.manage_nonce=st.session_state.get('manage_nonce',0)+1; st.rerun()
        except Exception as e:
            st.session_state.pop('manage_result',None); st.session_state.manage_nonce=st.session_state.get('manage_nonce',0)+1
            st.error('Operation stopped. Review actual YouTube status before retrying: '+(str(e) if isinstance(e,ValueError) else type(e).__name__))
    if st.session_state.get('manage_result'):
        r=st.session_state.manage_result; st.success(volume_controls(r['action'],st.session_state.get('manage_result_visibility'))[2]); st.write(choices.get(r.get('playlist_id'),{}).get('title') or r.get('title') or '')
    with st.expander('Management history'):
        rows=[]
        for p in sorted(vm.HISTORY.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True):
            r=ph.read(p); rows.append({'Started':r.get('started_at'),'Operation':label(r.get('action')),'Status':label(r.get('state')),'Playlist':r.get('title') or choices.get(r.get('playlist_id'),{}).get('title') or 'Not Available','Verified steps':len(r.get('steps',[])),'Error':r.get('error')})
        st.dataframe(rows,hide_index=True,width='stretch')

        with st.expander('Technical details — playlist IDs'):
            st.json([{'title':p['title'],'id':p['id']} for p in choices.values()])
