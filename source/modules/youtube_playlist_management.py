"""Manage owned playlists, never delete videos or local media."""
import uuid, time
from youtube_auth import CHANNEL, atomic, verify_channel, playlists
import youtube_volume_management as vm
import youtube_publication_history as ph


def detail(api, pid):
    rows=api.playlists().list(part='id,snippet,status,contentDetails',id=pid).execute().get('items',[])
    if len(rows)!=1 or rows[0].get('id')!=pid or rows[0].get('snippet',{}).get('channelId')!=CHANNEL:
        raise ValueError('Playlist ownership not verified')
    r=rows[0]; s=r['snippet']
    return {'id':pid,'title':s['title'],'description':s.get('description',''),'visibility':r['status']['privacyStatus'],'default_language':s.get('defaultLanguage'),'count':r.get('contentDetails',{}).get('itemCount')}


def inspect(api,pid):
    verify_channel(api)
    d=detail(api,pid)
    return d,vm.playlist_items(api,pid)


def retry(fn):
    for delay in (0,1,2,4,8):
        if delay: time.sleep(delay)
        if fn(): return
    raise ValueError('Change not verified; refresh actual YouTube status before retrying')


def apply(api, snapshot, action, *, title=None, description=None, visibility=None, item=None, production_id=None, old_record=None, confirmed=False):
    if not confirmed: raise ValueError('Explicit authorization required')
    if action not in ('edit','visibility','remove','reconcile'): raise ValueError('Unknown action')
    verify_channel(api); pid=snapshot['id']; current=detail(api,pid)
    if current!=snapshot: raise ValueError('Playlist changed; refresh before applying')
    if action=='edit':
        title=(title or '').strip()
        if not title or len(title)>150 or not isinstance(description,str) or len(description)>5000: raise ValueError('Invalid playlist title or description')
    if action=='visibility' and visibility not in ('public','private','unlisted'): raise ValueError('Invalid visibility')
    if action=='remove':
        vid=vm.targets([production_id])[production_id]; vm.owned_video(api,vid)
        matches=[i for i in vm.playlist_items(api,pid) if i['id']==item and vm.item_video(i)==vid]
        if len(matches)!=1: raise ValueError('Selected membership no longer exists; refresh')
    if action=='reconcile':
        if not old_record or not old_record.is_file() or old_record.parent!=vm.HISTORY: raise ValueError('Invalid history record')
        old=ph.read(old_record)
        if old.get('action')!='create' or old.get('state')!='review_required' or old.get('playlist_id')!=pid or old.get('title')!=current['title'] or old.get('visibility')!=current['visibility']: raise ValueError('Original create request does not match current playlist')
    record={'action':action,'playlist_id':pid,'title':current['title'],'started_at':vm.now(),'state':'running','steps':[],'before':current}
    path=vm.HISTORY/(uuid.uuid4().hex+'.json'); atomic(path,record)
    try:
        if action=='edit':
            snippet={'title':title,'description':description}
            if current['default_language']: snippet['defaultLanguage']=current['default_language']
            if (title,description)!=(current['title'],current['description']): api.playlists().update(part='snippet',body={'id':pid,'snippet':snippet}).execute()
            retry(lambda: (lambda d: d['title']==title and d['description']==description and d['visibility']==current['visibility'])(detail(api,pid)))
            record['title']=title
        elif action=='visibility':
            if visibility!=current['visibility']: api.playlists().update(part='status',body={'id':pid,'status':{'privacyStatus':visibility}}).execute()
            retry(lambda: detail(api,pid)['visibility']==visibility)
        elif action=='remove':
            api.playlistItems().delete(id=item).execute()
            retry(lambda: all(i['id']!=item for i in vm.playlist_items(api,pid)))
            if not any(vm.item_video(i)==vid for i in vm.playlist_items(api,pid)):
                e=vm.expected(production_id)
                vm.save_expected(production_id,playlists=[p for p in e.get('playlists',[]) if p!=pid],removed_playlists=list(dict.fromkeys(e.get('removed_playlists',[])+[pid])))
            ph.refresh(api,production_id)
            record.update(production_id=production_id,video_id=vid,item_id=item)
        else:
            record['reconciles']=old_record.name
        record['after']=detail(api,pid); record['steps'].append({'result':'verified'}); record['state']='completed'
    except Exception as e:
        record['state']='review_required'; record['error']=str(e) if isinstance(e,ValueError) else type(e).__name__; raise
    finally:
        record['finished_at']=vm.now(); atomic(path,record)
    return record
