"""Single-song publication using the existing private-first resumable uploader."""
import json, hashlib, time
from pathlib import Path
from youtube_auth import atomic, lock, connect, playlists
import youtube_uploader as u
import youtube_publishing_options as opt
from single_song_duplicate_guard import check
from single_song_outputs import records, valid_output, source_folder, song_dir

def plan(root,title,record_path,video_title,description,notify=False):
    matches=[r for p,r in records(root,title) if p==record_path]
    if len(matches)!=1 or matches[0]['state']!='completed': raise ValueError('Completed production required')
    r=matches[0]; out=Path(r['output'])
    if not valid_output(root,title,record_path,out) or out.parent!=source_folder(root,title): raise ValueError('Verified song-folder MP4 required')
    before=u.signature(out.stat())
    if u.digest(out)!=r['sha256'] or before!=u.signature(out.stat()): raise ValueError('MP4 verification failed')
    if not video_title.strip() or len(video_title)>100 or len(description.encode('utf-8'))>5000 or any(c in video_title+description for c in '<>'): raise ValueError('Invalid YouTube metadata')
    return dict(video_path=str(out),sha256=r['sha256'],size=out.stat().st_size,signature=before,notify=notify,body={'snippet':{'title':video_title,'description':description,'categoryId':'10'},'status':{'privacyStatus':'private'}})

def paths(root,title,sha):
    if len(sha)!=64 or any(c not in '0123456789abcdef' for c in sha): raise ValueError('Invalid checksum')
    folder=song_dir(root,title)/'publishing'; folder.mkdir(exist_ok=True)
    return folder/(sha+'.json'),folder/(sha+'.options.json')

def api_call(stage, request):
    try:
        return request.execute()
    except Exception as exc:
        code=getattr(getattr(exc,'resp',None),'status',None)
        if code is None: raise
        try:
            error=json.loads(exc.content).get('error',{})
            detail='; '.join(str(x.get('reason','')) for x in error.get('errors',[]))
            detail+=' '+str(error.get('message',''))
        except (AttributeError,ValueError,TypeError):
            detail=str(getattr(exc,'reason',''))
        raise ValueError(f'{stage}: HTTP {code}: {detail.strip()}') from exc


def paid_status(api,vid):
    rows=api_call('Read paid promotion',api.videos().list(part='paidProductPlacementDetails',id=vid)).get('items',[])
    if len(rows)!=1: raise ValueError('Paid promotion read-back unavailable')
    return rows[0].get('paidProductPlacementDetails',{}).get('hasPaidProductPlacement')


def apply_metadata(api, vid, o):
    v=opt.video(api,vid)
    status={k:v['status'][k] for k in ('privacyStatus','embeddable','publicStatsViewable','license','publishAt') if k in v['status']}
    status.update(selfDeclaredMadeForKids=o['kids'],containsSyntheticMedia=o['synthetic'])
    snippet={k:v['snippet'][k] for k in ('title','description','categoryId','tags') if k in v['snippet']}
    snippet.update(defaultAudioLanguage=o['audio_language'],defaultLanguage=o['text_language'])
    api_call('Apply publication metadata',api.videos().update(part='snippet,status,paidProductPlacementDetails',body={'id':vid,'snippet':snippet,'status':status,'paidProductPlacementDetails':{'hasPaidProductPlacement':o['paid_promotion']}}))
    return verify_metadata(api,vid,o)


def verify_metadata(api,vid,o):
    fields=[('status','selfDeclaredMadeForKids',o['kids']),('status','containsSyntheticMedia',o['synthetic']),('snippet','defaultAudioLanguage',o['audio_language']),('snippet','defaultLanguage',o['text_language'])]
    for delay in (0,1,2,4,8):
        if delay: time.sleep(delay)
        v=opt.video(api,vid)
        mismatches=[]; warnings=[]
        for part,field,wanted in fields:
            actual=v.get(part,{}).get(field)
            if field=='containsSyntheticMedia' and actual is None:
                warnings.append('AI disclosure requested; API omitted read-back. Verify in YouTube Studio.')
                continue
            if actual != wanted: mismatches.append(f'{field}: requested={wanted!r}, observed={actual!r}')
        paid=paid_status(api,vid)
        if type(paid) is not bool or paid != o['paid_promotion']:
            mismatches.append(f'Paid promotion: requested={o["paid_promotion"]!r}, observed={paid!r}')
        if not mismatches: return warnings
    raise ValueError('Metadata read-back mismatch: '+ '; '.join(mismatches))


def finish_settings(api,path,s,vid):
    """Attempt thumbnail separately; a rejected thumbnail must not block visibility."""
    o=s['options']
    if o.get('thumbnail') and not s.get('thumbnail_done'):
        from tempfile import TemporaryDirectory
        from PIL import Image
        from googleapiclient.http import MediaFileUpload
        opt.video(api,vid)
        p=Path(o['thumbnail'])
        try:
            if opt.verify_thumbnail(p,allow_large=True)!=o['thumbnail_hash']:
                raise ValueError('Thumbnail changed')
            with TemporaryDirectory() as tmp:
                prepared=p
                if p.stat().st_size>2_000_000:
                    prepared=opt.prepare_thumbnail(p,Path(tmp)/'thumbnail.jpg')
                with Image.open(prepared) as im: mime=Image.MIME[im.format]
                if opt.verify_thumbnail(p,allow_large=True)!=o['thumbnail_hash']:
                    raise ValueError('Thumbnail changed')
                api.thumbnails().set(videoId=vid,media_body=MediaFileUpload(str(prepared),mimetype=mime)).execute()
            s['thumbnail_done']=True
            s.pop('thumbnail_warning',None)
        except Exception as e:
            s['thumbnail_warning']='Thumbnail not confirmed: '+str(e)[:500]
        atomic(path,s)
    # Skip only the thumbnail stage in the shared finisher, retaining its true outcome.
    pending=bool(o.get('thumbnail')) and not s.get('thumbnail_done')
    if pending:
        working=dict(s,thumbnail_done=True)
        try: opt.finish(api,path,working,vid)
        finally:
            s.update(working); s['thumbnail_done']=False; atomic(path,s)
    else: opt.finish(api,path,s,vid)


