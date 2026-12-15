import argparse
import csv
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

import similarity_engine as v1


ROOT = Path(__file__).resolve().parent.parent
DB_PATH = v1.DB_PATH

ENGINE_VERSION = "2.0.0"

MODEL_NAME = "laion/clap-htsat-fused"

MODEL_REVISION = (
    "365dea6ef167def6676140ed93bbc43f84dabb28"
)

EMBEDDING_DIM = 512
SEGMENT_COUNT = 5

COMPONENTS = (
    "acoustic",
    "clap_full",
    "clap_core",
    "clap_segment",
    "style",
    "content"
)

# Provisional configuration.
# Final weights will be selected after validation.

DEFAULT_WEIGHTS = {
    "acoustic": 0.20,
    "clap_full": 0.20,
    "clap_core": 0.25,
    "clap_segment": 0.25,
    "style": 0.05,
    "content": 0.05
}

CACHE_PATH = (
    ROOT / "cache" / "similarity_matrices_v2.npz"
)

LOG_PATH = (
    ROOT / "logs" / "similarity_engine_v2.json"
)


def now():
    return datetime.now(timezone.utc).isoformat()


def normalize_vector(vector):
    vector = np.asarray(vector, dtype=np.float32)

    if not np.isfinite(vector).all():
        raise ValueError("Non-finite embedding")

    norm = np.linalg.norm(vector)

    if norm <= 1e-12:
        raise ValueError("Zero-norm embedding")

    return vector / norm


def decode_embedding(blob, dimension=EMBEDDING_DIM):
    if blob is None:
        raise ValueError("Missing embedding")

    vector = np.frombuffer(
        blob,
        dtype="<f4"
    ).copy()

    if vector.size != dimension:
        raise ValueError(
            f"Invalid embedding size: {vector.size}"
        )

    return normalize_vector(vector)


def decode_segments(blob):
    if blob is None:
        raise ValueError("Missing segment embeddings")

    matrix = np.frombuffer(
        blob,
        dtype="<f4"
    ).copy()

    expected = SEGMENT_COUNT * EMBEDDING_DIM

    if matrix.size != expected:
        raise ValueError(
            f"Invalid segment size: {matrix.size}"
        )

    matrix = matrix.reshape(
        SEGMENT_COUNT,
        EMBEDDING_DIM
    )

    return np.stack([
        normalize_vector(vector)
        for vector in matrix
    ])


def load_data(conn):
    rows = v1.load_songs(conn)

    clap_rows = conn.execute("""
        SELECT *
        FROM clap_embeddings
        WHERE status = 'complete'
          AND model_name = ?
          AND model_revision = ?
          AND embedding_dimension = ?
          AND segment_count = ?
    """, (
        MODEL_NAME,
        MODEL_REVISION,
        EMBEDDING_DIM,
        SEGMENT_COUNT
    )).fetchall()

    clap_index = {
        row["song_id"]: row
        for row in clap_rows
    }

    full = []
    core = []
    segments = []
    missing = []

    for row in rows:
        song_id = row["song_id"]

        if song_id not in clap_index:
            missing.append(row["title"])
            continue

        clap = clap_index[song_id]

        if clap["audio_path"] != row["audio_path"]:
            raise ValueError(
                f"Audio path mismatch: {row['title']}"
            )

        if abs(
            clap["duration_seconds"]
            - row["duration_seconds"]
        ) > 1.0:
            raise ValueError(
                f"Duration mismatch: {row['title']}"
            )

        full.append(
            decode_embedding(
                clap["full_embedding"]
            )
        )

        core.append(
            decode_embedding(
                clap["core_embedding"]
            )
        )

        segments.append(
            decode_segments(
                clap["segment_embeddings"]
            )
        )

    if missing:
        raise RuntimeError(
            "Missing compatible CLAP embeddings:\n"
            + "\n".join(missing)
        )

    if not rows:
        raise RuntimeError("No eligible songs")

    return {
        "rows": rows,
        "clap_index": clap_index,
        "full": np.stack(full),
        "core": np.stack(core),
        "segments": np.stack(segments)
    }


