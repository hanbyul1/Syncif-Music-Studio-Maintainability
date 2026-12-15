"""Read-only reconciliation, separate from upload and publishing journals."""
import json, re
from datetime import datetime, timezone
from youtube_auth import ROOT, CHANNEL, atomic
import youtube_uploader as u
import youtube_publishing_options as opt
CACHE=ROOT/'database/youtube_observations'

def read(path):
    return json.loads(path.read_text()) if path.is_file() else {}

def records(pid):
    if not re.fullmatch('[0-9a-f]{32}',pid): raise ValueError('Invalid production ID')
    return read(u.STATE/(pid+'.json')),read(opt.OPTIONS/(pid+'.json')),read(CACHE/(pid+'.json'))

def summarize(upload, publication, observed):
    vid=upload.get('video_id')
    return {'Upload':upload.get('state','not_started'), 'Publishing':'completed' if publication.get('completed') else 'pending' if publication else 'not_started', 'Processing':observed.get('processing','not checked'), 'Visibility':observed.get('visibility','not checked'), 'Scheduled':observed.get('publish_at'), 'Video ID':vid, 'URL':'https://www.youtube.com/watch?v='+vid if isinstance(vid,str) and re.fullmatch('[A-Za-z0-9_-]{11}',vid) else None,'Checked':observed.get('checked_at'),'Differences':'; '.join(observed.get('differences',[]))}

def observe(api, upload, publication):
    vid=upload.get('video_id')
    if not isinstance(vid,str) or not re.fullmatch('[A-Za-z0-9_-]{11}',vid): raise ValueError('No verified video ID')
    items=api.videos().list(part='id,snippet,status,processingDetails',id=vid).execute().get('items',[])
    if len(items)!=1 or items[0].get('id')!=vid or items[0].get('snippet',{}).get('channelId')!=CHANNEL: raise ValueError('Video missing or ownership not verified')
    v=items[0]; s=v.get('status',{}); p=v.get('processingDetails',{}); o=publication.get('options',{}); differences=[]
    if publication.get('visibility_done'):
        expected=o.get('visibility'); actual=s.get('privacyStatus')
        if expected=='scheduled':
            when=datetime.fromisoformat(o['publish_at']); expected='public' if when<=datetime.now(timezone.utc) else 'private'
            if expected=='private' and (not s.get('publishAt') or datetime.fromisoformat(s['publishAt'])!=when): differences.append('Schedule differs')
        if expected and actual!=expected: differences.append('Visibility differs')
    targets=list(o.get('playlists',[]))+([publication['new_id']] if publication.get('new_id') else [])
    membership={pid:opt.contains(api,pid,vid) for pid in dict.fromkeys(targets)}
    for pid in publication.get('added',[]):
        if not membership.get(pid): differences.append('Recorded playlist membership missing: '+pid)
    return {'video_id':vid,'checked_at':datetime.now(timezone.utc).isoformat(),'processing':p.get('processingStatus','unknown'),'upload_status':s.get('uploadStatus'),'visibility':s.get('privacyStatus'),'publish_at':s.get('publishAt'),'memberships':membership,'differences':differences,'failure_reason':p.get('processingFailureReason') or s.get('failureReason') or s.get('rejectionReason')}

def refresh(api,pid):
    a,b,_=records(pid)
    from youtube_volume_management import expected
    managed=expected(pid)
    if managed:
        b={**b,'options':dict(b.get('options',{}))}
        if 'visibility' in managed:
            b['options'].update(visibility=managed['visibility'],publish_at=managed.get('publish_at')); b['visibility_done']=True
        extra=managed.get('playlists',[])
        b['options']['playlists']=list(dict.fromkeys(b['options'].get('playlists',[])+extra))
        b['added']=list(dict.fromkeys(b.get('added',[])+extra))
        removed=set(managed.get('removed_playlists',[]))
        b['options']['playlists']=[p for p in b['options']['playlists'] if p not in removed]
        b['added']=[p for p in b['added'] if p not in removed]
        if b.get('new_id') in removed: b.pop('new_id',None)
    result=observe(api,a,b); atomic(CACHE/(pid+'.json'),result); return result

def row(pid):
    a,b,c=records(pid); return summarize(a,b,c)
