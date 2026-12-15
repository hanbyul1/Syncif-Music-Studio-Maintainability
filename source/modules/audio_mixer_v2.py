import argparse
import hashlib
import json
import math
import shutil
import tempfile
import uuid

from pathlib import Path

import numpy as np
import soundfile as sf

import audio_mixer as base
import adaptive_transition as adaptive


ROOT = Path(__file__).resolve().parent.parent

VERSION = "2.0.0"

SAMPLE_RATE = base.SAMPLE_RATE
CHANNELS = base.CHANNELS


def load_plan(report_path):

    report = json.loads(
        report_path.read_text(encoding="utf-8")
    )

    manifest_path = Path(
        report["source_manifest"]
    )

    manifest_bytes = manifest_path.read_bytes()

    digest = hashlib.sha256(
        manifest_bytes
    ).hexdigest()

    if digest != report["source_manifest_sha256"]:

        raise ValueError(
            "Source manifest changed."
        )

    manifest = json.loads(manifest_bytes)

    base.validate_sources(manifest)

    if report["engine_version"] != adaptive.VERSION:
        raise ValueError("Adaptive engine version mismatch.")

    if report["sample_rate"] != SAMPLE_RATE:
        raise ValueError("Sample rate mismatch.")

    for key in ("generation_id", "optimization_id"):

        if report.get(key) != manifest.get(key):
            raise ValueError(f"{key} mismatch.")

    tracks = report["tracks"]
    transitions = report["transitions"]

    if len(tracks) != len(manifest["tracks"]):
        raise ValueError("Track count mismatch.")

    if len(transitions) != len(tracks) - 1:
        raise ValueError("Transition count mismatch.")

    if len(tracks) < 2:
        raise ValueError("At least two tracks required.")

    for index, row in enumerate(tracks):

        source = manifest["tracks"][index]

        if row["song_id"] != source["song_id"]:
            raise ValueError("Track order mismatch.")

        for key in (
            "source_frames",
            "trim_start_frames",
            "trim_end_frames"
        ):

            if type(row[key]) is not int or row[key] < 0:
                raise ValueError(f"Invalid {key}.")

        if not math.isfinite(row["gain_db"]):
            raise ValueError("Invalid gain.")

        if row["source_frames"] <= 0:
            raise ValueError("Invalid source length.")

        for key in (
            "trim_start_frames",
            "trim_end_frames"
        ):

            if row[key] > round(
                adaptive.MAX_SILENCE_TRIM * SAMPLE_RATE
            ):
                raise ValueError("Excessive silence trim.")

    for index, transition in enumerate(transitions):

        if transition["position"] != index + 1:
            raise ValueError("Transition position mismatch.")

        if transition["from_song_id"] != tracks[index]["song_id"]:
            raise ValueError("Transition source mismatch.")

        if transition["to_song_id"] != tracks[index + 1]["song_id"]:
            raise ValueError("Transition destination mismatch.")

        selected = transition["selected"]

        if selected["curve"] not in (
            "linear",
            "equal_power"
        ):
            raise ValueError("Unsupported curve.")

        if selected["crossfade_seconds"] not in (
            adaptive.CROSSFADE_CANDIDATES
        ):
            raise ValueError("Invalid crossfade duration.")

        if type(selected["crossfade_frames"]) is not int:
            raise ValueError("Invalid crossfade frames.")

        if selected["crossfade_frames"] != round(
            selected["crossfade_seconds"] * SAMPLE_RATE
        ):
            raise ValueError("Crossfade frame mismatch.")

    return manifest, report


def build_schedule(manifest, report, method):

    if method not in (
        "adaptive",
        "fixed",
        "trimmed-fixed"
    ):
        raise ValueError("Invalid rendering method.")

    schedule = []

    for index, row in enumerate(report["tracks"]):

        first = index == 0
        last = index == len(report["tracks"]) - 1

        if method == "adaptive":

            incoming = (
                0 if first else
                report["transitions"][index - 1]
                ["selected"]["crossfade_frames"]
            )

            outgoing = (
                0 if last else
                report["transitions"][index]
                ["selected"]["crossfade_frames"]
            )

            curve = (
                None if first else
                report["transitions"][index - 1]
                ["selected"]["curve"]
            )

        else:

            fixed = round(
                manifest["crossfade_seconds"]
                * SAMPLE_RATE
            )

            incoming = 0 if first else fixed
            outgoing = 0 if last else fixed

            curve = None if first else "equal_power"

        trim_start = (
            0 if method == "fixed"
            else row["trim_start_frames"]
        )

        trim_end = (
            0 if method == "fixed"
            else row["trim_end_frames"]
        )

        available = (
            row["source_frames"]
            - trim_start
            - trim_end
        )

        if available <= incoming + outgoing:

            raise ValueError(
                f"Insufficient audio: {row['title']}"
            )

        schedule.append({
            "song_id": row["song_id"],
            "title": row["title"],
            "source_frames": row["source_frames"],
            "trim_start_frames": trim_start,
            "trim_end_frames": trim_end,
            "available_frames": available,
            "incoming_frames": incoming,
            "outgoing_frames": outgoing,
            "incoming_curve": curve,
            "gain_db": row["gain_db"]
        })

    return schedule