def data_fingerprint(data):
    digest = hashlib.sha256()

    digest.update(ENGINE_VERSION.encode())
    digest.update(MODEL_NAME.encode())
    digest.update(MODEL_REVISION.encode())

    digest.update(
        json.dumps(
            v1.AUDIO_GROUPS,
            sort_keys=True
        ).encode()
    )

    for row in data["rows"]:
        payload = dict(row)

        digest.update(
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                default=str
            ).encode("utf-8")
        )

        clap = data["clap_index"][
            row["song_id"]
        ]

        digest.update(
            clap["source_fingerprint"].encode()
        )

        for field in (
            "full_embedding",
            "core_embedding",
            "segment_embeddings"
        ):
            digest.update(clap[field])

    return digest.hexdigest()


def cosine_matrix(matrix):
    result = matrix @ matrix.T

    return np.clip(
        result,
        0.0,
        1.0
    ).astype(np.float32)


def text_matrix(texts):
    matrix = v1.build_text_matrix(texts)

    n = len(texts)

    if matrix is None:
        return np.full(
            (n, n),
            np.nan,
            dtype=np.float32
        )

    result = (
        matrix @ matrix.T
    ).toarray().astype(np.float32)

    result = np.clip(result, 0.0, 1.0)

    valid = np.asarray(
        matrix.getnnz(axis=1)
    ).ravel() > 0

    result[~valid, :] = np.nan
    result[:, ~valid] = np.nan

    return result


def acoustic_matrix(rows, use_tempo=True):
    groups = v1.build_audio_matrices(rows)

    n = len(rows)

    result = np.zeros(
        (n, n),
        dtype=np.float64
    )

    tempos = [
        v1.effective_tempo(
            row["tempo_bpm"],
            row["prompt_bpm"]
        )
        for row in rows
    ]

    for group, spec in v1.AUDIO_GROUPS.items():
        matrix = groups[group]

        difference = (
            matrix[:, None, :]
            - matrix[None, :, :]
        )

        distance = np.sqrt(
            np.mean(
                difference ** 2,
                axis=2
            )
        )

        similarity = np.exp(-distance)

        if group == "rhythm" and use_tempo:
            for i in range(n):
                for j in range(i, n):
                    score = v1.tempo_similarity(
                        tempos[i],
                        tempos[j]
                    )

                    if score is not None:
                        value = (
                            0.75 * similarity[i, j]
                            + 0.25 * score
                        )

                        similarity[i, j] = value
                        similarity[j, i] = value

        result += (
            spec["weight"] * similarity
        )

    return result.astype(np.float32)


def segment_similarity_matrix(segments):
    n = len(segments)

    result = np.empty(
        (n, n),
        dtype=np.float32
    )

    for i in range(n):
        a = segments[i]

        # Shape: (N, 5, 5)
        similarities = np.einsum(
            "ad,nbd->nab",
            a,
            segments,
            optimize=True
        )

        similarities = np.clip(
            similarities,
            0.0,
            1.0
        )

        forward = similarities.max(
            axis=2
        ).mean(axis=1)

        backward = similarities.max(
            axis=1
        ).mean(axis=1)

        result[i] = (
            forward + backward
        ) / 2.0

    result = (
        result + result.T
    ) / 2.0

    np.fill_diagonal(result, 1.0)

    return result.astype(np.float32)


