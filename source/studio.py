"""Run with streamlit run studio.py --server.address 127.0.0.1."""
import sys, json, subprocess, shutil
from pathlib import Path
import streamlit as st
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT/'modules'))
import studio_gui_backend as b
import production_manager as m
from gui_common import duration, local_date, create_reference
st.set_page_config(page_title='SYNCIF Music Studio',layout='wide')
st.title('SYNCIF Music Studio')
st.caption('Local music production · V1.1 — Phase 14.5')

def table(rows, fields=None):
    st.dataframe([{k:r.get(k) for k in fields} for r in rows] if fields else rows, width='stretch',hide_index=True)

def listen(path):
    if path and Path(path).is_file(): st.audio(str(path))
    else: st.warning('Audio unavailable')

def start(args):
    st.session_state.run=b.launch(args); st.success('Job submitted. Open Production Studio to monitor.'); st.code(st.session_state.run)

def monitor():
    runs=sorted(b.RUNS.glob('*/request.json'),key=lambda p:p.stat().st_mtime,reverse=True)
    if not runs: return
    ids=[p.parent.name for p in runs]; selected=st.selectbox('GUI run',ids,index=ids.index(st.session_state.run) if st.session_state.get('run') in ids else 0)
    run=b.RUNS/selected; st.json(m.read(run/'request.json'))
    if (run/'result.json').exists(): st.write(m.read(run/'result.json'))
    else: st.info('No exit result yet; check manager job state and log.')
    st.button('Refresh status')
    log=run/'console.log'
    if log.exists():
        with log.open('rb') as f: f.seek(max(0,log.stat().st_size-24000)); st.code(f.read().decode(errors='replace'))

