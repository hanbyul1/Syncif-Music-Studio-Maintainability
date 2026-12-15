import argparse
import hashlib
import json
import math
import re
import sqlite3
import subprocess
import traceback
from datetime import datetime, timezone
from pathlib import Path

import librosa
import numpy as np
from tqdm import tqdm


ROOT = Path(__file__).resolve().parent.parent

SETTINGS = json.loads(
    (ROOT / "config/settings.json").read_text(
        encoding="utf-8"
    )
)

DB_PATH = ROOT / SETTINGS["database"]["path"]
LOG_PATH = ROOT / "logs/audio_analysis.json"

ANALYZER_VERSION = "1.0.0"

ANALYSIS_SR = 22050
HOP_LENGTH = 512
N_FFT = 2048
TRANSITION_SECONDS = 10


FEATURE_COLUMNS = {
    "duration_seconds": "REAL",
    "original_sample_rate": "INTEGER",
    "channels": "INTEGER",
    "tempo_bpm": "REAL",
    "beat_count": "INTEGER",
    "beat_strength": "REAL",
    "tempo_stability": "REAL",
    "onset_density": "REAL",
    "rms_mean": "REAL",
    "rms_std": "REAL",
    "peak_amplitude": "REAL",
    "dynamic_range_db": "REAL",
    "integrated_lufs": "REAL",
    "loudness_range_lu": "REAL",
    "true_peak_dbtp": "REAL",
    "spectral_centroid_mean": "REAL",
    "spectral_centroid_std": "REAL",
    "spectral_rolloff_mean": "REAL",
    "spectral_bandwidth_mean": "REAL",
    "spectral_contrast_mean": "REAL",
    "zero_crossing_rate_mean": "REAL",
    "harmonic_energy_ratio": "REAL",
    "percussive_energy_ratio": "REAL",
    "intro_rms": "REAL",
    "outro_rms": "REAL",
    "intro_relative_energy": "REAL",
    "outro_relative_energy": "REAL",
    "silence_ratio": "REAL"
}


def now():
    return datetime.now(timezone.utc).isoformat()


def finite(value):
    if value is None:
        return None

    value = float(value)

    return value if math.isfinite(value) else None


