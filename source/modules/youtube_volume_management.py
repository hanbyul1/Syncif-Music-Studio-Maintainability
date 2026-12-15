"""Manage existing SYNCIF videos without uploading or accessing media."""
import re, uuid, json, time
from datetime import datetime, timezone
from youtube_auth import ROOT, CHANNEL, atomic, verify_channel, playlists
import youtube_publication_history as ph
import youtube_publishing_options as opt

HISTORY=ROOT/'database/youtube_management'
EXPECTED=HISTORY/'expected'

def now(): return datetime.now(timezone.utc).isoformat()

def expected(pid):
    if not re.fullmatch('[0-9a-f]{32}',pid): raise ValueError('Invalid production ID')
    return ph.read(EXPECTED/(pid+'.json'))

def save_expected(pid, **changes):
    atomic(EXPECTED/(pid+'.json'),{**expected(pid),**changes})

def targets(ids):
    if not ids or len(set(ids))!=len(ids): raise ValueError('Select distinct volumes')
    result={}
    for pid in ids:
        upload,pub,_=ph.records(pid); vid=upload.get('video_id')
        if upload.get('state')!='uploaded' or not pub.get('completed') or not isinstance(vid,str) or not re.fullmatch('[A-Za-z0-9_-]{11}',vid):
            raise ValueError('Volume has no completed upload: '+pid[:8])
        result[pid]=vid
    if len(set(result.values()))!=len(result): raise ValueError('Duplicate video IDs')
    return result

def owned_video(api,vid):
    rows=api.videos().list(part='id,snippet,status,processingDetails',id=vid).execute().get('items',[])
    if len(rows)!=1 or rows[0].get('id')!=vid or rows[0].get('snippet',{}).get('channelId')!=CHANNEL: raise ValueError('Video ownership not verified')
    return rows[0]

def playlist_items(api,pid):
    items=[]; page=None
    while True:
        data=api.playlistItems().list(part='id,snippet',playlistId=pid,maxResults=50,pageToken=page).execute()
        items.extend(data.get('items',[])); page=data.get('nextPageToken')
        if not page: return sorted(items,key=lambda x:x['snippet']['position'])

def item_video(item): return item['snippet']['resourceId']['videoId']

def verify_created_playlist(api, playlist_id, title, visibility, description=None):
    """Read by returned ID, not the possibly stale channel playlist index."""
    for delay in (0, 1, 2, 4, 8):
        if delay: time.sleep(delay)
        rows=api.playlists().list(part='id,snippet,status',id=playlist_id).execute().get('items',[])
        if len(rows)==1:
            row=rows[0]; snippet=row.get('snippet',{}); status=row.get('status',{})
            if row.get('id')==playlist_id and snippet.get('channelId')==CHANNEL and snippet.get('title')==title and status.get('privacyStatus')==visibility and (description is None or snippet.get('description','')==description):
                return
    raise ValueError('Playlist created but verification pending or mismatched; refresh status. Do not recreate.')

def verify_membership(api, playlist_id, vid):
    for delay in (0, 1, 2, 4, 8):
        if delay: time.sleep(delay)
        if opt.contains(api,playlist_id,vid): return
    raise ValueError('Playlist membership not confirmed; refresh before retrying')

