"""Phase 13.2: Studio Trending engine; preview by default."""
import argparse, json, re, time
from datetime import datetime, timezone
from pathlib import Path
from youtube_auth import connect, lock, atomic, CHANNEL

STATE = Path(__file__).resolve().parents[1] / 'data' / 'trending'

def pages(call, key="items"):
    token = None
    while True:
        res = call(token).execute()
        yield from res.get(key, [])
        token = res.get("nextPageToken")
        if not token:
            return


def duration_seconds(value):
    match = re.fullmatch(r"P(?:([0-9]+)D)?T?(?:([0-9]+)H)?(?:([0-9]+)M)?(?:([0-9]+)S)?", value)
    if not match:
        return 0
    d, h, m, s = (int(x or 0) for x in match.groups())
    return d * 86400 + h * 3600 + m * 60 + s


def channel_uploads(youtube):
    result = youtube.channels().list(part="id,contentDetails", mine=True).execute()
    if len(result.get("items", [])) != 1 or result["items"][0]["id"] != CHANNEL:
        raise RuntimeError("로그인한 계정의 YouTube 채널을 찾지 못했습니다.")
    return result["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]


def all_uploaded_ids(youtube, uploads_id):
    for item in pages(lambda t: youtube.playlistItems().list(
        part="contentDetails", playlistId=uploads_id, maxResults=50, pageToken=t)):
        yield item["contentDetails"]["videoId"]


def ranked_videos(youtube, uploads_id, minimum_seconds, limit):
    ids = list(dict.fromkeys(all_uploaded_ids(youtube, uploads_id)))
    results = []
    for start in range(0, len(ids), 50):
        batch = ids[start:start + 50]
        data = youtube.videos().list(part="snippet,contentDetails,statistics,status", id=",".join(batch)).execute()
        if {v["id"] for v in data.get("items", [])} != set(batch):
            raise RuntimeError("Incomplete video response; no changes applied")
        for v in data.get("items", []):
            if v.get("status", {}).get("privacyStatus") != "public":
                continue
            title = v["snippet"]["title"]
            seconds = duration_seconds(v["contentDetails"].get("duration", ""))
            # Shorts, trailers, short clips 제외: 필요하면 --min-seconds 값 변경
            if seconds < minimum_seconds:
                continue
            results.append({
                "id": v["id"], "title": title,
                "views": int(v.get("statistics", {}).get("viewCount", 0)),
                "duration": seconds,
            })
    results.sort(key=lambda v: (-v["views"], v["title"].casefold()))
    return results[:limit]


def find_trending(youtube, title):
    matches = [p for p in pages(lambda t: youtube.playlists().list(
        part="snippet", mine=True, maxResults=50, pageToken=t))
        if p["snippet"]["title"].strip().casefold() == title.casefold()]
    if len(matches) != 1:
        raise RuntimeError(f"'{title}' 플레이리스트 검색 결과 {len(matches)}개입니다. 하나만 있어야 합니다.")
    return matches[0]["id"]


def existing_items(youtube, playlist_id):
    return list(pages(lambda t: youtube.playlistItems().list(
        part="snippet,contentDetails", playlistId=playlist_id, maxResults=50, pageToken=t)))


def insert_item(youtube, playlist_id, video_id, position):
    youtube.playlistItems().insert(part="snippet", body={"snippet": {
        "playlistId": playlist_id, "position": position,
        "resourceId": {"kind": "youtube#video", "videoId": video_id}
    }}).execute()


def delete_item(youtube, playlist_item_id):
    youtube.playlistItems().delete(id=playlist_item_id).execute()


def update_position(youtube, item, playlist_id, position):
    video_id = item["contentDetails"]["videoId"]
    youtube.playlistItems().update(part="snippet", body={
        "id": item["id"],
        "snippet": {"playlistId": playlist_id, "position": position,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id}}
    }).execute()



def synchronize(api, playlist_id, ranked, apply=False, record=None, progress=None):
    report = progress or (lambda message: None)
    report("Reading current Trending playlist")
    target = [v['id'] for v in ranked]
    old = existing_items(api, playlist_id)
    before = [x['contentDetails']['videoId'] for x in old]
    if not target:
        raise RuntimeError('Empty ranking; refusing to modify playlist')
    result = {'before': before, 'target': target, 'added': [v for v in target if v not in before],
              'removed': [v for v in before if v not in target], 'operations': []}
    if record is not None:
        record.update(result)
        result = record
    if not apply:
        return result
    # Re-read authoritative state after each mutation; never assume insert position.
    def read():
        items = existing_items(api, playlist_id)
        result['actual'] = [x['contentDetails']['videoId'] for x in items]
        return items

    def wait_for(predicate):
        for delay in (0, 1, 2, 4, 8):
            if delay:
                report(f"Waiting {delay}s for YouTube confirmation")
                time.sleep(delay)
            items = read()
            if predicate(items):
                return items
        raise RuntimeError('Playlist mutation not verified; inspect history before retry')

    current = old
    for _ in range(3):
        seen = set()
        for item in current:
            vid = item['contentDetails']['videoId']
            if vid not in target or vid in seen:
                delete_item(api, item['id'])
                result['operations'].append(['remove', vid])
                wait_for(lambda items: all(x['id'] != item['id'] for x in items))
            else:
                seen.add(vid)
        for index, vid in enumerate(target):
            report(f"Checking rank {index+1}/{len(target)}")
            current = read()
            ids = result['actual']
            if index < len(ids) and ids[index] == vid:
                continue
            if vid not in ids:
                insert_item(api, playlist_id, vid, index)
                result['operations'].append(['add', vid])
                # YouTube may insert at a different position; correct separately.
                current = wait_for(lambda items: any(x['contentDetails']['videoId'] == vid for x in items))
                ids = result['actual']
            if index >= len(ids) or ids[index] != vid:
                item = current[ids.index(vid)]
                update_position(api, item, playlist_id, index)
                result['operations'].append(['move', vid])
                wait_for(lambda items: len(items) > index and items[index]['contentDetails']['videoId'] == vid)
        current = read()
        if result['actual'] == target:
            return result
    raise RuntimeError('Final playlist verification failed; inspect history')


def run(apply=False, progress=None):
    report = progress or (lambda message: None)
    with lock(STATE / 'run.lock'):
        stamp = datetime.now(timezone.utc).isoformat()
        record = {'time': stamp, 'mode': 'apply' if apply else 'preview'}
        try:
            report("Connecting to SYNCIF YouTube")
            _, api, _ = connect()
            if hasattr(api, "_http"):
                transport = getattr(api._http, "http", api._http)
                if hasattr(transport, "timeout"):
                    transport.timeout = 30
            report("Collecting current video statistics")
            uploads = channel_uploads(api)
            pid = find_trending(api, 'Trending')
            ranked = ranked_videos(api, uploads, 120, 50)
            atomic(STATE / 'preview.json', ranked)
            result = synchronize(api, pid, ranked, apply, record, progress)
            record.update(status='success')
            if apply:
                atomic(STATE / 'last_success.json', record)
            return ranked, record
        except Exception as exc:
            record.update(status='error', error=str(exc))
            raise
        finally:
            atomic(STATE / 'history' / (stamp.replace(':', '-') + '.json'), record)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    ranked, result = run(args.apply, lambda message: print(message, flush=True))
    for i, v in enumerate(ranked, 1):
        print(f"{i:2}. {v['views']:>7,} | {v['title']}")
    print(json.dumps(result, ensure_ascii=False, indent=2))

if __name__ == '__main__':
    main()