def create_table(conn):
    columns = ",\n".join(
        f"{name} {kind}"
        for name, kind in FEATURE_COLUMNS.items()
    )

    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS audio_features (
            song_id TEXT PRIMARY KEY,
            audio_path TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL,
            analyzer_version TEXT NOT NULL,
            analyzed_at TEXT NOT NULL,
            status TEXT NOT NULL,
            error_message TEXT,
            {columns},
            FOREIGN KEY (song_id) REFERENCES songs(id)
        )
    """)

    conn.commit()


def fingerprint(path):
    stat = path.stat()

    data = {
        "path": str(path),
        "size": stat.st_size,
        "modified_ns": stat.st_mtime_ns
    }

    return hashlib.sha256(
        json.dumps(
            data,
            sort_keys=True
        ).encode("utf-8")
    ).hexdigest()


def probe_audio(path):
    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-select_streams", "a:0",
            "-show_entries",
            "stream=sample_rate,channels:format=duration",
            "-of", "json",
            str(path)
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60
    )

    data = json.loads(result.stdout)
    stream = data["streams"][0]

    return {
        "duration_seconds": float(
            data["format"]["duration"]
        ),
        "original_sample_rate": int(
            stream["sample_rate"]
        ),
        "channels": int(
            stream["channels"]
        )
    }


def analyze_loudness(path):
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-i", str(path),
            "-vn",
            "-af",
            "loudnorm=I=-14:TP=-1:LRA=11:print_format=json",
            "-f", "null", "-"
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=300
    )

    matches = re.findall(
        r'\{\s*"input_i".*?\}',
        result.stderr,
        flags=re.DOTALL
    )

    if not matches:
        raise RuntimeError(
            "FFmpeg loudness result not found"
        )

    data = json.loads(matches[-1])

    return {
        "integrated_lufs": finite(data["input_i"]),
        "loudness_range_lu": finite(data["input_lra"]),
        "true_peak_dbtp": finite(data["input_tp"])
    }


def calculate_rms(y):
    if len(y) == 0:
        return 0.0

    return float(
        np.sqrt(np.mean(np.square(y)))
    )


def analyze_audio(path):
    features = probe_audio(path)

    y, sr = librosa.load(
        str(path),
        sr=ANALYSIS_SR,
        mono=True
    )

    if len(y) == 0:
        raise ValueError("Empty audio")

    if not np.all(np.isfinite(y)):
        raise ValueError("Invalid audio samples")

    if np.max(np.abs(y)) < 1e-8:
        raise ValueError("Silent audio")

    # --------------------------------
    # Energy and dynamics
    # --------------------------------

    rms = librosa.feature.rms(
        y=y,
        frame_length=N_FFT,
        hop_length=HOP_LENGTH
    )[0]

    features["rms_mean"] = float(np.mean(rms))
    features["rms_std"] = float(np.std(rms))

    features["peak_amplitude"] = float(
        np.max(np.abs(y))
    )

    rms_db = 20 * np.log10(
        np.maximum(rms, 1e-10)
    )

    features["dynamic_range_db"] = float(
        np.percentile(rms_db, 95)
        - np.percentile(rms_db, 10)
    )

    features["silence_ratio"] = float(
        np.mean(rms_db < -50)
    )

    # --------------------------------
    # Tempo and rhythm
    # --------------------------------

    onset_env = librosa.onset.onset_strength(
        y=y,
        sr=sr,
        hop_length=HOP_LENGTH
    )

    tempo, beats = librosa.beat.beat_track(
        onset_envelope=onset_env,
        sr=sr,
        hop_length=HOP_LENGTH
    )

    tempo = float(
        np.asarray(tempo).reshape(-1)[0]
    )

    features["tempo_bpm"] = (
        tempo if tempo > 0 else None
    )

    features["beat_count"] = int(len(beats))

    if len(beats) > 0:
        features["beat_strength"] = float(
            np.mean(onset_env[beats])
        )
    else:
        features["beat_strength"] = None

    if len(beats) >= 3:
        intervals = np.diff(
            librosa.frames_to_time(
                beats,
                sr=sr,
                hop_length=HOP_LENGTH
            )
        )

        mean_interval = np.mean(intervals)

        if mean_interval > 0:
            features["tempo_stability"] = float(
                1.0 / (
                    1.0
                    + np.std(intervals)
                    / mean_interval
                )
            )
        else:
            features["tempo_stability"] = None
    else:
        features["tempo_stability"] = None

    onsets = librosa.onset.onset_detect(
        onset_envelope=onset_env,
        sr=sr,
        hop_length=HOP_LENGTH
    )

    features["onset_density"] = float(
        len(onsets) / (len(y) / sr)
    )

    # --------------------------------
    # Spectral characteristics
    # --------------------------------

    S = np.abs(
        librosa.stft(
            y,
            n_fft=N_FFT,
            hop_length=HOP_LENGTH
        )
    )

    centroid = librosa.feature.spectral_centroid(
        S=S,
        sr=sr
    )

    features["spectral_centroid_mean"] = float(
        np.mean(centroid)
    )

    features["spectral_centroid_std"] = float(
        np.std(centroid)
    )

    features["spectral_rolloff_mean"] = float(
        np.mean(
            librosa.feature.spectral_rolloff(
                S=S,
                sr=sr
            )
        )
    )

    features["spectral_bandwidth_mean"] = float(
        np.mean(
            librosa.feature.spectral_bandwidth(
                S=S,
                sr=sr
            )
        )
    )

    features["spectral_contrast_mean"] = float(
        np.mean(
            librosa.feature.spectral_contrast(
                S=S,
                sr=sr
            )
        )
    )

    features["zero_crossing_rate_mean"] = float(
        np.mean(
            librosa.feature.zero_crossing_rate(
                y,
                frame_length=N_FFT,
                hop_length=HOP_LENGTH
            )
        )
    )

    # --------------------------------
    # Harmonic and percussive energy
    # --------------------------------

    harmonic, percussive = librosa.decompose.hpss(S)

    harmonic_energy = float(
        np.sum(harmonic ** 2, dtype=np.float64)
    )

    percussive_energy = float(
        np.sum(percussive ** 2, dtype=np.float64)
    )

    total_energy = (
        harmonic_energy + percussive_energy
    )

    if total_energy > 0:
        features["harmonic_energy_ratio"] = (
            harmonic_energy / total_energy
        )

        features["percussive_energy_ratio"] = (
            percussive_energy / total_energy
        )
    else:
        features["harmonic_energy_ratio"] = None
        features["percussive_energy_ratio"] = None

    del S, harmonic, percussive

    # --------------------------------
    # Intro and outro characteristics
    # --------------------------------

    n = min(
        int(sr * TRANSITION_SECONDS),
        len(y)
    )

    intro_rms = calculate_rms(y[:n])
    outro_rms = calculate_rms(y[-n:])
    overall_rms = calculate_rms(y)

    features["intro_rms"] = intro_rms
    features["outro_rms"] = outro_rms

    features["intro_relative_energy"] = (
        intro_rms / max(overall_rms, 1e-10)
    )

    features["outro_relative_energy"] = (
        outro_rms / max(overall_rms, 1e-10)
    )

    # --------------------------------
    # Loudness and true peak
    # --------------------------------

    features.update(analyze_loudness(path))

    return {
        key: finite(value)
        for key, value in features.items()
    }


def save_result(
    conn,
    song_id,
    path,
    source_fingerprint,
    status,
    features=None,
    error=None
):
    record = {
        "song_id": song_id,
        "audio_path": str(path),
        "source_fingerprint": source_fingerprint,
        "analyzer_version": ANALYZER_VERSION,
        "analyzed_at": now(),
        "status": status,
        "error_message": error
    }

    features = features or {}

    for key in FEATURE_COLUMNS:
        record[key] = features.get(key)

    columns = list(record.keys())

    placeholders = ", ".join(
        "?" for _ in columns
    )

    updates = ", ".join(
        f"{key}=excluded.{key}"
        for key in columns
        if key != "song_id"
    )

    conn.execute(
        f"""
        INSERT INTO audio_features (
            {", ".join(columns)}
        )
        VALUES ({placeholders})
        ON CONFLICT(song_id)
        DO UPDATE SET {updates}
        """,
        tuple(record[key] for key in columns)
    )

    conn.commit()


def main():
    parser = argparse.ArgumentParser(
        description="SYNCIF Audio Analyzer"
    )

    parser.add_argument(
        "--limit",
        type=int
    )

    parser.add_argument(
        "--song",
        type=str
    )

    parser.add_argument(
        "--force",
        action="store_true"
    )

    args = parser.parse_args()

    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")

    create_table(conn)

    songs = conn.execute("""
        SELECT
            s.id,
            s.title,
            f.file_path
        FROM songs s
        JOIN song_files f
            ON s.id = f.song_id
        WHERE f.file_type = 'audio'
          AND s.status NOT IN (
              'excluded',
              'missing',
              'unavailable'
          )
        ORDER BY s.title COLLATE NOCASE
    """).fetchall()

    if args.song:
        songs = [
            song for song in songs
            if args.song.casefold()
            in song[1].casefold()
        ]

    pending = []
    skipped = 0

    for song_id, title, file_path in songs:
        path = Path(file_path)

        try:
            fp = fingerprint(path)
        except OSError:
            fp = "unavailable"

        previous = conn.execute("""
            SELECT
                source_fingerprint,
                analyzer_version,
                status
            FROM audio_features
            WHERE song_id = ?
        """, (song_id,)).fetchone()

        if (
            not args.force
            and previous
            and previous[0] == fp
            and previous[1] == ANALYZER_VERSION
            and previous[2] == "complete"
        ):
            skipped += 1
            continue

        pending.append(
            (song_id, title, path, fp)
        )

    if args.limit is not None:
        pending = pending[:args.limit]

    print()
    print("=" * 60)
    print("SYNCIF MUSIC STUDIO — AUDIO ANALYZER")
    print("=" * 60)
    print(f"Analyzer version: {ANALYZER_VERSION}")
    print(f"Eligible songs:   {len(songs)}")
    print(f"Already analyzed: {skipped}")
    print(f"Pending this run: {len(pending)}")
    print()

    completed = 0
    failed = 0
    errors = []

    try:
        for song_id, title, path, fp in tqdm(
            pending,
            desc="Analyzing",
            unit="song"
        ):
            try:
                features = analyze_audio(path)

                if fingerprint(path) != fp:
                    raise RuntimeError(
                        "Audio changed during analysis"
                    )

                save_result(
                    conn,
                    song_id,
                    path,
                    fp,
                    "complete",
                    features=features
                )

                completed += 1

                bpm = features.get("tempo_bpm")
                lufs = features.get("integrated_lufs")
                percussion = features.get(
                    "percussive_energy_ratio"
                )

                bpm_text = (
                    f"{bpm:.1f}"
                    if bpm is not None else "N/A"
                )

                lufs_text = (
                    f"{lufs:.1f}"
                    if lufs is not None else "N/A"
                )

                percussion_text = (
                    f"{percussion:.3f}"
                    if percussion is not None else "N/A"
                )

                tqdm.write(
                    f"OK: {title}"
                    f" | BPM={bpm_text}"
                    f" | LUFS={lufs_text}"
                    f" | Percussion={percussion_text}"
                )

            except Exception as exc:
                failed += 1

                errors.append({
                    "title": title,
                    "path": str(path),
                    "error": str(exc),
                    "traceback": traceback.format_exc()
                })

                save_result(
                    conn,
                    song_id,
                    path,
                    fp,
                    "error",
                    error=str(exc)
                )

                tqdm.write(
                    f"ERROR: {title}: {exc}"
                )

    except KeyboardInterrupt:
        print("\nAnalysis interrupted.")
        print("Completed results have been saved.")

    finally:
        summary = {
            "analyzer_version": ANALYZER_VERSION,
            "finished_at": now(),
            "eligible": len(songs),
            "skipped": skipped,
            "scheduled": len(pending),
            "completed": completed,
            "failed": failed,
            "errors": errors
        }

        LOG_PATH.parent.mkdir(
            parents=True,
            exist_ok=True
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
        print("=" * 60)
        print("AUDIO ANALYSIS SUMMARY")
        print("=" * 60)
        print(f"Completed: {completed}")
        print(f"Failed:    {failed}")
        print(f"Skipped:   {skipped}")
        print(f"Log:       {LOG_PATH}")
        print()


if __name__ == "__main__":
    main()
