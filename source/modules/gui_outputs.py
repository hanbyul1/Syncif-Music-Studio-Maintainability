"""Separate historical production inspection from delivery-file browsing."""
from pathlib import Path
import json, subprocess
from gui_common import duration, local_date

def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))

def optional(path):
    try: return read(path) if path else {}
    except (OSError, ValueError, TypeError): return {}

def records(entry):
    p=Path(entry['publication']); r=read(p)
    v=optional(r.get('video_record_path')); a=optional(v.get('audio_production_record'))
    manifest=optional(a.get('manifest_path')); adaptive=optional(a.get('adaptive_report_path'))
    return p,r,v,a,manifest,adaptive

def track_rows(r):
    return [{'#':t.get('position'),'Title':t.get('title'),'Chapter':t.get('chapter'),
             'Duration':duration(t.get('original_duration_seconds')),
             'Source':('Reference' if t['is_reference'] else 'New') if t.get('is_reference') is not None else '—',
             'Similarity':round(t['similarity_score']*100,1) if t.get('similarity_score') is not None else None,
             'Crossfade in (s)':t.get('crossfade_in_seconds')} for t in r.get('tracks',[])]

def media_paths(r,a):
    return {'Video (MP4)':r.get('video_path'),'Audio (MP3)':a.get('mp3_path'),'Master (WAV)':a.get('master_path')}

def open_button(st,label,path,key):
    exists=bool(path and Path(path).exists())
    if st.button(label,key=key,disabled=not exists): subprocess.run(['open',str(path)],check=True)

def table(st,rows):
    if rows: st.dataframe(rows,hide_index=True,width='stretch')
    else: st.info('No data available.')

def fields(st,data,keys):
    table(st,[{'Setting':label,'Value':str(data[k])} for k,label in keys if data.get(k) is not None])

def render(st,b,m,history,page):
    from gui_storage_status import summary, display
    st.subheader(page)
    if not history: st.info('No registered productions.'); return
    ids=sorted(history,key=lambda k:history[k].get('registered_at',''),reverse=True)
    if page=='Production History':
        rows=[]
        for k in ids:
            e=history[k]; r=optional(e['publication'])
            rows.append({'Title':e['title'],'Reference':e.get('playlist'),'Tracks':len(e.get('song_ids',[])), 'Duration':duration(r.get('duration_seconds')),'Registered':local_date(e.get('registered_at')),'Record':'Available' if r else 'Unavailable',**summary(k)})
        table(st,rows)
    key=st.selectbox('Volume',ids,format_func=lambda k:history[k]['title']+' · '+k[:8],key=page+'volume')
    storage=display(st,key)
    from youtube_publication_history import row
    from gui_publication_display import display_status
    st.markdown('#### YouTube publication (last recorded status)')
    display_status(st,row(key))
    entry=history[key]; p=Path(entry['publication'])
    if not p.is_file(): st.warning('Local publication record unavailable. History retained.'); return
    p,r,v,a,g,ad=records(entry)
    st.markdown('### '+r['title'])
    cols=st.columns(3)
    cols[0].metric('Duration',duration(r.get('duration_seconds'))); cols[1].metric('Tracks',len(r.get('tracks',[]))); cols[2].metric('Reference tracks',sum(t.get('is_reference') is True or t.get('is_reference')==1 for t in r.get('tracks',[])))
    if page=='Production History':
        tabs=st.tabs(['Tracks','Configuration','Transitions','Quality','Technical details'])
        with tabs[0]:
            table(st,track_rows(r))
            used=set(entry.get('song_ids',[])); table(st,[{'Other volume':e['title'],'Shared tracks':len(used & set(e.get('song_ids',[])))} for k,e in history.items() if k!=key])
        with tabs[1]:
            fields(st,g,[('selection_mode','Selection'),('recommendation_mode','Recommendation'),('target_duration_seconds','Target seconds'),('actual_reference_ratio','Reference ratio'),('crossfade_seconds','Initial crossfade seconds')]); fields(st,g.get('configuration',{}),[(k,k.replace('_',' ').title()) for k in g.get('configuration',{})]); fields(st,v,[('encoder','Encoder'),('dissolve_seconds','Image dissolve seconds')]); fields(st,a,[('method','Audio mixing method')])
        with tabs[2]:
            fields(st,g.get('transition_optimization',{}),[(k,k.replace('_',' ').title()) for k,val in g.get('transition_optimization',{}).items() if isinstance(val,(int,float,str))]); fields(st,ad,[('total_trim_seconds','Silence trim seconds'),('total_crossfade_seconds','Total overlap seconds'),('baseline_total_cost','Baseline cost'),('adaptive_total_cost','Adaptive cost'),('improvement_percent','Cost reduction (%)')]); table(st,[{'From':t.get('from_title'),'To':t.get('to_title'),'Overlap (s)':t.get('selected',{}).get('crossfade_seconds'),'Curve':t.get('selected',{}).get('curve'),'Cost':t.get('selected',{}).get('cost')} for t in ad.get('transitions',[])])
        with tabs[3]:
            st.caption('Recorded production measurements; not a new media verification.')
            st.write('Audio master'); fields(st,a.get('master_validation',{}).get('after',{}),[('integrated_lufs','Integrated LUFS'),('true_peak_dbtp','True peak dBTP'),('loudness_range_lu','Loudness range LU')]); st.write('Video'); fields(st,v.get('validation',{}),[(k,k.replace('_',' ').title()) for k in v.get('validation',{})])
        with tabs[4]: st.json({'registry':entry,'manifest_available':bool(g),'adaptive_report_available':bool(ad),'audio_record_available':bool(a),'video_record_available':bool(v)})
        return
    tabs=st.tabs(['Media','Publication','Files','Archive'])
    with tabs[0]:
        st.caption('Open large media in the macOS default player to avoid loading gigabytes into the browser.')
        for label,path in media_paths(r,a).items():
            st.write(label); open_button(st,'Play / open '+label,path,'media'+label)
        open_button(st,'Open output folder in Finder',p.parent.parent,'folder')
    with tabs[1]:
        thumb=p.parent/'thumbnail.jpg'
        if thumb.is_file(): st.image(str(thumb),width=480)
        for name,label in [('youtube_title.txt','YouTube title'),('youtube_description.txt','YouTube description'),('youtube_chapters.txt','YouTube chapters'),('tracklist.txt','Track list'),('creation_record.txt','Creation record')]:
            f=p.parent/name
            if f.is_file():
                with st.expander(label,expanded=name=='youtube_title.txt'):
                    st.code(f.read_text(encoding='utf-8'),language=None); st.download_button('Download '+label,f.read_bytes(),file_name=name,key='download'+name)
        st.caption('Publication files are read-only here to preserve recorded hashes.')
    with tabs[2]:
        paths=[Path(x) for x in media_paths(r,a).values() if x]+[p]+[p.parent/n for n in r.get('files',{}) if Path(n).name==n]+[Path(x) for x in [r.get('video_record_path'),v.get('audio_production_record')] if x]
        paths=list(dict.fromkeys(paths)); table(st,[{'File':x.name,'Available':x.is_file(),'MiB':round(x.stat().st_size/1024**2,2) if x.is_file() else None} for x in paths]); chosen=st.selectbox('File',paths,format_func=lambda x:x.name); open_button(st,'Open selected file',chosen,'fileopen')
    with tabs[3]:
        st.write('Local media:',storage['Local'])
        st.write('Archive media:',storage['Archive'])
        st.info('Use Storage Manager in the sidebar for verified copy, move, removal and restore. No storage changes are made here.')
