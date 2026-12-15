"""Durable post-upload workflow. No automatic replay of ambiguous playlist creation."""
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from youtube_auth import CHANNEL, atomic, playlists
import youtube_uploader as u

OPTIONS = u.STATE.parent / 'youtube_publications'

def validate(o, future=True):
    if o['visibility'] not in ('private','unlisted','public','scheduled'): raise ValueError('Invalid visibility')
    for k in ('kids','synthetic','notify'):
        if type(o[k]) is not bool: raise ValueError('Explicit boolean required: '+k)
    if o['visibility']=='scheduled':
        d=datetime.fromisoformat(o['publish_at'])
        if d.tzinfo is None or (future and d<=datetime.now(timezone.utc)): raise ValueError('Schedule must be a future timezone-aware time')
    if len(set(o['playlists']))!=len(o['playlists']): raise ValueError('Duplicate playlist selection')
    if o['new_title'] and (len(o['new_title'])>150 or o['new_visibility'] not in ('private','public','unlisted')): raise ValueError('Invalid new playlist')
    return o

def verify_thumbnail(path, allow_large=False):
    from PIL import Image
    if not path.is_file() or (not allow_large and path.stat().st_size>2_000_000): raise ValueError('Thumbnail missing or larger than 2 MB')
    with Image.open(path) as im:
        if im.format not in ('JPEG','PNG'): raise ValueError('Thumbnail must be JPEG or PNG')
        im.verify()
    return u.digest(path)

def prepare_thumbnail(path, destination):
    from PIL import Image, ImageOps
    from io import BytesIO
    with Image.open(path) as source:
        im=ImageOps.exif_transpose(source).convert('RGB')
        im.thumbnail((1080,1920) if im.height>im.width else (1920,1080), Image.Resampling.LANCZOS)
        while True:
            for quality in (95,90,85,75,65,50):
                buf=BytesIO(); im.save(buf,format='JPEG',quality=quality,optimize=True)
                if buf.tell()<2_000_000:
                    destination.write_bytes(buf.getvalue()); return destination
            if min(im.size)<=64: raise ValueError('Cannot optimize thumbnail')
            im.thumbnail(tuple(max(1,int(n*0.8)) for n in im.size),Image.Resampling.LANCZOS)


def video(api, vid):
    rows=api.videos().list(part='id,snippet,status',id=vid).execute().get('items',[])
    if len(rows)!=1 or rows[0]['snippet']['channelId']!=CHANNEL: raise ValueError('Video ownership not verified')
    return rows[0]

def contains(api,pid,vid):
    return bool(api.playlistItems().list(part='id',playlistId=pid,videoId=vid,maxResults=50).execute().get('items'))

def finish(api, path, s, vid):
    o=s['options']; validate(o,False)
    v=video(api,vid); s['video_id']=vid; atomic(path,s)
    def mark(key,value=True):
        s[key]=value; atomic(path,s); print('COMPLETED:',key,flush=True)
    if not s.get('thumbnail_done'):
        if o['thumbnail']:
            p=Path(o['thumbnail'])
            if verify_thumbnail(p,allow_large=o.get('optimize_thumbnail',False))!=o['thumbnail_hash']: raise ValueError('Thumbnail changed')
            from googleapiclient.http import MediaFileUpload
            from PIL import Image
            with Image.open(p) as im: mime=Image.MIME[im.format]
            if o.get('optimize_thumbnail') and p.stat().st_size>2_000_000:
                from tempfile import TemporaryDirectory
                with TemporaryDirectory() as tmp:
                    prepared=prepare_thumbnail(p,Path(tmp)/'thumbnail.jpg')
                    if verify_thumbnail(p,allow_large=True)!=o['thumbnail_hash']: raise ValueError('Thumbnail changed')
                    api.thumbnails().set(videoId=vid,media_body=MediaFileUpload(str(prepared),mimetype='image/jpeg')).execute()
            else:
                api.thumbnails().set(videoId=vid,media_body=MediaFileUpload(str(p),mimetype=mime)).execute()
        mark('thumbnail_done')
    if o['new_title'] and not s.get('new_id'):
        if s.get('creating'): raise ValueError('Playlist creation uncertain; manual review required, no automatic duplicate creation')
        mark('creating')
        result=api.playlists().insert(part='snippet,status',body={'snippet':{'title':o['new_title']},'status':{'privacyStatus':o['new_visibility']}}).execute()
        mark('new_id',result['id'])
    targets=o['playlists']+([s['new_id']] if s.get('new_id') else [])
    allowed={p['id'] for p in playlists(api)}
    if not set(targets)<=allowed: raise ValueError('Target playlist ownership not verified')
    for pid in dict.fromkeys(targets):
        if pid in s.get('added',[]): continue
        if not contains(api,pid,vid):
            if pid in s.get('adding',[]): raise ValueError('Playlist insertion uncertain; manual review required')
            mark('adding',s.get('adding',[])+[pid])
            api.playlistItems().insert(part='snippet',body={'snippet':{'playlistId':pid,'resourceId':{'kind':'youtube#video','videoId':vid}}}).execute()
        mark('added',s.get('added',[])+[pid])
    if not s.get('visibility_done'):
        old=video(api,vid)['status']
        status={k:old[k] for k in ('embeddable','publicStatsViewable','license') if k in old}
        status.update(privacyStatus='private' if o['visibility']=='scheduled' else o['visibility'],selfDeclaredMadeForKids=o['kids'],containsSyntheticMedia=o['synthetic'])
        if o['visibility']=='scheduled':
            if datetime.fromisoformat(o['publish_at'])<=datetime.now(timezone.utc): raise ValueError('Scheduled time passed; manual review required')
            status['publishAt']=o['publish_at']
        def matches(observed):
            if observed.get('privacyStatus') != status['privacyStatus']:
                return False
            if 'publishAt' in status:
                return bool(observed.get('publishAt')) and datetime.fromisoformat(observed['publishAt']) == datetime.fromisoformat(status['publishAt'])
            return not observed.get('publishAt')
        # On recovery, avoid repeating a change already applied remotely.
        observed=old
        if not matches(observed):
            api.videos().update(part='status',body={'id':vid,'status':status}).execute()
        for delay in (0,1,2,4,8,15,30):
            if delay: time.sleep(delay)
            observed=video(api,vid)['status']
            if matches(observed): break
        else:
            raise ValueError(f"Visibility/schedule read-back mismatch: requested={status['privacyStatus']!r}, observed={observed.get('privacyStatus')!r}, requested schedule={status.get('publishAt')!r}, observed schedule={observed.get('publishAt')!r}; retry existing video settings")
        mark('visibility_done')
    mark('completed')
