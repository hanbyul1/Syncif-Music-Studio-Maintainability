"""Read-only reconciliation of an unfinished single-song publication."""
import json
from datetime import datetime, timezone
from youtube_auth import atomic


def assess(o, state, current, video, paid):
    checks = {}
    def check(name, wanted, actual):
        checks[name] = dict(requested=wanted, observed=actual, result='unverified' if actual is None or wanted is None else 'match' if wanted == actual else 'mismatch')
    status=video.get('status',{}); snippet=video.get('snippet',{})
    check('Visibility',o.get('visibility'),current.get('visibility'))
    check('Made for kids',o.get('kids'),status.get('selfDeclaredMadeForKids'))
    check('Synthetic media',o.get('synthetic'),status.get('containsSyntheticMedia'))
    check('Video language',o.get('audio_language'),snippet.get('defaultAudioLanguage'))
    check('Title and description language',o.get('text_language'),snippet.get('defaultLanguage'))
    check('Paid promotion',o.get('paid_promotion'),paid)
    targets=o.get('playlists',[])+([state['new_id']] if state.get('new_id') else [])
    for pid in targets:
        p=current['playlists'].get(pid)
        check('Playlist '+(p['title'] if p else pid),True,bool(p['items']) if p else None)
    if o.get('new_title') and not state.get('new_id'): check('New playlist',True,None)
    if o.get('thumbnail'): check('Requested thumbnail',True,True if state.get('thumbnail_done') else None)
    return checks


def refresh_pending(api, record, vid, current, confirm=None):
    if not record.exists(): return
    state=json.loads(record.read_text())
    upload=record.with_name(record.name.removesuffix('.options.json')+'.json')
    old=json.loads(upload.read_text()) if upload.exists() else {}
    if (state.get('completed') and not state.get('refresh_verification')) or old.get('state')!='uploaded' or old.get('video_id')!=vid or state.get('video_id')!=vid or current['visibility'] in ('Deleted','Deleted / unavailable'): return
    from youtube_publishing_options import video
    from single_song_publishing import paid_status
    v=video(api,vid)
    paid_error=None
    try: paid=paid_status(api,vid)
    except Exception as exc: paid=None; paid_error=str(exc)[:500]
    checks=assess(state['options'],state,current,v,paid)
    previous=state.get('manual_verification',{})
    manual={name: entry for name,entry in previous.items() if name in checks and checks[name]['result']=='unverified' and entry.get('requested')==checks[name]['requested']}
    eligible={name for name,c in checks.items() if c['result']=='unverified' and name in ('Synthetic media','Requested thumbnail') and c['requested'] is not None}
    if confirm is not None:
        if set(confirm)!=eligible-set(manual) or not eligible or any(c['result']=='mismatch' for c in checks.values()):
            raise ValueError('Verification changed or settings mismatch; refresh and review again')
        for name in confirm:
            manual[name]={'requested':checks[name]['requested'],'at':datetime.now(timezone.utc).isoformat()}
    state['manual_verification']=manual
    for name in manual: checks[name]['result']='manual'
    state['refresh_verification']={'at':datetime.now(timezone.utc).isoformat(),'checks':checks,'paid_error':paid_error}
    state['completed']=all(c['result'] in ('match','manual') for c in checks.values())
    if state['completed']:
        state.update(metadata_done=True,visibility_done=True,metadata_warnings=[])
        state['added']=list(dict.fromkeys(state['options'].get('playlists',[])+([state['new_id']] if state.get('new_id') else [])))
        state.pop('thumbnail_warning',None)
    atomic(record,state)


def publication_label(state):
    checks=state.get('refresh_verification',{}).get('checks',{})
    if any(c['result']=='mismatch' for c in checks.values()): return 'Settings Mismatch'
    if not state.get('completed'): return 'Published — Verification Pending'
    if any(c['result']=='manual' for c in checks.values()): return 'Published — Manually Verified'
    return 'Published — Verified' if checks else 'Published — Completed'
