import argparse
import csv
import json
import re
import sqlite3
import unicodedata
import uuid

from datetime import datetime, timezone
from pathlib import Path

import numpy as np

import similarity_engine_v2 as v2
import recommendation_validator_v2 as validator


ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "database/music_library.sqlite3"
CACHE_PATH = ROOT / "cache/similarity_matrices_v2.npz"
VALIDATION_PATH = ROOT / "logs/recommendation_validation_v2.json"

ENGINE_VERSION = "3.0.0"

COMPONENTS = (
    "acoustic",
    "clap_full",
    "clap_core",
    "clap_segment",
    "style",
    "content"
)

MODES = {
    "sound": {
        "weight_name": "C01_Acoustic_CLAP_Core",
        "neighbors": 5,
        "use_tempo": True,
        "normalization": "raw",
        "missing_policy": "available"
    },
    "balanced": {
        "weight_name": "D04_Core_Content_Equal",
        "neighbors": 3,
        "use_tempo": False,
        "normalization": "raw",
        "missing_policy": "neutral"
    },
    "theme": {
        "weight_name": "E05_Audio30_Content70",
        "neighbors": 3,
        "use_tempo": False,
        "normalization": "raw",
        "missing_policy": "neutral"
    },
    "best": {
        "weight_name": "D04_Core_Content_Equal",
        "neighbors": 1,
        "use_tempo": False,
        "normalization": "raw",
        "missing_policy": "neutral"
    }
}


def now():
    return datetime.now(timezone.utc).isoformat()


def slugify(text):
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"[^\w]+", "_", text.lower())
    return text.strip("_") or "playlist"


def finite_float(value):
    if value is None:
        return None

    value = float(value)

    return value if np.isfinite(value) else None


def load_configuration(args):
    mode = args.mode

    if mode == "custom":
        if not args.weights:
            raise ValueError(
                "Custom mode requires --weights."
            )

        supplied = json.loads(args.weights)

        unknown = set(supplied) - set(COMPONENTS)

        if unknown:
            raise ValueError(
                f"Unknown components: {unknown}"
            )

        weights = {
            name: float(supplied.get(name, 0))
            for name in COMPONENTS
        }

        config = {
            "weight_name": "custom",
            "neighbors": 5,
            "use_tempo": True,
            "normalization": "raw",
            "missing_policy": "available"
        }

    else:
        config = dict(MODES[mode])

        weights = dict(
            validator.WEIGHT_CONFIGURATIONS[
                config["weight_name"]
            ]
        )

    if any(
        not np.isfinite(w) or w < 0
        for w in weights.values()
    ):
        raise ValueError("Invalid weights.")

    total = sum(weights.values())

    if total <= 0:
        raise ValueError(
            "At least one positive weight is required."
        )

    config["weights"] = {
        name: value / total
        for name, value in weights.items()
    }

    if args.neighbors is not None:
        config["neighbors"] = args.neighbors

    if args.normalization is not None:
        config["normalization"] = args.normalization

    if args.missing_policy is not None:
        config["missing_policy"] = args.missing_policy

    if args.tempo is not None:
        config["use_tempo"] = args.tempo

    config["mode"] = mode

    return config


def load_cache():
    if not CACHE_PATH.exists():
        raise RuntimeError(
            "Similarity matrix cache not found. "
            "Run similarity_engine_v2.py first."
        )

    with np.load(
        CACHE_PATH,
        allow_pickle=False
    ) as data:

        fingerprint = str(
            data["fingerprint"].item()
        )

        song_ids = [
            str(x) for x in data["song_ids"]
        ]

        matrices = {
            name: np.asarray(
                data[name],
                dtype=np.float64
            )
            for name in (
                *COMPONENTS,
                "acoustic_no_tempo"
            )
        }

    n = len(song_ids)

    if len(set(song_ids)) != n:
        raise RuntimeError(
            "Duplicate song IDs in matrix cache."
        )

    for name, matrix in matrices.items():
        if matrix.shape != (n, n):
            raise RuntimeError(
                f"Invalid matrix shape: {name}"
            )

    return fingerprint, song_ids, matrices


