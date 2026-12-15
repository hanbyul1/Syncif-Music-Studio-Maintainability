import argparse
import copy
import hashlib
import json
import math
import random
import sqlite3
import uuid

from pathlib import Path
from datetime import datetime, timezone

import numpy as np

import playlist_generator as pg


ROOT = Path(__file__).resolve().parent.parent
DB_PATH = pg.DB_PATH

VERSION = "1.0.0"

MODEL_NAME = "laion/clap-htsat-fused"

MODEL_REVISION = (
    "365dea6ef167def6676140ed93bbc43f84dabb28"
)

WEIGHTS = {
    "boundary_clap": 0.40,
    "boundary_energy": 0.25,
    "core_clap": 0.15,
    "tempo": 0.10,
    "loudness": 0.05,
    "percussion": 0.05
}

TARGET_LUFS = pg.SETTINGS["production"][
    "target_loudness_lufs"
]


def now():

    return datetime.now(
        timezone.utc
    ).isoformat()


def decode_embedding(blob):

    if blob is None:
        raise ValueError("Missing CLAP embedding.")

    vector = np.frombuffer(
        blob,
        dtype="<f4"
    ).astype(np.float64)

    if vector.size != 512:
        raise ValueError(
            "Invalid embedding dimension."
        )

    if not np.all(np.isfinite(vector)):
        raise ValueError(
            "Non-finite embedding."
        )

    norm = np.linalg.norm(vector)

    if norm <= 0:
        raise ValueError(
            "Zero-length embedding."
        )

    return vector / norm


def cosine_cost(a, b):

    similarity = float(
        np.clip(
            np.dot(a, b),
            0.0,
            1.0
        )
    )

    return 1.0 - similarity


def valid_positive(value):

    return (
        value is not None
        and math.isfinite(value)
        and value > 0
    )


def effective_tempo(audio_bpm, prompt_bpm):

    if not valid_positive(audio_bpm):

        if valid_positive(prompt_bpm):
            return float(prompt_bpm)

        return None

    if not valid_positive(prompt_bpm):
        return float(audio_bpm)

    candidates = [
        audio_bpm / 2,
        audio_bpm,
        audio_bpm * 2
    ]

    best = min(
        candidates,
        key=lambda bpm: abs(
            math.log2(bpm / prompt_bpm)
        )
    )

    if abs(best - prompt_bpm) / prompt_bpm <= 0.15:
        return float(best)

    return float(audio_bpm)


def tempo_cost(a, b):

    if not valid_positive(a):
        return None

    if not valid_positive(b):
        return None

    distance = min(
        abs(
            math.log2(a / (b * factor))
        )
        for factor in (0.5, 1.0, 2.0)
    )

    return 1.0 - math.exp(
        -distance / 0.20
    )


def bounded_difference(a, b, scale):

    if a is None or b is None:
        return None

    if not math.isfinite(a):
        return None

    if not math.isfinite(b):
        return None

    return 1.0 - math.exp(
        -abs(a - b) / scale
    )


def normalized_energy(rms, lufs):

    if rms is None or rms < 0:
        return None

    if lufs is None:
        return None

    if not math.isfinite(rms):
        return None

    if not math.isfinite(lufs):
        return None

    gain_db = TARGET_LUFS - lufs

    energy_db = 20.0 * math.log10(
        max(rms, 1e-8)
    )

    return energy_db + gain_db


def verify_source(track, prefix):

    path = Path(
        track[f"{prefix}_path"]
    )

    if not path.is_file():
        raise ValueError(
            f"Missing source: {path}"
        )

    stat = path.stat()

    if (
        stat.st_size
        != track[f"{prefix}_size"]
        or stat.st_mtime_ns
        != track[f"{prefix}_modified_ns"]
    ):

        raise ValueError(
            f"Source changed: {path}"
        )


