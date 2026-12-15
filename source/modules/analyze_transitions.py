import argparse
import hashlib
import json
import tempfile

from pathlib import Path

import audio_mixer as mixer
import adaptive_transition as adaptive


ROOT = Path(__file__).resolve().parent.parent


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "manifest",
        type=Path
    )

    args = parser.parse_args()

    manifest_bytes = args.manifest.read_bytes()

    manifest = json.loads(
        manifest_bytes
    )

    mixer.validate_sources(
        manifest
    )

    mixer.check_disk(
        manifest,
        ROOT,
        preview=True
    )

    tracks = manifest["tracks"]

    if len(tracks) < 2:

        raise ValueError(
            "At least two tracks required."
        )

    print("=" * 76)
    print("SYNCIF — ADAPTIVE TRANSITION ANALYSIS")
    print("=" * 76)

    print("Version:", adaptive.VERSION)
    print("Title:", manifest["title"])
    print("Tracks:", len(tracks))

    boundaries = []

    track_records = []

    transitions = []

    with tempfile.TemporaryDirectory(
        prefix=".adaptive_",
        dir=ROOT / "cache"
    ) as temp:

        temp = Path(temp)

        for index, row in enumerate(
            tracks,
            start=1
        ):

            print()
            print(
                f"Analyzing {index}/{len(tracks)}:"
                f" {row['title']}",
                flush=True
            )

            path, record = mixer.prepare_track(
                row,
                temp
            )

            result = adaptive.read_boundaries(
                path,
                record["gain_multiplier"]
            )

            boundaries.append(result)

            track_records.append({
                "song_id": row["song_id"],
                "title": row["title"],
                "gain_db": record["gain_db"],
                "source_frames": result["total_frames"],
                "trim_start_frames": (
                    result["trim_start_frames"]
                ),
                "trim_end_frames": (
                    result["trim_end_frames"]
                ),
                "trim_start_seconds": (
                    result["trim_start_seconds"]
                ),
                "trim_end_seconds": (
                    result["trim_end_seconds"]
                ),
                "head_features": (
                    result["head_features"]
                ),
                "tail_features": (
                    result["tail_features"]
                )
            })

            print(
                "  Trim start:",
                f"{result['trim_start_seconds']:.2f}s"
            )

            print(
                "  Trim end:",
                f"{result['trim_end_seconds']:.2f}s"
            )

            print(
                "  Intro energy change:",
                f"{result['head_features']['energy_change_db']:+.2f} dB"
            )

            print(
                "  Outro energy change:",
                f"{result['tail_features']['energy_change_db']:+.2f} dB"
            )

            path.unlink()

        print()
        print("=" * 76)
        print("TRANSITION CANDIDATE EVALUATION")
        print("=" * 76)

        for index in range(
            len(boundaries) - 1
        ):

            left = boundaries[index]

            right = boundaries[index + 1]

            print()
            print(
                f"{index + 1}. "
                f"{tracks[index]['title']} -> "
                f"{tracks[index + 1]['title']}",
                flush=True
            )

            result = adaptive.plan_transition(
                left,
                right
            )

            selected = result["selected"]

            baseline = result["baseline"]

            transitions.append({
                "position": index + 1,
                "from_song_id": (
                    tracks[index]["song_id"]
                ),
                "to_song_id": (
                    tracks[index + 1]["song_id"]
                ),
                "from_title": (
                    tracks[index]["title"]
                ),
                "to_title": (
                    tracks[index + 1]["title"]
                ),
                **result
            })

            print(
                "  Selected:",
                f"{selected['crossfade_seconds']:.1f}s",
                selected["curve"]
            )

            print(
                "  Harmonic similarity:",
                f"{selected['harmonic_similarity']:.3f}"
            )

            print(
                "  Adaptive cost:",
                f"{selected['cost']:.4f}"
            )

            if baseline:

                print(
                    "  Baseline cost:",
                    f"{baseline['cost']:.4f}"
                )

    total_trim_frames = sum(
        row["trim_start_frames"]
        + row["trim_end_frames"]
        for row in track_records
    )

    total_crossfade_frames = sum(
        row["selected"]["crossfade_frames"]
        for row in transitions
    )

    total_source_frames = sum(
        row["source_frames"]
        for row in track_records
    )

    for index, row in enumerate(
        track_records
    ):

        incoming = (
            transitions[index - 1]["selected"][
                "crossfade_frames"
            ]
            if index > 0
            else 0
        )

        outgoing = (
            transitions[index]["selected"][
                "crossfade_frames"
            ]
            if index < len(transitions)
            else 0
        )

        available = (
            row["source_frames"]
            - row["trim_start_frames"]
            - row["trim_end_frames"]
        )

        if available <= incoming + outgoing:

            raise ValueError(
                f"Insufficient audio: {row['title']}"
            )

    estimated_duration = (
        total_source_frames
        - total_trim_frames
        - total_crossfade_frames
    ) / mixer.SAMPLE_RATE

    baseline_cost = sum(
        row["baseline"]["cost"]
        for row in transitions
        if row["baseline"] is not None
    )

    adaptive_cost = sum(
        row["selected"]["cost"]
        for row in transitions
    )

    baseline_complete = all(
        row["baseline"] is not None
        for row in transitions
    )

    improvement = (
        100 * (
            baseline_cost - adaptive_cost
        ) / baseline_cost
        if baseline_complete and baseline_cost > 0
        else None
    )

    report = {
        "engine_version": adaptive.VERSION,
        "created_at": mixer.now(),
        "title": manifest["title"],
        "source_manifest": str(
            args.manifest.resolve()
        ),
        "source_manifest_sha256": (
            hashlib.sha256(
                manifest_bytes
            ).hexdigest()
        ),
        "generation_id": manifest.get(
            "generation_id"
        ),
        "optimization_id": manifest.get(
            "optimization_id"
        ),
        "sample_rate": mixer.SAMPLE_RATE,
        "weights": adaptive.WEIGHTS,
        "silence_threshold_db": (
            adaptive.SILENCE_THRESHOLD_DB
        ),
        "crossfade_candidates": (
            adaptive.CROSSFADE_CANDIDATES
        ),
        "original_duration_seconds": (
            manifest["estimated_duration_seconds"]
        ),
        "estimated_duration_seconds": (
            estimated_duration
        ),
        "total_trim_seconds": (
            total_trim_frames
            / mixer.SAMPLE_RATE
        ),
        "total_crossfade_seconds": (
            total_crossfade_frames
            / mixer.SAMPLE_RATE
        ),
        "baseline_total_cost": (
            baseline_cost
            if baseline_complete
            else None
        ),
        "adaptive_total_cost": adaptive_cost,
        "improvement_percent": improvement,
        "tracks": track_records,
        "transitions": transitions
    }

    directory = (
        ROOT / "playlists" / "adaptive"
    )

    directory.mkdir(
        parents=True,
        exist_ok=True
    )

    report_path = directory / (
        args.manifest.stem
        + "_adaptive.json"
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

    print()
    print("=" * 76)
    print("ADAPTIVE TRANSITION SUMMARY")
    print("=" * 76)

    print("Tracks:", len(tracks))

    print(
        "Transitions:",
        len(transitions)
    )

    print(
        "Total silence trim:",
        f"{report['total_trim_seconds']:.2f}s"
    )

    print(
        "Total crossfade:",
        f"{report['total_crossfade_seconds']:.2f}s"
    )

    print(
        "Original duration:",
        f"{report['original_duration_seconds']:.2f}s"
    )

    print(
        "Adaptive duration:",
        f"{estimated_duration:.2f}s"
    )

    print(
        "Baseline cost:",
        f"{baseline_cost:.4f}"
        if baseline_complete
        else "Unavailable"
    )

    print(
        "Adaptive cost:",
        f"{adaptive_cost:.4f}"
    )

    if improvement is not None:

        print(
            "Cost reduction:",
            f"{improvement:.2f}%"
        )

    print("Report:", report_path)

    print()
    print("=" * 76)
    print("ADAPTIVE TRANSITION ANALYSIS COMPLETE")
    print("=" * 76)


if __name__ == "__main__":
    main()
