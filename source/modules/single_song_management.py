"""Manage verified single-song publications without uploading again."""
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from youtube_auth import connect, playlists, atomic, lock
from youtube_publishing_options import video, CHANNEL
import youtube_uploader as u


def local_time(value):
    try: return datetime.fromisoformat(value).astimezone().strftime('%b %d, %Y, %I:%M %p %Z')
    except (ValueError, TypeError): return 'Unknown'


def error_details(exc):
    status=getattr(getattr(exc,'resp',None),'status',None)
    try:
        data=json.loads(exc.content)
        reasons=[x.get('reason','') for x in data.get('error',{}).get('errors',[])]
    except (AttributeError,TypeError,ValueError): reasons=[]
    return status,reasons


def missing_video(exc):
    status,reasons=error_details(exc)
    return status==404 and 'videoNotFound' in reasons


def describe_error(exc):
    status,reasons=error_details(exc)
    return ('HTTP '+str(status)+' '+', '.join(reasons)) if status else (str(exc) if isinstance(exc,ValueError) else type(exc).__name__)


def snapshot(api, vid):
    try:
        rows=api.videos().list(part='id,snippet,status',id=vid).execute()['items']
    except Exception as exc:
        if not missing_video(exc): raise
        rows=[]
    if rows and (len(rows)!=1 or rows[0]['snippet']['channelId']!=CHANNEL): raise ValueError('Video ownership not verified')
    v=rows[0] if rows else None; memberships={}
    for p in playlists(api):
        items=[]; token=None
        while True:
            # A deleted video ID may cause the filtered playlist query to fail.
            # Enumerate all entries for unavailable videos, including tombstones.
            args=dict(part='id,snippet,contentDetails',playlistId=p['id'],maxResults=50,pageToken=token)
            # Always enumerate: a recently deleted video can still appear in videos.list.
            response=api.playlistItems().list(**args).execute()
            for x in response['items']:
                if vid in (x.get('contentDetails',{}).get('videoId'),x.get('snippet',{}).get('resourceId',{}).get('videoId')): items.append(x['id'])
            token=response.get('nextPageToken')
            if not token: break
        memberships[p['id']]={'title':p['title'],'items':items}
    if v is None: return {'title':'Unavailable video '+vid,'description':'','visibility':'Deleted / unavailable','publish_at':None,'playlists':memberships}
    s=v['snippet']; status=v['status']
    return {'title':s['title'],'description':s.get('description',''),'visibility':status['privacyStatus'],'publish_at':status.get('publishAt'),'playlists':memberships}


def verify_record_identity(record, vid):
    opts=json.loads(record.read_text()) if record.exists() else {}
    upload=record.with_name(record.name.removesuffix('.options.json')+'.json')
    state=json.loads(upload.read_text()) if upload.exists() else {}
    ids={x for x in (opts.get('video_id'),state.get('video_id')) if x}
    if ids!={vid}: raise ValueError('Recorded publication identity not verified')