def resume_settings(root,title,sha,vid):
    """Only update an existing owned video; never call the uploader."""
    path,opath=paths(root,title,sha)
    with lock(u.STATE/'.upload.lock'):
        old=json.loads(path.read_text()); s=json.loads(opath.read_text())
        if old.get('state')!='uploaded' or old.get('video_id')!=vid or s.get('video_id')!=vid or s.get('completed'):
            raise ValueError('Existing incomplete upload not verified')
        if (opath.parent/('deleted-'+vid+'.json')).exists(): raise ValueError('Video was deleted')
        o=s['options']; opt.validate(o,False)
        _,api,_=connect(); opt.video(api,vid)
        if not set(o['playlists'])<={x['id'] for x in playlists(api)}: raise ValueError('Playlist ownership not verified')
        s['metadata_warnings']=apply_metadata(api,vid,o)
        s['metadata_done']=True; atomic(opath,s)
        try:
            finish_settings(api,opath,s,vid)
            s['metadata_warnings']=apply_metadata(api,vid,o); atomic(opath,s)
        except Exception:
            s['completed']=False; atomic(opath,s); raise
        return vid


def publish(root,title,p,o):
    from google.auth.transport.requests import AuthorizedSession
    opt.validate(o)
    if any(o.get(k) not in ('en','ko') for k in ('audio_language','text_language')) or type(o.get('paid_promotion')) is not bool: raise ValueError('Invalid publication metadata')
    path,opath=paths(root,title,p['sha256'])
    matches=[r for _,r in records(root,title) if r.get('sha256')==p['sha256'] and r.get('state')=='completed']
    short=bool(matches) and all(r.get('kind')=='short' for r in matches)
    with lock(u.STATE/'.upload.lock'):
        creds,api,_=connect()
        if len(matches)!=1: raise ValueError("Unique production required")
        blocked=check(api,root,title,matches[0],records(root,title),paths)
        if blocked: raise ValueError(blocked)
        if not set(o['playlists'])<={x['id'] for x in playlists(api)}: raise ValueError('Playlist ownership not verified')
        if o['thumbnail'] and opt.verify_thumbnail(Path(o['thumbnail']),allow_large=o.get('optimize_thumbnail',False))!=o['thumbnail_hash']: raise ValueError('Thumbnail changed')
        for other in list(u.STATE.glob('*.json'))+list((Path(root)/'single_song_records').glob('*/publishing/*.json')):
            if other!=path and json.loads(other.read_text()).get('plan',{}).get('sha256')==p['sha256']: raise ValueError('Duplicate upload attempt exists')
        if opath.exists():
            previous=json.loads(opath.read_text()); vid=previous.get('video_id')
            if vid and (opath.parent/('deleted-'+vid+'.json')).exists():
                from single_song_management import missing_video
                try:
                    items=api.videos().list(part="id",id=vid).execute()["items"]
                except Exception as exc:
                    if not missing_video(exc): raise
                    items=[]
                if items: raise ValueError("Deletion no longer verified")
                archive=opath.parent/'retired'/vid; archive.mkdir(parents=True,exist_ok=True)
                for f in (path,opath):
                    if f.exists(): atomic(archive/f.name,json.loads(f.read_text()))
                for f in (path,opath):
                    if f.exists(): f.unlink()
        s=json.loads(opath.read_text()) if opath.exists() else {'options':o}
        if s['options']!=o:
            prior=dict(s['options']); current=dict(o)
            for k in ('audio_language','text_language','paid_promotion'):
                if k not in prior: current.pop(k,None)
            if short and not o.get('thumbnail'):
                for k in ('thumbnail','thumbnail_hash','optimize_thumbnail'):
                    prior.pop(k,None); current.pop(k,None)
            if prior!=current or s.get('completed'): raise ValueError('Saved publication options differ; review existing attempt')
            s['options']=o
        atomic(opath,s)
        old=json.loads(path.read_text()) if path.exists() else None
        if old and old['plan']!=p: raise ValueError('Saved upload plan differs')
        if old and old.get('video_id'):
            if old['state']!='uploaded': raise ValueError('Upload requires manual review')
            result=old
        else:
            with AuthorizedSession(creds) as http: result=u.upload(http,p,path,resume=old is not None)
        s['video_id']=result['video_id']
        if not o.get('thumbnail'):
            s['thumbnail_done']=True
        atomic(opath,s)
        s['metadata_warnings']=apply_metadata(api,result['video_id'],o)
        s['metadata_done']=True; atomic(opath,s)
        finish_settings(api,opath,s,result['video_id'])
        try:
            s['metadata_warnings']=apply_metadata(api,result['video_id'],o); atomic(opath,s)
        except Exception:
            s['completed']=False; atomic(opath,s); raise
        return result['video_id']
