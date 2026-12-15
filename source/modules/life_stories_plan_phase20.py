"""Create one chronological Life Stories manifest from the approved 19-song preview."""
import hashlib
import unicodedata
import re
import sys
import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
import transition_optimizer as tr

ROOT=Path(__file__).resolve().parents[1]

def main():
    raw=(ROOT/'playlists/life_stories_phase20_preview.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != '6591a288fcb4886ff8c7db309371b70ade7ae6ba7f99e40a9c31587dda7036af': raise ValueError('Preview changed; review required')
    p=json.loads(raw); rows=p['tracks']
    if p['playlist_name']!='우리말 노래 — 삶과 이야기' or len(rows)!=19 or len({r['song_id'] for r in rows})!=19: raise ValueError('Unexpected preview membership')
    if any(r['match_status']!='matched' or r['local_status']!='video_ready' for r in rows): raise ValueError('Unready preview')
    dates=[datetime.fromisoformat(r['published_at'].replace('Z','+00:00')) for r in rows]
    if dates!=sorted(dates,reverse=True) or [r['recency_rank'] for r in rows]!=list(range(1,20)): raise ValueError('Recency order mismatch')
    tracks=[]
    with sqlite3.connect((ROOT/'database/music_library.sqlite3').as_uri()+'?mode=ro',uri=True) as c:
        c.row_factory=sqlite3.Row
        for r in rows:
            found=c.execute('''SELECT s.id AS song_id,s.title,s.status AS local_status,a.duration_seconds,a.audio_path AS analyzed_path,af.file_path AS audio_path,af.file_size AS audio_size,af.modified_ns AS audio_modified_ns,im.file_path AS image_path,im.file_size AS image_size,im.modified_ns AS image_modified_ns FROM songs s JOIN audio_features a ON a.song_id=s.id AND a.status='complete' JOIN song_files af ON af.song_id=s.id AND af.file_type='audio' JOIN song_files im ON im.song_id=s.id AND im.file_type='video_image' WHERE s.id=? AND s.status='video_ready' ''',(r['song_id'],)).fetchall()
            if len(found)!=1: raise ValueError('Missing source: '+r['local_title'])
            t=dict(found[0])
            if t['audio_path']!=t['analyzed_path'] or abs(t['duration_seconds']-r['duration_seconds'])>0.01 or t['title']!=r['local_title']: raise ValueError('Source changed: '+t['title'])
            for prefix in ('audio','image'): tr.verify_source(t,prefix)
            t.update(is_reference=True,feedback_status='unreviewed',recency_rank=r['recency_rank'],published_at=r['published_at'])
            t['local_title']=t['title']
            t['youtube_title']=r['youtube_title']
            t['title']=re.sub(r'\s*\(Original Audio\)\s*$', '', re.sub(r'^Syncif\s*-\s*', '', unicodedata.normalize('NFC',r['youtube_title']), flags=re.I), flags=re.I).strip()
            t['title']=re.sub(r'\s*\|\s*SYNCIF\s*$', '', t['title'], flags=re.I).strip()
            tracks.append(t)
    sec=sum(t['duration_seconds'] for t in tracks)-3*(len(tracks)-1)
    fp=hashlib.sha256(raw+json.dumps(tracks,sort_keys=True).encode()).hexdigest()
    m=dict(title='우리말 노래 — 삶과 이야기 — Volume 1',artist='SYNCIF',generation_id=fp[:32],optimization_id=fp[32:],created_at=datetime.now(timezone.utc).isoformat(),generator_version='life-stories-20.2.1',reference_playlist_id=p['playlist_id'],reference_playlist_name=p['playlist_name'],selection_mode='reference',recommendation_mode='sound',target_duration_seconds=sec,estimated_duration_seconds=sec,duration_difference_seconds=0,crossfade_seconds=3.0,track_count=len(tracks),reference_count=len(tracks),new_track_count=0,actual_reference_ratio=1.0,ordering_status='chronological',tracks=tracks,configuration=dict(sample_rate=44100,audio_channels=2,video_width=1920,video_height=1080,video_fps=30),data_fingerprint=fp)
    m['tracks']=tr.rebuild_timeline(m,list(range(len(tracks))))
    out=ROOT/'playlists/optimized'; out.mkdir(parents=True,exist_ok=True)
    path=out/'life_stories_phase20_volume_1.json'
    tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(m,ensure_ascii=False,indent=2,allow_nan=False)); tmp.replace(path)
    for t in m['tracks']: print(f"{t['recency_rank']:02d} | {t['published_at'][:10]} | {t['title']}")
    print('Manifest:',path)
    import analyze_transitions as analysis
    analysis.adaptive.CROSSFADE_CANDIDATES=(1.0,2.0,3.0,4.0)
    sys.argv=['analyze_transitions.py',str(path)]
    analysis.main()

if __name__=='__main__': main()
