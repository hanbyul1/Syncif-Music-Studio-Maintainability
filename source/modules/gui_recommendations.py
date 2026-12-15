"""Recommendation browsing, independent of playlist production."""
import json
from gui_common import duration, local_date
MODES={'sound':'Acoustic features and audio embeddings; emphasizes sound.', 'balanced':'Audio embeddings and lyrical content.', 'theme':'Emphasizes lyrical content with audio features.', 'best':'Nearest-reference configuration with the best internal MRR; not independently validated.'}

def enrich(rows,byid,history,playlist_id,feedback):
    used={sid for entry in history.values() if entry.get('playlist_id')==playlist_id for sid in entry.get('song_ids',[])}
    out=[]
    for r in rows:
        sid=r['song_id']; song=byid.get(sid,{})
        if not song: continue
        detail=json.loads(r['result_json'])
        out.append(dict(r,title=song['title'],language=song.get('language') or 'Unknown',duration=song.get('duration_seconds'),used=sid in used,feedback=feedback.get(sid,{}).get('status','unreviewed'),detail=detail))
    return out

def filter_rows(rows,search='',language='All',kind='All',hide_used=True,minimum=0,feedback='All'):
    return [r for r in rows if search.casefold() in r['title'].casefold() and (language=='All' or r['language']==language) and (kind=='All' or bool(r['is_reference'])==(kind=='Reference')) and (not hide_used or not r['used']) and r['similarity_score']*100>=minimum and (feedback=='All' or r['feedback']==feedback)]

def render(st,b,ref,playlist,byid,history,listen):
    import feedback_manager as fm
    st.subheader('Recommendations')
    mode=st.selectbox('Recommendation mode',list(MODES),format_func=str.title)
    st.caption(MODES[mode])
    key='recommend_run_'+ref['playlist_id']+'_'+mode
    if st.button('Generate recommendations'):
        st.session_state[key]=b.launch(['recommend-only','--playlist',playlist,'--mode',mode,'--include-references','--ready-only'])
    if st.session_state.get(key):
        run=b.RUNS/st.session_state[key]; result=run/'result.json'
        if result.exists():
            code=json.loads(result.read_text())['exit_code']
            if code==0: st.success('Recommendations generated.')
            else: st.error('Recommendation job failed. Check the log below.')
        else: st.info('Recommendation job running or awaiting exit result.')
        st.button('Refresh recommendations')
        with st.expander('Recommendation log'):
            log=run/'console.log'
            if log.exists():
                with log.open('rb') as f:
                    f.seek(max(0,log.stat().st_size-12000)); st.code(f.read().decode(errors='replace'))
    runs=b.query('SELECT * FROM recommendation_runs_v3 WHERE playlist_id=? AND mode=? ORDER BY calculated_at DESC',(ref['playlist_id'],mode))
    if not runs: st.info('Generate recommendations first.'); return
    labels={r['run_id']:f"{local_date(r['calculated_at'])} · {r['result_count']} tracks · {r['run_id'][:8]}" for r in runs}
    rid=st.selectbox('Recommendation run',list(labels),format_func=labels.get)
    raw=b.query('SELECT song_id,rank,similarity_score,is_reference,result_json FROM recommendation_results_v3 WHERE run_id=? ORDER BY rank',(rid,))
    with fm.connect() as conn: feedback=fm.get_feedback(conn,ref['playlist_id'])
    rows=enrich(raw,byid,history,ref['playlist_id'],feedback)
    c=st.columns(3)
    c[0].metric('Reference tracks',sum(bool(r['is_reference']) for r in rows)); c[1].metric('New tracks',sum(not r['is_reference'] for r in rows)); c[2].metric('Previously used',sum(r['used'] for r in rows))
    search=st.text_input('Search title'); c=st.columns(3)
    lang=c[0].selectbox('Language',['All']+sorted({r['language'] for r in rows})); kind=c[1].selectbox('Track type',['All','Reference','New']); status=c[2].selectbox('Feedback filter',['All','unreviewed','favorite','approved','rejected'])
    minimum=st.slider('Minimum similarity score',0,100,0); hide=st.checkbox('Hide previously used tracks in this reference playlist',True)
    rows=filter_rows(rows,search,lang,kind,hide,minimum,status)
    st.caption(f'{len(rows)} matching tracks. Similarity is a ranking score, not a probability.')
    if not rows: st.info('No tracks match these filters.'); return
    st.dataframe([{'Rank':r['rank'],'Title':r['title'],'Score':round(r['similarity_score']*100,1),'Type':'Reference' if r['is_reference'] else 'New','Previously used':'Yes' if r['used'] else 'No','Language':r['language'],'Duration':duration(r['duration']),'Feedback':r['feedback'].title()} for r in rows],hide_index=True,width='stretch')
    index={r['song_id']:r for r in rows}; sid=st.selectbox('Listen / inspect',list(index),format_func=lambda x:index[x]['title']); r=index[sid]; listen(byid[sid].get('audio_path'))
    st.write('Closest reference: '+str(r['detail'].get('nearest_reference_title') or 'Unknown'))
    with st.expander('Similarity details'):
        st.dataframe([{'Reference':n['title'],'Score':round(n['similarity_score']*100,1)} for n in r['detail'].get('nearest_references',[])],hide_index=True,width='stretch')
    old=feedback.get(sid,{}); opts=['Choose feedback','favorite','approved','rejected']; widgetkey=ref['playlist_id']+sid
    choice=st.selectbox('Feedback',opts,index=opts.index(old.get('status','Choose feedback')),key='rec_status_'+widgetkey)
    notes=st.text_area('Notes',old.get('notes') or '',key='rec_notes_'+widgetkey)
    if st.button('Save feedback',disabled=choice==opts[0]):
        with fm.connect() as conn: fm.set_feedback(conn,ref['playlist_id'],sid,choice,notes)
        st.rerun()
