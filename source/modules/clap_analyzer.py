import os
from pathlib import Path

os.environ["HF_HOME"] = str(
    Path(__file__).resolve().parent.parent / "cache/models"
)

import argparse
import hashlib
import json
import sqlite3
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import librosa
import numpy as np
import torch

from tqdm import tqdm
from transformers import ClapModel, ClapProcessor


ROOT = Path(__file__).resolve().parent.parent

SETTINGS = json.loads(
    (ROOT / "config/settings.json").read_text(
        encoding="utf-8"
    )
)

DB_PATH = ROOT / SETTINGS["database"]["path"]

LOG_PATH = ROOT / "logs/clap_analysis.json"

ANALYZER_VERSION = "1.0.0"

MODEL_NAME = "laion/clap-htsat-fused"

SAMPLE_RATE = 48000
SEGMENT_SECONDS = 10
NUM_SEGMENTS = 5
EMBEDDING_DIM = 512


def now():
    return datetime.now(timezone.utc).isoformat()


def select_device(requested):
    if requested == "auto":
        return (
            "mps"
            if torch.backends.mps.is_available()
            else "cpu"
        )

    if requested == "mps":
        if not torch.backends.mps.is_available():
            raise RuntimeError("MPS is not available")

    return requested


def create_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS clap_embeddings (
            song_id TEXT PRIMARY KEY,
            audio_path TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL,
            analyzer_version TEXT NOT NULL,
            model_name TEXT NOT NULL,
            model_revision TEXT,
            analyzed_at TEXT NOT NULL,
            status TEXT NOT NULL,
            error_message TEXT,

            duration_seconds REAL,
            sample_rate INTEGER,
            segment_seconds REAL,
            segment_count INTEGER,
            embedding_dimension INTEGER,

            full_embedding BLOB,
            core_embedding BLOB,
            intro_embedding BLOB,
            outro_embedding BLOB,
            segment_embeddings BLOB,

            segment_positions_json TEXT,

            internal_consistency REAL,
            core_consistency REAL,
            intro_core_similarity REAL,
            outro_core_similarity REAL,
            intro_outro_similarity REAL,

            inference_seconds REAL,
            processing_seconds REAL,

            FOREIGN KEY (song_id)
                REFERENCES songs(id)
        )
    """)

    conn.commit()


def source_fingerprint(path, model_revision):
    stat = path.stat()

    data = {
        "path": str(path),
        "size": stat.st_size,
        "modified_ns": stat.st_mtime_ns,
        "model": MODEL_NAME,
        "model_revision": model_revision,
        "version": ANALYZER_VERSION,
        "sample_rate": SAMPLE_RATE,
        "segment_seconds": SEGMENT_SECONDS,
        "segment_count": NUM_SEGMENTS
    }

    return hashlib.sha256(
        json.dumps(
            data,
            sort_keys=True
        ).encode("utf-8")
    ).hexdigest()


def load_songs(conn):
    return conn.execute("""
        SELECT
            s.id AS song_id,
            s.title,
            s.status AS local_status,
            a.audio_path,
            a.duration_seconds
        FROM songs s
        JOIN audio_features a
            ON a.song_id = s.id
        WHERE a.status = 'complete'
          AND s.status NOT IN (
              'excluded',
              'missing',
              'unavailable'
          )
        ORDER BY s.title COLLATE NOCASE
    """).fetchall()


def already_analyzed(conn, song_id, fingerprint):
    row = conn.execute("""
        SELECT
            status,
            source_fingerprint,
            analyzer_version,
            model_name
        FROM clap_embeddings
        WHERE song_id = ?
    """, (song_id,)).fetchone()

    if row is None:
        return False

    return (
        row["status"] == "complete"
        and row["source_fingerprint"] == fingerprint
        and row["analyzer_version"] == ANALYZER_VERSION
        and row["model_name"] == MODEL_NAME
    )


def normalize_vector(vector):
    vector = np.asarray(
        vector,
        dtype=np.float32
    )

    norm = np.linalg.norm(vector)

    if not np.isfinite(norm) or norm <= 0:
        raise ValueError("Invalid embedding norm")

    return vector / norm


def normalize_matrix(matrix):
    matrix = np.asarray(
        matrix,
        dtype=np.float32
    )

    norms = np.linalg.norm(
        matrix,
        axis=1,
        keepdims=True
    )

    if not np.isfinite(norms).all():
        raise ValueError("Non-finite embedding norms")

    if np.any(norms <= 0):
        raise ValueError("Zero-length embedding")

    return matrix / norms


def vector_blob(vector):
    return np.asarray(
        vector,
        dtype="<f4"
    ).tobytes()


def mean_pairwise_similarity(matrix):
    if len(matrix) < 2:
        return None

    similarities = matrix @ matrix.T

    indices = np.triu_indices(
        len(matrix),
        k=1
    )

    return float(
        np.mean(similarities[indices])
    )


def cosine_similarity(a, b):
    return float(
        np.clip(
            np.dot(a, b),
            -1.0,
            1.0
        )
    )


def extract_segments(audio):
    segment_samples = int(
        SEGMENT_SECONDS * SAMPLE_RATE
    )

    max_start = max(
        0,
        len(audio) - segment_samples
    )

    positions = np.linspace(
        0,
        max_start,
        NUM_SEGMENTS
    ).astype(np.int64)

    segments = []

    for start in positions:
        segment = audio[
            start:start + segment_samples
        ]

        if len(segment) < segment_samples:
            segment = np.pad(
                segment,
                (
                    0,
                    segment_samples - len(segment)
                )
            )

        segments.append(
            np.asarray(
                segment,
                dtype=np.float32
            )
        )

    return segments, positions


def extract_model_output(output):
    if torch.is_tensor(output):
        return output

    for field in (
        "audio_embeds",
        "pooler_output"
    ):
        value = getattr(
            output,
            field,
            None
        )

        if torch.is_tensor(value):
            return value

    raise TypeError(
        f"Unsupported CLAP output: {type(output)}"
    )


def analyze_song(
    audio_path,
    processor,
    model,
    device
):
    started = time.perf_counter()

    audio, sr = librosa.load(
        str(audio_path),
        sr=SAMPLE_RATE,
        mono=True,
        dtype=np.float32
    )

    if len(audio) == 0:
        raise ValueError("Empty audio file")

    if not np.isfinite(audio).all():
        raise ValueError("Non-finite audio samples")

    duration = len(audio) / sr

    segments, positions = extract_segments(
        audio
    )

    inputs = processor(
        audio=segments,
        sampling_rate=SAMPLE_RATE,
        return_tensors="pt"
    )

    inputs = {
        key: value.to(device)
        for key, value in inputs.items()
    }

    inference_started = time.perf_counter()

    with torch.inference_mode():
        output = model.get_audio_features(
            **inputs
        )

        features = extract_model_output(
            output
        )

    if device == "mps":
        torch.mps.synchronize()

    inference_seconds = (
        time.perf_counter()
        - inference_started
    )

    embeddings = features.detach().float().cpu().numpy()

    expected_shape = (
        NUM_SEGMENTS,
        EMBEDDING_DIM
    )

    if embeddings.shape != expected_shape:
        raise ValueError(
            f"Unexpected embedding shape: "
            f"{embeddings.shape}; "
            f"expected {expected_shape}"
        )

    if not np.isfinite(embeddings).all():
        raise ValueError(
            "Non-finite embedding values"
        )

    embeddings = normalize_matrix(
        embeddings
    )

    full_embedding = normalize_vector(
        np.mean(
            embeddings,
            axis=0
        )
    )

    core_segments = embeddings[1:-1]

    core_embedding = normalize_vector(
        np.mean(
            core_segments,
            axis=0
        )
    )

    intro_embedding = embeddings[0]
    outro_embedding = embeddings[-1]

    return {
        "duration_seconds": duration,
        "sample_rate": sr,
        "segment_seconds": SEGMENT_SECONDS,
        "segment_count": NUM_SEGMENTS,
        "embedding_dimension": EMBEDDING_DIM,

        "full_embedding": vector_blob(
            full_embedding
        ),

        "core_embedding": vector_blob(
            core_embedding
        ),

        "intro_embedding": vector_blob(
            intro_embedding
        ),

        "outro_embedding": vector_blob(
            outro_embedding
        ),

        "segment_embeddings": vector_blob(
            embeddings
        ),

        "segment_positions_json": json.dumps(
            (positions / sr).tolist()
        ),

        "internal_consistency":
            mean_pairwise_similarity(
                embeddings
            ),

        "core_consistency":
            mean_pairwise_similarity(
                core_segments
            ),

        "intro_core_similarity":
            cosine_similarity(
                intro_embedding,
                core_embedding
            ),

        "outro_core_similarity":
            cosine_similarity(
                outro_embedding,
                core_embedding
            ),

        "intro_outro_similarity":
            cosine_similarity(
                intro_embedding,
                outro_embedding
            ),

        "inference_seconds": inference_seconds,

        "processing_seconds": (
            time.perf_counter() - started
        )
    }


def save_record(
    conn,
    song,
    fingerprint,
    model_revision,
    status,
    features=None,
    error_message=None
):
    record = {
        "song_id": song["song_id"],
        "audio_path": song["audio_path"],
        "source_fingerprint": fingerprint,
        "analyzer_version": ANALYZER_VERSION,
        "model_name": MODEL_NAME,
        "model_revision": model_revision,
        "analyzed_at": now(),
        "status": status,
        "error_message": error_message
    }

    if features:
        record.update(features)

    columns = list(record.keys())

    placeholders = ", ".join(
        "?" for _ in columns
    )

    sql = f"""
        INSERT OR REPLACE INTO clap_embeddings (
            {", ".join(columns)}
        )
        VALUES ({placeholders})
    """

    with conn:
        conn.execute(
            sql,
            [record[column] for column in columns]
        )


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--limit",
        type=int,
        default=None
    )

    parser.add_argument(
        "--song",
        type=str,
        default=None
    )

    parser.add_argument(
        "--force",
        action="store_true"
    )

    parser.add_argument(
        "--device",
        choices=["auto", "mps", "cpu"],
        default="auto"
    )

    parser.add_argument(
        "--revision",
        default=None
    )

    args = parser.parse_args()

    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")

    device = select_device(
        args.device
    )

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    conn.execute(
        "PRAGMA foreign_keys = ON"
    )

    create_tables(conn)

    songs = load_songs(conn)

    if args.song:
        songs = [
            song for song in songs
            if args.song.casefold()
            in song["title"].casefold()
        ]

    if not songs:
        conn.close()
        raise RuntimeError("No eligible songs found")

    print("=" * 72)
    print("SYNCIF MUSIC STUDIO — CLAP ANALYZER")
    print("=" * 72)

    print("Analyzer version:", ANALYZER_VERSION)
    print("Model:           ", MODEL_NAME)
    print("Device:          ", device)
    print("Eligible songs:  ", len(songs))
    print("Segments/song:   ", NUM_SEGMENTS)
    print("Segment length:  ", SEGMENT_SECONDS)
    print("Embedding dim:   ", EMBEDDING_DIM)

    print("\nLoading CLAP processor...")

    processor = ClapProcessor.from_pretrained(
        MODEL_NAME,
        revision=args.revision,
        local_files_only=True
    )

    print("Loading CLAP model...")

    model = ClapModel.from_pretrained(
        MODEL_NAME,
        revision=args.revision,
        local_files_only=True
    )

    model_revision = (
        getattr(
            model.config,
            "_commit_hash",
            None
        )
        or args.revision
        or "cached-unresolved"
    )

    model = model.to(device)
    model.eval()

    print("Model revision:  ", model_revision)

    pending = []
    skipped = 0
    failures = []

    for song in songs:
        path = Path(
            song["audio_path"]
        )

        try:
            fingerprint = source_fingerprint(
                path,
                model_revision
            )

        except OSError as error:
            failures.append({
                "song_id": song["song_id"],
                "title": song["title"],
                "error": str(error)
            })

            save_record(
                conn,
                song,
                "unavailable",
                model_revision,
                "failed",
                error_message=str(error)
            )

            continue

        if (
            not args.force
            and already_analyzed(
                conn,
                song["song_id"],
                fingerprint
            )
        ):
            skipped += 1
            continue

        pending.append(
            (song, path, fingerprint)
        )

    if args.limit is not None:
        pending = pending[:args.limit]

    print()
    print("Already analyzed:", skipped)
    print("Pending this run:", len(pending))
    print()

    completed = 0
    interrupted = False

    started = time.perf_counter()

    try:
        for song, path, fingerprint in tqdm(
            pending,
            desc="CLAP analysis",
            unit="song"
        ):
            try:
                features = analyze_song(
                    path,
                    processor,
                    model,
                    device
                )

                save_record(
                    conn,
                    song,
                    fingerprint,
                    model_revision,
                    "complete",
                    features=features
                )

                completed += 1

                tqdm.write(
                    f"OK: {song['title']}"
                    f" | Internal="
                    f"{features['internal_consistency']:.3f}"
                    f" | Core="
                    f"{features['core_consistency']:.3f}"
                    f" | Time="
                    f"{features['processing_seconds']:.2f}s"
                )

            except Exception as error:
                failures.append({
                    "song_id": song["song_id"],
                    "title": song["title"],
                    "error": str(error),
                    "traceback": traceback.format_exc()
                })

                save_record(
                    conn,
                    song,
                    fingerprint,
                    model_revision,
                    "failed",
                    error_message=str(error)
                )

                tqdm.write(
                    f"FAILED: {song['title']}"
                    f" | {error}"
                )

    except KeyboardInterrupt:
        interrupted = True

        print(
            "\nInterrupted. "
            "Completed songs have been saved."
        )

    elapsed = time.perf_counter() - started

    total_complete = conn.execute("""
        SELECT COUNT(*)
        FROM clap_embeddings
        WHERE status = 'complete'
    """).fetchone()[0]

    summary = {
        "analyzer_version": ANALYZER_VERSION,
        "model_name": MODEL_NAME,
        "model_revision": model_revision,
        "device": device,
        "completed_at": now(),
        "eligible_songs": len(songs),
        "pending_this_run": len(pending),
        "completed_this_run": completed,
        "failed_this_run": len(failures),
        "skipped": skipped,
        "total_complete_in_database": total_complete,
        "interrupted": interrupted,
        "elapsed_seconds": elapsed,
        "failures": failures
    }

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
    print("=" * 72)
    print("CLAP ANALYSIS SUMMARY")
    print("=" * 72)

    print("Completed this run:", completed)
    print("Failed this run:   ", len(failures))
    print("Skipped:           ", skipped)
    print("Total in database: ", total_complete)
    print("Interrupted:       ", interrupted)
    print(f"Elapsed time:       {elapsed:.2f}s")

    if completed:
        print(
            f"Average time/song:  "
            f"{elapsed / completed:.2f}s"
        )

    print("Log:", LOG_PATH)

    print("=" * 72)


if __name__ == "__main__":
    main()
