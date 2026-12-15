"""Fail closed for existing or ambiguous single-song upload attempts."""
import json
from pathlib import Path

def read(p):
    return json.loads(p.read_text()) if p.exists() else {}

def kind(r):
    return r.get('kind') or ('full' if ' - YouTube' in Path(r.get('output','')).stem else None)

def check(api, root, title, candidate, records, paths):
    from youtube_auth import CHANNEL
    from single_song_management import missing_video, verify_record_identity
    from youtube_auth import atomic
    from datetime import datetime, timezone
    from youtube_auth import verify_channel
    verify_channel(api)
    target=kind(candidate)
    if target not in ('full','short'): return 'Unknown video type'
    a,b=paths(root,title,candidate['sha256'])
    known={}
    for _,r in records:
        if r.get('sha256') and len(r['sha256'])==64: known.setdefault(r['sha256'],set()).add(kind(r))
    for sha in sorted({p.name.split('.')[0] for p in a.parent.glob('*.json')}):
        if len(sha)!=64 or any(c not in '0123456789abcdef' for c in sha): continue
        if sha!=candidate['sha256'] and known.get(sha) and target not in known[sha] and None not in known[sha]: continue
        x,y=paths(root,title,sha); s,o=read(x),read(y)
        ids={v for v in (s.get('video_id'),o.get('video_id')) if v}
        if len(ids)>1: return 'Conflicting upload IDs; review required'
        if not ids:
            if s or o: return 'Unresolved upload attempt; review required'
            continue
        vid=next(iter(ids))
        try:
            items=api.videos().list(part='id,snippet,status',id=vid).execute()['items']
        except Exception as e:
            if not missing_video(e): raise
            items=[]
        if items:
            if len(items)!=1 or items[0]['id']!=vid or items[0]['snippet']['channelId']!=CHANNEL: return 'Video ownership not verified'
            (a.parent/('deleted-'+vid+'.json')).unlink(missing_ok=True)
            return 'Already uploaded: '+vid+' ('+items[0]['status']['privacyStatus']+')'
        # A successful authenticated lookup with no video is sufficient to
        # retire the old publication. Playlist tombstones are not live videos.
        verify_record_identity(y,vid)
        atomic(a.parent/('actual-'+vid+'.json'), {'visibility':'Deleted / unavailable'})
        atomic(a.parent/('deleted-'+vid+'.json'), {'video_id':vid,'verified_at':datetime.now(timezone.utc).isoformat(),'source':'authenticated video lookup','meaning':'Unavailable on verified channel; playlist entries may remain'})
        if sha==candidate['sha256'] and o.get('video_id')!=vid: return 'Deletion record needs reconciliation'
    return None