def load_features(conn, tracks):

    features = []

    for track in tracks:

        verify_source(track, "audio")
        verify_source(track, "image")

        record = conn.execute("""
            SELECT
                s.status AS local_status,

                a.audio_path AS analyzed_audio_path,
                a.duration_seconds,
                a.tempo_bpm,
                a.integrated_lufs,
                a.intro_rms,
                a.outro_rms,
                a.percussive_energy_ratio,

                c.audio_path AS clap_audio_path,
                c.duration_seconds AS clap_duration,
                c.intro_embedding,
                c.outro_embedding,
                c.core_embedding,

                m.prompt_bpm

            FROM songs s

            JOIN audio_features a
                ON a.song_id = s.id

            JOIN clap_embeddings c
                ON c.song_id = s.id

            LEFT JOIN song_metadata m
                ON m.song_id = s.id

            WHERE s.id = ?
              AND a.status = 'complete'
              AND c.status = 'complete'
              AND c.model_name = ?
              AND c.model_revision = ?
              AND c.embedding_dimension = 512
        """, (
            track["song_id"],
            MODEL_NAME,
            MODEL_REVISION
        )).fetchone()

        if record is None:

            raise ValueError(
                "Missing compatible analysis: "
                + track["title"]
            )

        row = dict(record)

        if row["local_status"] != "video_ready":

            raise ValueError(
                "Song is no longer video-ready: "
                + track["title"]
            )

        if (
            row["analyzed_audio_path"]
            != track["audio_path"]
            or row["clap_audio_path"]
            != track["audio_path"]
        ):

            raise ValueError(
                "Analysis source mismatch: "
                + track["title"]
            )

        if (
            abs(
                row["duration_seconds"]
                - track["duration_seconds"]
            ) > 0.01
            or abs(
                row["clap_duration"]
                - track["duration_seconds"]
            ) > 1.0
        ):

            raise ValueError(
                "Analysis duration mismatch: "
                + track["title"]
            )

        row["song_id"] = track["song_id"]
        row["title"] = track["title"]

        for field in (
            "intro_embedding",
            "outro_embedding",
            "core_embedding"
        ):

            row[field] = decode_embedding(
                row[field]
            )

        row["effective_tempo"] = effective_tempo(
            row["tempo_bpm"],
            row["prompt_bpm"]
        )

        row["intro_energy_db"] = normalized_energy(
            row["intro_rms"],
            row["integrated_lufs"]
        )

        row["outro_energy_db"] = normalized_energy(
            row["outro_rms"],
            row["integrated_lufs"]
        )

        features.append(row)

    return features


def transition_components(a, b):

    return {
        "boundary_clap": cosine_cost(
            a["outro_embedding"],
            b["intro_embedding"]
        ),

        "boundary_energy": bounded_difference(
            a["outro_energy_db"],
            b["intro_energy_db"],
            12.0
        ),

        "core_clap": cosine_cost(
            a["core_embedding"],
            b["core_embedding"]
        ),

        "tempo": tempo_cost(
            a["effective_tempo"],
            b["effective_tempo"]
        ),

        "loudness": bounded_difference(
            a["integrated_lufs"],
            b["integrated_lufs"],
            4.0
        ),

        "percussion": bounded_difference(
            a["percussive_energy_ratio"],
            b["percussive_energy_ratio"],
            0.20
        )
    }


def weighted_cost(components):

    numerator = 0.0
    denominator = 0.0

    for key, weight in WEIGHTS.items():

        value = components.get(key)

        if value is None:
            continue

        numerator += weight * value
        denominator += weight

    if denominator <= 0:

        raise ValueError(
            "No usable transition features."
        )

    return numerator / denominator


def build_cost_matrix(features):

    n = len(features)

    matrix = np.zeros(
        (n, n),
        dtype=np.float64
    )

    details = {}

    for i in range(n):

        for j in range(n):

            if i == j:
                continue

            components = transition_components(
                features[i],
                features[j]
            )

            cost = weighted_cost(
                components
            )

            matrix[i, j] = cost

            details[(i, j)] = components

    if not np.all(np.isfinite(matrix)):
        raise ValueError(
            "Invalid transition matrix."
        )

    if np.any(matrix < 0) or np.any(matrix > 1):
        raise ValueError(
            "Transition cost outside valid range."
        )

    return matrix, details


def path_cost(order, matrix):

    if len(order) < 2:
        return 0.0

    return float(
        sum(
            matrix[a, b]
            for a, b in zip(
                order[:-1],
                order[1:]
            )
        )
    )


def nearest_neighbor(matrix, start):

    remaining = set(
        range(len(matrix))
    )

    remaining.remove(start)

    order = [start]

    while remaining:

        current = order[-1]

        following = min(
            remaining,
            key=lambda j: (
                matrix[current, j],
                j
            )
        )

        order.append(following)
        remaining.remove(following)

    return order