try:
    page=st.sidebar.radio('Workspace',['Dashboard','Music Library','Single Song Studio','Single Song Publication History','YouTube Reference Playlists','Trending Manager','Recommendations','Volume Playlist Builder','Production Studio','Production History','Output Browser','YouTube Publishing','Storage Manager','Feedback','Settings'])
    if page=='Trending Manager':
        from gui_trending_manager import render
        render(st,ROOT)
        st.stop()
    refs=b.query('SELECT * FROM reference_playlists ORDER BY name')
    songs=b.query("SELECT s.id,s.title,s.status,m.language,m.vocal_gender,a.duration_seconds,a.tempo_bpm,a.integrated_lufs,f.file_path AS audio_path FROM songs s LEFT JOIN song_metadata m ON m.song_id=s.id LEFT JOIN audio_features a ON a.song_id=s.id LEFT JOIN song_files f ON f.song_id=s.id AND f.file_type='audio' ORDER BY s.title COLLATE NOCASE")
    history=m.registry()
    names=[r['name'] for r in refs]
    if not names: st.error('No reference playlists available. Import a reference first using existing tools.'); st.stop()
    playlist=st.sidebar.selectbox('Reference playlist',names, help='YouTube or locally created reference playlist used for recommendations.')
    ref=next(r for r in refs if r['name']==playlist)
    byid={s['id']:s for s in songs}
    if page=='Dashboard':
        cols=st.columns(4)
        for col,label,value in zip(cols,['Library songs','Video ready','Productions','Free disk GiB'],[len(songs),sum(s['status']=='video_ready' for s in songs),len(history),round(shutil.disk_usage(ROOT).free/1024**3,1)]): col.metric(label,value)
        from gui_storage_status import summary, archive_free
        free=archive_free()
        st.metric('Time Capsule free GiB',free if free is not None else 'Disconnected / unavailable')
        rows=[{'Title':r['title'],'Reference':r['playlist'],'Registered':local_date(r['registered_at']),**summary(k)} for k,r in history.items()]
        table(rows)
    elif page=='Single Song Studio':
        from gui_single_song import render
        render(st,ROOT)
    elif page=='Single Song Publication History':
        from gui_single_publication_history import render
        render(st,ROOT)
    elif page=='Music Library':
        q=st.text_input('Search title')
        c1,c2,c3=st.columns(3)
        lang=c1.selectbox('Language',['All']+sorted({r['language'] for r in songs if r['language']}))
        vocal=c2.selectbox('Vocal',['All']+sorted({r['vocal_gender'] for r in songs if r['vocal_gender']}))
        status=c3.selectbox('Status',['All']+sorted({r['status'] for r in songs if r['status']}))
        rows=[r for r in songs if q.casefold() in r['title'].casefold() and (lang=='All' or r['language']==lang) and (vocal=='All' or r['vocal_gender']==vocal) and (status=='All' or r['status']==status)]
        st.caption(f'{len(rows)} tracks')
        table([{'Title':r['title'],'Status':r['status'],'Language':r['language'],'Vocal':r['vocal_gender'],'Duration':duration(r['duration_seconds']),'Detected BPM':round(r['tempo_bpm'],1) if r['tempo_bpm'] is not None else None,'LUFS':round(r['integrated_lufs'],1) if r['integrated_lufs'] is not None else None} for r in rows])
        if rows:
            sid=st.selectbox('Listen / inspect',[r['id'] for r in rows],format_func=lambda x:byid[x]['title'])
            listen(byid[sid]['audio_path'])
            images=b.query("SELECT file_path FROM song_files WHERE song_id=? AND file_type='video_image'",(sid,))
            if images and Path(images[0]['file_path']).is_file(): st.image(images[0]['file_path'],width=480)
            meta=b.query('SELECT style_prompt,lyrics_text,youtube_description FROM song_metadata WHERE song_id=?',(sid,))
            if meta:
                for k,label in [('style_prompt','Style prompt'),('lyrics_text','Lyrics'),('youtube_description','YouTube description')]:
                    with st.expander(label): st.text(meta[0][k] or 'Unavailable')
    elif page=='YouTube Reference Playlists':
        st.subheader(playlist)
        st.caption('YouTube reference playlists and optional locally created references.')
        st.caption(f"Source: {ref['source']} · Imported: {local_date(ref['imported_at'])}")
        if ref['source_url']: st.write(ref['source_url'])
        rows=b.query('SELECT position,youtube_title,match_status,song_id FROM reference_playlist_tracks WHERE playlist_id=? ORDER BY position',(ref['playlist_id'],))
        st.metric('Matched tracks',sum(r['match_status']=='matched' for r in rows))
        table([{'Position':r['position'],'Title':byid.get(r['song_id'],{}).get('title',r['youtube_title']),'Match':r['match_status']} for r in rows])
        matched=[r['song_id'] for r in rows if r['song_id'] in byid]
        if matched:
            sid=st.selectbox('Listen',matched,format_func=lambda x:byid[x]['title']); listen(byid[sid]['audio_path'])
        with st.expander('Create local reference playlist'):
            name=st.text_input('New reference name')
            ids=st.multiselect('Reference tracks',[r['id'] for r in songs if r['status']=='video_ready'],format_func=lambda x:byid[x]['title'])
            if st.button('Create reference',disabled=not name.strip() or not ids):
                create_reference(b.DB,name,ids); st.rerun()
        st.caption('Existing YouTube references are preserved. YouTube import and editing are not changed in Phase 1.')
    elif page=='Recommendations':
        from gui_recommendations import render
        render(st,b,ref,playlist,byid,history,listen)
    elif page=='Volume Playlist Builder':
        if playlist.casefold()=='comfort flow':
            from gui_comfort_flow import render
            render(st,b,m,history,listen,start)
        else:
            from gui_playlist_builder import render
            render(st,b,playlist,ref,byid,history,listen,start)
    elif page=='Production Studio':
        from gui_production import render
        render(st,b,m,playlist,start)
    elif page in ('Production History','Output Browser'):
        from gui_outputs import render
        render(st,b,m,history,page)
    elif page=='YouTube Publishing':
        mode=st.radio('YouTube workspace',['Upload & Publish','Manage Published Volumes','Manage YouTube Playlists'],horizontal=True)
        if mode=='Manage Published Volumes':
            from gui_youtube_management import render
        elif mode=='Manage YouTube Playlists':
            from gui_youtube_playlists import render
        else:
            from gui_youtube_publishing import render
        render(st,history)
    elif page=='Storage Manager':
        section=st.radio('Storage workspace',['Archive / Restore','Cleanup'],horizontal=True)
        if section=='Cleanup':
            from gui_storage_cleanup import render
            render(st)
        else:
            from gui_storage import render
            render(st,history)
    elif page=='Feedback':
        import feedback_manager as fm
        available=[r['id'] for r in songs if r['audio_path']]
        if not available: st.info('No audio available'); st.stop()
        sid=st.selectbox('Song',available,format_func=lambda x:byid[x]['title']); listen(byid[sid]['audio_path'])
        existing=b.query('SELECT status,notes FROM song_feedback WHERE playlist_id=? AND song_id=?',(ref['playlist_id'],sid))
        old=existing[0] if existing else {}
        st.caption('Current feedback: '+old.get('status','unreviewed'))
        options=['Choose feedback','favorite','approved','rejected']; key=ref['playlist_id']+sid
        status=st.selectbox('Feedback',options,index=options.index(old.get('status','Choose feedback')),key='status'+key)
        notes=st.text_area('Notes',value=old.get('notes') or '',key='notes'+key)
        if st.button('Save feedback',disabled=status==options[0]):
            with fm.connect() as conn: fm.set_feedback(conn,ref['playlist_id'],sid,status,notes)
            st.success('Saved')
        rows=b.query('SELECT s.title,f.status,f.notes,f.updated_at FROM song_feedback f JOIN songs s ON s.id=f.song_id WHERE f.playlist_id=?',(ref['playlist_id'],))
        if rows: table([{'Title':r['title'],'Feedback':r['status'],'Notes':r['notes'],'Updated':local_date(r['updated_at'])} for r in rows])
        else: st.info('No feedback recorded for this reference.')
    else:
        cfg=m.read(ROOT/'config/settings.json')
        for section in ['library','database','production']:
            st.subheader(section.title()); table([{'Setting':k.replace('_',' ').title(),'Value':str(v)} for k,v in cfg[section].items()])
        st.subheader('Mounted volumes'); st.write([str(p) for p in Path('/Volumes').glob('*')]); st.caption('Settings are read-only in Phase 1.')
        with st.expander('Technical configuration'): st.json(cfg)
except Exception as e:
    st.error(str(e))
