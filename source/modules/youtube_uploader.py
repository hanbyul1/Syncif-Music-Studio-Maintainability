"""Private-only resumable upload with durable session checkpoint and fail-closed recovery."""
import argparse, hashlib, json, re, time
from pathlib import Path
from urllib.parse import urlsplit
from datetime import datetime, timezone
from youtube_auth import ROOT, CHANNEL, TOKEN, atomic, lock, connect, playlists

STATE = ROOT / 'database/youtube_uploads'
REGISTRY = ROOT / 'database/production_registry.json'
CHUNK = 8 * 1024 * 1024
ENDPOINT = 'https://www.googleapis.com/upload/youtube/v3/videos'

def digest(path):
    with path.open('rb') as f: return hashlib.file_digest(f, 'sha256').hexdigest()

def prepare(pid):
    if not re.fullmatch('[0-9a-f]{32}', pid): raise ValueError('Invalid production ID')
    entry = json.loads(REGISTRY.read_text())[pid]
    p = Path(entry['publication']).resolve()
    r = json.loads(p.read_text())
    if r['video_production_id'] != pid: raise ValueError('Production ID mismatch')
    video = Path(r['video_path']).resolve()
    if video.suffix.lower() != '.mp4' or not video.is_file() or not video.stat().st_size: raise ValueError('Missing MP4')
    before = video.stat()
    if digest(video) != r['video_sha256']: raise ValueError('MP4 hash mismatch')
    after = video.stat()
    if signature(before) != signature(after): raise ValueError('MP4 changed during validation')
    texts = {}
    for name in ('youtube_title.txt', 'youtube_description.txt'):
        f = p.parent / name
        raw = f.read_bytes()
        if hashlib.sha256(raw).hexdigest() != r['files'][name]['sha256']: raise ValueError('Publication hash mismatch: '+name)
        texts[name] = raw.decode('utf-8').strip()
    title, description = texts.values()
    if not title or len(title)>100 or len(description.encode('utf-8'))>5000 or any(c in title+description for c in '<>'):
        raise ValueError('Invalid YouTube metadata')
    return {'production_id':pid,'video_path':str(video),'sha256':r['video_sha256'],'size':after.st_size,'signature':signature(after),'body':{'snippet':{'title':title,'description':description,'categoryId':'10'},'status':{'privacyStatus':'private'}}}

def signature(s): return [s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns]
def session_url(url):
    u = urlsplit(url)
    if u.scheme != 'https' or u.netloc not in ('www.googleapis.com','youtube.googleapis.com') or u.path != '/upload/youtube/v3/videos':
        raise ValueError('Unexpected upload session URL')
    return url

def offset(response, total):
    value = response.headers.get('Range')
    if not value: return 0
    m = re.fullmatch(r'bytes=0-(\d+)', value)
    if not m or int(m[1])+1 >= total: raise ValueError('Invalid server range; manual review required')
    return int(m[1])+1