def local_search(
    order,
    matrix,
    max_passes=30
):

    current = list(order)
    current_cost = path_cost(
        current,
        matrix
    )

    n = len(current)

    for _ in range(max_passes):

        best = current
        best_cost = current_cost

        # Directed segment reversal.
        # Recalculate the complete path because
        # transition costs are asymmetric.

        for i in range(n - 1):

            for j in range(i + 1, n):

                candidate = (
                    current[:i]
                    + current[i:j + 1][::-1]
                    + current[j + 1:]
                )

                cost = path_cost(
                    candidate,
                    matrix
                )

                if cost < best_cost - 1e-10:

                    best = candidate
                    best_cost = cost

        # Single-track relocation.

        for i in range(n):

            shortened = current.copy()
            item = shortened.pop(i)

            for j in range(n):

                if i == j:
                    continue

                candidate = shortened.copy()
                candidate.insert(j, item)

                cost = path_cost(
                    candidate,
                    matrix
                )

                if cost < best_cost - 1e-10:

                    best = candidate
                    best_cost = cost

        # Track swap.

        for i in range(n - 1):

            for j in range(i + 1, n):

                candidate = current.copy()

                candidate[i], candidate[j] = (
                    candidate[j],
                    candidate[i]
                )

                cost = path_cost(
                    candidate,
                    matrix
                )

                if cost < best_cost - 1e-10:

                    best = candidate
                    best_cost = cost

        if best_cost >= current_cost - 1e-10:
            break

        current = best
        current_cost = best_cost

    return current, current_cost