def apply(record, vid, before, operation, value):
    if operation not in ('metadata','visibility','add','remove','delete'): raise ValueError('Unknown operation')
    with lock(u.STATE/'.upload.lock'):
        _,api,_=connect(); current=snapshot(api,vid)
        if before.get('visibility')=='Deleted' and current['visibility']=='Deleted / unavailable': before=dict(before,visibility='Deleted / unavailable')
        if current!=before: raise ValueError('YouTube state changed; refresh before applying')
        if operation=='delete':
            verify_record_identity(record,vid)
            if value!=vid: raise ValueError('Deletion confirmation mismatch')
        elif current['visibility']=='Deleted / unavailable': raise ValueError('Video unavailable; only cleanup is permitted')
        elif operation=='metadata':
            title,desc=value
            if not title.strip() or len(title)>100 or len(desc.encode('utf-8'))>5000 or any(c in title+desc for c in '<>'): raise ValueError('Invalid metadata')
        elif operation=='visibility':
            if value not in ('private','unlisted','public') or current['publish_at']: raise ValueError('Invalid visibility or scheduled video')
        else:
            value = [value] if isinstance(value, str) else value
            if not isinstance(value, (list, tuple)) or not value or any(not isinstance(i, str) or i not in current['playlists'] for i in value):
                raise ValueError('Playlist ownership not verified or no playlists selected')
            value = list(dict.fromkeys(value))
            if any(bool(current['playlists'][i]['items']) != (operation == 'remove') for i in value):
                raise ValueError('Playlist membership changed or operation is unnecessary')
        folder=record.parent/'management'; folder.mkdir(exist_ok=True)
        path=folder/(uuid4().hex+'.json'); entry=dict(video_id=vid,operation=operation,value=value,before=before,state='pending',at=datetime.now(timezone.utc).isoformat()); atomic(path,entry)
        try:
            if operation=='delete':
                for membership in current['playlists'].values():
                    for item in membership['items']: api.playlistItems().delete(id=item).execute()
                clean=snapshot(api,vid)
                if any(p['items'] for p in clean['playlists'].values()): raise ValueError('Playlist cleanup not verified; video deletion stopped')
                if clean['visibility']!='Deleted / unavailable':
                    video(api,vid)
                    api.videos().delete(id=vid).execute()
            elif operation=='metadata':
                v=video(api,vid)
                s={k:v['snippet'][k] for k in ('categoryId','tags','defaultLanguage','defaultAudioLanguage') if k in v['snippet']}; s.update(title=title,description=desc)
                api.videos().update(part='snippet',body={'id':vid,'snippet':s}).execute()
            elif operation=='visibility':
                v=video(api,vid)
                s={k:v['status'][k] for k in ('embeddable','publicStatsViewable','license','selfDeclaredMadeForKids','containsSyntheticMedia') if k in v['status']}; s['privacyStatus']=value
                api.videos().update(part='status',body={'id':vid,'status':s}).execute()
            elif operation=='add':
                for pid in value:
                    api.playlistItems().insert(part='snippet',body={'snippet':{'playlistId':pid,'resourceId':{'kind':'youtube#video','videoId':vid}}}).execute()
            else:
                for pid in value:
                    for item in current['playlists'][pid]['items']: api.playlistItems().delete(id=item).execute()
            for delay in (0, 1, 2, 4, 8):
                if delay: time.sleep(delay)
                try:
                    after=snapshot(api,vid)
                except Exception as exc:
                    status,_=error_details(exc)
                    if operation=='delete' and delay!=8 and (status in (404,429,500,502,503,504)):
                        continue
                    raise
                ok=(after['visibility']=='Deleted / unavailable' and not any(p['items'] for p in after['playlists'].values())) if operation=='delete' else (after['title']==title and after['description']==desc) if operation=='metadata' else after['visibility']==value if operation=='visibility' else all(bool(after['playlists'][pid]['items'])==(operation=='add') for pid in value)
                if ok: break
            if not ok: raise ValueError('Update acknowledged, but read-back mismatch; refresh actual YouTube status')
            if operation=='delete':
                after['visibility']='Deleted'
                atomic(record.parent/('deleted-'+vid+'.json'),{'video_id':vid,'verified_at':datetime.now(timezone.utc).isoformat()})
            entry.update(state='verified',after=after); atomic(path,entry); atomic(record.parent/('actual-'+vid+'.json'),after); return after
        except Exception as exc:
            entry['state']='review_required'; entry['error']=describe_error(exc); atomic(path,entry); raise


def reconcile(record, vid, current):
    folder=record.parent/'management'
    for path in sorted(folder.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True):
        entry=json.loads(path.read_text())
        if entry.get('video_id')!=vid: continue
        if entry.get('state') in ('pending','review_required') and entry.get('operation')=='visibility' and current['visibility']==entry.get('value'):
            entry.update(state='verified',after=current,reconciled_at=datetime.now(timezone.utc).isoformat())
            atomic(path,entry)
        break
    if current['visibility']=='Deleted / unavailable':
        verify_record_identity(record,vid)
        if not any(p['items'] for p in current['playlists'].values()):
            atomic(record.parent/('deleted-'+vid+'.json'),{'video_id':vid,'verified_at':datetime.now(timezone.utc).isoformat(),'source':'refresh','meaning':'Unavailable on verified channel; no matching playlist entries'})
            current['visibility']='Deleted'
    elif (record.parent/('deleted-'+vid+'.json')).exists():
        (record.parent/('deleted-'+vid+'.json')).unlink()
    if current['visibility']=='Deleted':
        for path in sorted(folder.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True):
            entry=json.loads(path.read_text())
            if entry.get('video_id')==vid and entry.get('operation')=='delete':
                if entry.get('state') in ('pending','review_required'):
                    entry.update(state='verified',after=current,reconciled_at=datetime.now(timezone.utc).isoformat())
                    atomic(path,entry)
                break
    atomic(record.parent/('actual-'+vid+'.json'),current)


def refresh(api, record, vid, confirm=None):
    from publication_refresh import refresh_pending
    with lock(u.STATE/'.upload.lock'):
        verify_record_identity(record,vid)
        current=snapshot(api,vid)
        reconcile(record,vid,current)
        refresh_pending(api,record,vid,current,confirm)
        return current


