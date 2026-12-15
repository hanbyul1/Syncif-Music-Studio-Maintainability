from single_song_library import scan, configured_root, RULES
from PIL import Image


def image_details(path, expected):
    with Image.open(path) as im:
        w, h = im.size
        fmt = im.format or 'Unknown'
    from math import gcd
    d = gcd(w, h)
    return f'{w} × {h} px · {w//d}:{h//d} · {fmt} · {path.stat().st_size/1_000_000:.2f} MB', (w, h) == expected


def render(st, root):
    st.subheader('Single Song Studio')
    st.caption('Discover original song assets. Existing Suno files are protected; new MP4 files are added to the song folder. Full video rendering is available; Shorts rendering is available; YouTube publishing is available.')
    library=configured_root(root)
    st.caption(str(library))
    if st.button('Refresh song files'): st.rerun()
    rows=scan(library)
    q=st.text_input('Search song title',key='single_search')
    rows=[r for r in rows if q.casefold() in r['title'].casefold()]
    if not rows: st.info('No matching song folders found.'); return
    # The table is the sole song selector. A changed result set gets a new
    # widget identity so positional selections cannot refer to another song.
    import hashlib, json
    folders=[str(r['folder']) for r in rows]
    table_key='single_song_table_'+hashlib.sha256(json.dumps(folders).encode()).hexdigest()
    event=st.dataframe([{'Song':r['title'],'Full video assets':'Ready' if r['video_ready'] else 'Incomplete','Short assets':'Ready' if r['short_ready'] else 'Incomplete'} for r in rows],hide_index=True,key=table_key,on_select='rerun',selection_mode='single-row')
    indices=event.selection.rows
    selected=folders[indices[0]] if indices and 0<=indices[0]<len(folders) else (folders[0] if len(folders)==1 else None)
    if st.session_state.get('single_active_folder')!=selected:
        for k in list(st.session_state):
            if k.startswith('single_pub_') and k.endswith('approve') or k=='short_preview':
                del st.session_state[k]
        st.session_state['single_active_folder']=selected
    if selected is None:
        st.info('Select a song row to open its assets and production controls.')
        return
    st.markdown('**Selected song: '+next(r['title'] for r in rows if str(r['folder'])==selected)+'**')
    row=next(r for r in rows if str(r['folder'])==selected); f=row['files']
    st.dataframe([{'Asset':k,'File':f[k].name if k in f else 'Not found'} for k in RULES],hide_index=True)
    for issue in row['issues']: st.warning(issue)
    audio=f.get('wav') or f.get('mp3')
    if audio: st.audio(str(audio))
    cols=st.columns(2)
    for col,k,label in zip(cols,['video','reel'],['YouTube image','Short / Reel image']):
        expected = (1920, 1080) if k == 'video' else (1080, 1920)
        if k in f:
            col.image(str(f[k]), caption=label, width=300)
            try:
                details, exact = image_details(f[k], expected)
                col.caption(details)
                col.caption(f'File: {f[k].name}')
                if not exact:
                    col.warning(f'Expected {expected[0]} × {expected[1]} px. Check image before rendering.')
            except (OSError, ValueError) as exc:
                col.warning(f'Cannot read image dimensions: {exc}')
        else:
            col.caption(f'{label}: not found · Expected {expected[0]} × {expected[1]} px')
    for k,label in [('description','YouTube description'),('lyrics','Lyrics'),('creation','Creation record')]:
        if k in f:
            with st.expander(label): st.text(f[k].read_text(encoding='utf-8-sig',errors='replace'))
    st.divider()
    st.subheader('Full YouTube Video')
    from single_song_video import prepare, render as render_video
    full_section(st,root,row)
    short_section(st,root,row)
    from single_song_outputs import records, migrate, valid_output, cleanup, base_dir, reconcile_outputs
    from pathlib import Path
    import subprocess, sys
    st.divider(); st.subheader('Production Results')
    if st.button('Refresh Production Results'): st.rerun()
    try:
        for issue in reconcile_outputs(root,row['title']): st.warning(issue)
    except Exception as exc: st.warning('Output reconciliation: '+str(exc))
    rows=records(root,row['title'])
    if any(Path(r.get('output','')).parent!=Path(row['folder']) for p,r in rows if r.get('state')=='completed'):
        if st.button('Copy existing videos to song folder'):
            try:
                moved=migrate(root,row['title']); st.success(f'Copied {len(moved)} verified videos. Previous files retained.'); rows=records(root,row['title'])
            except Exception as exc: st.error(str(exc))
    if any(base_dir(root,'single_song_outputs') in p.parents and r.get('state')=='completed' for p,r in rows):
        st.caption('Move legacy production records and remove only SHA-256 verified duplicate videos from Studio.')
        if st.button('Clean up legacy Studio outputs'):
            try:
                moved=cleanup(root,row['title']); st.success(f'Organized {len(moved)} production records.'); rows=records(root,row['title'])
            except Exception as exc: st.error(str(exc))
    if not rows: st.info('No production records yet.'); return
    def label(r): return 'Shorts / Reel Video' if r.get('kind')=='short' else 'Full YouTube Video'
    st.dataframe([{'Video':label(r),'Status':r['state'].capitalize(),'Duration':f"{int(r.get('duration',0))//60}:{int(r.get('duration',0))%60:02d}",'Resolution':'1080 × 1920' if r.get('kind')=='short' else '1920 × 1080','File size':f"{r['bytes']/1_000_000:.2f} MB" if r.get('bytes') else '—','Video bitrate':f"{r['video_bitrate']/1000:.0f} kbps" if r.get('video_bitrate') else '—','Audio bitrate':f"{r['audio_bitrate']/1000:.0f} kbps" if r.get('audio_bitrate') else '—'} for p,r in rows if r['state'] not in ('superseded','missing')],hide_index=True)
    for p,r in rows:
        if r['state'] in ('superseded','missing'): continue
        key=str(p); out=Path(r.get('output',''))
        with st.expander(label(r)+' · '+r['state'].capitalize()+' · '+Path(r.get('output','')).name):
            if r['state']=='completed' and valid_output(root,row['title'],p,out):
                if st.button('Preview Video',key=key+'preview'): st.video(str(out))
                if sys.platform=='darwin' and st.button('Open Output Folder',key=key+'open'): subprocess.run(['open',str(out.parent)],check=False)
                with out.open('rb') as f: st.download_button('Download MP4',f,file_name=out.name,mime='video/mp4',key=key+'download')
            elif r['state']=='completed': st.warning('Output file unavailable.')
            if st.checkbox('View Production Details',key=key+'details'): st.json(r)
    st.caption('To recreate a video, use its creation controls above. A verified new render replaces the existing MP4 of the same type.')
    from gui_single_song_publishing import render as publish_section
    publish_section(st,root,row,rows)