def optimize_order(
    matrix,
    seed=42,
    restarts=20,
    max_passes=30
):

    n = len(matrix)

    original = list(range(n))

    if n < 2:
        return original, 0.0

    rng = random.Random(seed)

    best_order = original.copy()
    best_cost = path_cost(
        original,
        matrix
    )

    initial_orders = [
        original,
        original[::-1]
    ]

    for start in range(n):

        initial_orders.append(
            nearest_neighbor(
                matrix,
                start
            )
        )

    unique_orders = {
        tuple(order)
        for order in initial_orders
    }

    ranked = sorted(
        unique_orders,
        key=lambda order: (
            path_cost(order, matrix),
            order
        )
    )

    selected_starts = ranked[
        :min(8, len(ranked))
    ]

    # Always optimize the original order too.

    selected_starts.append(
        tuple(original)
    )

    for order in selected_starts:

        candidate, cost = local_search(
            order,
            matrix,
            max_passes
        )

        if cost < best_cost - 1e-10:

            best_order = candidate
            best_cost = cost

    # Perturb the best sequence and search again.

    for _ in range(restarts):

        candidate = best_order.copy()

        for _ in range(
            max(1, n // 8)
        ):

            i, j = rng.sample(
                range(n),
                2
            )

            candidate[i], candidate[j] = (
                candidate[j],
                candidate[i]
            )

        candidate, cost = local_search(
            candidate,
            matrix,
            max_passes
        )

        if cost < best_cost - 1e-10:

            best_order = candidate
            best_cost = cost

    return best_order, best_cost


def summarize_order(order, matrix):

    costs = [
        float(matrix[a, b])
        for a, b in zip(
            order[:-1],
            order[1:]
        )
    ]

    return {
        "transition_count": len(costs),
        "total_cost": float(sum(costs)),
        "mean_cost": (
            float(np.mean(costs))
            if costs else 0.0
        ),
        "maximum_cost": (
            max(costs)
            if costs else 0.0
        ),
        "minimum_cost": (
            min(costs)
            if costs else 0.0
        )
    }


def rebuild_timeline(manifest, order):

    tracks = manifest["tracks"]

    crossfade = manifest[
        "crossfade_seconds"
    ]

    reordered = [
        copy.deepcopy(tracks[i])
        for i in order
    ]

    cursor = 0.0

    for index, track in enumerate(reordered):

        start = cursor

        end = (
            start
            + track["duration_seconds"]
        )

        track.update({
            "position": index + 1,

            "start_seconds": round(
                start, 6
            ),

            "end_seconds": round(
                end, 6
            ),

            "crossfade_in_seconds": (
                crossfade if index > 0
                else 0.0
            ),

            "crossfade_out_seconds": (
                crossfade
                if index < len(reordered) - 1
                else 0.0
            )
        })

        cursor = end - crossfade

    return reordered


def build_transition_report(
    order,
    features,
    matrix,
    details
):

    transitions = []

    for position, (a, b) in enumerate(
        zip(order[:-1], order[1:]),
        start=1
    ):

        transitions.append({
            "position": position,

            "from_song_id": features[a][
                "song_id"
            ],

            "from_title": features[a][
                "title"
            ],

            "to_song_id": features[b][
                "song_id"
            ],

            "to_title": features[b][
                "title"
            ],

            "transition_cost": float(
                matrix[a, b]
            ),

            "components": details[(a, b)],

            "from_effective_tempo": features[a][
                "effective_tempo"
            ],

            "to_effective_tempo": features[b][
                "effective_tempo"
            ]
        })

    return transitions


def validate_result(original, optimized):

    pg.validate_manifest(optimized)

    before = {
        track["song_id"]
        for track in original["tracks"]
    }

    after = {
        track["song_id"]
        for track in optimized["tracks"]
    }

    if before != after:

        raise ValueError(
            "Selected songs changed."
        )

    for key in (
        "track_count",
        "reference_count",
        "new_track_count",
        "actual_reference_ratio",
        "target_duration_seconds",
        "estimated_duration_seconds",
        "crossfade_seconds"
    ):

        if original[key] != optimized[key]:

            raise ValueError(
                f"Playlist property changed: {key}"
            )

    original_tracks = {
        row["song_id"]: row
        for row in original["tracks"]
    }

    for row in optimized["tracks"]:

        previous = original_tracks[
            row["song_id"]
        ]

        for key in (
            "audio_path",
            "image_path",
            "duration_seconds",
            "similarity_score",
            "selection_score",
            "feedback_status",
            "is_reference"
        ):

            if row[key] != previous[key]:

                raise ValueError(
                    f"Track property changed: {key}"
                )

    if abs(
        optimized["tracks"][0]["start_seconds"]
    ) > 1e-6:

        raise ValueError(
            "Timeline does not start at zero."
        )

    for index, track in enumerate(
        optimized["tracks"]
    ):

        if track["position"] != index + 1:

            raise ValueError(
                "Invalid track position."
            )


def print_report(manifest):

    report = manifest[
        "transition_optimization"
    ]

    print()
    print("=" * 76)
    print("TRANSITION OPTIMIZATION RESULT")
    print("=" * 76)

    print(
        "Tracks:",
        manifest["track_count"]
    )

    print(
        "Original mean cost:",
        f"{report['before']['mean_cost']:.6f}"
    )

    print(
        "Optimized mean cost:",
        f"{report['after']['mean_cost']:.6f}"
    )

    print(
        "Total cost reduction:",
        f"{report['improvement_percent']:.2f}%"
    )

    print(
        "Original maximum cost:",
        f"{report['before']['maximum_cost']:.6f}"
    )

    print(
        "Optimized maximum cost:",
        f"{report['after']['maximum_cost']:.6f}"
    )

    print()
    print("=" * 76)
    print("OPTIMIZED TRACK ORDER")
    print("=" * 76)

    transitions = report["transitions"]

    for index, track in enumerate(
        manifest["tracks"]
    ):

        print(
            f"{index + 1:3d}. "
            f"{track['title']}"
        )

        print(
            "     "
            + pg.format_time(
                track["start_seconds"]
            )
            + " - "
            + pg.format_time(
                track["end_seconds"]
            )
        )

        if index > 0:

            cost = transitions[
                index - 1
            ]["transition_cost"]

            print(
                f"     Incoming cost: {cost:.4f}"
            )

    print()
    print("=" * 76)
    print("HIGHEST-COST TRANSITIONS")
    print("=" * 76)

    worst = sorted(
        transitions,
        key=lambda item: item[
            "transition_cost"
        ],
        reverse=True
    )[:5]

    for item in worst:

        print(
            f"{item['transition_cost']:.4f} | "
            f"{item['from_title']} "
            f"-> {item['to_title']}"
        )


def main():

    parser = argparse.ArgumentParser(
        description=(
            "SYNCIF Transition Optimizer"
        )
    )

    parser.add_argument(
        "manifest",
        type=Path
    )

    parser.add_argument(
        "--seed",
        type=int,
        default=42
    )

    parser.add_argument(
        "--restarts",
        type=int,
        default=20
    )

    parser.add_argument(
        "--max-passes",
        type=int,
        default=30
    )

    parser.add_argument(
        "--reorder-manual",
        action="store_true"
    )

    parser.add_argument(
        "--dry-run",
        action="store_true"
    )

    args = parser.parse_args()

    if args.restarts < 0:
        parser.error("Invalid restart count.")

    if args.max_passes < 1:
        parser.error("Invalid pass count.")

    try:

        source_path = args.manifest.resolve()

        source_bytes = source_path.read_bytes()

        original = json.loads(
            source_bytes.decode("utf-8")
        )

        pg.validate_manifest(original)

        if (
            original["ordering_status"] == "manual"
            and not args.reorder_manual
        ):

            raise ValueError(
                "Manual order is protected. "
                "Use --reorder-manual to override."
            )

        print("=" * 76)
        print("SYNCIF — TRANSITION OPTIMIZER")
        print("=" * 76)

        print("Version:", VERSION)
        print("Title:", original["title"])
        print("Tracks:", original["track_count"])

        conn = sqlite3.connect(
            DB_PATH
        )

        conn.row_factory = sqlite3.Row

        try:

            conn.execute(
                "PRAGMA query_only = ON"
            )

            features = load_features(
                conn,
                original["tracks"]
            )

        finally:

            conn.close()

        matrix, details = build_cost_matrix(
            features
        )

        print()
        print("Transition matrix:", matrix.shape)

        print(
            "Mean directional difference:",
            f"{np.mean(np.abs(matrix - matrix.T)):.6f}"
        )

        original_order = list(
            range(len(features))
        )

        before = summarize_order(
            original_order,
            matrix
        )

        print("Optimizing sequence...")

        order, _ = optimize_order(
            matrix,
            args.seed,
            args.restarts,
            args.max_passes
        )

        after = summarize_order(
            order,
            matrix
        )

        if (
            after["total_cost"]
            > before["total_cost"] + 1e-9
        ):

            raise ValueError(
                "Optimization increased cost."
            )

        improvement = 0.0

        if before["total_cost"] > 0:

            improvement = (
                100.0
                * (
                    before["total_cost"]
                    - after["total_cost"]
                )
                / before["total_cost"]
            )

        optimized = copy.deepcopy(
            original
        )

        optimization_id = uuid.uuid4().hex

        optimized["optimization_id"] = (
            optimization_id
        )

        optimized["ordering_status"] = (
            "optimized"
        )

        optimized["tracks"] = rebuild_timeline(
            original,
            order
        )

        optimized["transition_optimization"] = {

            "optimizer_version": VERSION,

            "optimized_at": now(),

            "source_manifest": str(
                source_path
            ),

            "source_manifest_sha256": (
                hashlib.sha256(
                    source_bytes
                ).hexdigest()
            ),

            "method": (
                "multi_start_iterative_local_search"
            ),

            "weights": WEIGHTS.copy(),

            "target_lufs": TARGET_LUFS,

            "seed": args.seed,

            "restarts": args.restarts,

            "max_passes": args.max_passes,

            "before": before,

            "after": after,

            "improvement_percent": improvement,

            "original_song_order": [
                row["song_id"]
                for row in original["tracks"]
            ],

            "optimized_song_order": [
                row["song_id"]
                for row in optimized["tracks"]
            ],

            "transitions": build_transition_report(
                order,
                features,
                matrix,
                details
            )
        }

        validate_result(
            original,
            optimized
        )

        print_report(optimized)

        print()
        print("Song preservation: PASSED")
        print("Duration preservation: PASSED")
        print("Reference ratio preservation: PASSED")
        print("Timeline validation: PASSED")
        print("Cost validation: PASSED")

        if args.dry_run:

            print()
            print("Dry run: no files saved.")

        else:

            directory = (
                ROOT
                / "playlists"
                / "optimized"
            )

            directory.mkdir(
                parents=True,
                exist_ok=True
            )

            stem = (
                pg.slugify(
                    optimized["title"]
                )
                + "_"
                + optimization_id[:8]
            )

            output_path = (
                directory
                / f"{stem}.json"
            )

            report_path = (
                directory
                / f"{stem}_transitions.json"
            )

            output_path.write_text(
                json.dumps(
                    optimized,
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False
                ),
                encoding="utf-8"
            )

            report_path.write_text(
                json.dumps(
                    optimized[
                        "transition_optimization"
                    ],
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False
                ),
                encoding="utf-8"
            )

            print()
            print(
                "Optimization ID:",
                optimization_id
            )

            print(
                "Optimized manifest:",
                output_path
            )

            print(
                "Transition report:",
                report_path
            )

        print()
        print("=" * 76)
        print("TRANSITION OPTIMIZATION COMPLETE")
        print("=" * 76)

    except (
        ValueError,
        OSError,
        KeyError,
        sqlite3.Error
    ) as exc:

        parser.exit(
            1,
            f"Error: {exc}\n"
        )


if __name__ == "__main__":

    main()
