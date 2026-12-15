import argparse
import csv
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import RobustScaler

ROOT = Path(__file__).resolve().parent.parent

SETTINGS = json.loads(
    (ROOT / "config/settings.json").read_text(
        encoding="utf-8"
    )
)

DB_PATH = ROOT / SETTINGS["database"]["path"]

ENGINE_VERSION = "1.0.0"

DEFAULT_PLAYLIST = "Gentle Flow"

MODALITY_WEIGHTS = {
    "audio": 0.60,
    "style": 0.30,
    "content": 0.10
}

AUDIO_GROUPS = {
    "rhythm": {
        "weight": 0.30,
        "fields": [
            "beat_strength",
            "tempo_stability",
            "onset_density"
        ]
    },
    "timbre": {
        "weight": 0.25,
        "fields": [
            "spectral_centroid_mean",
            "spectral_centroid_std",
            "spectral_rolloff_mean",
            "spectral_bandwidth_mean",
            "spectral_contrast_mean",
            "zero_crossing_rate_mean"
        ]
    },
    "harmonic_percussive": {
        "weight": 0.20,
        "fields": [
            "percussive_energy_ratio"
        ]
    },
    "energy": {
        "weight": 0.15,
        "fields": [
            "rms_mean",
            "integrated_lufs"
        ]
    },
    "dynamics": {
        "weight": 0.10,
        "fields": [
            "rms_std",
            "dynamic_range_db",
            "loudness_range_lu"
        ]
    }
}

STYLE_FIELDS = [
    "genre",
    "vocal_description",
    "style_prompt",
    "instrumentation",
    "melodic_direction"
]

CONTENT_FIELDS = [
    "concept",
    "lyrics_text",
    "youtube_description"
]


def now():
    return datetime.now(timezone.utc).isoformat()


def normalize_text(text):
    if not text:
        return ""

    text = unicodedata.normalize("NFC", str(text))
    text = text.casefold()

    return re.sub(r"\s+", " ", text).strip()


def combine_text(row, fields):
    return normalize_text(
        " ".join(
            str(row[field])
            for field in fields
            if row[field]
        )
    )


def positive_style(row):
    text = combine_text(row, STYLE_FIELDS)

    if not row["style_prompt"]:
        original = row["original_style_prompt"] or ""

        lines = []

        for line in original.splitlines():
            line = line.strip()

            if line.startswith(
                ("-", "-", "–", "—", "−")
            ):
                continue

            if re.match(
                r"^(exclude|negative prompt|exclusions)\b",
                line,
                re.IGNORECASE
            ):
                break

            lines.append(line)

        text = normalize_text(
            text + " " + " ".join(lines)
        )

    return text


def effective_tempo(audio_bpm, prompt_bpm):
    if not audio_bpm or audio_bpm <= 0:
        return prompt_bpm

    if not prompt_bpm or prompt_bpm <= 0:
        return audio_bpm

    options = [
        audio_bpm / 2,
        audio_bpm,
        audio_bpm * 2
    ]

    best = min(
        options,
        key=lambda value: abs(
            np.log2(value / prompt_bpm)
        )
    )

    if abs(best - prompt_bpm) / prompt_bpm <= 0.15:
        return best

    return audio_bpm


def tempo_similarity(a, b):
    if not a or not b or a <= 0 or b <= 0:
        return None

    distance = min(
        abs(np.log2(a / (b * factor)))
        for factor in (0.5, 1.0, 2.0)
    )

    return float(
        np.exp(-distance / 0.20)
    )