def load_library(conn):
    rows = conn.execute("""
        SELECT
            s.id AS song_id,
            s.title,
            s.folder_path,
            s.status AS local_status,
            m.language,
            m.vocal_gender,
            m.is_instrumental,
            m.prompt_bpm,
            a.duration_seconds,
            a.tempo_bpm,
            a.integrated_lufs,
            a.percussive_energy_ratio,
            c.internal_consistency,
            c.core_consistency,

            (
                SELECT file_path
                FROM song_files f
                WHERE f.song_id = s.id
                AND f.file_type = 'audio'
            ) AS audio_path,

            (
                SELECT file_path
                FROM song_files f
                WHERE f.song_id = s.id
                AND f.file_type = 'video_image'
            ) AS image_path

        FROM songs s

        JOIN audio_features a
            ON a.song_id = s.id

        JOIN clap_embeddings c
            ON c.song_id = s.id

        LEFT JOIN song_metadata m
            ON m.song_id = s.id

        WHERE a.status = 'complete'
        AND c.status = 'complete'

        AND s.status NOT IN (
            'excluded',
            'missing',
            'unavailable'
        )
    """).fetchall()

    return {
        row["song_id"]: dict(row)
        for row in rows
    }


def load_reference(conn, playlist_name):
    playlists = conn.execute("""
        SELECT playlist_id, name
        FROM reference_playlists
        WHERE lower(name) = lower(?)
    """, (playlist_name,)).fetchall()

    if len(playlists) != 1:
        raise RuntimeError(
            f"Playlist not uniquely found: {playlist_name}"
        )

    playlist = playlists[0]

    tracks = conn.execute("""
        SELECT song_id
        FROM reference_playlist_tracks
        WHERE playlist_id = ?
        AND match_status = 'matched'
        AND song_id IS NOT NULL
        ORDER BY position
    """, (playlist["playlist_id"],)).fetchall()

    reference_ids = list(dict.fromkeys(
        row["song_id"] for row in tracks
    ))

    if not reference_ids:
        raise RuntimeError(
            "Reference playlist contains no matched songs."
        )

    return (
        playlist["playlist_id"],
        playlist["name"],
        reference_ids
    )


def check_cache(conn, fingerprint, song_ids, library):
    cached = set(song_ids)
    current = set(library)

    if cached != current:
        raise RuntimeError(
            "Library and cache contain different songs. "
            "Rebuild similarity matrices."
        )

    current_data = v2.load_data(conn)
    current_fingerprint = v2.data_fingerprint(
        current_data
    )

    if str(current_fingerprint) != fingerprint:
        raise RuntimeError(
            "Similarity cache is outdated. "
            "Run similarity_engine_v2.py again."
        )


def combine_scores(matrices, config):
    selected = {
        name: matrices[name]
        for name in COMPONENTS
    }

    if not config["use_tempo"]:
        selected["acoustic"] = matrices[
            "acoustic_no_tempo"
        ]

    normalized = {
        name: validator.normalize_matrix(
            matrix,
            config["normalization"]
        )
        for name, matrix in selected.items()
    }

    n = len(next(iter(normalized.values())))

    numerator = np.zeros((n, n))
    denominator = np.zeros((n, n))

    off_diagonal = ~np.eye(n, dtype=bool)

    neutral_values = {}

    for name, weight in config["weights"].items():

        if weight <= 0:
            continue

        matrix = normalized[name]

        valid = np.isfinite(matrix)

        observed = matrix[
            valid & off_diagonal
        ]

        neutral = (
            float(observed.mean())
            if observed.size
            else 0.5
        )

        neutral_values[name] = neutral

        if config["missing_policy"] == "neutral":

            filled = np.where(
                valid,
                matrix,
                neutral
            )

            numerator += weight * filled
            denominator += weight

        else:
            numerator += weight * np.where(
                valid,
                matrix,
                0.0
            )

            denominator += weight * valid

    combined = np.full((n, n), np.nan)

    np.divide(
        numerator,
        denominator,
        out=combined,
        where=denominator > 0
    )

    np.fill_diagonal(combined, np.nan)

    return combined, selected, neutral_values


