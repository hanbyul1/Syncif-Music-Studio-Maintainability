import argparse
import json
import math
import shutil
import subprocess
import tempfile
import uuid

from pathlib import Path
from datetime import datetime, timezone

import numpy as np
import soundfile as sf


ROOT = Path(__file__).resolve().parent.parent

SETTINGS = json.loads(
    (ROOT / "config/settings.json").read_text(
        encoding="utf-8"
    )
)

VERSION = "1.0.0"

SAMPLE_RATE = 44100
CHANNELS = 2
TARGET_LUFS = -14.0
TARGET_PEAK = -1.0
BLOCK_SIZE = 65536


def now():

    return datetime.now(timezone.utc).isoformat()


def run_command(command):

    result = subprocess.run(
        command,
        capture_output=True,
        text=True
    )

    if result.returncode != 0:

        raise ValueError(
            result.stderr[-4000:]
        )

    return result


def measure_audio(path):

    result = run_command([
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-i", str(path),
        "-af",
        "loudnorm=I=-14:TP=-1:LRA=11:print_format=json",
        "-f", "null",
        "-"
    ])

    text = result.stderr

    start = text.rfind("{")
    end = text.rfind("}")

    if start < 0 or end < start:

        raise ValueError(
            f"Loudness measurement failed: {path}"
        )

    data = json.loads(
        text[start:end + 1]
    )

    measurement = {
        "integrated_lufs": float(data["input_i"]),
        "true_peak_dbtp": float(data["input_tp"]),
        "loudness_range_lu": float(data["input_lra"])
    }

    if not all(
        math.isfinite(value)
        for value in measurement.values()
    ):

        raise ValueError(
            f"Invalid loudness measurement: {path}"
        )

    return measurement


def calculate_gain(lufs, peak):

    desired_gain = TARGET_LUFS - lufs

    safe_gain = TARGET_PEAK - peak

    return min(
        desired_gain,
        safe_gain
    )


def validate_sources(manifest):

    tracks = manifest["tracks"]

    if not tracks:

        raise ValueError("Empty playlist.")

    ids = [
        row["song_id"]
        for row in tracks
    ]

    if len(ids) != len(set(ids)):

        raise ValueError("Duplicate songs.")

    crossfade = float(
        manifest["crossfade_seconds"]
    )

    if (
        not math.isfinite(crossfade)
        or crossfade < 0
        or crossfade > 15
    ):

        raise ValueError("Invalid crossfade.")

    for row in tracks:

        path = Path(row["audio_path"])

        if not path.is_file():

            raise ValueError(
                f"Missing source: {path}"
            )

        stat = path.stat()

        if (
            stat.st_size != row["audio_size"]
            or stat.st_mtime_ns
                != row["audio_modified_ns"]
        ):

            raise ValueError(
                f"Source changed: {path}"
            )

        if row["duration_seconds"] <= 2 * crossfade:

            raise ValueError(
                f"Track too short: {row['title']}"
            )


def prepare_track(row, directory):

    source = Path(row["audio_path"])

    destination = (
        directory / f"{row['song_id']}.wav"
    )

    run_command([
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(source),
        "-vn",
        "-ar", str(SAMPLE_RATE),
        "-ac", str(CHANNELS),
        "-c:a", "pcm_f32le",
        str(destination)
    ])

    measurement = measure_audio(
        destination
    )

    gain = calculate_gain(
        measurement["integrated_lufs"],
        measurement["true_peak_dbtp"]
    )

    info = sf.info(destination)

    actual_duration = (
        info.frames / SAMPLE_RATE
    )

    if abs(
        actual_duration - row["duration_seconds"]
    ) > 0.25:

        raise ValueError(
            f"Duration mismatch: {row['title']}"
        )

    record = {
        "song_id": row["song_id"],
        "title": row["title"],
        "source": str(source),
        "frames": info.frames,
        "duration_seconds": actual_duration,
        **measurement,
        "gain_db": gain,
        "gain_multiplier": 10 ** (gain / 20)
    }

    return destination, record


