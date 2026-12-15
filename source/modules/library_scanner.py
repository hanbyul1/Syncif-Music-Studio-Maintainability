from audio_selection import choose
import json
import re
import sqlite3
import hashlib
import unicodedata
from pathlib import Path
from datetime import datetime, timezone
from collections import Counter

PROJECT_ROOT = Path(__file__).resolve().parents[1]

with open(PROJECT_ROOT / "config/settings.json", encoding="utf-8") as f:
    CONFIG = json.load(f)

LIBRARY_ROOT = Path(CONFIG["library"]["root"]).expanduser()
DB_PATH = PROJECT_ROOT / CONFIG["database"]["path"]

AUDIO_PRIORITY = CONFIG["library"]["audio_priority"]

FILE_RULES = {
    "creation_record": "_creation_record.txt",
    "lyrics": "_lyrics.txt",
    "youtube_description": "_youtube_description.txt",
    "youtube_image": "_youtube_1920x1080.png",
    "cover_image": "_cover_3000x3000.png",
    "reel_image": "_reel_1080x1920.png"
}


def normalize(text):
    return unicodedata.normalize("NFC", text)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def initialize_database(conn):
    conn.execute("PRAGMA foreign_keys = ON")

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS songs (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            folder_path TEXT UNIQUE NOT NULL,
            fingerprint TEXT,
            status TEXT,
            first_seen TEXT,
            last_updated TEXT
        );

        CREATE TABLE IF NOT EXISTS song_files (
            song_id TEXT NOT NULL,
            file_type TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_size INTEGER,
            modified_ns INTEGER,
            PRIMARY KEY (song_id, file_type),
            FOREIGN KEY (song_id) REFERENCES songs(id)
        );

        CREATE TABLE IF NOT EXISTS scan_issues (
            song_id TEXT NOT NULL,
            issue TEXT NOT NULL,
            FOREIGN KEY (song_id) REFERENCES songs(id)
        );
    """)



EXCLUDED_FOLDERS = {
    "background",
    "channel branding"
}


def canonical(text):
    text = normalize(text).casefold()
    return re.sub(r"[\W_]+", "", text)


def is_old_or_demo(path):
    name = normalize(path.stem).casefold()

    return bool(re.search(
        r"(?:^|[\s_-])(?:old|demo|draft|backup)(?:$|[\s_-])",
        name
    ))


def metadata_rank(path, folder, suffix):
    stem = canonical(path.stem)
    title = canonical(folder.name)
    label = canonical(Path(suffix).stem)

    exact = stem == title + label

    return (
        not exact,
        len(path.stem),
        canonical(path.name)
    )


def inspect_folder(folder):
    files = sorted(
        [
            p for p in folder.iterdir()
            if p.is_file() and not p.name.startswith(".")
        ],
        key=lambda p: canonical(p.name)
    )

    selected = {}
    issues = []

    if canonical(folder.name) in {
        canonical(name) for name in EXCLUDED_FOLDERS
    }:
        return selected, ["Excluded non-song folder"]

    audio = choose(files)
    if audio is not None:
        selected["audio"] = audio

    for file_type, suffix in FILE_RULES.items():
        expected = canonical(suffix)

        candidates = [
            p for p in files
            if canonical(p.name).endswith(expected)
            and p.suffix.lower() == Path(suffix).suffix.lower()
            and not is_old_or_demo(p)
        ]

        if candidates:
            candidates.sort(
                key=lambda p: metadata_rank(
                    p, folder, suffix
                )
            )

            selected[file_type] = candidates[0]

            if len(candidates) > 1:
                issues.append(
                    f"Multiple {file_type} candidates: "
                    + ", ".join(p.name for p in candidates)
                )

    if "audio" not in selected:
        issues.append("Missing audio")

    for file_type in [
        "creation_record",
        "lyrics",
        "youtube_description"
    ]:
        if file_type not in selected:
            issues.append(f"Missing optional {file_type}")

    if "youtube_image" in selected:
        selected["video_image"] = selected["youtube_image"]

    elif "cover_image" in selected:
        selected["video_image"] = selected["cover_image"]
        issues.append("Using square cover as video image")

    else:
        issues.append("Missing video image")

    return selected, issues


def calculate_fingerprint(selected, issues):
    records = []

    for file_type, path in sorted(selected.items()):
        stat = path.stat()

        records.append([
            file_type,
            str(path),
            stat.st_size,
            stat.st_mtime_ns
        ])

    payload = json.dumps(
        [records, sorted(issues)],
        ensure_ascii=False
    )

    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def scan_library():
    if not LIBRARY_ROOT.is_dir():
        raise FileNotFoundError(LIBRARY_ROOT)

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(DB_PATH)
    initialize_database(conn)

    folders = sorted(
        [
            p for p in LIBRARY_ROOT.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        ],
        key=lambda p: normalize(p.name).casefold()
    )

    counts = Counter()
    missing_counts = Counter()
    seen_ids = set()
    report = []

    print("=" * 60)
    print("SYNCIF MUSIC STUDIO — LIBRARY SCANNER")
    print("=" * 60)
    print(f"Library: {LIBRARY_ROOT}")
    print(f"Folders: {len(folders)}")
    print()

    for folder in folders:
        title = normalize(folder.name)

        song_id = hashlib.sha256(
            str(folder).encode("utf-8")
        ).hexdigest()

        seen_ids.add(song_id)

        selected, issues = inspect_folder(folder)
        fingerprint = calculate_fingerprint(selected, issues)

        previous = conn.execute(
            """
            SELECT fingerprint, status FROM songs
            WHERE id = ?
            """,
            (song_id,)
        ).fetchone()

        if previous is None:
            action = "new"
        elif previous[0] != fingerprint or previous[1] in ("missing", "complete"):
            action = "updated"
        else:
            action = "unchanged"

        counts[action] += 1

        if "Excluded non-song folder" in issues:
            status = "excluded"
        elif "audio" not in selected:
            status = "unavailable"
        elif "video_image" not in selected:
            status = "audio_ready"
        elif any(
            issue.startswith(("Audio version review", "Multiple"))
            for issue in issues
        ):
            status = "review"
        else:
            status = "video_ready"

        counts[status] += 1

        for issue in issues:
            if issue.startswith("Missing"):
                missing_counts[issue] += 1

        if action != "unchanged" or previous[1] != status:
            now = utc_now()

            conn.execute("""
                INSERT INTO songs (
                    id, title, folder_path,
                    fingerprint, status,
                    first_seen, last_updated
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    folder_path = excluded.folder_path,
                    fingerprint = excluded.fingerprint,
                    status = excluded.status,
                    last_updated = excluded.last_updated
            """, (
                song_id, title, str(folder),
                fingerprint, status, now, now
            ))

            conn.execute(
                "DELETE FROM song_files WHERE song_id = ?",
                (song_id,)
            )

            conn.execute(
                "DELETE FROM scan_issues WHERE song_id = ?",
                (song_id,)
            )

            for file_type, path in selected.items():
                stat = path.stat()

                conn.execute("""
                    INSERT INTO song_files
                    VALUES (?, ?, ?, ?, ?)
                """, (
                    song_id,
                    file_type,
                    str(path),
                    stat.st_size,
                    stat.st_mtime_ns
                ))

            for issue in issues:
                conn.execute(
                    "INSERT INTO scan_issues VALUES (?, ?)",
                    (song_id, issue)
                )

        report.append({
            "title": title,
            "folder": str(folder),
            "action": action,
            "status": status,
            "files": {
                k: str(v) for k, v in selected.items()
            },
            "issues": issues
        })

        if issues:
            print(f"[REVIEW] {title}")
            for issue in issues:
                print(f"    {issue}")

    # Mark removed folders without deleting database records.
    existing = conn.execute(
        "SELECT id FROM songs WHERE status != 'missing'"
    ).fetchall()

    for (song_id,) in existing:
        if song_id not in seen_ids:
            conn.execute(
                """
                UPDATE songs
                SET status = 'missing', last_updated = ?
                WHERE id = ?
                """,
                (utc_now(), song_id)
            )
            counts["missing_folders"] += 1

    conn.commit()
    conn.close()

    report_path = PROJECT_ROOT / "logs/library_scan.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    with open(report_path, "w", encoding="utf-8") as f:
        json.dump({
            "scanned_at": utc_now(),
            "library": str(LIBRARY_ROOT),
            "summary": dict(counts),
            "missing_files": dict(missing_counts),
            "songs": report
        }, f, ensure_ascii=False, indent=2)

    print()
    print("=" * 60)
    print("SCAN SUMMARY")
    print("=" * 60)
    print(f"Total folders:    {len(folders)}")
    print(f"New songs:        {counts['new']}")
    print(f"Updated songs:    {counts['updated']}")
    print(f"Unchanged songs:  {counts['unchanged']}")
    print(f"Video ready:      {counts['video_ready']}")
    print(f"Audio only ready: {counts['audio_ready']}")
    print(f"Excluded folders: {counts['excluded']}")
    print(f"Unavailable:      {counts['unavailable']}")
    print(f"Review required:  {counts['review']}")
    print(f"Missing folders:  {counts['missing_folders']}")

    if missing_counts:
        print("\nMissing files:")
        for issue, count in missing_counts.items():
            print(f"  {issue}: {count}")

    print(f"\nDatabase: {DB_PATH}")
    print(f"Report:   {report_path}")
    print("=" * 60)


if __name__ == "__main__":
    scan_library()
