"""Read 우리말 노래 - 옛이야기 and rank exact local matches by actual video publication date."""
import sqlite3
import unicodedata
from datetime import datetime
from pathlib import Path
import comfort_flow_import as base
import playlist_matcher as matcher
from youtube_auth import connect, atomic, CHANNEL

ROOT=Path(__file__).resolve().parents[1]

def main():
    base.NAME='우리말 노래 - 옛이야기'
    _,api,channel=connect()
    normalize=lambda value: unicodedata.normalize('NFC', value.strip()).casefold()
    from youtube_auth import playlists
    matches=[p for p in playlists(api) if normalize(p['title'])==normalize(base.NAME)]
    if len(matches)!=1: raise ValueError(f'Expected one {base.NAME} playlist; found {len(matches)}')
    base.NAME=matches[0]['title'].strip()
    data=base.collect(api)
    ids=[e['id'] for e in data['entries']]
    if len(ids)!=17 or len(set(ids))!=17:
        raise ValueError(f'Expected 17 distinct videos, found {len(ids)}')
    videos=[]
    for start in range(0,len(ids),50):
        videos.extend(api.videos().list(part='snippet',id=','.join(ids[start:start+50]),maxResults=50).execute()['items'])
    dates={v['id']:v['snippet']['publishedAt'] for v in videos if v['snippet']['channelId']==CHANNEL}
    if set(dates)!=set(ids): raise ValueError('Missing video or unexpected channel')
    with sqlite3.connect(matcher.DB_PATH.as_uri()+'?mode=ro',uri=True) as conn:
        rows=base.preview(data,conn)
        aliases = {
            '칠패장': '칠패장(七牌場)',
            '거턴 덜빗 아래셔': '같은 달빛 아래서',
            '거튼 덜빛 아래셔': '같은 달빛 아래서',
            '덜빗이라도': '달빛이라도',
            '덜빛이라도': '달빛이라도',
        }
        alias_index = {matcher.normalize_title(k): v for k,v in aliases.items()}
        for r in rows:
            target = alias_index.get(matcher.normalize_title(matcher.clean_youtube_title(r['youtube_title'])))
            if target:
                hits = conn.execute('SELECT id,title,status FROM songs WHERE status NOT IN (\'excluded\',\'missing\',\'unavailable\')').fetchall()
                hits = [h for h in hits if normalize(h['title']) == normalize(target)]
                if len(hits) != 1: raise ValueError(f'Alias target not unique: {target}')
                h = hits[0]
                r.update(song_id=h['id'],local_title=h['title'],local_status=h['status'],match_method='explicit_folder_alias',match_score=1.0,match_status='matched',candidates=[])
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
    report=dict(playlist_id=data['id'],playlist_name='우리말 노래 - 옛이야기',tracks=rows)
    atomic(ROOT/'playlists/old_stories_phase19_preview.json',report)
    matched=[r for r in rows if r['match_status']=='matched' and r['local_status']=='video_ready' and r['duration_seconds'] and r['duration_seconds']>6]
    print(f'Ready: {len(matched)}/17; unique: {len({r["song_id"] for r in matched})}; total minutes: {sum(r["duration_seconds"] for r in matched)/60:.2f}')
    print('Preview only. No reference database changes, upload or rendering.')
    if len(matched)!=17 or len({r['song_id'] for r in matched})!=17: raise ValueError('Review required before planning')
if __name__=='__main__': main()
