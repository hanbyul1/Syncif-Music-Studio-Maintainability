"""Create two chronological Gentle Flow manifests from the approved 64-song preview."""
import hashlib
import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
import transition_optimizer as tr

ROOT=Path(__file__).resolve().parents[1]

def main():
    raw=(ROOT/'playlists/gentle_flow_phase17_preview.json').read_bytes()
    p=json.loads(raw); rows=p['tracks']
    if p['playlist_name']!='Gentle Flow' or len(rows)!=64 or len({r['song_id'] for r in rows})!=64: raise ValueError('Unexpected preview membership')
    if any(r['match_status']!='matched' or r['local_status']!='video_ready' for r in rows): raise ValueError('Unready preview')
    dates=[datetime.fromisoformat(r['published_at'].replace('Z','+00:00')) for r in rows]
    if dates!=sorted(dates,reverse=True) or [r['recency_rank'] for r in rows]!=list(range(1,65)): raise ValueError('Recency order mismatch')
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
            tracks.append(t)
    def duration(ts): return sum(t['duration_seconds'] for t in ts)-max(0,len(ts)-1)
    start=0; manifests=[]
    for n in (1,2):
        end=min(range(start+2,len(tracks)+1),key=lambda e:abs(duration(tracks[start:e])-7200))
        ts=tracks[start:end]; sec=duration(ts)
        if abs(sec-7200)>180: raise ValueError('Duration outside three-minute tolerance')
        fp=hashlib.sha256(raw+json.dumps(ts,sort_keys=True).encode()+str(n).encode()).hexdigest()
        m=dict(title=f'Gentle Flow — Volume {n}',artist='SYNCIF',generation_id=fp[:32],optimization_id=fp[32:],created_at=datetime.now(timezone.utc).isoformat(),generator_version='gentle-17.3',reference_playlist_id=p['playlist_id'],reference_playlist_name='Gentle Flow',selection_mode='reference',recommendation_mode='sound',target_duration_seconds=7200,estimated_duration_seconds=sec,duration_difference_seconds=sec-7200,crossfade_seconds=1.0,track_count=len(ts),reference_count=len(ts),new_track_count=0,actual_reference_ratio=1.0,ordering_status='chronological',tracks=ts,configuration=dict(sample_rate=44100,audio_channels=2,video_width=1920,video_height=1080,video_fps=30),data_fingerprint=fp)
        m['tracks']=tr.rebuild_timeline(m,list(range(len(ts))))
        manifests.append((n,m)); start=end
    out=ROOT/'playlists/optimized'; out.mkdir(parents=True,exist_ok=True)
    for n,m in manifests:
        path=out/f'gentle_flow_phase17_volume_{n}.json'
        tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(m,ensure_ascii=False,indent=2,allow_nan=False)); tmp.replace(path)
        print(f"\nVolume {n}: {m['track_count']} tracks | {m['estimated_duration_seconds']/60:.2f} min")
        for t in m['tracks']: print(f"{t['recency_rank']:02d} | {t['published_at'][:10]} | {t['title']}")
        print('Manifest:',path)
    print('\nUnused:',len(tracks)-start)
    for t in tracks[start:]: print(t['recency_rank'],t['title'])
    print('No database writes, rendering or upload.')

if __name__=='__main__': main()
