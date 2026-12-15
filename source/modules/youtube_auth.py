"""Studio-only OAuth credentials; never writes Localizer files."""
import json, os, tempfile, fcntl, time
from pathlib import Path
from contextlib import contextmanager
ROOT = Path(__file__).resolve().parents[1]
TOKEN = ROOT / 'credentials/youtube_token.json'
CHANNEL = 'UCsQAJacxJlyIXDUS6QyHQQA'
SCOPE = 'https://www.googleapis.com/auth/youtube'

@contextmanager
def lock(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'w') as f:
        deadline = time.monotonic() + 15
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline: raise
                time.sleep(0.1)
        yield

def atomic(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush(); os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name): os.unlink(name)

def verify_channel(api):
    items = api.channels().list(part='id,snippet', mine=True).execute().get('items', [])
    if len(items) != 1 or items[0]['id'] != CHANNEL:
        raise ValueError('Unexpected YouTube channel; operation blocked')
    return items[0]['snippet']['title']

def connect():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    with lock(TOKEN.with_suffix('.lock')):
        data = json.loads(TOKEN.read_text())
        if SCOPE not in data.get('scopes', []) or not data.get('refresh_token'):
            raise ValueError('Studio token lacks required scope or refresh token')
        creds = Credentials.from_authorized_user_info(data)
        if not creds.valid:
            creds.refresh(Request())
        api = build('youtube', 'v3', credentials=creds, cache_discovery=False)
        title = verify_channel(api)
        atomic(TOKEN, json.loads(creds.to_json()))
    return creds, api, title

def playlists(api):
    page = None
    while True:
        result = api.playlists().list(part='id,snippet,status', mine=True, maxResults=50, pageToken=page).execute()
        for item in result.get('items', []):
            yield {'id':item['id'], 'title':item['snippet']['title'], 'visibility':item['status']['privacyStatus']}
        page = result.get('nextPageToken')
        if not page: return