def apply(api,ids,action,*,playlist_id=None,title=None,visibility=None,publish_at=None,description=None,confirmed=False):
    if not confirmed: raise ValueError('Explicit authorization required')
    if action not in ('create','add','order','visibility'): raise ValueError('Unknown action')
    verify_channel(api)
    vids=targets(ids) if action!='create' else {}
    videos={pid:owned_video(api,vid) for pid,vid in vids.items()}
    owned={p['id']:p for p in playlists(api)}
    if action in ('add','order') and playlist_id not in owned: raise ValueError('Playlist ownership not verified')
    if action=='create':
        title=(title or '').strip()
        if description is not None and (not isinstance(description,str) or len(description)>5000): raise ValueError('Invalid playlist description')
        if not title or len(title)>150 or visibility not in ('private','public','unlisted'): raise ValueError('Invalid playlist settings')
        if any(p['title'].casefold()==title.casefold() for p in owned.values()): raise ValueError('Playlist name already exists; select existing playlist')
        for path in HISTORY.glob('*.json'):
            old=ph.read(path)
            if old.get('action')=='create' and old.get('title','').casefold()==title.casefold() and old.get('state')!='completed': raise ValueError('Previous creation uncertain; inspect YouTube before creating another playlist')
    if action=='visibility':
        if visibility not in ('public','private','unlisted','scheduled'): raise ValueError('Invalid visibility')
        if visibility=='scheduled':
            dt=datetime.fromisoformat(publish_at or '')
            if dt.tzinfo is None or dt<=datetime.now(timezone.utc): raise ValueError('Future schedule required')
        for v in videos.values():
            s=v.get('status',{})
            if visibility in ('public','unlisted','scheduled') and v.get('processingDetails',{}).get('processingStatus')!='succeeded': raise ValueError('Video processing not complete; refresh before publishing')
            if visibility=='scheduled' and s.get('privacyStatus')!='private': raise ValueError('Scheduling requires a private video never previously published')
    path=HISTORY/(uuid.uuid4().hex+'.json'); record={'action':action,'ids':ids,'title':title,'playlist_id':playlist_id,'visibility':visibility,'publish_at':publish_at,'started_at':now(),'state':'running','steps':[]}
    def write(): atomic(path,record)
    def step(**data): record['steps'].append(data); write()
    write()
    try:
        if action=='create':
            snippet={'title':title}
            if description is not None: snippet['description']=description
            r=api.playlists().insert(part='snippet,status',body={'snippet':snippet,'status':{'privacyStatus':visibility}}).execute()
            record['playlist_id']=r['id']; write()
            verify_created_playlist(api,r['id'],title,visibility,description)
            step(playlist_id=r['id'],result='verified')
        elif action in ('add','order'):
            if action=='order':
                items=playlist_items(api,playlist_id)
                if len(items)!=len(vids) or set(map(item_video,items))!=set(vids.values()): raise ValueError('Reordering allowed only when selection exactly matches playlist contents')
            for pos,(pid,vid) in enumerate(vids.items()):
                if action=='add':
                    if not opt.contains(api,playlist_id,vid):
                        api.playlistItems().insert(part='snippet',body={'snippet':{'playlistId':playlist_id,'resourceId':{'kind':'youtube#video','videoId':vid}}}).execute()
                    verify_membership(api,playlist_id,vid)
                else:
                    items=playlist_items(api,playlist_id); item=next(i for i in items if item_video(i)==vid)
                    if item['snippet']['position']!=pos:
                        api.playlistItems().update(part='snippet',body={'id':item['id'],'snippet':{'playlistId':playlist_id,'resourceId':{'kind':'youtube#video','videoId':vid},'position':pos}}).execute()
                save_expected(pid,playlists=list(dict.fromkeys(expected(pid).get('playlists',[])+[playlist_id])),removed_playlists=[p for p in expected(pid).get('removed_playlists',[]) if p!=playlist_id])
                step(production_id=pid,video_id=vid,result='verified' if action=='add' else 'position requested')
            if action=='order' and list(map(item_video,playlist_items(api,playlist_id)))!=list(vids.values()): raise ValueError('Playlist order not verified; check manual ordering in YouTube Studio')
        else:
            for pid,vid in vids.items():
                old=owned_video(api,vid)['status']; target='private' if visibility=='scheduled' else visibility
                status={k:old[k] for k in ('embeddable','publicStatsViewable','license','selfDeclaredMadeForKids') if k in old}
                status['privacyStatus']=target
                if visibility=='scheduled': status['publishAt']=publish_at
                if old.get('privacyStatus')!=target or old.get('publishAt') or visibility=='scheduled':
                    api.videos().update(part='status',body={'id':vid,'status':status}).execute()
                actual=owned_video(api,vid)['status']
                if actual.get('privacyStatus')!=target or (visibility=='scheduled' and (not actual.get('publishAt') or datetime.fromisoformat(actual['publishAt'])!=datetime.fromisoformat(publish_at))) or (visibility!='scheduled' and actual.get('publishAt')): raise ValueError('Visibility read-back mismatch')
                save_expected(pid,visibility=visibility,publish_at=publish_at if visibility=='scheduled' else None)
                step(production_id=pid,video_id=vid,result='verified')
        for pid in vids: ph.refresh(api,pid)
        record['state']='completed'
    except Exception as e:
        record['state']='review_required'; record['error']=str(e) if isinstance(e,ValueError) else type(e).__name__; raise
    finally:
        record['finished_at']=now(); write()
    return record