def expected_frames(schedule):

    return sum(
        row["available_frames"]
        - row["incoming_frames"]
        for row in schedule
    )


def prepare_sources(manifest, schedule, directory):

    prepared = []

    for index, (row, plan) in enumerate(
        zip(manifest["tracks"], schedule),
        start=1
    ):

        print(
            f"Preparing {index}/{len(schedule)}:"
            f" {row['title']}",
            flush=True
        )

        path, record = base.prepare_track(
            row,
            directory
        )

        if record["frames"] != plan["source_frames"]:

            raise ValueError(
                f"Source frame count changed: {row['title']}"
            )

        if abs(
            record["gain_db"] - plan["gain_db"]
        ) > 0.02:

            raise ValueError(
                f"Source gain changed: {row['title']}"
            )

        record["gain_db"] = plan["gain_db"]

        record["gain_multiplier"] = (
            10 ** (plan["gain_db"] / 20)
        )

        prepared.append((path, record))

    return prepared


def read_exact(source, frames):

    data = source.read(
        frames,
        dtype="float32",
        always_2d=True
    )

    if len(data) != frames:
        raise ValueError("Unexpected end of audio.")

    return data


def render_mix(prepared, schedule, destination):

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

        for index, ((path, record), plan) in enumerate(
            zip(prepared, schedule)
        ):

            gain = record["gain_multiplier"]

            incoming = plan["incoming_frames"]
            outgoing = plan["outgoing_frames"]

            available = plan["available_frames"]

            start = cursor - incoming

            with sf.SoundFile(path) as source:

                source.seek(
                    plan["trim_start_frames"]
                )

                if incoming:

                    head = read_exact(
                        source,
                        incoming
                    ) * gain

                    if previous_tail is None:
                        raise ValueError("Missing previous tail.")

                    mixed = adaptive.crossfade(
                        previous_tail,
                        head,
                        plan["incoming_curve"]
                    )

                    output.write(mixed)

                middle = (
                    available
                    - incoming
                    - outgoing
                )

                base.write_frames(
                    source,
                    output,
                    middle,
                    gain
                )

                if outgoing:

                    previous_tail = read_exact(
                        source,
                        outgoing
                    ) * gain

                else:

                    previous_tail = None

            end = start + available

            timeline.append({
                "position": index + 1,
                "song_id": plan["song_id"],
                "title": plan["title"],
                "start_frame": start,
                "end_frame": end,
                "start_seconds": start / SAMPLE_RATE,
                "end_seconds": end / SAMPLE_RATE,
                "trim_start_frames": plan["trim_start_frames"],
                "trim_end_frames": plan["trim_end_frames"],
                "crossfade_in_frames": incoming,
                "crossfade_out_frames": outgoing,
                "crossfade_in_seconds": incoming / SAMPLE_RATE,
                "crossfade_out_seconds": outgoing / SAMPLE_RATE,
                "incoming_curve": plan["incoming_curve"]
            })

            cursor = end

            print(
                f"Mixed {index + 1}/{len(schedule)}:"
                f" {plan['title']}",
                flush=True
            )

    actual = sf.info(destination).frames

    expected = expected_frames(schedule)

    if actual != expected:
        raise ValueError(
            f"Frame count mismatch: {actual} != {expected}"
        )

    if timeline[-1]["end_frame"] != actual:
        raise ValueError("Timeline duration mismatch.")

    return timeline


def read_region(path, start, count, gain):

    with sf.SoundFile(path) as source:

        source.seek(start)

        return read_exact(
            source,
            count
        ) * gain


def transition_segment(
    prepared,
    schedule,
    index,
    context_seconds=8
):

    left_path, left_record = prepared[index]
    right_path, right_record = prepared[index + 1]

    left_plan = schedule[index]
    right_plan = schedule[index + 1]

    n = right_plan["incoming_frames"]

    context = round(
        context_seconds * SAMPLE_RATE
    )

    left_count = min(
        left_plan["available_frames"],
        context + n
    )

    right_count = min(
        right_plan["available_frames"],
        context + n
    )

    left_end = (
        left_plan["source_frames"]
        - left_plan["trim_end_frames"]
    )

    left = read_region(
        left_path,
        left_end - left_count,
        left_count,
        left_record["gain_multiplier"]
    )

    right = read_region(
        right_path,
        right_plan["trim_start_frames"],
        right_count,
        right_record["gain_multiplier"]
    )

    if n:

        segment = np.concatenate([
            left[:-n],
            adaptive.crossfade(
                left[-n:],
                right[:n],
                right_plan["incoming_curve"]
            ),
            right[n:]
        ])

    else:

        segment = np.concatenate([
            left,
            right
        ])

    return segment, len(left) - n


