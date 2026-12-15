import json
import re
import sqlite3
import unicodedata

from pathlib import Path
from datetime import datetime, timezone
from difflib import SequenceMatcher
from collections import defaultdict

PROJECT_ROOT = Path(__file__).resolve().parents[1]

DB_PATH = PROJECT_ROOT / "database/music_library.sqlite3"

INPUT_PATH = (
    PROJECT_ROOT / "playlists/gentle_flow_youtube.json"
)

OUTPUT_PATH = (
    PROJECT_ROOT / "playlists/gentle_flow_matched.json"
)

LOG_PATH = (
    PROJECT_ROOT / "logs/playlist_matching.json"
)

MATCHER_VERSION = "1.0.0"


def now():
    return datetime.now(timezone.utc).isoformat()


def normalize_title(title):
    title = unicodedata.normalize("NFKC", title or "")
    title = title.casefold()

    return "".join(
        c for c in title
        if c.isalnum()
    )


def clean_youtube_title(title):
    title = unicodedata.normalize("NFKC", title or "")

    title = re.sub(
        r"^\s*syncif\b\s*[-–—:|]?\s*",
        "",
        title,
        flags=re.IGNORECASE
    )

    title = re.sub(
        r"\s*\(?\s*(original|official)\s+audio\s*\)?\s*$",
        "",
        title,
        flags=re.IGNORECASE
    )

    return title.strip()


def initialize_database(conn):

    conn.execute("""
        CREATE TABLE IF NOT EXISTS reference_playlists (
            playlist_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            source TEXT NOT NULL,
            source_url TEXT,
            imported_at TEXT NOT NULL,
            matcher_version TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS reference_playlist_tracks (
            playlist_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            youtube_video_id TEXT,
            youtube_title TEXT,
            youtube_duration REAL,
            song_id TEXT,
            match_method TEXT,
            match_score REAL,
            match_status TEXT NOT NULL,

            PRIMARY KEY (playlist_id, position),

            FOREIGN KEY (playlist_id)
                REFERENCES reference_playlists(playlist_id),

            FOREIGN KEY (song_id)
                REFERENCES songs(id)
        )
    """)

    conn.commit()


def load_library(conn):

    rows = conn.execute("""
        SELECT
            s.id,
            s.title,
            s.status,
            m.title AS metadata_title
        FROM songs s
        LEFT JOIN song_metadata m
            ON s.id = m.song_id
        WHERE s.status NOT IN (
            'excluded',
            'missing',
            'unavailable'
        )
        ORDER BY s.title
    """).fetchall()

    return [dict(row) for row in rows]


def build_title_index(songs):

    index = defaultdict(set)

    for song in songs:

        for title in (
            song["title"],
            song["metadata_title"]
        ):

            if title:

                key = normalize_title(title)

                if key:
                    index[key].add(song["id"])

    return index


def find_match(title, songs, index):

    cleaned = clean_youtube_title(title)
    normalized = normalize_title(cleaned)

    if not normalized:
        return None, "none", 0.0, "unmatched", []

    exact_ids = index.get(normalized, set())

    if len(exact_ids) == 1:

        song_id = next(iter(exact_ids))

        return (
            song_id,
            "normalized_exact",
            1.0,
            "matched",
            []
        )

    if len(exact_ids) > 1:

        candidates = [
            {
                "song_id": song["id"],
                "title": song["title"],
                "score": 1.0
            }
            for song in songs
            if song["id"] in exact_ids
        ]

        return (
            None,
            "ambiguous_exact",
            1.0,
            "review",
            candidates
        )

    candidates = []

    for song in songs:

        titles = [
            song["title"],
            song["metadata_title"]
        ]

        scores = [
            SequenceMatcher(
                None,
                normalized,
                normalize_title(t)
            ).ratio()
            for t in titles
            if t
        ]

        if not scores:
            continue

        candidates.append({
            "song_id": song["id"],
            "title": song["title"],
            "score": round(max(scores), 4)
        })

    candidates.sort(
        key=lambda x: x["score"],
        reverse=True
    )

    top = candidates[:5]

    best_score = top[0]["score"] if top else 0.0

    if best_score >= 0.75:

        return (
            None,
            "fuzzy_candidate",
            best_score,
            "review",
            top
        )

    return (
        None,
        "none",
        best_score,
        "unmatched",
        top
    )