def validate_matrices(matrices, n):
    for name, matrix in matrices.items():
        if matrix.shape != (n, n):
            raise ValueError(
                f"Invalid matrix shape: {name}"
            )

        if not np.allclose(
            matrix,
            matrix.T,
            atol=1e-5,
            equal_nan=True
        ):
            raise ValueError(
                f"Asymmetric matrix: {name}"
            )

        valid = matrix[np.isfinite(matrix)]

        if not valid.size:
            continue

        if valid.min() < -1e-5:
            raise ValueError(
                f"Negative similarity: {name}"
            )

        if valid.max() > 1.00001:
            raise ValueError(
                f"Similarity above one: {name}"
            )

        if name not in ("style", "content"):
            if not np.isfinite(matrix).all():
                raise ValueError(
                    f"Missing audio similarity: {name}"
                )

            if not np.allclose(
                np.diag(matrix),
                1.0,
                atol=1e-5
            ):
                raise ValueError(
                    f"Invalid diagonal: {name}"
                )


def build_matrices(data, force=False):
    rows = data["rows"]

    fingerprint = data_fingerprint(data)

    names = COMPONENTS + (
        "acoustic_no_tempo",
    )

    if CACHE_PATH.exists() and not force:
        try:
            with np.load(
                CACHE_PATH,
                allow_pickle=False
            ) as cache:

                cached_fingerprint = str(
                    cache["fingerprint"].item()
                )

                if cached_fingerprint == fingerprint:
                    matrices = {
                        name: cache[name]
                        for name in names
                    }

                    validate_matrices(
                        matrices,
                        len(rows)
                    )

                    print("Using cached matrices.")

                    return matrices, fingerprint

        except (
            OSError,
            ValueError,
            KeyError
        ) as error:
            print("Cache rejected:", error)

    print("Building acoustic matrix...")
    acoustic = acoustic_matrix(
        rows,
        use_tempo=True
    )

    print("Building acoustic matrix without tempo...")
    acoustic_no_tempo = acoustic_matrix(
        rows,
        use_tempo=False
    )

    print("Building CLAP full matrix...")
    clap_full = cosine_matrix(data["full"])

    print("Building CLAP core matrix...")
    clap_core = cosine_matrix(data["core"])

    print("Building CLAP segment matrix...")
    clap_segment = segment_similarity_matrix(
        data["segments"]
    )

    print("Building style matrix...")
    style = text_matrix([
        v1.positive_style(row)
        for row in rows
    ])

    print("Building content matrix...")
    content = text_matrix([
        v1.combine_text(
            row,
            v1.CONTENT_FIELDS
        )
        for row in rows
    ])

    matrices = {
        "acoustic": acoustic,
        "acoustic_no_tempo": acoustic_no_tempo,
        "clap_full": clap_full,
        "clap_core": clap_core,
        "clap_segment": clap_segment,
        "style": style,
        "content": content
    }

    validate_matrices(
        matrices,
        len(rows)
    )

    CACHE_PATH.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    np.savez_compressed(
        CACHE_PATH,
        fingerprint=np.array(fingerprint),
        song_ids=np.array([
            row["song_id"]
            for row in rows
        ]),
        **matrices
    )

    print("Saved matrix cache:", CACHE_PATH)

    return matrices, fingerprint


def combine_matrices(
    matrices,
    weights,
    use_tempo=True
):
    unknown = set(weights) - set(COMPONENTS)

    if unknown:
        raise ValueError(
            f"Unknown components: {unknown}"
        )

    for weight in weights.values():
        if not np.isfinite(weight) or weight < 0:
            raise ValueError("Invalid weight")

    if sum(weights.values()) <= 0:
        raise ValueError("No positive weights")

    shape = matrices["acoustic"].shape

    numerator = np.zeros(
        shape,
        dtype=np.float64
    )

    denominator = np.zeros(
        shape,
        dtype=np.float64
    )

    for name in COMPONENTS:
        weight = float(
            weights.get(name, 0.0)
        )

        if weight <= 0:
            continue

        key = name

        if name == "acoustic" and not use_tempo:
            key = "acoustic_no_tempo"

        matrix = matrices[key]

        valid = np.isfinite(matrix)

        numerator[valid] += (
            weight * matrix[valid]
        )

        denominator[valid] += weight

    result = np.full(
        shape,
        np.nan,
        dtype=np.float64
    )

    np.divide(
        numerator,
        denominator,
        out=result,
        where=denominator > 0
    )

    return result