def soften_preview_edges(segment):

    # Prevent artificial clicks between excerpts.
    # This does not modify the actual song transition.

    result = segment.copy()

    n = min(
        round(0.10 * SAMPLE_RATE),
        len(result) // 2
    )

    if n:

        ramp = np.linspace(
            0, 1, n,
            dtype=np.float32
        )[:, None]

        result[:n] *= ramp
        result[-n:] *= ramp[::-1]

    return result


def render_preview(
    prepared,
    schedule,
    destination,
    context_seconds=8,
    gap_seconds=0
):

    gap = round(
        gap_seconds * SAMPLE_RATE
    )

    cursor = 0

    timeline = []

    with sf.SoundFile(
        destination,
        mode="w",
        samplerate=SAMPLE_RATE,
        channels=CHANNELS,
        subtype="FLOAT"
    ) as output:

        for index in range(len(schedule) - 1):

            segment, transition_start = transition_segment(
                prepared,
                schedule,
                index,
                context_seconds
            )

            segment = soften_preview_edges(segment)

            plan = schedule[index + 1]

            output.write(segment)

            timeline.append({
                "position": index + 1,
                "from": schedule[index]["title"],
                "to": plan["title"],
                "start_seconds": cursor / SAMPLE_RATE,
                "crossfade_start_seconds": (
                    cursor + transition_start
                ) / SAMPLE_RATE,
                "crossfade_seconds": (
                    plan["incoming_frames"] / SAMPLE_RATE
                ),
                "curve": plan["incoming_curve"],
                "end_seconds": (
                    cursor + len(segment)
                ) / SAMPLE_RATE
            })

            cursor += len(segment)

            if index < len(schedule) - 2 and gap:

                output.write(
                    np.zeros(
                        (gap, CHANNELS),
                        dtype=np.float32
                    )
                )

                cursor += gap

            print(
                f"Preview {index + 1}: "
                f"{schedule[index]['title']} -> "
                f"{plan['title']}",
                flush=True
            )

    if sf.info(destination).frames != cursor:
        raise ValueError("Preview frame count mismatch.")

    return timeline


def check_disk(schedule, directory, preview, context, gap):

    prepared_bytes = sum(
        row["source_frames"]
        for row in schedule
    ) * CHANNELS * 4

    if preview:

        output_frames = sum(
            round(2 * context * SAMPLE_RATE)
            + row["incoming_frames"]
            for row in schedule[1:]
        )

        output_frames += round(
            gap * SAMPLE_RATE
        ) * max(0, len(schedule) - 2)

    else:

        output_frames = expected_frames(schedule)

    output_bytes = output_frames * CHANNELS * 8

    reserve = (
        base.SETTINGS["production"]["minimum_free_disk_gb"]
        * 1024 ** 3
    )

    required = (
        prepared_bytes
        + output_bytes
        + reserve
    )

    free = shutil.disk_usage(directory).free

    print(
        "Available disk:",
        f"{free / 1024**3:.2f} GiB"
    )

    print(
        "Required including reserve:",
        f"{required / 1024**3:.2f} GiB"
    )

    if free < required:
        raise ValueError("Insufficient free disk space.")


def print_schedule(schedule):

    print()
    print("=" * 76)
    print("TRANSITION SCHEDULE")
    print("=" * 76)

    for index, row in enumerate(schedule):

        if index:

            print(
                f"{index:2d}. "
                f"{schedule[index - 1]['title']} -> "
                f"{row['title']}"
            )

            print(
                "    Crossfade:",
                f"{row['incoming_frames'] / SAMPLE_RATE:.2f}s",
                row["incoming_curve"]
            )

    trim = sum(
        row["trim_start_frames"]
        + row["trim_end_frames"]
        for row in schedule
    ) / SAMPLE_RATE

    overlap = sum(
        row["incoming_frames"]
        for row in schedule
    ) / SAMPLE_RATE

    print()
    print("Total trim:", f"{trim:.2f}s")
    print("Total overlap:", f"{overlap:.2f}s")

    print(
        "Expected full duration:",
        f"{expected_frames(schedule) / SAMPLE_RATE:.3f}s"
    )


