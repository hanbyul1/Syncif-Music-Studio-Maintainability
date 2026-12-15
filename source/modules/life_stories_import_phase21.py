"""Read 우리말 노래 — 삶과 이야기 and rank exact local matches by actual video publication date."""
import sqlite3
import re
import unicodedata
from datetime import datetime
from pathlib import Path
import comfort_flow_import as base
import playlist_matcher as matcher
from youtube_auth import connect, atomic, CHANNEL

ROOT=Path(__file__).resolve().parents[1]

def main():
    base.NAME='우리말 노래 — 삶과 이야기'
    _,api,channel=connect()
    normalize=lambda value: unicodedata.normalize('NFC', value.strip()).casefold()
    playlist_key=lambda value: re.sub(r'\s*[-–—]\s*', ' — ', normalize(value))
    from youtube_auth import playlists
    matches=[p for p in playlists(api) if playlist_key(p['title'])==playlist_key(base.NAME)]
    if len(matches)!=1: raise ValueError(f'Expected one {base.NAME} playlist; found {len(matches)}')
    base.NAME=matches[0]['title'].strip()
    data=base.collect(api)
    ids=[e['id'] for e in data['entries']]
    if len(ids)!=18 or len(set(ids))!=18:
        raise ValueError(f'Expected 18 distinct videos, found {len(ids)}')
    videos=[]
    for start in range(0,len(ids),50):
        videos.extend(api.videos().list(part='snippet',id=','.join(ids[start:start+50]),maxResults=50).execute()['items'])
    dates={v['id']:v['snippet']['publishedAt'] for v in videos if v['snippet']['channelId']==CHANNEL}
    if set(dates)!=set(ids): raise ValueError('Missing video or unexpected channel')
    with sqlite3.connect(matcher.DB_PATH.as_uri()+'?mode=ro',uri=True) as conn:
        rows=base.preview(data,conn)
        for r in rows:
            r['published_at']=dates[r['youtube_video_id']]
            r['duration_seconds']=None
            if r['song_id']:
                a=conn.execute("SELECT a.duration_seconds FROM audio_features a JOIN song_files f ON f.song_id=a.song_id AND f.file_type='audio' AND f.file_path=a.audio_path WHERE a.song_id=? AND a.status='complete'",(r['song_id'],)).fetchall()
                if len(a)==1: r['duration_seconds']=a[0][0]
    rows.sort(key=lambda r:datetime.fromisoformat(r['published_at'].replace('Z','+00:00')),reverse=True)
    for i,r in enumerate(rows,1):
        r['recency_rank']=i
        d=r['duration_seconds']
        print(f"{i:02d} {r['published_at'][:10]} | {d/60:.2f} min | {r['match_status']} | {r['local_title']}" if d else f"{i:02d} {r['published_at'][:10]} | NO AUDIO | {r['match_status']} | {r['youtube_title']}")
    if [r["song_id"] for r in rows] != ['4f77b83a309c0ce92e29561521028d20f796d51dfe220ad69191a3cf12784a53', '2ff618d70450d709b3f81e9d0e78c7eec428750d5a93b5d7a6dfdedecff7b64f', '90f8aeb3f05088c231ac6d5e0c1fa54969aba7132407a2ab0939abb9e87cfab9', '4609df05397d246ea1f6866e36de298bdab816848e275486d7bb17c0226e5c90', 'a54efd67885b371759b1ae6ec2c06cc58eadef28e387936f8f7aa4f92e69cea5', '1e558065d1fda5c4891b222962742ec49bf5ce50656826f1adaa25d2964ff419', 'fe840d272373eca71e0a38871eebef257a2c106bdc05cc1c3b5fc874b29f3ca4', '17a894dae53ab7543e8e144f44099b9272fb670d30ff8cd2f59a408303da5410', 'ada98b22257e2fa5b7e9486add7b8c208c897494c526882a8e55792549153525', 'f1e96e6977ecb4b5a9b33863fe193dc625a72f1d14e989eaa9550bee874ccd6a', '0357190809a3b258a517f00444b0a39edadc9d42bc2d1c7ed8973710f3b13903', 'ba347bdc135f48665549c5069d6b00937582ee41c4bc4604c9fed9b74a21b1e7', '468ee713f6b660cb042d2f17597466dc25c0c75873dbe3f3d550a79bca0c243f', '7f6280805df99fd85cad164c547be09f1a15c77601ddc911f9b3d4cd4089c100', 'f5dd8b0da66b69c4324be56cae2a8f5cfc2585fbd9f48aad07e37fd36914e21d', 'b28efdf241a7c154768d26325bddb47e23801d0134325fec002f219c72a8a51e', 'e898e77f8c6dc51510412feba9107508d733e081b608eb0e8307d3a82657f558', 'fd1a6d9b4c71003513a4021a53b5e02b9b94c3c26129e93b518bed8fe8ef32df']: raise ValueError("Unexpected membership/order; expected original list minus 주사")
    report=dict(playlist_id=data['id'],playlist_name='우리말 노래 — 삶과 이야기',tracks=rows)
    atomic(ROOT/'playlists/life_stories_phase21_preview.json',report)
    matched=[r for r in rows if r['match_status']=='matched' and r['local_status']=='video_ready' and r['duration_seconds'] and r['duration_seconds']>6]
    print(f'Ready: {len(matched)}/18; unique: {len({r["song_id"] for r in matched})}; total minutes: {sum(r["duration_seconds"] for r in matched)/60:.2f}')
    print('Preview only. No reference database changes, upload or rendering.')
    if len(matched)!=18 or len({r['song_id'] for r in matched})!=18: raise ValueError('Review required before planning')
if __name__=='__main__': main()
