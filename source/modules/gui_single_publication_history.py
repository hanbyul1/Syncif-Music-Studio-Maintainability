"""Cross-song publication inventory, independent of source media availability."""
import json
import re
from pathlib import Path
from single_song_management import render as manage, local_time, refresh, describe_error
from youtube_auth import connect
from publication_refresh import publication_label


def inventory(root):
    base=Path(root)/'single_song_records'
    rows=[]; issues=[]
    if base.is_symlink(): return rows,['Unsafe records directory']
    for p in sorted(base.glob('*/publishing/*.options.json')):
        if any(x.is_symlink() for x in (p,p.parent,p.parent.parent)): continue
        try:
            sha=p.name.removesuffix('.options.json')
            if not re.fullmatch('[0-9a-f]{64}',sha): continue
            a=p.with_name(sha+'.json')
            if a.is_symlink(): raise ValueError('Unsafe upload record')
            opts=json.loads(p.read_text()); state=json.loads(a.read_text()) if a.exists() else {}
            vid=state.get('video_id') or opts.get('video_id')
            if not vid: continue
            if not isinstance(vid,str) or not re.fullmatch('[A-Za-z0-9_-]{11}',vid): raise ValueError('Invalid video ID')
            if state.get('video_id') and opts.get('video_id') and state['video_id']!=opts['video_id']: raise ValueError('Conflicting video IDs')
            plan=state.get('plan',{}); title=plan.get('body',{}).get('snippet',{}).get('title','')
            kind='Unknown'; filename=Path(plan.get('video_path','')).name
            for r in p.parent.parent.glob('*/production.json'):
                if r.is_symlink() or r.parent.is_symlink(): continue
                prod=json.loads(r.read_text())
                if prod.get('sha256')==sha:
                    kind=prod.get('kind') or ('full' if ' - YouTube' in filename else 'Unknown'); break
            actual=p.parent/('actual-'+vid+'.json')
            verified=json.loads(actual.read_text()) if actual.is_file() and not actual.is_symlink() else {}
            rows.append(dict(song=p.parent.parent.name,kind=kind,vid=vid,title=title,filename=filename,uploaded=state.get('uploaded_at'),visibility=opts.get('options',{}).get('visibility','Unknown'),verified='Deleted' if (p.parent/('deleted-'+vid+'.json')).is_file() else verified.get('visibility','Not checked'),record=p,publication=publication_label(opts)))
        except (OSError,ValueError,TypeError,AttributeError) as e: issues.append(f'{p.parent.parent.name}: {type(e).__name__}')
    return sorted(rows,key=lambda r:r['uploaded'] or '',reverse=True),issues


def management_groups(rows):
    unavailable = ("Deleted", "Deleted / unavailable")
    return ([r for r in rows if r["verified"] not in unavailable],
            [r for r in rows if r["verified"] == "Deleted / unavailable"])


def render(st,root):
    st.subheader('Single Song Publication History')
    st.caption('Uploads recorded by Studio, including incomplete publication settings. Last verified status is not a live query.')
    rows,issues=inventory(root)
    for issue in issues: st.warning(issue)
    if st.button('Refresh all YouTube statuses',key='single_history_refresh_all'):
        errors=[]
        try:
            _,api,_=connect()
            for r in rows:
                try: refresh(api,r['record'],r['vid'])
                except Exception as exc: errors.append(r['vid']+': '+describe_error(exc))
        except Exception as exc: errors.append(describe_error(exc))
        for error in errors: st.error(error)
        if not errors: st.success('All publication statuses refreshed.')
        rows,issues=inventory(root)
    q=st.text_input('Search published songs',key='single_history_search')
    kind=st.selectbox('Video type',['All','Full video','Short','Unknown'],key='single_history_kind')
    labels={'full':'Full video','short':'Short'}
    rows=[r for r in rows if q.casefold() in (r['song']+' '+r['title']).casefold() and (kind=='All' or labels.get(r['kind'],'Unknown')==kind)]
    st.caption(f'{len(rows)} publication records')
    if not rows: st.info('No matching publication records.'); return
    st.dataframe([{'Song':r['song'],'Type':labels.get(r['kind'],'Unknown'),'Uploaded':local_time(r['uploaded']),'Requested visibility':r['visibility'],'Last verified visibility':r['verified'],'Publication':r['publication'],'Video ID':r['vid']} for r in rows],hide_index=True)
    active, cleanup = management_groups(rows)
    if cleanup:
        with st.expander('Unavailable videos — clean playlist traces'):
            pending = {str(r['record']): r for r in cleanup}
            chosen = st.selectbox('Select unavailable video for cleanup', list(pending), index=None, format_func=lambda i: pending[i]['song']+' · '+pending[i]['vid'], key='single_history_cleanup_selected')
            if chosen in pending:
                r = pending[chosen]
                if r['kind'] in ('full','short'):
                    manage(st,r['record'],r['vid'],'single_history_cleanup_'+chosen,kind=r['kind'],filename=r['filename'])
                else: st.warning('Video type unknown; review the original production record.')
    ids=[str(r['record']) for r in active]; byid=dict(zip(ids,active))
    # Explicit None overrides the frontend's previous widget value.
    if st.session_state.get('single_history_selected') not in ids:
        st.session_state['single_history_selected']=None
    if not ids:
        st.info('No active publications to manage.'); return
    selected=st.selectbox('Select publication to manage',ids,index=None,format_func=lambda i:byid[i]['song']+' · '+labels.get(byid[i]['kind'],'Unknown')+' · '+byid[i]['vid'],key='single_history_selected')
    if selected not in byid: return
    r=byid[selected]
    st.markdown('[Open on YouTube](https://www.youtube.com/watch?v='+r['vid']+')')
    if r['kind'] not in ('full','short'): st.warning('Video type unknown; manage from the original song after reviewing its production record.'); return
    manage(st,r['record'],r['vid'],'single_history_'+selected,kind=r['kind'],filename=r['filename'])