def load_songs(conn):
    return conn.execute("""
        SELECT
            s.id AS song_id,
            s.title,
            s.status AS local_status,
            a.*,
            m.prompt_bpm,
            m.genre,
            m.vocal_description,
            m.vocal_gender,
            m.is_instrumental,
            m.style_prompt,
            m.original_style_prompt,
            m.instrumentation,
            m.melodic_direction,
            m.concept,
            m.lyrics_text,
            m.youtube_description
        FROM songs s
        JOIN audio_features a
            ON a.song_id = s.id
        LEFT JOIN song_metadata m
            ON m.song_id = s.id
        WHERE a.status = 'complete'
          AND s.status NOT IN (
              'excluded',
              'missing',
              'unavailable'
          )
        ORDER BY s.title COLLATE NOCASE
    """).fetchall()


def load_reference(conn, playlist_name):
    playlists = conn.execute("""
        SELECT playlist_id, name
        FROM reference_playlists
        WHERE name = ? COLLATE NOCASE
    """, (playlist_name,)).fetchall()

    if len(playlists) != 1:
        raise ValueError(
            f"Expected one reference playlist: "
            f"{playlist_name}"
        )

    playlist = playlists[0]

    tracks = conn.execute("""
        SELECT DISTINCT song_id
        FROM reference_playlist_tracks
        WHERE playlist_id = ?
          AND match_status = 'matched'
          AND song_id IS NOT NULL
    """, (playlist["playlist_id"],)).fetchall()

    return (
        playlist["playlist_id"],
        {row["song_id"] for row in tracks}
    )


def build_audio_matrices(rows):
    matrices = {}

    for group, spec in AUDIO_GROUPS.items():
        matrix = np.array([
            [
                float(row[field])
                if row[field] is not None
                else np.nan
                for field in spec["fields"]
            ]
            for row in rows
        ], dtype=float)

        for column in range(matrix.shape[1]):
            values = matrix[:, column]
            valid = np.isfinite(values)

            median = (
                np.median(values[valid])
                if np.any(valid)
                else 0.0
            )

            matrix[~valid, column] = median

        scaler = RobustScaler()

        matrices[group] = np.clip(
            scaler.fit_transform(matrix),
            -5.0,
            5.0
        )

    return matrices


def build_text_matrix(texts):
    if not any(texts):
        return None

    try:
        vectorizer = TfidfVectorizer(
            analyzer="char",
            ngram_range=(3, 5),
            min_df=2,
            max_features=30000,
            sublinear_tf=True,
            norm="l2"
        )

        return vectorizer.fit_transform(texts)

    except ValueError:
        return None


def text_similarity(matrix, i, j):
    if matrix is None:
        return None

    a = matrix[i]
    b = matrix[j]

    if a.nnz == 0 or b.nnz == 0:
        return None

    return float(np.clip(
        a.multiply(b).sum(),
        0.0,
        1.0
    ))


def audio_similarity(matrices, tempos, i, j):
    scores = {}

    for group, spec in AUDIO_GROUPS.items():
        matrix = matrices[group]

        distance = float(np.sqrt(
            np.mean(
                (matrix[i] - matrix[j]) ** 2
            )
        ))

        similarity = float(
            np.exp(-distance)
        )

        if group == "rhythm":
            tempo_score = tempo_similarity(
                tempos[i],
                tempos[j]
            )

            if tempo_score is not None:
                similarity = (
                    0.75 * similarity
                    + 0.25 * tempo_score
                )

        scores[group] = similarity

    total = sum(
        scores[group] * AUDIO_GROUPS[group]["weight"]
        for group in scores
    )

    return float(total), scores


def combined_similarity(audio, style, content):
    scores = {
        "audio": audio,
        "style": style,
        "content": content
    }

    available = {
        key: value
        for key, value in scores.items()
        if value is not None
    }

    total_weight = sum(
        MODALITY_WEIGHTS[key]
        for key in available
    )

    return float(
        sum(
            value * MODALITY_WEIGHTS[key]
            for key, value in available.items()
        ) / total_weight
    )


def rounded(value):
    if value is None:
        return None

    return round(float(value), 4)