def full_section(st,root,row):
    from single_song_video import prepare, render as render_video
    if not row['video_ready']:
        st.info('Full video assets are incomplete.'); return
    try:
        audio,image,seconds=prepare(root,row['folder'])
    except Exception as exc:
        st.error(str(exc)); return
    st.caption(f'{seconds:.2f} seconds · 1920 × 1080 · 30 fps · H.264 / AAC · {audio.name}')
    encoder=st.selectbox('Video encoder',(['libx264','h264_videotoolbox'] if __import__('sys').platform=='darwin' else ['libx264']),index=0,format_func=lambda x:'Compact / High quality (H.264 CRF 18)' if x=='libx264' else 'Fast / Larger file (Apple VideoToolbox)')
    st.caption('Compact mode preserves resolution, 30 fps and AAC 320 kbps; encoding may take longer.')
    if st.button('Create Full YouTube Video',type='primary'):
        bar=st.progress(0); status=st.empty()
        def update(p,eta):
            bar.progress(float(p)); status.caption(f'{p:.0%} · ETA {eta:.0f} s' if eta is not None else 'Starting…')
        try:
            result=render_video(root,row['folder'],encoder,update)
            bar.progress(1.0); status.caption('100% · Completed'); st.success('Video created and verified.')
        except Exception as exc: st.error(str(exc))