def main():

    parser = argparse.ArgumentParser(
        description="SYNCIF Adaptive Audio Mixer V2"
    )

    parser.add_argument(
        "report",
        type=Path
    )

    parser.add_argument(
        "--method",
        choices=[
            "adaptive",
            "fixed",
            "trimmed-fixed"
        ],
        default="adaptive"
    )

    parser.add_argument(
        "--preview",
        action="store_true"
    )

    parser.add_argument(
        "--context",
        type=float,
        default=8
    )

    parser.add_argument(
        "--gap",
        type=float,
        default=0
    )

    parser.add_argument(
        "--dry-run",
        action="store_true"
    )

    args = parser.parse_args()

    try:

        if not (
            math.isfinite(args.context)
            and 1 <= args.context <= 30
        ):
            raise ValueError("Invalid preview context.")

        if not (
            math.isfinite(args.gap)
            and 0 <= args.gap <= 5
        ):
            raise ValueError("Invalid preview gap.")

        manifest, report = load_plan(args.report)

        schedule = build_schedule(
            manifest,
            report,
            args.method
        )

        expected = expected_frames(schedule)

        if args.method == "adaptive":

            reported = round(
                report["estimated_duration_seconds"]
                * SAMPLE_RATE
            )

            if expected != reported:
                raise ValueError("Report duration mismatch.")

        print("=" * 76)
        print("SYNCIF — ADAPTIVE AUDIO MIXER")
        print("=" * 76)

        print("Version:", VERSION)
        print("Title:", manifest["title"])
        print("Method:", args.method)
        print("Tracks:", len(schedule))
        print("Preview:", args.preview)
        print("Source validation: PASSED")

        print_schedule(schedule)

        directory = ROOT / "outputs"

        directory.mkdir(
            parents=True,
            exist_ok=True
        )

        check_disk(
            schedule,
            directory,
            args.preview,
            args.context,
            args.gap
        )

        if args.dry_run:

            print("Dry run: no audio generated.")

            return

        production_id = uuid.uuid4().hex

        mode = (
            "preview" if args.preview
            else "master"
        )

        stem = (
            f"gentle_flow_v2_"
            f"{args.method}_{mode}_"
            f"{production_id[:8]}"
        )

        output_directory = directory / stem

        output_directory.mkdir()

        try:

            with tempfile.TemporaryDirectory(
                prefix=".audio_work_",
                dir=output_directory
            ) as temp:

                temp = Path(temp)

                prepared = prepare_sources(
                    manifest,
                    schedule,
                    temp
                )

                raw = temp / "raw_mix.wav"

                if args.preview:

                    timeline = render_preview(
                        prepared,
                        schedule,
                        raw,
                        args.context,
                        args.gap
                    )

                else:

                    timeline = render_mix(
                        prepared,
                        schedule,
                        raw
                    )

                master = output_directory / f"{stem}.wav"

                mp3 = output_directory / f"{stem}.mp3"

                validation = base.finalize_audio(
                    raw,
                    master
                )

                base.encode_mp3(
                    master,
                    mp3
                )

                mp3_measurement = base.measure_audio(mp3)

                info = sf.info(master)

                actual_duration = (
                    info.frames / SAMPLE_RATE
                )

                if not args.preview:

                    if info.frames != expected:
                        raise ValueError(
                            "Final duration mismatch."
                        )

                production_record = {
                    "production_id": production_id,
                    "mixer_version": VERSION,
                    "created_at": base.now(),
                    "title": manifest["title"],
                    "mode": mode,
                    "method": args.method,
                    "generation_id": manifest["generation_id"],
                    "optimization_id": manifest.get(
                        "optimization_id"
                    ),
                    "manifest_path": report["source_manifest"],
                    "manifest_sha256": report[
                        "source_manifest_sha256"
                    ],
                    "adaptive_report_path": str(
                        args.report.resolve()
                    ),
                    "adaptive_report_sha256": hashlib.sha256(
                        args.report.read_bytes()
                    ).hexdigest(),
                    "sample_rate": SAMPLE_RATE,
                    "channels": CHANNELS,
                    "target_lufs": base.TARGET_LUFS,
                    "target_true_peak": base.TARGET_PEAK,
                    "actual_duration_seconds": actual_duration,
                    "total_frames": info.frames,
                    "expected_full_duration_seconds": (
                        expected / SAMPLE_RATE
                    ),
                    "preview_context_seconds": (
                        args.context if args.preview else None
                    ),
                    "preview_gap_seconds": (
                        args.gap if args.preview else None
                    ),
                    "schedule": schedule,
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
                        production_record,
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
        print("ADAPTIVE AUDIO PRODUCTION COMPLETE")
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