def verify_configuration(
    combined,
    config,
    fingerprint,
    playlist_id,
    reference_indices,
    unselected_indices
):
    if not VALIDATION_PATH.exists():
        return {"status": "validation_not_found"}

    validation = json.loads(
        VALIDATION_PATH.read_text(
            encoding="utf-8"
        )
    )

    summary = validation["summary"]

    if summary["data_fingerprint"] != fingerprint:
        return {"status": "different_fingerprint"}

    if summary["playlist_id"] != playlist_id:
        return {"status": "different_playlist"}

    expected = None

    for record in validation["results"]:

        same_weights = all(
            abs(
                record["weights"].get(name, 0)
                - config["weights"].get(name, 0)
            ) < 1e-9
            for name in COMPONENTS
        )

        if (
            same_weights
            and record["neighbors"]
                == config["neighbors"]
            and record["use_tempo"]
                == config["use_tempo"]
            and record["normalization"]
                == config["normalization"]
            and record["missing_policy"]
                == config["missing_policy"]
        ):
            expected = record
            break

    if expected is None:
        return {"status": "custom_configuration"}

    ranks = []

    references = np.asarray(
        reference_indices,
        dtype=int
    )

    unselected = np.asarray(
        unselected_indices,
        dtype=int
    )

    for held_out in references:

        training = references[
            references != held_out
        ]

        candidates = np.concatenate([
            unselected,
            [held_out]
        ])

        scores = []

        for i in candidates:

            values = combined[i, training]
            values = values[np.isfinite(values)]

            if not values.size:
                scores.append(-np.inf)
                continue

            k = min(
                config["neighbors"],
                len(values)
            )

            scores.append(float(
                np.sort(values)[-k:].mean()
            ))

        scores = np.asarray(scores)

        held_score = scores[-1]

        if not np.isfinite(held_score):
            ranks.append(float("inf"))
            continue

        greater = int(np.sum(
            scores > held_score
        ))

        tied = int(np.sum(
            scores == held_score
        ))

        rank = greater + (tied + 1) / 2

        ranks.append(rank)

    ranks = np.asarray(ranks)

    observed_mrr = float(
        np.mean(1.0 / ranks)
    )

    expected_mrr = float(expected["mrr"])

    difference = abs(
        observed_mrr - expected_mrr
    )

    result = {
        "status": (
            "passed"
            if difference < 1e-6
            else "mismatch"
        ),
        "configuration_id":
            expected["configuration_id"],
        "expected_mrr": expected_mrr,
        "observed_mrr": observed_mrr,
        "absolute_difference": difference
    }

    return result


def matches_language(row, language):
    if language == "all":
        return True

    value = (
        row.get("language") or ""
    ).casefold()

    if language == "english":
        return bool(re.search(
            r"\benglish\b|\beng\b|영어",
            value
        ))

    if language == "korean":
        return bool(re.search(
            r"\bkorean\b|\bkor\b|한국어|한글",
            value
        ))

    if language == "instrumental":
        return row.get("is_instrumental") == 1

    return False


def eligible(row, args):
    if not matches_language(
        row,
        args.language
    ):
        return False

    duration = row.get("duration_seconds")

    if duration is None:
        return False

    if duration < args.min_duration:
        return False

    if (
        args.max_duration is not None
        and duration > args.max_duration
    ):
        return False

    if args.ready_only:
        if row["local_status"] != "video_ready":
            return False

        for field in ("audio_path", "image_path"):
            path = row.get(field)

            if not path or not Path(path).is_file():
                return False

    return True


def recommend(
    combined,
    components,
    song_ids,
    library,
    reference_indices,
    config,
    args
):
    results = []

    reference_set = set(reference_indices)

    for i, song_id in enumerate(song_ids):

        is_reference = i in reference_set

        if is_reference and not args.include_references:
            continue

        row = library[song_id]

        if not eligible(row, args):
            continue

        pairs = []

        for j in reference_indices:

            if i == j:
                continue

            score = finite_float(
                combined[i, j]
            )

            if score is not None:
                pairs.append((j, score))

        pairs.sort(
            key=lambda x: (-x[1], x[0])
        )

        pairs = pairs[:config["neighbors"]]

        if not pairs:
            continue

        score = float(np.mean([
            value for _, value in pairs
        ]))

        if score < args.min_score:
            continue

        neighbors = []

        for j, value in pairs:

            reference_id = song_ids[j]

            neighbor = {
                "song_id": reference_id,
                "title": library[
                    reference_id
                ]["title"],
                "similarity_score": value
            }

            for name in COMPONENTS:
                neighbor[name + "_similarity"] = (
                    finite_float(
                        components[name][i, j]
                    )
                )

            neighbors.append(neighbor)

        result = {
            **row,
            "is_reference": is_reference,
            "similarity_score": score,
            "nearest_reference_id":
                neighbors[0]["song_id"],
            "nearest_reference_title":
                neighbors[0]["title"],
            "nearest_references": neighbors
        }

        for name in COMPONENTS:

            field = name + "_similarity"

            values = [
                neighbor[field]
                for neighbor in neighbors
                if neighbor[field] is not None
            ]

            result[field] = (
                float(np.mean(values))
                if values else None
            )

        results.append(result)

    results.sort(
        key=lambda row: (
            -row["similarity_score"],
            row["title"].casefold(),
            row["song_id"]
        )
    )

    for rank, result in enumerate(
        results,
        start=1
    ):
        result["rank"] = rank

    return results