def upload(http, plan, path, resume=False):
    total = plan['size']; source = Path(plan['video_path'])
    if path.exists():
        state = json.loads(path.read_text())
        if state['plan'] != plan: raise ValueError('Source or metadata changed; manual review required')
        if state.get('video_id'): raise ValueError('Already uploaded: '+state['video_id'])
        if not resume or not state.get('session'): raise ValueError('Existing or ambiguous attempt; no new upload permitted')
    else:
        if resume: raise ValueError('No saved session')
        state = {'plan':plan,'state':'initiating','offset':0}
        atomic(path,state)
        response = http.post(ENDPOINT,params={'uploadType':'resumable','part':'snippet,status', **({'notifySubscribers':str(plan['notify']).lower()} if 'notify' in plan else {})},json=plan['body'],headers={'X-Upload-Content-Length':str(total),'X-Upload-Content-Type':'video/mp4'},timeout=60,allow_redirects=False)
        if response.status_code not in (200,201): raise ValueError(f'Session initialization HTTP {response.status_code}; manual review required')
        state.update(session=session_url(response.headers['Location']),state='uploading'); atomic(path,state)
    url = session_url(state['session']); failures=0; started=time.monotonic(); initial=state['offset']; query=True
    with source.open('rb') as f:
        import os
        import requests
        while True:
            if signature(os.fstat(f.fileno())) != plan['signature'] or signature(source.stat()) != plan['signature']: raise ValueError('MP4 changed; stopped')
            if query:
                payload=b''; content_range=f'bytes */{total}'
            else:
                start=state['offset']; f.seek(start); payload=f.read(min(CHUNK,total-start))
                if not payload: raise ValueError('Unexpected end of file')
                content_range=f'bytes {start}-{start+len(payload)-1}/{total}'
            try:
                response=http.put(url,data=payload,headers={'Content-Length':str(len(payload)),'Content-Range':content_range,'Content-Type':'video/mp4'},timeout=120,allow_redirects=False)
            except (requests.ConnectionError,requests.Timeout):
                response=None
            if response is None or response.status_code in (429,500,502,503,504):
                failures+=1
                if failures>5: raise ValueError('Retry limit reached; use resume')
                time.sleep(min(2**failures,30)); query=True; continue
            if response.status_code in (200,201):
                result=response.json(); vid=result.get('id'); channel=result.get('snippet',{}).get('channelId')
                if not isinstance(vid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{11}',vid): raise ValueError('Ambiguous completion; manual review required')
                state.update(video_id=vid,video_url='https://www.youtube.com/watch?v='+vid,offset=total,state='uploaded' if channel==CHANNEL else 'channel_review',uploaded_at=datetime.now(timezone.utc).isoformat()); state.pop('session',None); atomic(path,state)
                if channel!=CHANNEL: raise ValueError('Video returned unexpected channel; review required')
                print('UPLOAD COMPLETE:',state['video_url'],flush=True); return state
            if response.status_code!=308: raise ValueError(f'Upload HTTP {response.status_code}; no automatic restart; review or resume existing session')
            new=offset(response,total)
            if not query and new<=state['offset']:
                failures+=1
                if failures>5: raise ValueError('No upload progress; use resume')
                time.sleep(min(2**failures,30)); query=True; continue
            if new>state['offset']: failures=0
            state['offset']=new; atomic(path,state); query=False
            rate=max(0,new-initial)/max(time.monotonic()-started,0.001)
            eta=(total-new)/rate if rate else None
            print(f'UPLOAD {100*new/total:.1f}% | {rate/1024**2:.2f} MiB/s | ETA {round(eta) if eta is not None else "unknown"} s',flush=True)

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('action',choices=['check','plan','upload','resume','status']); parser.add_argument('--production-id'); parser.add_argument('--apply',action='store_true'); args=parser.parse_args()
    if args.action=='check':
        _,api,title=connect(); print('CHANNEL VERIFIED:',title); print('PLAYLIST COUNT:',len(list(playlists(api)))); return
    if not args.production_id or not re.fullmatch('[0-9a-f]{32}',args.production_id): parser.error('Valid --production-id required')
    path=STATE/(args.production_id+'.json')
    if args.action=='status':
        state=json.loads(path.read_text()) if path.exists() else {'state':'not_started'}
        print(json.dumps({k:v for k,v in state.items() if k not in ('session','plan')},indent=2)); return
    plan=prepare(args.production_id)
    if args.action=='plan': print(json.dumps(plan,ensure_ascii=False,indent=2)); return
    if not args.apply: parser.error('Explicit --apply required for private upload')
    from google.auth.transport.requests import AuthorizedSession
    with lock(STATE/'.upload.lock'):
        # Block duplicate bytes even under a different production ID.
        for other in STATE.glob('*.json'):
            if other!=path and json.loads(other.read_text()).get('plan',{}).get('sha256')==plan['sha256']: raise ValueError('Same MP4 already has an upload attempt')
        creds,_,title=connect(); print('CHANNEL VERIFIED:',title,flush=True)
        with AuthorizedSession(creds) as http: upload(http,plan,path,args.action=='resume')
        with lock(TOKEN.with_suffix('.lock')): atomic(TOKEN,json.loads(creds.to_json()))

if __name__=='__main__':
    try: main()
    except Exception as e:
        # Avoid exposing authentication/session URLs in exception text.
        import sys
        print('ERROR:',str(e) if isinstance(e,ValueError) else type(e).__name__,file=sys.stderr); sys.exit(1)