def rank_candidates(
    combined,
    reference_indices,
    candidate_indices,
    neighbors=3
):
    if neighbors < 1:
        raise ValueError("Invalid neighbor count")

    if not len(reference_indices):
        raise ValueError("Empty reference set")

    results = []

    reference_indices = np.asarray(
        reference_indices,
        dtype=int
    )

    for i in candidate_indices:
        scores = combined[
            i,
            reference_indices
        ]

        valid = np.flatnonzero(
            np.isfinite(scores)
        )

        if not valid.size:
            results.append({
                "index": int(i),
                "score": None,
                "neighbors": []
            })

            continue

        order = valid[
            np.argsort(
                -scores[valid],
                kind="stable"
            )
        ]

        selected = order[:neighbors]

        results.append({
            "index": int(i),
            "score": float(
                scores[selected].mean()
            ),
            "neighbors": [
                int(reference_indices[j])
                for j in selected
            ]
        })

    results.sort(
        key=lambda item: (
            item["score"] is None,
            -item["score"]
            if item["score"] is not None
            else 0.0,
            item["index"]
        )
    )

    return results


def component_average(
    matrix,
    index,
    neighbors
):
    if not neighbors:
        return None

    values = matrix[index, neighbors]

    values = values[np.isfinite(values)]

    if not values.size:
        return None

    return float(values.mean())