def create_tables(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS
        recommendation_runs_v3 (
            run_id TEXT PRIMARY KEY,
            playlist_id TEXT NOT NULL,
            mode TEXT NOT NULL,
            configuration_json TEXT NOT NULL,
            filters_json TEXT NOT NULL,
            data_fingerprint TEXT NOT NULL,
            verification_json TEXT NOT NULL,
            engine_version TEXT NOT NULL,
            calculated_at TEXT NOT NULL,
            result_count INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS
        recommendation_results_v3 (
            run_id TEXT NOT NULL,
            song_id TEXT NOT NULL,
            rank INTEGER NOT NULL,
            similarity_score REAL NOT NULL,
            is_reference INTEGER NOT NULL,
            result_json TEXT NOT NULL,

            PRIMARY KEY (run_id, song_id),

            FOREIGN KEY (run_id)
                REFERENCES recommendation_runs_v3(run_id),

            FOREIGN KEY (song_id)
                REFERENCES songs(id)
        );
    """)


def save_database(conn, summary, results):
    create_tables(conn)

    with conn:
        conn.execute("""
            INSERT INTO recommendation_runs_v3
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            summary["run_id"],
            summary["playlist_id"],
            summary["mode"],
            json.dumps(summary["configuration"]),
            json.dumps(summary["filters"]),
            summary["data_fingerprint"],
            json.dumps(summary["verification"]),
            ENGINE_VERSION,
            summary["calculated_at"],
            len(results)
        ))

        conn.executemany("""
            INSERT INTO recommendation_results_v3
            VALUES (?, ?, ?, ?, ?, ?)
        """, [
            (
                summary["run_id"],
                row["song_id"],
                row["rank"],
                row["similarity_score"],
                int(row["is_reference"]),
                json.dumps(
                    row,
                    ensure_ascii=False,
                    allow_nan=False
                )
            )
            for row in results
        ])