def short_section(st,root,row):
    from single_song_video import prepare, render, preview, waveform
    import math
    st.divider(); st.subheader('Shorts / Reel Video')
    if not row['short_ready']:
        st.info('Short assets are incomplete.'); return
    try: audio,image,total=prepare(root,row['folder'],True)
    except Exception as exc: st.error(str(exc)); return
    if total<30: st.warning('Audio must be at least 30 seconds.'); return
    key='short_'+str(row['folder'])
    maximum=math.floor((total-30)*100)/100
    st.caption(f'30 seconds · 1080 × 1920 · 30 fps · {audio.name}')
    def sync(source,target): st.session_state[target]=st.session_state[source]
    slider=key+'_slider'; number=key+'_number'
    if maximum>0:
        st.slider('Start position (seconds)',0.0,maximum,step=.01,key=slider,on_change=sync,args=(slider,number))
        offset=st.number_input('Start time (seconds)',0.0,maximum,step=.01,key=number,on_change=sync,args=(number,slider))
    else: offset=0.0
    st.caption(f'Selected range: {offset:.2f} – {offset+30:.2f} seconds')
    try:
        import matplotlib.pyplot as plt
        import numpy as np
        peaks=st.cache_data(show_spinner=False)(waveform_cached)(str(audio),audio.stat().st_mtime_ns)
        fig,ax=plt.subplots(figsize=(10,2)); t=np.linspace(0,total,len(peaks)); ax.fill_between(t,-peaks,peaks); ax.axvspan(offset,offset+30,alpha=.25,color='orange'); ax.set(xlabel='Seconds',xlim=(0,total)); st.pyplot(fig); plt.close(fig)
    except Exception as exc: st.warning('Waveform unavailable: '+str(exc))
    fi=st.number_input('Fade in (seconds)',0.0,5.0,0.0,.1,key=key+'_fi')
    fo=st.number_input('Fade out (seconds)',0.0,5.0,0.0,.1,key=key+'_fo')
    signature=(str(audio),audio.stat().st_mtime_ns,offset,fi,fo)
    if st.button('Preview selected 30 seconds',key=key+'_preview'):
        try: st.session_state['short_preview']=(signature,preview(audio,offset,fi,fo))
        except Exception as exc: st.error(str(exc))
    saved=st.session_state.get('short_preview')
    if saved and saved[0]==signature: st.audio(saved[1],format='audio/wav')
    encoder=st.selectbox('Short video encoder',(['libx264','h264_videotoolbox'] if __import__('sys').platform=='darwin' else ['libx264']),index=0,key=key+'_encoder',format_func=lambda x:'Compact / High quality (H.264 CRF 18)' if x=='libx264' else 'Fast / Larger file (Apple VideoToolbox)')
    st.caption('Compact mode preserves resolution, 30 fps and AAC 320 kbps; encoding may take longer.')
    if st.button('Create Shorts / Reel Video',type='primary',key=key+'_create'):
        bar=st.progress(0.0); status=st.empty()
        def update(p,eta):
            bar.progress(float(p)); status.caption(f'{p:.0%} · ETA {eta:.0f} s' if eta is not None else 'Starting…')
        try:
            render(root,row['folder'],encoder,update,short=True,offset=offset,fade_in=fi,fade_out=fo)
            bar.progress(1.0); status.caption('100% · Completed'); st.success('Short video created and verified.')
        except Exception as exc: st.error(str(exc))


def waveform_cached(path,mtime):
    from single_song_video import waveform
    return waveform(path)
