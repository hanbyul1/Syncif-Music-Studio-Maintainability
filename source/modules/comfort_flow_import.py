"""Read-only YouTube import; preview before updating the local reference."""
import argparse
import json
import re
import unicodedata
import sqlite3
from pathlib import Path
import playlist_matcher as matcher
from youtube_auth import connect, playlists, atomic

ROOT = Path(__file__).resolve().parents[1]
NAME = 'Comfort Flow'

_original_clean = matcher.clean_youtube_title
def clean_title(title):
    title = unicodedata.normalize('NFKC', title or '')
    title = re.sub(r'\s*\|\s*SYNCIF\s*$', '', title, flags=re.IGNORECASE)
    return _original_clean(title)

matcher.clean_youtube_title = clean_title


def collect(api):
    matches = [p for p in playlists(api) if p['title'].strip().casefold() == NAME.casefold()]
    if len(matches) != 1:
        raise ValueError(f'Expected one Comfort Flow playlist; found {len(matches)}')
    pid = matches[0]['id']
    items = []
    page = None
    while True:
        response = api.playlistItems().list(part='snippet', playlistId=pid, maxResults=50, pageToken=page).execute()
        items.extend(response.get('items', []))
        page = response.get('nextPageToken')
        if not page:
            break
    entries = [{'id': s['resourceId']['videoId'], 'title': s['title']} for s in sorted((i['snippet'] for i in items), key=lambda s:s['position'])]
    if not entries:
        raise ValueError('Playlist is empty')
    return {'id':pid, 'title':NAME, 'webpage_url':'https://www.youtube.com/playlist?list='+pid, 'entries':entries}


def preview(data, conn):
    conn.row_factory = sqlite3.Row
    songs = matcher.load_library(conn)
    index = matcher.build_title_index(songs)
    lookup = {s['id']:s for s in songs}
    rows = []
    for pos, entry in enumerate(data['entries'], 1):
        sid, method, score, status, candidates = matcher.find_match(entry['title'], songs, index)
        rows.append(dict(position=pos, youtube_video_id=entry['id'], youtube_title=entry['title'], song_id=sid, local_title=lookup.get(sid,{}).get('title'), local_status=lookup.get(sid,{}).get('status'), match_method=method, match_score=score, match_status=status, candidates=candidates))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Import exact matches into local reference database')
    args = parser.parse_args()
    _, api, _ = connect()
    data = collect(api)
    with sqlite3.connect(matcher.DB_PATH.as_uri()+'?mode=ro', uri=True) as conn:
        rows = preview(data, conn)
    report = {'playlist_id':data['id'], 'playlist_name':NAME, 'total_tracks':len(rows), 'matched':sum(r['match_status']=='matched' for r in rows), 'unique_matched_songs':len({r['song_id'] for r in rows if r['song_id']}), 'tracks':rows}
    atomic(ROOT/'playlists/comfort_flow_preview.json', report)
    for r in rows:
        print(f"{r['position']:02d} [{r['match_status']}] {r['youtube_title']} -> {r['local_title'] or '-'}")
    print(f"Matched {report['matched']}/{len(rows)}; unique songs: {report['unique_matched_songs']}")
    if not args.apply:
        print('Preview only; reference database unchanged.')
        return
    if any(r['match_status']!='matched' or r['local_status']=='review' for r in rows):
        raise ValueError('Unresolved matches or local versions; import blocked pending review')
    with sqlite3.connect(matcher.DB_PATH) as conn:
        conflicts = conn.execute('SELECT playlist_id,name FROM reference_playlists WHERE lower(name)=lower(?) OR playlist_id=?',(NAME,data['id'])).fetchall()
        if any(pid!=data['id'] or name.casefold()!=NAME.casefold() for pid,name in conflicts):
            raise ValueError('Existing reference conflicts; import blocked')
    atomic(ROOT/'playlists/comfort_flow_youtube.json', data)
    matcher.INPUT_PATH = ROOT/'playlists/comfort_flow_youtube.json'
    matcher.OUTPUT_PATH = ROOT/'playlists/comfort_flow_matched.json'
    matcher.LOG_PATH = ROOT/'logs/comfort_flow_matching.json'
    matcher.LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    matcher.main()

if __name__ == '__main__':
    main()
