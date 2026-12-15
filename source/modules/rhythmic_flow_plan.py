"""Read-only curated Rhythmic Flow ordering; no rendering or database writes."""
import hashlib
import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
import transition_optimizer as tr

ROOT = Path(__file__).resolve().parents[1]
WEIGHTS = dict(boundary_clap=.30, boundary_energy=.20, core_clap=.15, tempo=.20, loudness=.05, percussion=.10)

def main():
    raw = (ROOT/'playlists/rhythmic_flow_preview.json').read_bytes()
    source = json.loads(raw)
    rows = sorted(source['tracks'], key=lambda r:r['recency_rank'])
    if source['playlist_name'] != 'Rhythmic Flow' or len(rows)!=37 or len({r['song_id'] for r in rows})!=37 or len({r['youtube_video_id'] for r in rows})!=37 or any(r['match_status']!='matched' or r['local_status']!='video_ready' or not r['duration_seconds'] or r['duration_seconds']<=6 or r['youtube_video_id']=='f3791srt2KE' for r in rows):
        raise ValueError('Unexpected playlist membership')
    tracks=[]
    with sqlite3.connect((ROOT/'database/music_library.sqlite3').as_uri()+'?mode=ro',uri=True) as c:
        c.row_factory=sqlite3.Row
        revisions=set()
        for r in rows:
            t=c.execute('''SELECT s.id AS song_id,s.title,s.status AS local_status,a.duration_seconds,a.audio_path AS analyzed_path,af.file_path AS audio_path,af.file_size AS audio_size,af.modified_ns AS audio_modified_ns,im.file_path AS image_path,im.file_size AS image_size,im.modified_ns AS image_modified_ns,ce.model_revision FROM songs s JOIN audio_features a ON a.song_id=s.id AND a.status='complete' JOIN clap_embeddings ce ON ce.song_id=s.id AND ce.status='complete' AND ce.model_name=? JOIN song_files af ON af.song_id=s.id AND af.file_type='audio' JOIN song_files im ON im.song_id=s.id AND im.file_type='video_image' WHERE s.id=? AND s.status='video_ready' ''',(tr.MODEL_NAME,r['song_id'])).fetchone()
            if t is None: raise ValueError('Missing ready source or analysis: '+r['local_title'])
            t=dict(t); revisions.add(t.pop('model_revision'))
            if abs(t['duration_seconds']-r['duration_seconds'])>.01: raise ValueError('Duration changed: '+t['title'])
            t.update(is_reference=True,feedback_status='unreviewed',recency_rank=r['recency_rank'],published_at=r['published_at'],youtube_video_id=r['youtube_video_id'])
            tracks.append(t)
        if len(revisions)!=1 or None in revisions: raise ValueError('Incompatible CLAP revisions')
        tr.MODEL_REVISION=revisions.pop()
        features=tr.load_features(c,tracks)
    tr.WEIGHTS=WEIGHTS.copy()
    matrix,_=tr.build_cost_matrix(features)
    # Keep newest three within the opening five by fixing the newest three as the opening group.
    # Evaluate all six opening permutations, optimize remaining path with the opening boundary included.
    import itertools
    best=None
    for prefix in itertools.permutations(range(3)):
        subset=[prefix[-1]]+list(range(3,len(tracks)))
        m=matrix[subset,:][:,subset].copy()
        # Penalize incoming edges to the fixed anchor, forcing it to be first in the open path.
        m[:,0]=100.0; m[0,0]=0.0
        order,_=tr.optimize_order(m,restarts=5,max_passes=15)
        if order[0]!=0: raise ValueError('Opening anchor constraint failed')
        candidate=list(prefix[:-1])+[subset[i] for i in order]
        cost=tr.path_cost(candidate,matrix)
        if best is None or cost<best[0]: best=(cost,candidate)
    cost,order=best
    baseline=tr.path_cost(list(range(len(tracks))),matrix)
    tracks=[tracks[i] for i in order]
    duration=sum(t['duration_seconds'] for t in tracks)-3*(len(tracks)-1)
    fingerprint=hashlib.sha256(json.dumps({'tracks':tracks,'weights':WEIGHTS,'revision':tr.MODEL_REVISION},sort_keys=True,ensure_ascii=False,allow_nan=False).encode()).hexdigest()
    manifest=dict(title='Rhythmic Flow — Volume 1',artist='SYNCIF',generation_id=fingerprint[:32],optimization_id=fingerprint[32:],created_at=datetime.now(timezone.utc).isoformat(),generator_version='rhythmic-16.3',reference_playlist_id=source['playlist_id'],reference_playlist_name='Rhythmic Flow',selection_mode='reference',recommendation_mode='sound',target_duration_seconds=7200,estimated_duration_seconds=duration,duration_difference_seconds=duration-7200,crossfade_seconds=3.0,track_count=37,reference_count=37,new_track_count=0,actual_reference_ratio=1.0,ordering_status='optimized',tracks=tracks,configuration=dict(sample_rate=44100,audio_channels=2,video_width=1920,video_height=1080,video_fps=30),data_fingerprint=fingerprint,model_revision=tr.MODEL_REVISION,transition_weights=WEIGHTS,transition_cost=cost,recency_order_cost=baseline)
    manifest['tracks']=tr.rebuild_timeline(manifest,list(range(37)))
    path=ROOT/'playlists/optimized'/f'rhythmic_flow_2h_volume_1_{fingerprint[:8]}.json'
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(manifest,ensure_ascii=False,indent=2,allow_nan=False)); tmp.replace(path)
    print('SOURCE VALIDATION PASSED: 37/37')
    print('CLAP revision:',tr.MODEL_REVISION)
    for t in manifest['tracks']:
        print(f"{t['position']:02d} | newest rank {t['recency_rank']:02d} | {t['title']}")
    print(f'Estimated minutes: {duration/60:.2f}')
    print(f'Recency order cost: {baseline:.4f}; optimized cost: {cost:.4f}')
    print('Manifest:',path)
    print('No database changes, rendering or upload.')
if __name__=='__main__': main()