def create_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS similarity_results (
            playlist_id TEXT NOT NULL,
            song_id TEXT NOT NULL,
            rank INTEGER NOT NULL,
            similarity_score REAL NOT NULL,
            audio_similarity REAL,
            style_similarity REAL,
            content_similarity REAL,
            nearest_reference_id TEXT,
            nearest_reference_title TEXT,
            nearest_references_json TEXT,
            engine_version TEXT NOT NULL,
            calculated_at TEXT NOT NULL,
            PRIMARY KEY (playlist_id, song_id),
            FOREIGN KEY (song_id)
                REFERENCES songs(id)
        )
    """)

    conn.commit()


def save_results(conn, playlist_id, results):
    create_tables(conn)

    with conn:
        conn.execute("""
            DELETE FROM similarity_results
            WHERE playlist_id = ?
        """, (playlist_id,))

        for result in results:
            conn.execute("""
                INSERT INTO similarity_results (
                    playlist_id,
                    song_id,
                    rank,
                    similarity_score,
                    audio_similarity,
                    style_similarity,
                    content_similarity,
                    nearest_reference_id,
                    nearest_reference_title,
                    nearest_references_json,
                    engine_version,
                    calculated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                playlist_id,
                result["song_id"],
                result["rank"],
                result["similarity_score"],
                result["audio_similarity"],
                result["style_similarity"],
                result["content_similarity"],
                result["nearest_reference_id"],
                result["nearest_reference_title"],
                json.dumps(
                    result["nearest_references"],
                    ensure_ascii=False
                ),
                ENGINE_VERSION,
                now()
            ))