def main():

    data = json.loads(
        INPUT_PATH.read_text(encoding="utf-8")
    )

    playlist_id = data.get("id")
    playlist_name = data.get("title")
    entries = data.get("entries") or []

    if not playlist_id or not entries:
        raise ValueError("Invalid or empty playlist")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    initialize_database(conn)

    songs = load_library(conn)
    song_lookup = {s["id"]: s for s in songs}
    index = build_title_index(songs)

    results = []

    print("=" * 70)
    print("SYNCIF MUSIC STUDIO — PLAYLIST MATCHER")
    print("=" * 70)

    print(f"Playlist:       {playlist_name}")
    print(f"YouTube tracks: {len(entries)}")
    print(f"Local songs:    {len(songs)}")
    print()

    for position, entry in enumerate(entries, 1):

        entry = entry or {}

        title = entry.get("title") or ""

        song_id, method, score, status, candidates = (
            find_match(title, songs, index)
        )

        song = song_lookup.get(song_id, {})

        result = {
            "position": position,
            "youtube_video_id": entry.get("id"),
            "youtube_title": title,
            "cleaned_title": clean_youtube_title(title),
            "youtube_duration": entry.get("duration"),
            "song_id": song_id,
            "local_title": song.get("title"),
            "local_status": song.get("status"),
            "match_method": method,
            "match_score": score,
            "match_status": status,
            "candidates": candidates
        }

        results.append(result)

        if status == "matched":

            print(
                f"[MATCH] {position:02d}. "
                f"{song['title']}"
            )

        else:

            print(
                f"[{status.upper()}] {position:02d}. "
                f"{title}"
            )

            for candidate in candidates[:3]:

                print(
                    f"        {candidate['title']} "
                    f"({candidate['score']:.3f})"
                )

    imported_at = now()

    with conn:

        conn.execute("""
            INSERT INTO reference_playlists (
                playlist_id,
                name,
                source,
                source_url,
                imported_at,
                matcher_version
            )
            VALUES (?, ?, ?, ?, ?, ?)

            ON CONFLICT(playlist_id) DO UPDATE SET
                name = excluded.name,
                source = excluded.source,
                source_url = excluded.source_url,
                imported_at = excluded.imported_at,
                matcher_version = excluded.matcher_version
        """, (
            playlist_id,
            playlist_name or "Unknown",
            "youtube",
            data.get("webpage_url"),
            imported_at,
            MATCHER_VERSION
        ))

        conn.execute("""
            DELETE FROM reference_playlist_tracks
            WHERE playlist_id = ?
        """, (playlist_id,))

        for r in results:

            conn.execute("""
                INSERT INTO reference_playlist_tracks (
                    playlist_id,
                    position,
                    youtube_video_id,
                    youtube_title,
                    youtube_duration,
                    song_id,
                    match_method,
                    match_score,
                    match_status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                playlist_id,
                r["position"],
                r["youtube_video_id"],
                r["youtube_title"],
                r["youtube_duration"],
                r["song_id"],
                r["match_method"],
                r["match_score"],
                r["match_status"]
            ))

    matched = sum(
        r["match_status"] == "matched"
        for r in results
    )

    review = sum(
        r["match_status"] == "review"
        for r in results
    )

    unmatched = sum(
        r["match_status"] == "unmatched"
        for r in results
    )

    unique_songs = len({
        r["song_id"]
        for r in results
        if r["song_id"]
    })

    summary = {
        "playlist_id": playlist_id,
        "playlist_name": playlist_name,
        "matcher_version": MATCHER_VERSION,
        "imported_at": imported_at,
        "total_tracks": len(results),
        "matched": matched,
        "review": review,
        "unmatched": unmatched,
        "unique_matched_songs": unique_songs,
        "matched_local_version_review": sum(
            r["match_status"] == "matched"
            and r["local_status"] == "review"
            for r in results
        )
    }

    OUTPUT_PATH.write_text(
        json.dumps(
            {
                "summary": summary,
                "tracks": results
            },
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    LOG_PATH.write_text(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    conn.close()

    print()
    print("=" * 70)
    print("PLAYLIST MATCHING SUMMARY")
    print("=" * 70)

    print(f"Total tracks:    {len(results)}")
    print(f"Matched:         {matched}")
    print(f"Review required: {review}")
    print(f"Unmatched:       {unmatched}")
    print(f"Unique songs:    {unique_songs}")
    print(
        "Local version review:",
        summary["matched_local_version_review"]
    )
    print()
    print(f"Output: {OUTPUT_PATH}")
    print(f"Log:    {LOG_PATH}")


if __name__ == "__main__":
    main()