def equal_power_crossfade(left, right):

    if left.shape != right.shape:

        raise ValueError(
            "Crossfade shape mismatch."
        )

    if len(left) == 0:

        return left

    theta = np.linspace(
        0,
        np.pi / 2,
        len(left),
        dtype=np.float32
    )

    fade_out = np.cos(theta)[:, None]
    fade_in = np.sin(theta)[:, None]

    return (
        left * fade_out
        + right * fade_in
    )


def write_frames(source, output, count, gain):

    remaining = count

    while remaining > 0:

        block = source.read(
            min(BLOCK_SIZE, remaining),
            dtype="float32",
            always_2d=True
        )

        if len(block) == 0:

            raise ValueError(
                "Unexpected end of audio."
            )

        output.write(
            block * gain
        )

        remaining -= len(block)


def render_mix(
    prepared,
    destination,
    crossfade_frames
):

    previous_tail = None

    timeline = []

    cursor = 0

    with sf.SoundFile(
        destination,
        mode="w",
        samplerate=SAMPLE_RATE,
        channels=CHANNELS,
        subtype="FLOAT"
    ) as output:

        for index, (path, record) in enumerate(
            prepared
        ):

            gain = record["gain_multiplier"]

            first = index == 0

            last = index == len(prepared) - 1

            incoming = (
                0 if first
                else crossfade_frames
            )

            outgoing = (
                0 if last
                else crossfade_frames
            )

            frames = record["frames"]

            if frames <= incoming + outgoing:

                raise ValueError(
                    "Track too short for crossfade."
                )

            start = cursor - incoming

            with sf.SoundFile(path) as source:

                if incoming:

                    head = source.read(
                        incoming,
                        dtype="float32",
                        always_2d=True
                    ) * gain

                    output.write(
                        equal_power_crossfade(
                            previous_tail,
                            head
                        )
                    )

                middle = (
                    frames
                    - incoming
                    - outgoing
                )

                write_frames(
                    source,
                    output,
                    middle,
                    gain
                )

                if outgoing:

                    previous_tail = source.read(
                        outgoing,
                        dtype="float32",
                        always_2d=True
                    ) * gain

            end = start + frames

            timeline.append({
                "position": index + 1,
                "song_id": record["song_id"],
                "title": record["title"],
                "start_frame": start,
                "end_frame": end,
                "start_seconds": start / SAMPLE_RATE,
                "end_seconds": end / SAMPLE_RATE
            })

            cursor = end

            print(
                f"Mixed {index + 1}/{len(prepared)}:"
                f" {record['title']}"
            )

    expected = (
        sum(
            record["frames"]
            for _, record in prepared
        )
        - crossfade_frames
        * (len(prepared) - 1)
    )

    actual = sf.info(destination).frames

    if actual != expected:

        raise ValueError(
            f"Frame count mismatch: "
            f"{actual} != {expected}"
        )

    return timeline


def render_preview(
    prepared,
    destination,
    crossfade_frames,
    context_seconds=10,
    gap_seconds=2
):

    context = round(
        context_seconds * SAMPLE_RATE
    )

    gap = round(
        gap_seconds * SAMPLE_RATE
    )

    if len(prepared) < 2:

        raise ValueError(
            "Preview requires at least two tracks."
        )

    if context < crossfade_frames:

        raise ValueError(
            "Preview context shorter than crossfade."
        )

    records = []

    cursor = 0

    with sf.SoundFile(
        destination,
        mode="w",
        samplerate=SAMPLE_RATE,
        channels=CHANNELS,
        subtype="FLOAT"
    ) as output:

        for index in range(
            len(prepared) - 1
        ):

            left_path, left_record = prepared[index]

            right_path, right_record = (
                prepared[index + 1]
            )

            with sf.SoundFile(left_path) as source:

                count = min(
                    context,
                    source.frames
                )

                source.seek(
                    source.frames - count
                )

                left = source.read(
                    count,
                    dtype="float32",
                    always_2d=True
                )

                left *= left_record["gain_multiplier"]

            with sf.SoundFile(right_path) as source:

                right = source.read(
                    context,
                    dtype="float32",
                    always_2d=True
                )

                right *= right_record["gain_multiplier"]

            n = crossfade_frames

            if n:

                segment = np.concatenate([
                    left[:-n],
                    equal_power_crossfade(
                        left[-n:],
                        right[:n]
                    ),
                    right[n:]
                ])

            else:

                segment = np.concatenate([
                    left,
                    right
                ])

            records.append({
                "transition": index + 1,
                "from": left_record["title"],
                "to": right_record["title"],
                "start_seconds": cursor / SAMPLE_RATE,
                "crossfade_start_seconds": (
                    cursor + len(left) - n
                ) / SAMPLE_RATE,
                "end_seconds": (
                    cursor + len(segment)
                ) / SAMPLE_RATE
            })

            output.write(segment)

            cursor += len(segment)

            if index < len(prepared) - 2:

                output.write(
                    np.zeros(
                        (gap, CHANNELS),
                        dtype=np.float32
                    )
                )

                cursor += gap

            print(
                f"Preview {index + 1}: "
                f"{left_record['title']} -> "
                f"{right_record['title']}"
            )

    return records