def mean_available(neighbors, field):
    values = [
        item[field]
        for item in neighbors
        if item[field] is not None
    ]

    return (
        float(np.mean(values))
        if values
        else None
    )


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--playlist",
        default=DEFAULT_PLAYLIST
    )

    parser.add_argument(
        "--top",
        type=int,
        default=30
    )

    parser.add_argument(
        "--neighbors",
        type=int,
        default=5
    )

    args = parser.parse_args()

    if args.top < 1 or args.neighbors < 1:
        parser.error(
            "--top and --neighbors must be positive"
        )

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    rows = load_songs(conn)

    playlist_id, reference_ids = load_reference(
        conn,
        args.playlist
    )

    reference_indices = [
        i for i, row in enumerate(rows)
        if row["song_id"] in reference_ids
    ]

    candidate_indices = [
        i for i, row in enumerate(rows)
        if row["song_id"] not in reference_ids
    ]

    if not reference_indices:
        raise RuntimeError(
            "No analyzed reference songs found"
        )

    print("=" * 72)
    print("SYNCIF MUSIC STUDIO — SIMILARITY ENGINE")
    print("=" * 72)

    print("Engine version:  ", ENGINE_VERSION)
    print("Reference:       ", args.playlist)
    print("Analyzed songs:  ", len(rows))
    print("Reference songs: ", len(reference_indices))
    print("Candidates:      ", len(candidate_indices))
    print(
        "Missing reference songs:",
        len(reference_ids) - len(reference_indices)
    )

    print("\nBuilding audio feature matrices...")

    audio_matrices = build_audio_matrices(rows)

    tempos = [
        effective_tempo(
            row["tempo_bpm"],
            row["prompt_bpm"]
        )
        for row in rows
    ]

    print("Building style feature matrix...")

    style_matrix = build_text_matrix([
        positive_style(row)
        for row in rows
    ])

    print("Building content feature matrix...")

    content_matrix = build_text_matrix([
        combine_text(row, CONTENT_FIELDS)
        for row in rows
    ])

    print("Calculating similarities...")

    results = []

    for i in candidate_indices:
        row = rows[i]
        neighbors = []

        for j in reference_indices:
            audio, groups = audio_similarity(
                audio_matrices,
                tempos,
                i,
                j
            )

            style = text_similarity(
                style_matrix,
                i,
                j
            )

            content = text_similarity(
                content_matrix,
                i,
                j
            )

            total = combined_similarity(
                audio,
                style,
                content
            )

            neighbors.append({
                "song_id": rows[j]["song_id"],
                "title": rows[j]["title"],
                "similarity_score": total,
                "audio_similarity": audio,
                "style_similarity": style,
                "content_similarity": content,
                "audio_groups": groups
            })

        neighbors.sort(
            key=lambda item: item["similarity_score"],
            reverse=True
        )

        nearest = neighbors[:args.neighbors]
        best = nearest[0]

        result = {
            "song_id": row["song_id"],
            "title": row["title"],
            "local_status": row["local_status"],
            "duration_seconds": row["duration_seconds"],
            "detected_bpm": rounded(row["tempo_bpm"]),
            "prompt_bpm": rounded(row["prompt_bpm"]),
            "effective_bpm": rounded(tempos[i]),
            "percussive_energy_ratio": rounded(
                row["percussive_energy_ratio"]
            ),
            "similarity_score": float(np.mean([
                item["similarity_score"]
                for item in nearest
            ])),
            "audio_similarity": mean_available(
                nearest,
                "audio_similarity"
            ),
            "style_similarity": mean_available(
                nearest,
                "style_similarity"
            ),
            "content_similarity": mean_available(
                nearest,
                "content_similarity"
            ),
            "nearest_reference_id": best["song_id"],
            "nearest_reference_title": best["title"],
            "nearest_references": nearest
        }

        results.append(result)

    results.sort(
        key=lambda item: item["similarity_score"],
        reverse=True
    )

    for rank, result in enumerate(results, 1):
        result["rank"] = rank

    save_results(
        conn,
        playlist_id,
        results
    )

    slug = re.sub(
        r"[^\w]+",
        "_",
        args.playlist.casefold()
    ).strip("_") or "playlist"

    output_json = (
        ROOT / "playlists"
        / f"{slug}_recommendations.json"
    )

    output_csv = (
        ROOT / "playlists"
        / f"{slug}_recommendations.csv"
    )

    summary = {
        "engine_version": ENGINE_VERSION,
        "calculated_at": now(),
        "playlist_id": playlist_id,
        "playlist_name": args.playlist,
        "analyzed_songs": len(rows),
        "reference_songs": len(reference_indices),
        "candidate_songs": len(candidate_indices),
        "missing_reference_songs": (
            len(reference_ids) - len(reference_indices)
        ),
        "neighbors": args.neighbors,
        "modality_weights": MODALITY_WEIGHTS,
        "audio_groups": AUDIO_GROUPS
    }

    output_json.write_text(
        json.dumps(
            {
                "summary": summary,
                "recommendations": results
            },
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    csv_fields = [
        "rank",
        "title",
        "similarity_score",
        "audio_similarity",
        "style_similarity",
        "content_similarity",
        "nearest_reference_title",
        "detected_bpm",
        "prompt_bpm",
        "effective_bpm",
        "percussive_energy_ratio",
        "duration_seconds",
        "local_status",
        "song_id"
    ]

    with output_csv.open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=csv_fields,
            extrasaction="ignore"
        )

        writer.writeheader()
        writer.writerows(results)

    print()
    print("=" * 72)
    print("TOP RECOMMENDATIONS")
    print("=" * 72)

    for result in results[:args.top]:
        print(
            f"{result['rank']:3d}. "
            f"{result['title']}"
        )

        print(
            f"     Similarity: "
            f"{result['similarity_score'] * 100:.1f}"
            f" | Audio: "
            f"{result['audio_similarity'] * 100:.1f}"
        )

        print(
            f"     Closest reference: "
            f"{result['nearest_reference_title']}"
        )

        print(
            f"     Local status: "
            f"{result['local_status']}"
        )

    print()
    print("=" * 72)
    print("SIMILARITY ANALYSIS COMPLETE")
    print("=" * 72)

    print("Recommendations:", len(results))
    print("JSON:", output_json)
    print("CSV: ", output_csv)

    conn.close()


if __name__ == "__main__":
    main()