def save_exports(summary, results):

    prefix = (
        slugify(summary["playlist_name"])
        + "_"
        + summary["mode"]
        + "_v3"
        + "_"
        + summary["run_id"][:8]
    )

    directory = ROOT / "playlists"
    directory.mkdir(exist_ok=True)

    json_path = directory / (prefix + ".json")
    csv_path = directory / (prefix + ".csv")

    json_path.write_text(
        json.dumps(
            {
                "summary": summary,
                "recommendations": results
            },
            ensure_ascii=False,
            indent=2,
            allow_nan=False
        ),
        encoding="utf-8"
    )

    fields = [
        "rank",
        "song_id",
        "title",
        "similarity_score",
        "is_reference",
        "language",
        "duration_seconds",
        "local_status",
        "vocal_gender",
        "prompt_bpm",
        "tempo_bpm",
        "integrated_lufs",
        "percussive_energy_ratio",
        "internal_consistency",
        "core_consistency",
        *[
            name + "_similarity"
            for name in COMPONENTS
        ],
        "nearest_reference_title",
        "nearest_reference_id",
        "audio_path",
        "image_path",
        "folder_path"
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
        writer.writerows(results)

    return json_path, csv_path


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--playlist",
        default="Gentle Flow"
    )

    parser.add_argument(
        "--mode",
        choices=[
            "sound",
            "balanced",
            "theme",
            "best",
            "custom"
        ],
        default="sound"
    )

    parser.add_argument(
        "--language",
        choices=[
            "all",
            "english",
            "korean",
            "instrumental"
        ],
        default="all"
    )

    parser.add_argument(
        "--top",
        type=int,
        default=30
    )

    parser.add_argument(
        "--neighbors",
        type=int
    )

    parser.add_argument(
        "--min-score",
        type=float,
        default=0.0
    )

    parser.add_argument(
        "--min-duration",
        type=float,
        default=0
    )

    parser.add_argument(
        "--max-duration",
        type=float
    )

    parser.add_argument(
        "--ready-only",
        action="store_true"
    )

    parser.add_argument(
        "--include-references",
        action="store_true"
    )

    parser.add_argument(
        "--weights"
    )

    parser.add_argument(
        "--normalization",
        choices=validator.NORMALIZATIONS
    )

    parser.add_argument(
        "--missing-policy",
        choices=validator.MISSING_POLICIES
    )

    parser.add_argument(
        "--tempo",
        action=argparse.BooleanOptionalAction,
        default=None
    )

    parser.add_argument(
        "--verify-only",
        action="store_true"
    )

    args = parser.parse_args()

    config = load_configuration(args)

    if config["neighbors"] < 1:
        parser.error(
            "Neighbors must be positive."
        )

    if args.top < 0:
        parser.error(
            "Top must be nonnegative."
        )

    if not 0 <= args.min_score <= 1:
        parser.error(
            "Minimum score must be in [0, 1]."
        )

    if args.min_duration < 0:
        parser.error(
            "Minimum duration must be nonnegative."
        )

    if (
        args.max_duration is not None
        and args.max_duration < args.min_duration
    ):
        parser.error(
            "Invalid duration range."
        )

    print("=" * 76)
    print("SYNCIF — RECOMMENDATION ENGINE V3")
    print("=" * 76)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    try:
        fingerprint, song_ids, matrices = load_cache()

        library = load_library(conn)

        check_cache(
            conn,
            fingerprint,
            song_ids,
            library
        )

        playlist_id, playlist_name, references = (
            load_reference(
                conn,
                args.playlist
            )
        )

        index = {
            song_id: i
            for i, song_id in enumerate(song_ids)
        }

        missing = [
            song_id
            for song_id in references
            if song_id not in index
        ]

        if missing:
            raise RuntimeError(
                f"Missing reference songs: {len(missing)}"
            )

        reference_indices = [
            index[song_id]
            for song_id in references
        ]

        reference_set = set(reference_indices)

        unselected_indices = [
            i for i in range(len(song_ids))
            if i not in reference_set
        ]

        print("Engine version:", ENGINE_VERSION)
        print("Playlist:      ", playlist_name)
        print("Mode:          ", args.mode)
        print("Library:       ", len(song_ids))
        print("References:    ", len(references))
        print("Unselected:    ", len(unselected_indices))
        print("Neighbors:     ", config["neighbors"])
        print("Tempo:         ", config["use_tempo"])
        print("Normalization: ", config["normalization"])
        print("Missing policy:", config["missing_policy"])
        print("Language:      ", args.language)

        print("\nWeights:")

        for name, value in config["weights"].items():
            print(f"  {name:18s} {value:.3f}")

        combined, components, neutral_values = (
            combine_scores(
                matrices,
                config
            )
        )

        verification = verify_configuration(
            combined,
            config,
            fingerprint,
            playlist_id,
            reference_indices,
            unselected_indices
        )

        print("\nVALIDATION REPRODUCTION")
        print(json.dumps(
            verification,
            indent=2
        ))

        if verification["status"] == "mismatch":
            raise RuntimeError(
                "Validation reproduction failed. "
                "No recommendations were saved."
            )

        if args.verify_only:
            return

        results = recommend(
            combined,
            components,
            song_ids,
            library,
            reference_indices,
            config,
            args
        )

        summary = {
            "run_id": uuid.uuid4().hex,
            "engine_version": ENGINE_VERSION,
            "playlist_id": playlist_id,
            "playlist_name": playlist_name,
            "mode": args.mode,
            "configuration": config,
            "data_fingerprint": fingerprint,
            "verification": verification,
            "neutral_values": neutral_values,
            "calculated_at": now(),
            "reference_count": len(references),
            "library_count": len(song_ids),
            "result_count": len(results),
            "filters": {
                "language": args.language,
                "ready_only": args.ready_only,
                "include_references":
                    args.include_references,
                "min_score": args.min_score,
                "min_duration": args.min_duration,
                "max_duration": args.max_duration
            }
        }

        json_path, csv_path = save_exports(
            summary,
            results
        )

        save_database(
            conn,
            summary,
            results
        )

        print()
        print("=" * 76)
        print("TOP RECOMMENDATIONS")
        print("=" * 76)

        for row in results[:args.top]:

            print(
                f"{row['rank']:3d}. "
                f"{row['title']}"
            )

            print(
                f"     Score: "
                f"{row['similarity_score'] * 100:.1f}"
                f" | Duration: "
                f"{row['duration_seconds'] / 60:.2f} min"
            )

            print(
                "     Closest: "
                + row["nearest_reference_title"]
            )

            print(
                "     Language: "
                + str(row["language"])
                + " | Status: "
                + row["local_status"]
            )

        print()
        print("=" * 76)
        print("RECOMMENDATION ENGINE V3 COMPLETE")
        print("=" * 76)

        print("Run ID: ", summary["run_id"])
        print("Results:", len(results))
        print("JSON:   ", json_path)
        print("CSV:    ", csv_path)

    finally:
        conn.close()


if __name__ == "__main__":
    main()
