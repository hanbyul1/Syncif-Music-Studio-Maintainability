"""Read Gentle Flow and rank exact local matches by actual video publication date."""
import sqlite3
from datetime import datetime
from pathlib import Path
import comfort_flow_import as base
import playlist_matcher as matcher
from youtube_auth import connect, atomic, CHANNEL

ROOT=Path(__file__).resolve().parents[1]

def main():
    base.NAME='Gentle Flow'
    _,api,channel=connect()
    data=base.collect(api)
    ids=[e['id'] for e in data['entries']]
    if len(ids)!=64 or len(set(ids))!=64:
        raise ValueError(f'Expected 64 distinct videos, found {len(ids)}')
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
                a=conn.execute("SELECT duration_seconds FROM audio_features WHERE song_id=? AND status='complete'",(r['song_id'],)).fetchall()
                if len(a)==1: r['duration_seconds']=a[0][0]
    rows.sort(key=lambda r:datetime.fromisoformat(r['published_at'].replace('Z','+00:00')),reverse=True)
    for i,r in enumerate(rows,1):
        r['recency_rank']=i
        d=r['duration_seconds']
        print(f"{i:02d} {r['published_at'][:10]} | {d/60:.2f} min | {r['match_status']} | {r['local_title']}" if d else f"{i:02d} {r['published_at'][:10]} | NO AUDIO | {r['match_status']} | {r['youtube_title']}")
    report=dict(playlist_id=data['id'],playlist_name='Gentle Flow',tracks=rows)
    atomic(ROOT/'playlists/gentle_flow_phase17_preview.json',report)
    matched=[r for r in rows if r['match_status']=='matched' and r['local_status']=='video_ready' and r['duration_seconds'] and r['duration_seconds']>6]
    print(f'Ready: {len(matched)}/64; unique: {len({r["song_id"] for r in matched})}; total minutes: {sum(r["duration_seconds"] for r in matched)/60:.2f}')
    print('Preview only. No reference database changes, upload or rendering.')
    if len(matched)!=64 or len({r['song_id'] for r in matched})!=64: raise ValueError('Review required before planning')
if __name__=='__main__': main()
