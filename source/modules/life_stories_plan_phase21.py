"""Create one chronological Life Stories manifest from the approved 18-song preview."""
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
    raw=(ROOT/'playlists/life_stories_phase21_preview.json').read_bytes()
    p=json.loads(raw); rows=p['tracks']
    if p['playlist_name']!='우리말 노래 — 삶과 이야기' or len(rows)!=18 or len({r['song_id'] for r in rows})!=18: raise ValueError('Unexpected preview membership')
    if any(r['match_status']!='matched' or r['local_status']!='video_ready' for r in rows): raise ValueError('Unready preview')
    dates=[datetime.fromisoformat(r['published_at'].replace('Z','+00:00')) for r in rows]
    if dates!=sorted(dates,reverse=True) or [r['recency_rank'] for r in rows]!=list(range(1,19)): raise ValueError('Recency order mismatch')
    if [r["song_id"] for r in rows] != ['4f77b83a309c0ce92e29561521028d20f796d51dfe220ad69191a3cf12784a53', '2ff618d70450d709b3f81e9d0e78c7eec428750d5a93b5d7a6dfdedecff7b64f', '90f8aeb3f05088c231ac6d5e0c1fa54969aba7132407a2ab0939abb9e87cfab9', '4609df05397d246ea1f6866e36de298bdab816848e275486d7bb17c0226e5c90', 'a54efd67885b371759b1ae6ec2c06cc58eadef28e387936f8f7aa4f92e69cea5', '1e558065d1fda5c4891b222962742ec49bf5ce50656826f1adaa25d2964ff419', 'fe840d272373eca71e0a38871eebef257a2c106bdc05cc1c3b5fc874b29f3ca4', '17a894dae53ab7543e8e144f44099b9272fb670d30ff8cd2f59a408303da5410', 'ada98b22257e2fa5b7e9486add7b8c208c897494c526882a8e55792549153525', 'f1e96e6977ecb4b5a9b33863fe193dc625a72f1d14e989eaa9550bee874ccd6a', '0357190809a3b258a517f00444b0a39edadc9d42bc2d1c7ed8973710f3b13903', 'ba347bdc135f48665549c5069d6b00937582ee41c4bc4604c9fed9b74a21b1e7', '468ee713f6b660cb042d2f17597466dc25c0c75873dbe3f3d550a79bca0c243f', '7f6280805df99fd85cad164c547be09f1a15c77601ddc911f9b3d4cd4089c100', 'f5dd8b0da66b69c4324be56cae2a8f5cfc2585fbd9f48aad07e37fd36914e21d', 'b28efdf241a7c154768d26325bddb47e23801d0134325fec002f219c72a8a51e', 'e898e77f8c6dc51510412feba9107508d733e081b608eb0e8307d3a82657f558', 'fd1a6d9b4c71003513a4021a53b5e02b9b94c3c26129e93b518bed8fe8ef32df']: raise ValueError("Unexpected membership/order")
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
    m=dict(title='우리말 노래 — 삶과 이야기 — Volume 1',artist='SYNCIF',generation_id=fp[:32],optimization_id=fp[32:],created_at=datetime.now(timezone.utc).isoformat(),generator_version='life-stories-21.1',reference_playlist_id=p['playlist_id'],reference_playlist_name=p['playlist_name'],selection_mode='reference',recommendation_mode='sound',target_duration_seconds=sec,estimated_duration_seconds=sec,duration_difference_seconds=0,crossfade_seconds=3.0,track_count=len(tracks),reference_count=len(tracks),new_track_count=0,actual_reference_ratio=1.0,ordering_status='chronological',tracks=tracks,configuration=dict(sample_rate=44100,audio_channels=2,video_width=1920,video_height=1080,video_fps=30),data_fingerprint=fp)
    m['tracks']=tr.rebuild_timeline(m,list(range(len(tracks))))
    out=ROOT/'playlists/optimized'; out.mkdir(parents=True,exist_ok=True)
    path=out/'life_stories_phase21_volume_1.json'
    tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(m,ensure_ascii=False,indent=2,allow_nan=False)); tmp.replace(path)
    for t in m['tracks']: print(f"{t['recency_rank']:02d} | {t['published_at'][:10]} | {t['title']}")
    print('Manifest:',path)
    import analyze_transitions as analysis
    analysis.adaptive.CROSSFADE_CANDIDATES=(1.0,2.0,3.0,4.0)
    sys.argv=['analyze_transitions.py',str(path)]
    analysis.main()

if __name__=='__main__': main()
