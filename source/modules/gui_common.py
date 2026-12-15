"""Presentation helpers and non-destructive local reference creation."""
import math, sqlite3, uuid
from datetime import datetime, timezone

def duration(value):
    if value is None or not math.isfinite(float(value)) or float(value)<0: return '—'
    n=round(float(value)); h,r=divmod(n,3600); m,s=divmod(r,60)
    return f'{h}:{m:02}:{s:02}' if h else f'{m}:{s:02}'

def local_date(value):
    try: return datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M')
    except (ValueError,TypeError): return '—'

def create_reference(db,name,ids):
    name=name.strip(); ids=list(dict.fromkeys(ids))
    if not name or not ids: raise ValueError('Name and at least one track required')
    with sqlite3.connect(db) as c:
        c.execute('PRAGMA foreign_keys=ON'); c.execute('BEGIN IMMEDIATE')
        if any(r[0].casefold()==name.casefold() for r in c.execute('SELECT name FROM reference_playlists')): raise ValueError('Reference name already exists')
        pid='local-'+uuid.uuid4().hex
        c.execute('INSERT INTO reference_playlists VALUES (?,?,?,?,?,?)',(pid,name,'local',None,datetime.now(timezone.utc).isoformat(),'gui-1.1'))
        for pos,sid in enumerate(ids,1):
            row=c.execute("SELECT title FROM songs WHERE id=? AND status='video_ready'",(sid,)).fetchone()
            if not row: raise ValueError('Track is not video ready')
            c.execute('INSERT INTO reference_playlist_tracks (playlist_id,position,youtube_title,song_id,match_method,match_score,match_status) VALUES (?,?,?,?,?,?,?)',(pid,pos,row[0],sid,'manual',1.0,'matched'))
    return pid