def create_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS similarity_results_v2 (
            playlist_id TEXT NOT NULL,
            song_id TEXT NOT NULL,
            rank INTEGER NOT NULL,
            similarity_score REAL,
            acoustic_similarity REAL,
            clap_full_similarity REAL,
            clap_core_similarity REAL,
            clap_segment_similarity REAL,
            style_similarity REAL,
            content_similarity REAL,
            nearest_reference_id TEXT,
            nearest_reference_title TEXT,
            nearest_references_json TEXT,
            configuration_json TEXT NOT NULL,
            data_fingerprint TEXT NOT NULL,
            engine_version TEXT NOT NULL,
            calculated_at TEXT NOT NULL,
            PRIMARY KEY (playlist_id, song_id),
            FOREIGN KEY (song_id)
                REFERENCES songs(id)
        )
    """)

    conn.commit()


def save_results(
    conn,
    playlist_id,
    results,
    configuration,
    fingerprint
):
    create_tables(conn)

    configuration_json = json.dumps(
        configuration,
        sort_keys=True
    )

    timestamp = now()

    with conn:
        conn.execute("""
            DELETE FROM similarity_results_v2
            WHERE playlist_id = ?
        """, (playlist_id,))

        conn.executemany("""
            INSERT INTO similarity_results_v2 (
                playlist_id,
                song_id,
                rank,
                similarity_score,
                acoustic_similarity,
                clap_full_similarity,
                clap_core_similarity,
                clap_segment_similarity,
                style_similarity,
                content_similarity,
                nearest_reference_id,
                nearest_reference_title,
                nearest_references_json,
                configuration_json,
                data_fingerprint,
                engine_version,
                calculated_at
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?
            )
        """, [
            (
                playlist_id,
                result["song_id"],
                result["rank"],
                result["similarity_score"],
                result["acoustic_similarity"],
                result["clap_full_similarity"],
                result["clap_core_similarity"],
                result["clap_segment_similarity"],
                result["style_similarity"],
                result["content_similarity"],
                result["nearest_reference_id"],
                result["nearest_reference_title"],
                json.dumps(
                    result["nearest_references"],
                    ensure_ascii=False
                ),
                configuration_json,
                fingerprint,
                ENGINE_VERSION,
                timestamp
            )
            for result in results
        ])


def matrix_statistics(matrices):
    statistics = {}

    for name, matrix in matrices.items():
        mask = ~np.eye(
            matrix.shape[0],
            dtype=bool
        )

        values = matrix[mask]

        valid = values[
            np.isfinite(values)
        ]

        statistics[name] = {
            "coverage": float(
                valid.size / values.size
            ) if values.size else 0.0,
            "minimum": float(valid.min())
                if valid.size else None,
            "mean": float(valid.mean())
                if valid.size else None,
            "maximum": float(valid.max())
                if valid.size else None,
            "std": float(valid.std())
                if valid.size else None
        }

    return statistics


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--playlist",
        default="Gentle Flow"
    )

    parser.add_argument(
        "--top",
        type=int,
        default=30
    )

    parser.add_argument(
        "--neighbors",
        type=int,
        default=3
    )

    parser.add_argument(
        "--weights",
        type=str,
        default=None,
        help="JSON object containing component weights"
    )

    parser.add_argument(
        "--no-tempo",
        action="store_true"
    )

    parser.add_argument(
        "--force",
        action="store_true"
    )

    args = parser.parse_args()

    if args.top < 1 or args.neighbors < 1:
        parser.error(
            "--top and --neighbors must be positive"
        )

    weights = (
        json.loads(args.weights)
        if args.weights
        else DEFAULT_WEIGHTS.copy()
    )

    use_tempo = not args.no_tempo

    conn = sqlite3.connect(DB_PATH)

    conn.row_factory = sqlite3.Row

    conn.execute("PRAGMA foreign_keys = ON")

    print("=" * 76)
    print("SYNCIF MUSIC STUDIO — SIMILARITY ENGINE V2")
    print("=" * 76)

    print("Engine version:", ENGINE_VERSION)
    print("Reference:     ", args.playlist)
    print("CLAP model:    ", MODEL_NAME)
    print("Model revision:", MODEL_REVISION)

    data = load_data(conn)

    rows = data["rows"]

    playlist_id, reference_ids = (
        v1.load_reference(
            conn,
            args.playlist
        )
    )

    reference_indices = [
        i for i, row in enumerate(rows)
        if row["song_id"] in reference_ids
    ]

    candidate_indices = [
        i for i, row in enumerate(rows)
        if row["song_id"] not in reference_ids
    ]

    missing = (
        len(reference_ids)
        - len(reference_indices)
    )

    if missing:
        raise RuntimeError(
            f"Missing reference songs: {missing}"
        )

    print("Analyzed songs: ", len(rows))
    print("Reference songs:", len(reference_indices))
    print("Candidates:     ", len(candidate_indices))

    print("\nWeights:")

    for name in COMPONENTS:
        print(
            f"  {name:18s}"
            f"{weights.get(name, 0):.3f}"
        )

    print()

    matrices, fingerprint = build_matrices(
        data,
        force=args.force
    )

    statistics = matrix_statistics(matrices)

    print()
    print("=" * 76)
    print("SIMILARITY MATRIX STATISTICS")
    print("=" * 76)

    for name, stats in statistics.items():
        if stats["mean"] is None:
            print(f"{name:20s} No valid values")
            continue

        print(
            f"{name:20s}"
            f" Coverage={stats['coverage'] * 100:6.1f}%"
            f" Mean={stats['mean']:.4f}"
            f" Std={stats['std']:.4f}"
        )

    combined = combine_matrices(
        matrices,
        weights,
        use_tempo=use_tempo
    )

    ranked = rank_candidates(
        combined,
        reference_indices,
        candidate_indices,
        neighbors=args.neighbors
    )

    configuration = {
        "weights": weights,
        "neighbors": args.neighbors,
        "use_tempo": use_tempo,
        "provisional": args.weights is None
    }

    results = []

    for rank, item in enumerate(ranked, 1):
        i = item["index"]

        row = rows[i]

        nearest = item["neighbors"]

        result = {
            "rank": rank,
            "song_id": row["song_id"],
            "title": row["title"],
            "local_status": row["local_status"],
            "duration_seconds": row["duration_seconds"],
            "similarity_score": item["score"],
            "nearest_reference_id": (
                rows[nearest[0]]["song_id"]
                if nearest else None
            ),
            "nearest_reference_title": (
                rows[nearest[0]]["title"]
                if nearest else None
            ),
            "nearest_references": [
                {
                    "song_id": rows[j]["song_id"],
                    "title": rows[j]["title"],
                    "similarity_score": float(
                        combined[i, j]
                    )
                }
                for j in nearest
            ]
        }

        for name in COMPONENTS:
            key = name

            if (
                name == "acoustic"
                and not use_tempo
            ):
                key = "acoustic_no_tempo"

            result[f"{name}_similarity"] = (
                component_average(
                    matrices[key],
                    i,
                    nearest
                )
            )

        results.append(result)

    save_results(
        conn,
        playlist_id,
        results,
        configuration,
        fingerprint
    )

    slug = re.sub(
        r"[^\w]+",
        "_",
        args.playlist.casefold()
    ).strip("_") or "playlist"

    output_json = (
        ROOT / "playlists"
        / f"{slug}_recommendations_v2.json"
    )

    output_csv = (
        ROOT / "playlists"
        / f"{slug}_recommendations_v2.csv"
    )

    summary = {
        "engine_version": ENGINE_VERSION,
        "calculated_at": now(),
        "playlist_id": playlist_id,
        "playlist_name": args.playlist,
        "model_name": MODEL_NAME,
        "model_revision": MODEL_REVISION,
        "analyzed_songs": len(rows),
        "reference_songs": len(reference_indices),
        "candidate_songs": len(candidate_indices),
        "scored_candidates": sum(
            result["similarity_score"] is not None
            for result in results
        ),
        "configuration": configuration,
        "data_fingerprint": fingerprint,
        "matrix_statistics": statistics
    }

    output_json.write_text(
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

    csv_fields = [
        "rank",
        "title",
        "similarity_score",
        "acoustic_similarity",
        "clap_full_similarity",
        "clap_core_similarity",
        "clap_segment_similarity",
        "style_similarity",
        "content_similarity",
        "nearest_reference_title",
        "duration_seconds",
        "local_status",
        "song_id"
    ]

    with output_csv.open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=csv_fields,
            extrasaction="ignore"
        )

        writer.writeheader()
        writer.writerows(results)

    LOG_PATH.write_text(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
            allow_nan=False
        ),
        encoding="utf-8"
    )

    print()
    print("=" * 76)
    print("TOP RECOMMENDATIONS — V2")
    print("=" * 76)

    def fmt(value):
        return (
            f"{value * 100:.1f}"
            if value is not None
            else "N/A"
        )

    for result in results[:args.top]:
        print(
            f"{result['rank']:3d}. "
            f"{result['title']}"
        )

        print(
            "     Total: "
            + fmt(result["similarity_score"])
            + " | Acoustic: "
            + fmt(result["acoustic_similarity"])
            + " | Full: "
            + fmt(result["clap_full_similarity"])
            + " | Core: "
            + fmt(result["clap_core_similarity"])
            + " | Segment: "
            + fmt(result["clap_segment_similarity"])
        )

        print(
            "     Style: "
            + fmt(result["style_similarity"])
            + " | Content: "
            + fmt(result["content_similarity"])
        )

        print(
            "     Closest reference:",
            result["nearest_reference_title"]
        )

        print(
            "     Local status:",
            result["local_status"]
        )

    print()
    print("=" * 76)
    print("SIMILARITY ENGINE V2 COMPLETE")
    print("=" * 76)

    print("Recommendations:", len(results))
    print("Matrix cache:   ", CACHE_PATH)
    print("JSON:           ", output_json)
    print("CSV:            ", output_csv)
    print("Log:            ", LOG_PATH)

    conn.close()


if __name__ == "__main__":
    main()