def finalize_audio(
    source,
    destination
):

    before = measure_audio(source)

    # Global gain preserves relative track dynamics.
    # Additional headroom accounts for final encoding.

    gain = min(
        TARGET_LUFS
        - before["integrated_lufs"],
        TARGET_PEAK
        - before["true_peak_dbtp"]
        - 0.1
    )

    run_command([
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(source),
        "-af", f"volume={gain:.8f}dB",
        "-c:a", "pcm_s24le",
        str(destination)
    ])

    after = measure_audio(
        destination
    )

    if after["true_peak_dbtp"] > TARGET_PEAK + 0.1:

        raise ValueError(
            "Master true peak exceeds tolerance."
        )

    if sf.info(source).frames != sf.info(destination).frames:

        raise ValueError(
            "Master frame count changed."
        )

    return {
        "before": before,
        "global_gain_db": gain,
        "after": after
    }


def encode_mp3(source, destination):

    run_command([
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(source),
        "-c:a", "libmp3lame",
        "-b:a", "320k",
        str(destination)
    ])


def check_disk(manifest, directory, preview):

    total = sum(
        row["duration_seconds"]
        for row in manifest["tracks"]
    )

    prepared_bytes = (
        total * SAMPLE_RATE * CHANNELS * 4
    )

    output_seconds = (
        22 * (len(manifest["tracks"]) - 1)
        if preview
        else total
    )

    output_bytes = (
        output_seconds
        * SAMPLE_RATE
        * CHANNELS
        * 8
    )

    reserve = (
        SETTINGS["production"]["minimum_free_disk_gb"]
        * 1024 ** 3
    )

    required = (
        prepared_bytes
        + output_bytes
        + reserve
    )

    free = shutil.disk_usage(
        directory
    ).free

    print(
        "Available disk:",
        f"{free / 1024**3:.2f} GiB"
    )

    print(
        "Required including reserve:",
        f"{required / 1024**3:.2f} GiB"
    )

    if free < required:

        raise ValueError(
            "Insufficient free disk space."
        )


