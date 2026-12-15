import argparse
import csv
import json
import math
import random
import sqlite3
import uuid

from pathlib import Path
from datetime import datetime, timezone

import feedback_manager as fm
import playlist_optimizer as optimizer


ROOT = Path(__file__).resolve().parent.parent

SETTINGS = json.loads(
    (ROOT / "config/settings.json").read_text(
        encoding="utf-8"
    )
)

DB_PATH = ROOT / SETTINGS["database"]["path"]

VERSION = "1.2.0"

SELECTION_MODES = (
    "reference",
    "automatic",
    "hybrid",
    "manual"
)

RECOMMENDATION_MODES = (
    "sound",
    "balanced",
    "theme",
    "best"
)

FEEDBACK_BONUS = {
    "favorite": 0.10,
    "approved": 0.03,
    "unreviewed": 0.0
}


def now():
    return datetime.now(timezone.utc).isoformat()


def slugify(text):

    return "_".join(
        "".join(
            c if c.isalnum() else " "
            for c in text.lower()
        ).split()
    )


def format_time(seconds):

    seconds = int(round(seconds))

    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def connect():

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    return conn


def create_tables(conn):

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS generated_playlists (
            generation_id TEXT PRIMARY KEY,
            reference_playlist_id TEXT NOT NULL,
            title TEXT NOT NULL,
            selection_mode TEXT NOT NULL,
            recommendation_mode TEXT NOT NULL,
            recommendation_run_id TEXT NOT NULL,
            target_duration_seconds REAL NOT NULL,
            estimated_duration_seconds REAL NOT NULL,
            track_count INTEGER NOT NULL,
            configuration_json TEXT NOT NULL,
            manifest_json TEXT NOT NULL,
            generator_version TEXT NOT NULL,
            created_at TEXT NOT NULL,

            FOREIGN KEY (reference_playlist_id)
                REFERENCES reference_playlists(playlist_id),

            FOREIGN KEY (recommendation_run_id)
                REFERENCES recommendation_runs_v3(run_id)
        );

        CREATE TABLE IF NOT EXISTS generated_playlist_tracks (
            generation_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            song_id TEXT NOT NULL,
            selection_score REAL,
            feedback_status TEXT NOT NULL,
            is_reference INTEGER NOT NULL,
            duration_seconds REAL NOT NULL,
            track_json TEXT NOT NULL,

            PRIMARY KEY (
                generation_id,
                position
            ),

            UNIQUE (
                generation_id,
                song_id
            ),

            FOREIGN KEY (generation_id)
                REFERENCES generated_playlists(generation_id),

            FOREIGN KEY (song_id)
                REFERENCES songs(id)
        );
    """)

    conn.commit()


def load_recommendation_run(
    conn,
    playlist_id,
    mode,
    run_id=None
):

    rows = conn.execute("""
        SELECT *
        FROM recommendation_runs_v3
        WHERE playlist_id = ?
          AND mode = ?
        ORDER BY calculated_at DESC
    """, (
        playlist_id,
        mode
    )).fetchall()

    for row in rows:

        if run_id and row["run_id"] != run_id:
            continue

        filters = json.loads(
            row["filters_json"]
        )

        verification = json.loads(
            row["verification_json"]
        )

        if verification.get("status") != "passed":
            continue

        if not filters.get("include_references"):
            continue

        if filters.get("language") != "all":
            continue

        if not filters.get("ready_only"):
            continue

        if filters.get("min_score", 0) != 0:
            continue

        if filters.get("min_duration", 0) != 0:
            continue

        if filters.get("max_duration") is not None:
            continue

        return dict(row)

    raise ValueError(
        "No suitable verified recommendation run found. "
        "Run recommendation_engine_v3.py with "
        "--include-references --ready-only."
    )


def matches_language(row, language):

    if language == "all":
        return True

    value = str(
        row.get("language") or ""
    ).casefold()

    if language == "english":
        return "english" in value

    if language == "korean":
        return "korean" in value

    if language == "instrumental":
        return row.get("is_instrumental") == 1

    return False


def load_candidates(
    conn,
    run,
    playlist_id,
    language,
    min_score
):

    feedback = fm.get_feedback(
        conn,
        playlist_id
    )

    references = {
        row[0]
        for row in conn.execute("""
            SELECT DISTINCT song_id
            FROM reference_playlist_tracks
            WHERE playlist_id = ?
              AND match_status = 'matched'
              AND song_id IS NOT NULL
        """, (playlist_id,))
    }

    records = conn.execute("""
        SELECT
            r.result_json,
            s.status AS current_status,
            s.title AS current_title,
            a.duration_seconds AS current_duration,
            a.audio_path AS analyzed_audio_path,
            af.file_path AS current_audio_path,
            af.file_size AS audio_size,
            af.modified_ns AS audio_modified,
            im.file_path AS current_image_path,
            im.file_size AS image_size,
            im.modified_ns AS image_modified

        FROM recommendation_results_v3 r

        JOIN songs s
            ON s.id = r.song_id

        JOIN audio_features a
            ON a.song_id = r.song_id

        JOIN song_files af
            ON af.song_id = r.song_id
            AND af.file_type = 'audio'

        JOIN song_files im
            ON im.song_id = r.song_id
            AND im.file_type = 'video_image'

        WHERE r.run_id = ?
          AND a.status = 'complete'
    """, (run["run_id"],)).fetchall()

    candidates = []
    exclusions = {}

    def exclude(reason):
        exclusions[reason] = (
            exclusions.get(reason, 0) + 1
        )

    for record in records:

        row = json.loads(
            record["result_json"]
        )

        song_id = row["song_id"]

        if record["current_status"] != "video_ready":
            exclude("not_video_ready")
            continue

        if not matches_language(row, language):
            exclude("language")
            continue

        status = feedback.get(
            song_id, {}
        ).get(
            "status", "unreviewed"
        )

        if status == "rejected":
            exclude("rejected")
            continue

        score = row.get("similarity_score")

        if score is None or not math.isfinite(score):
            exclude("invalid_score")
            continue

        if (
            score < min_score
            and status not in (
                "favorite", "approved"
            )
        ):
            exclude("minimum_score")
            continue

        duration = record["current_duration"]

        if (
            duration is None
            or not math.isfinite(duration)
            or duration <= 0
        ):
            exclude("invalid_duration")
            continue

        if (
            record["analyzed_audio_path"]
            != record["current_audio_path"]
            or row.get("audio_path")
            != record["current_audio_path"]
            or abs(
                row["duration_seconds"] - duration
            ) > 0.01
        ):
            exclude("stale_recommendation")
            continue

        audio_path = Path(
            record["current_audio_path"]
        )

        image_path = Path(
            record["current_image_path"]
        )

        try:

            audio_stat = audio_path.stat()
            image_stat = image_path.stat()

        except OSError:

            exclude("missing_source_file")
            continue

        if (
            not audio_path.is_file()
            or not image_path.is_file()
            or audio_stat.st_size
                != record["audio_size"]
            or audio_stat.st_mtime_ns
                != record["audio_modified"]
            or image_stat.st_size
                != record["image_size"]
            or image_stat.st_mtime_ns
                != record["image_modified"]
        ):
            exclude("source_file_changed")
            continue

        row.update({
            "title": record["current_title"],
            "local_status": record["current_status"],
            "duration_seconds": float(duration),
            "audio_path": str(audio_path),
            "image_path": str(image_path),
            "audio_size": audio_stat.st_size,
            "audio_modified_ns": audio_stat.st_mtime_ns,
            "image_size": image_stat.st_size,
            "image_modified_ns": image_stat.st_mtime_ns,
            "is_reference": song_id in references,
            "feedback_status": status,
            "selection_score": (
                score + FEEDBACK_BONUS[status]
            )
        })

        candidates.append(row)

    return candidates, exclusions


def estimated_duration(tracks, crossfade):

    if not tracks:
        return 0.0

    return (
        sum(
            row["duration_seconds"]
            for row in tracks
        )
        - crossfade * (len(tracks) - 1)
    )


def select_manual(candidates, titles):

    selected = []

    for title in titles:

        matches = [
            row for row in candidates
            if (
                row["song_id"] == title
                or fm.normalize(row["title"])
                == fm.normalize(title)
            )
        ]

        if len(matches) != 1:

            raise ValueError(
                "Manual selection unavailable "
                f"or ambiguous: {title}"
            )

        row = matches[0]

        if any(
            item["song_id"] == row["song_id"]
            for item in selected
        ):
            raise ValueError(
                f"Duplicate song: {title}"
            )

        selected.append(row)

    if not selected:
        raise ValueError(
            "Manual mode requires --song."
        )

    return selected


def selection_utility(
    row,
    selected,
    mode,
    reference_ratio,
    rng,
    variation
):

    score = row["selection_score"]

    if mode == "hybrid":

        reference_count = sum(
            item["is_reference"]
            for item in selected
        )

        projected_count = len(selected) + 1

        projected_references = (
            reference_count
            + int(row["is_reference"])
        )

        expected = (
            projected_count
            * reference_ratio
        )

        imbalance = abs(
            projected_references - expected
        )

        score -= 0.08 * imbalance

    score += rng.uniform(
        -variation,
        variation
    )

    return score


def select_tracks(
    candidates,
    target,
    crossfade,
    mode,
    reference_ratio,
    seed,
    variation
):

    if mode == "reference":

        candidates = [
            row for row in candidates
            if row["is_reference"]
        ]

    elif mode == "automatic":

        candidates = [
            row for row in candidates
            if not row["is_reference"]
        ]

    if not candidates:
        raise ValueError(
            "No eligible candidates."
        )

    rng = random.Random(seed)

    remaining = list(candidates)
    selected = []

    while remaining:

        current = estimated_duration(
            selected,
            crossfade
        )

        if current >= target:
            break

        ranked = sorted(
            remaining,
            key=lambda row: (
                selection_utility(
                    row,
                    selected,
                    mode,
                    reference_ratio,
                    rng,
                    variation
                )
            ),
            reverse=True
        )

        best = ranked[0]

        projected = (
            current
            + best["duration_seconds"]
            - (crossfade if selected else 0)
        )

        if projected > target:

            alternatives = sorted(
                remaining,
                key=lambda row: (
                    abs(
                        target - (
                            current
                            + row["duration_seconds"]
                            - (
                                crossfade
                                if selected else 0
                            )
                        )
                    ),
                    -row["selection_score"]
                )
            )

            best = alternatives[0]

            projected = (
                current
                + best["duration_seconds"]
                - (
                    crossfade
                    if selected else 0
                )
            )

            if (
                selected
                and abs(target - current)
                <= abs(target - projected)
            ):
                break

        selected.append(best)

        remaining = [
            row for row in remaining
            if row["song_id"] != best["song_id"]
        ]

    return selected


def build_manifest(
    playlist,
    run,
    selected,
    args,
    exclusions
):

    generation_id = uuid.uuid4().hex

    crossfade = args.crossfade

    duration = estimated_duration(
        selected,
        crossfade
    )

    reference_count = sum(
        row["is_reference"]
        for row in selected
    )

    tracks = []
    cursor = 0.0

    for position, row in enumerate(
        selected,
        start=1
    ):

        start = cursor

        end = (
            start
            + row["duration_seconds"]
        )

        tracks.append({
            **row,
            "position": position,
            "start_seconds": round(start, 6),
            "end_seconds": round(end, 6),
            "crossfade_in_seconds": (
                crossfade if position > 1 else 0
            ),
            "crossfade_out_seconds": (
                crossfade
                if position < len(selected)
                else 0
            )
        })

        cursor = end - crossfade

    return {
        "generation_id": generation_id,
        "generator_version": VERSION,
        "created_at": now(),
        "title": args.title,
        "artist": "SYNCIF",
        "reference_playlist_id": playlist["playlist_id"],
        "reference_playlist_name": playlist["name"],
        "recommendation_run_id": run["run_id"],
        "data_fingerprint": run["data_fingerprint"],
        "selection_mode": args.selection,
        "recommendation_mode": args.mode,
        "target_duration_seconds": args.minutes * 60,
        "estimated_duration_seconds": round(duration, 6),
        "duration_difference_seconds": round(
            duration - args.minutes * 60, 6
        ),
        "crossfade_seconds": crossfade,
        "track_count": len(tracks),
        "reference_count": reference_count,
        "new_track_count": len(tracks) - reference_count,
        "actual_reference_ratio": (
            reference_count / len(tracks)
        ),
        "ordering_status": (
            "manual"
            if args.selection == "manual"
            else "provisional"
        ),
        "configuration": {
            "reference_ratio": args.reference_ratio,
            "language": args.language,
            "minimum_score": args.min_score,
            "seed": args.seed,
            "variation": args.variation,
            "sample_rate": SETTINGS["production"]["sample_rate"],
            "audio_channels": SETTINGS["production"]["audio_channels"],
            "video_width": SETTINGS["production"]["video_width"],
            "video_height": SETTINGS["production"]["video_height"],
            "video_fps": SETTINGS["production"]["video_fps"]
        },
        "exclusions": exclusions,
        "tracks": tracks
    }


def validate_manifest(manifest):

    tracks = manifest["tracks"]

    if not tracks:
        raise ValueError("Empty playlist.")

    ids = [
        row["song_id"]
        for row in tracks
    ]

    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate song IDs.")

    crossfade = manifest["crossfade_seconds"]

    for index, row in enumerate(tracks):

        if row["feedback_status"] == "rejected":
            raise ValueError("Rejected song included.")

        if row["local_status"] != "video_ready":
            raise ValueError("Unready song included.")

        if row["duration_seconds"] <= 2 * crossfade:
            raise ValueError(
                "Crossfade too long for song."
            )

        if index > 0:

            expected = (
                tracks[index - 1]["end_seconds"]
                - crossfade
            )

            if abs(
                expected - row["start_seconds"]
            ) > 0.00001:
                raise ValueError(
                    "Invalid track timeline."
                )

    if abs(
        tracks[-1]["end_seconds"]
        - manifest["estimated_duration_seconds"]
    ) > 0.00001:
        raise ValueError(
            "Invalid total duration."
        )

    if manifest["selection_mode"] == "reference":

        if not all(
            row["is_reference"]
            for row in tracks
        ):
            raise ValueError(
                "Non-reference song included."
            )

    if manifest["selection_mode"] == "automatic":

        if any(
            row["is_reference"]
            for row in tracks
        ):
            raise ValueError(
                "Reference song included."
            )


def save_database(conn, manifest):

    with conn:

        conn.execute("""
            INSERT INTO generated_playlists (
                generation_id,
                reference_playlist_id,
                title,
                selection_mode,
                recommendation_mode,
                recommendation_run_id,
                target_duration_seconds,
                estimated_duration_seconds,
                track_count,
                configuration_json,
                manifest_json,
                generator_version,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            manifest["generation_id"],
            manifest["reference_playlist_id"],
            manifest["title"],
            manifest["selection_mode"],
            manifest["recommendation_mode"],
            manifest["recommendation_run_id"],
            manifest["target_duration_seconds"],
            manifest["estimated_duration_seconds"],
            manifest["track_count"],
            json.dumps(manifest["configuration"]),
            json.dumps(
                manifest,
                ensure_ascii=False
            ),
            VERSION,
            manifest["created_at"]
        ))

        conn.executemany("""
            INSERT INTO generated_playlist_tracks (
                generation_id,
                position,
                song_id,
                selection_score,
                feedback_status,
                is_reference,
                duration_seconds,
                track_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, [
            (
                manifest["generation_id"],
                row["position"],
                row["song_id"],
                row["selection_score"],
                row["feedback_status"],
                int(row["is_reference"]),
                row["duration_seconds"],
                json.dumps(
                    row,
                    ensure_ascii=False
                )
            )
            for row in manifest["tracks"]
        ])


def save_exports(manifest):

    directory = ROOT / "playlists" / "generated"

    directory.mkdir(
        parents=True,
        exist_ok=True
    )

    stem = (
        slugify(manifest["title"])
        + "_"
        + manifest["generation_id"][:8]
    )

    json_path = directory / f"{stem}.json"
    csv_path = directory / f"{stem}.csv"

    json_path.write_text(
        json.dumps(
            manifest,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    fields = [
        "position",
        "song_id",
        "title",
        "is_reference",
        "feedback_status",
        "similarity_score",
        "selection_score",
        "duration_seconds",
        "start_seconds",
        "end_seconds",
        "audio_path",
        "image_path"
    ]

    with csv_path.open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=fields,
            extrasaction="ignore"
        )

        writer.writeheader()
        writer.writerows(manifest["tracks"])

    return json_path, csv_path


def print_manifest(manifest):

    print()
    print("=" * 76)
    print("GENERATED PLAYLIST")
    print("=" * 76)

    for row in manifest["tracks"]:

        source = (
            "REF"
            if row["is_reference"]
            else "NEW"
        )

        print(
            f"{row['position']:3d}. "
            f"[{source}] "
            f"{row['title']}"
        )

        print(
            f"     "
            f"{format_time(row['start_seconds'])}"
            f" - "
            f"{format_time(row['end_seconds'])}"
            f" | Score: "
            f"{row['similarity_score'] * 100:.1f}"
            f" | {row['feedback_status']}"
        )

    print()
    print("=" * 76)
    print("PLAYLIST SUMMARY")
    print("=" * 76)

    print("Title:          ", manifest["title"])
    print("Selection:      ", manifest["selection_mode"])
    print("Recommendation: ", manifest["recommendation_mode"])
    print("Tracks:         ", manifest["track_count"])
    print("Reference:      ", manifest["reference_count"])
    print("New:            ", manifest["new_track_count"])

    print(
        "Reference ratio:",
        f"{manifest['actual_reference_ratio']:.1%}"
    )

    print(
        "Target:         ",
        format_time(
            manifest["target_duration_seconds"]
        )
    )

    print(
        "Estimated:      ",
        format_time(
            manifest["estimated_duration_seconds"]
        )
    )

    print(
        "Difference:     ",
        f"{manifest['duration_difference_seconds']:+.2f}s"
    )

    print("Crossfade:      ", manifest["crossfade_seconds"])
    print("Ordering:       ", manifest["ordering_status"])
    print("Exclusions:     ", manifest["exclusions"])


def main():

    parser = argparse.ArgumentParser(
        description="SYNCIF Playlist Generator"
    )

    parser.add_argument(
        "--playlist",
        default="Gentle Flow"
    )

    parser.add_argument(
        "--title",
        default="Gentle Flow — Volume 1"
    )

    parser.add_argument(
        "--selection",
        choices=SELECTION_MODES,
        default="hybrid"
    )

    parser.add_argument(
        "--mode",
        choices=RECOMMENDATION_MODES,
        default="sound"
    )

    parser.add_argument(
        "--minutes",
        type=float,
        default=60
    )

    parser.add_argument(
        "--reference-ratio",
        type=float,
        default=0.70
    )

    parser.add_argument(
        "--crossfade",
        type=float,
        default=3.0
    )

    parser.add_argument(
        "--language",
        choices=(
            "all",
            "english",
            "korean",
            "instrumental"
        ),
        default="all"
    )

    parser.add_argument(
        "--min-score",
        type=float,
        default=None
    )

    parser.add_argument(
        "--seed",
        type=int,
        default=42
    )

    parser.add_argument(
        "--variation",
        type=float,
        default=0.01
    )

    parser.add_argument(
        "--song",
        action="append",
        default=[]
    )

    parser.add_argument(
        "--run-id",
        default=None
    )

    parser.add_argument(
        "--dry-run",
        action="store_true"
    )

    parser.add_argument(
        "--duration-tolerance",
        type=float,
        default=0.02
    )

    parser.add_argument("--exclude-ids-file", type=Path)
    args = parser.parse_args()

    if args.min_score is None:

        args.min_score = (
            0.0
            if args.selection == "manual"
            else optimizer.DEFAULT_MINIMUM_SCORES[
                args.mode
            ]
        )

    if (
        not math.isfinite(args.duration_tolerance)
        or not 0 <= args.duration_tolerance < 1
    ):
        parser.error("Invalid duration tolerance.")

    for value in (
        args.minutes,
        args.reference_ratio,
        args.crossfade,
        args.min_score,
        args.variation
    ):

        if not math.isfinite(value):
            parser.error("Non-finite numeric argument.")

    if args.minutes <= 0:
        parser.error("Duration must be positive.")

    if not 0 <= args.reference_ratio <= 1:
        parser.error("Invalid reference ratio.")

    if not 0 <= args.min_score <= 1:
        parser.error("Invalid minimum score.")

    if not 0 <= args.crossfade <= 15:
        parser.error("Crossfade must be 0–15 seconds.")

    if not 0 <= args.variation <= 0.1:
        parser.error("Variation must be 0–0.1.")

    conn = connect()

    try:

        playlist = fm.resolve_playlist(
            conn,
            args.playlist
        )

        run = load_recommendation_run(
            conn,
            playlist["playlist_id"],
            args.mode,
            args.run_id
        )

        candidates, exclusions = load_candidates(
            conn,
            run,
            playlist["playlist_id"],
            args.language,
            args.min_score
        )

        if args.exclude_ids_file:
            ids = json.loads(args.exclude_ids_file.read_text(encoding="utf-8"))
            if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
                raise ValueError("Invalid exclusion list")
            excluded = set(ids)
            before = len(candidates)
            candidates = [r for r in candidates if r["song_id"] not in excluded]
            exclusions["previous_productions"] = before - len(candidates)

        print("=" * 76)
        print("SYNCIF — PLAYLIST GENERATOR")
        print("=" * 76)

        print("Version:   ", VERSION)
        print("Playlist:  ", playlist["name"])
        print("Run ID:    ", run["run_id"])
        print("Candidates:", len(candidates))

        optimization_report = None

        if args.selection == "manual":

            selected = select_manual(
                candidates,
                args.song
            )

        else:

            selected, optimization_report = optimizer.optimize(
                candidates=candidates,
                target=args.minutes * 60,
                crossfade=args.crossfade,
                mode=args.selection,
                reference_ratio=args.reference_ratio,
                seed=args.seed,
                variation=args.variation,
                tolerance=args.duration_tolerance,
                minimum_score=args.min_score
            )

        if not selected:
            raise ValueError(
                "No songs selected."
            )

        manifest = build_manifest(
            playlist,
            run,
            selected,
            args,
            exclusions
        )

        manifest["configuration"]["duration_tolerance"] = (
            args.duration_tolerance
        )

        manifest["optimization"] = optimization_report

        validate_manifest(manifest)

        if args.selection != "manual":

            target = manifest["target_duration_seconds"]
            actual = manifest["estimated_duration_seconds"]

            if abs(actual - target) > (
                target * args.duration_tolerance + 0.001
            ):
                raise ValueError(
                    "Duration constraint violated."
                )

            if args.selection == "hybrid":

                expected = optimizer.reference_target(
                    manifest["track_count"],
                    args.reference_ratio
                )

                if manifest["reference_count"] != expected:
                    raise ValueError(
                        "Reference ratio constraint violated."
                    )

            if any(
                row["similarity_score"] < args.min_score
                for row in manifest["tracks"]
            ):
                raise ValueError(
                    "Minimum similarity constraint violated."
                )

        print_manifest(manifest)

        print()
        print("Manifest validation: PASSED")

        if args.dry_run:

            print("Dry run: no playlist saved.")

        else:

            create_tables(conn)

            json_path, csv_path = save_exports(
                manifest
            )

            save_database(conn, manifest)

            print("Generation ID:", manifest["generation_id"])
            print("JSON:", json_path)
            print("CSV: ", csv_path)

        print()
        print("=" * 76)
        print("PLAYLIST GENERATION COMPLETE")
        print("=" * 76)

    except ValueError as exc:

        parser.exit(
            1,
            f"Error: {exc}\n"
        )

    finally:

        conn.close()


if __name__ == "__main__":
    main()
