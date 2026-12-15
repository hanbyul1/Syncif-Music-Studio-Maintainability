"""Expose approved Comfort Flow volumes without mutating their production inputs."""
from pathlib import Path
from gui_common import duration
from gui_production import busy
from comfort_flow_production import REPORTS, EXPECTED

def render(st,b,m,history,listen,start):
    st.subheader('Comfort Flow · Volume Playlist Builder')
    st.caption('Approved two-hour volumes · English songs and confirmed instrumental · no repeated tracks')
    n=st.radio('Volume',[1,2],format_func=lambda n:f'Volume {n}',horizontal=True,key='cf_volume')
    path=m.ROOT/'playlists/adaptive'/REPORTS[n]
    if not path.is_file() or m.digest(path)!=EXPECTED[n]:
        st.error('Approved adaptive report missing or changed. Production disabled.'); return
    report=m.read(path)
    manifest=Path(report['source_manifest'])
    if not manifest.is_file() or m.digest(manifest)!=report['source_manifest_sha256']:
        st.error('Approved manifest missing or changed. Production disabled.'); return
    plan=m.read(manifest); tracks=plan['tracks']
    cols=st.columns(4)
    for col,label,value in zip(cols,['Tracks','Duration','Reference tracks','Transition cost reduction'],[len(tracks),duration(report['estimated_duration_seconds']),sum(t['is_reference'] for t in tracks),f"{report['improvement_percent']:.2f}%"]): col.metric(label,value)
    st.dataframe([{'Position':i,'Title':t['title'],'Source':'Reference' if t['is_reference'] else 'Similar song','Duration':duration(t['duration_seconds'])} for i,t in enumerate(tracks,1)],hide_index=True,width='stretch')
    idx=st.selectbox('Listen to source track',list(range(len(tracks))),format_func=lambda i:tracks[i]['title'],key=f'cf_listen_{n}')
    listen(tracks[idx]['audio_path'])
    with st.expander('Adaptive transitions'):
        st.dataframe(report['transitions'],hide_index=True,width='stretch')
    bundle=m.ROOT/'outputs'/f'Comfort Flow - Volume {n}'
    publication=bundle/'publication'/'publication_record.json'
    if publication.is_file():
        st.success('Local publication bundle available')
        st.code(str(bundle))
        for name in ('youtube_title.txt','youtube_description.txt','youtube_chapters.txt'):
            p=publication.parent/name
            if p.is_file():
                with st.expander(name): st.text(p.read_text(encoding='utf-8'))
        st.info('Use Output Browser or YouTube Publishing for registered productions.')
    else:
        st.warning('Local publication bundle not found; it may have been archived. Check Output Browser before resuming.')
        confirm=st.checkbox('I checked existing outputs and want to resume this approved production',key=f'cf_confirm_{n}')
        if st.button('Resume approved production',disabled=not confirm or busy(m.JOBS),key=f'cf_produce_{n}'):
            start(['comfort-approved',str(n)])
    st.caption('Approved selections are locked. New Comfort Flow planning and replacement are not enabled in this release.')