def main():

    parser = argparse.ArgumentParser(
        description="SYNCIF Audio Mixer"
    )

    parser.add_argument(
        "manifest",
        type=Path
    )

    parser.add_argument(
        "--preview",
        action="store_true"
    )

    parser.add_argument(
        "--dry-run",
        action="store_true"
    )

    args = parser.parse_args()

    try:

        manifest = json.loads(
            args.manifest.read_text(
                encoding="utf-8"
            )
        )

        print("=" * 76)
        print("SYNCIF — AUDIO MIXER")
        print("=" * 76)

        print("Version:", VERSION)
        print("Title:", manifest["title"])
        print("Tracks:", len(manifest["tracks"]))
        print("Preview:", args.preview)

        validate_sources(manifest)

        print("Source validation: PASSED")

        directory = ROOT / "outputs"

        directory.mkdir(
            parents=True,
            exist_ok=True
        )

        check_disk(
            manifest,
            directory,
            args.preview
        )

        if args.dry_run:

            print("Dry run: no audio generated.")

            return

        production_id = uuid.uuid4().hex

        mode = (
            "preview"
            if args.preview
            else "master"
        )

        stem = (
            f"gentle_flow_{mode}_"
            f"{production_id[:8]}"
        )

        output_directory = (
            directory / stem
        )

        output_directory.mkdir()

        try:

            with tempfile.TemporaryDirectory(
                prefix=".audio_work_",
                dir=output_directory
            ) as temp:

                temp = Path(temp)

                prepared = []

                for index, row in enumerate(
                    manifest["tracks"],
                    start=1
                ):

                    print(
                        f"Preparing {index}/"
                        f"{len(manifest['tracks'])}:"
                        f" {row['title']}"
                    )

                    item = prepare_track(
                        row,
                        temp
                    )

                    prepared.append(item)

                    print(
                        "  Gain:",
                        f"{item[1]['gain_db']:+.2f} dB"
                    )

                crossfade_frames = round(
                    manifest["crossfade_seconds"]
                    * SAMPLE_RATE
                )

                raw = temp / "raw_mix.wav"

                if args.preview:

                    timeline = render_preview(
                        prepared,
                        raw,
                        crossfade_frames
                    )

                else:

                    timeline = render_mix(
                        prepared,
                        raw,
                        crossfade_frames
                    )

                master = (
                    output_directory / f"{stem}.wav"
                )

                mp3 = (
                    output_directory / f"{stem}.mp3"
                )

                validation = finalize_audio(
                    raw,
                    master
                )

                encode_mp3(
                    master,
                    mp3
                )

                mp3_measurement = measure_audio(mp3)

                info = sf.info(master)

                actual_duration = (
                    info.frames / SAMPLE_RATE
                )

                if not args.preview:

                    difference = abs(
                        actual_duration
                        - manifest[
                            "estimated_duration_seconds"
                        ]
                    )

                    if difference > (
                        0.25 * len(prepared)
                    ):

                        raise ValueError(
                            "Manifest duration mismatch."
                        )

                report = {
                    "production_id": production_id,
                    "mixer_version": VERSION,
                    "created_at": now(),
                    "title": manifest["title"],
                    "mode": mode,
                    "manifest_path": str(
                        args.manifest.resolve()
                    ),
                    "generation_id": manifest.get(
                        "generation_id"
                    ),
                    "sample_rate": SAMPLE_RATE,
                    "channels": CHANNELS,
                    "crossfade_seconds": (
                        crossfade_frames / SAMPLE_RATE
                    ),
                    "crossfade_curve": "equal_power",
                    "target_lufs": TARGET_LUFS,
                    "target_true_peak": TARGET_PEAK,
                    "actual_duration_seconds": actual_duration,
                    "total_frames": info.frames,
                    "tracks": [
                        record
                        for _, record in prepared
                    ],
                    "timeline": timeline,
                    "master_validation": validation,
                    "mp3_measurement": mp3_measurement,
                    "master_path": str(master),
                    "mp3_path": str(mp3)
                }

                report_path = (
                    output_directory
                    / "production_record.json"
                )

                report_path.write_text(
                    json.dumps(
                        report,
                        ensure_ascii=False,
                        indent=2,
                        allow_nan=False
                    ),
                    encoding="utf-8"
                )

        except BaseException:

            shutil.rmtree(
                output_directory,
                ignore_errors=True
            )

            raise

        print()
        print("=" * 76)
        print("AUDIO PRODUCTION COMPLETE")
        print("=" * 76)

        print(
            "Duration:",
            f"{actual_duration:.3f}s"
        )

        print(
            "Master LUFS:",
            validation["after"]["integrated_lufs"]
        )

        print(
            "Master True Peak:",
            validation["after"]["true_peak_dbtp"]
        )

        print(
            "MP3 True Peak:",
            mp3_measurement["true_peak_dbtp"]
        )

        print("WAV:", master)
        print("MP3:", mp3)
        print("Record:", report_path)

    except (
        ValueError,
        OSError,
        KeyError,
        RuntimeError
    ) as exc:

        parser.exit(
            1,
            f"Error: {exc}\n"
        )


if __name__ == "__main__":

    main()