def render(st, record, vid, key, kind='full', filename=None):
    label = 'Manage published short' if kind == 'short' else 'Manage published video'
    with st.expander(label+' · '+(filename or vid)):
        st.caption('Video ID: '+vid)
        k=key+vid+'manage'; sk=k+'snapshot'
        if st.button('Refresh actual YouTube status',key=k+'refresh'):
            try:
                _,api,_=connect(); st.session_state[sk]=refresh(api,record,vid)
                st.session_state[k+'revision']=st.session_state.get(k+'revision',0)+1
                st.session_state.pop(k+'error',None)
            except Exception as e: st.session_state.pop(sk,None); st.error('Refresh failed: '+describe_error(e))
            else: st.rerun()
        if st.session_state.get(k+'error'): st.error(st.session_state[k+'error'])
        current=st.session_state.get(sk)
        if current:
            w=k+str(st.session_state.get(k+'revision',0)); st.write('Current visibility: '+current['visibility']); st.write('Current title: '+current['title']); st.write('Playlists: '+(', '.join(p['title'] for p in current['playlists'].values() if p['items']) or 'None'))
            from publication_refresh import publication_label
            opts=json.loads(record.read_text()) if record.exists() else {}
            checks=opts.get('refresh_verification',{}).get('checks',{})
            st.caption(publication_label(opts))
            pending=[name for name,c in checks.items() if c['result']=='unverified' and name in ('Synthetic media','Requested thumbnail') and c['requested'] is not None]
            if pending and not any(c['result']=='mismatch' for c in checks.values()) and current['visibility'] not in ('Deleted','Deleted / unavailable'):
                st.caption('Confirm only after checking these settings in YouTube Studio: '+', '.join(pending))
                approved_manual=st.checkbox('I manually verified these exact settings',key=w+'manual'+repr(pending))
                if st.button('Confirm manually verified settings',key=w+'confirm_manual',disabled=not approved_manual):
                    try:
                        _,api,_=connect(); st.session_state[sk]=refresh(api,record,vid,pending)
                        st.session_state[k+'revision']=st.session_state.get(k+'revision',0)+1
                        st.rerun()
                    except Exception as e: st.error(describe_error(e))
            op=st.radio('Operation',(['delete'] if current['visibility'] in ('Deleted','Deleted / unavailable') else ['metadata','visibility','add','remove','delete']),format_func=lambda x:{'metadata':'Edit title and description','visibility':'Change visibility','add':'Add to playlists','remove':'Remove from playlists','delete':'Delete video / clean playlist traces'}[x],key=w+'op')
            if op=='delete':
                st.warning('Remove remaining playlist entries for this exact video ID.' if current['visibility'] in ('Deleted','Deleted / unavailable') else 'Permanent YouTube deletion. Views, comments and URL cannot be restored. Local files are retained.')
                st.caption('Target video ID: '+vid)
                value=vid; changed=True
            elif op=='metadata': value=(st.text_input('Title',current['title'],key=w+'title'),st.text_area('Description',current['description'],key=w+'desc')); changed=value!=(current['title'],current['description'])
            elif op=='visibility': value=st.selectbox('New visibility',['private','unlisted','public'],index=['private','unlisted','public'].index(current['visibility']),key=w+'vis'); changed=value!=current['visibility'] and not current['publish_at']
            else:
                ids=[i for i,p in current['playlists'].items() if bool(p['items'])==(op=='remove')]; value=st.multiselect('Playlists',ids,format_func=lambda i:current['playlists'][i]['title'],key=w+op); changed=bool(value)
                if not ids: st.caption('No eligible playlists.')
            import hashlib
            approval=w+hashlib.sha256(repr((op,value)).encode()).hexdigest()
            if op=='delete': approval += 'delete_checkbox_v2'
            approved=st.checkbox('I authorize exactly this video operation',key=approval,disabled=not changed)
            if st.button('Apply video operation',key=w+'apply',disabled=not changed or not approved):
                try:
                    st.session_state[sk]=apply(record,vid,current,op,value); st.session_state[k+'revision']=st.session_state.get(k+'revision',0)+1; st.rerun()
                except Exception as e:
                    st.session_state.pop(sk,None)
                    st.session_state[k+'revision']=st.session_state.get(k+'revision',0)+1
                    st.session_state[k+'error']='Operation requires review; refresh actual YouTube status: '+describe_error(e)
                    st.rerun()
        folder=record.parent/'management'
        for p in sorted(folder.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True):
            e=json.loads(p.read_text())
            if e['video_id']==vid: st.caption(local_time(e['at'])+' · '+e['operation']+' · '+e['state'].replace('_',' ').title())
