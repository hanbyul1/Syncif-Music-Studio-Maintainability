import argparse
import hashlib
import json
import math
import shutil
import subprocess
import tempfile
import uuid

from pathlib import Path
from datetime import datetime, timezone

from PIL import Image, ImageOps
import soundfile as sf


ROOT = Path(__file__).resolve().parent.parent

VERSION = "1.0.0"

WIDTH = 1920
HEIGHT = 1080
FPS = 30

VIDEO_BITRATE = "4M"
AUDIO_BITRATE = "320k"

DEFAULT_DISSOLVE = 2.0
MIN_FREE_GIB = 10


def now():

    return datetime.now(
        timezone.utc
    ).isoformat()


def run(command):

    result = subprocess.run(
        [str(item) for item in command],
        capture_output=True,
        text=True
    )

    if result.returncode != 0:

        raise RuntimeError(
            result.stderr[-5000:]
        )

    return result.stdout


def sha256(data):

    return hashlib.sha256(
        data
    ).hexdigest()


def load_production(record_path):

    record = json.loads(
        record_path.read_text(
            encoding="utf-8"
        )
    )

    if record["mode"] != "master":

        raise ValueError(
            "A master audio record is required."
        )

    manifest_path = Path(
        record["manifest_path"]
    )

    manifest_bytes = manifest_path.read_bytes()

    if sha256(manifest_bytes) != record["manifest_sha256"]:

        raise ValueError(
            "Source manifest has changed."
        )

    manifest = json.loads(
        manifest_bytes
    )

    for key in (
        "generation_id",
        "optimization_id"
    ):

        if record.get(key) != manifest.get(key):

            raise ValueError(
                f"Manifest identity mismatch: {key}"
            )

    audio_path = Path(
        record["master_path"]
    )

    if not audio_path.is_file():

        raise ValueError(
            "Master audio not found."
        )

    info = sf.info(audio_path)

    if (
        info.frames != record["total_frames"]
        or info.samplerate != record["sample_rate"]
        or info.channels != record["channels"]
    ):

        raise ValueError(
            "Master audio properties mismatch."
        )

    tracks = manifest["tracks"]

    timeline = record["timeline"]

    if len(tracks) != len(timeline):

        raise ValueError(
            "Track count mismatch."
        )

    if not tracks:

        raise ValueError(
            "Empty playlist."
        )

    previous_end = 0
    previous_overlap = 0

    for index, (track, timing) in enumerate(
        zip(tracks, timeline)
    ):

        if track["song_id"] != timing["song_id"]:

            raise ValueError(
                "Track order mismatch."
            )

        start = timing["start_frame"]
        end = timing["end_frame"]
        incoming = timing["crossfade_in_frames"]
        outgoing = timing["crossfade_out_frames"]

        if (
            start < 0
            or end <= start
            or incoming < 0
            or outgoing < 0
            or end - start <= incoming + outgoing
        ):

            raise ValueError(
                "Invalid audio timeline."
            )

        if index == 0:

            if start != 0 or incoming != 0:

                raise ValueError(
                    "Invalid first track."
                )

        else:

            if (
                incoming != previous_overlap
                or start != previous_end - incoming
            ):

                raise ValueError(
                    "Audio timeline overlap mismatch."
                )

        previous_end = end
        previous_overlap = outgoing

        image_path = Path(
            track["image_path"]
        )

        stat = image_path.stat()

        if (
            stat.st_size != track["image_size"]
            or stat.st_mtime_ns
            != track["image_modified_ns"]
        ):

            raise ValueError(
                f"Source image changed: {image_path}"
            )

        with Image.open(image_path) as image:

            image.load()

    if (
        previous_end != record["total_frames"]
        or previous_overlap != 0
    ):

        raise ValueError(
            "Final timeline mismatch."
        )

    return record, manifest, audio_path


def audio_to_video_frame(
    audio_frame,
    sample_rate
):

    return round(
        audio_frame * FPS / sample_rate
    )


def build_schedule(
    timeline,
    sample_rate,
    total_audio_frames,
    dissolve_seconds
):

    if (
        not math.isfinite(dissolve_seconds)
        or dissolve_seconds < 0
        or dissolve_seconds > 10
    ):

        raise ValueError(
            "Invalid dissolve duration."
        )

    total_video_frames = math.ceil(
        total_audio_frames * FPS
        / sample_rate
    )

    dissolve_frames = round(
        dissolve_seconds * FPS
    )

    transitions = []

    for index in range(
        1, len(timeline)
    ):

        timing = timeline[index]

        center_audio_frame = (
            timing["start_frame"]
            + timing["crossfade_in_frames"] / 2
        )

        center = audio_to_video_frame(
            center_audio_frame,
            sample_rate
        )

        transitions.append({
            "from_index": index - 1,
            "to_index": index,
            "center_frame": center,
            "start_frame": (
                center - dissolve_frames // 2
            ),
            "end_frame": (
                center - dissolve_frames // 2
                + dissolve_frames
            )
        })

    segments = []

    cursor = 0

    for transition in transitions:

        start = transition["start_frame"]
        end = transition["end_frame"]

        if (
            start < cursor
            or end > total_video_frames
        ):

            raise ValueError(
                "Overlapping or invalid video transitions."
            )

        if start > cursor:

            segments.append({
                "type": "static",
                "image_index": transition["from_index"],
                "start_frame": cursor,
                "end_frame": start,
                "frames": start - cursor
            })

        if end > start:

            segments.append({
                "type": "dissolve",
                "from_index": transition["from_index"],
                "to_index": transition["to_index"],
                "start_frame": start,
                "end_frame": end,
                "frames": end - start
            })

        cursor = end

    if cursor < total_video_frames:

        segments.append({
            "type": "static",
            "image_index": len(timeline) - 1,
            "start_frame": cursor,
            "end_frame": total_video_frames,
            "frames": total_video_frames - cursor
        })

    if sum(
        item["frames"]
        for item in segments
    ) != total_video_frames:

        raise ValueError(
            "Video frame count mismatch."
        )

    return {
        "total_video_frames": total_video_frames,
        "transitions": transitions,
        "segments": segments
    }


def prepare_image(source, destination):

    with Image.open(source) as original:

        image = ImageOps.exif_transpose(
            original
        ).convert("RGBA")

        background = Image.new(
            "RGBA",
            image.size,
            (0, 0, 0, 255)
        )

        background.alpha_composite(image)

        image = ImageOps.contain(
            background.convert("RGB"),
            (WIDTH, HEIGHT),
            method=Image.Resampling.LANCZOS
        )

        canvas = Image.new(
            "RGB",
            (WIDTH, HEIGHT),
            (0, 0, 0)
        )

        canvas.paste(
            image,
            (
                (WIDTH - image.width) // 2,
                (HEIGHT - image.height) // 2
            )
        )

        canvas.save(destination)


def encoder_options(encoder):

    options = [
        "-c:v", encoder,
        "-pix_fmt", "yuv420p",
        "-profile:v", "high",
        "-g", str(FPS * 2),
        "-bf", "0",
        "-video_track_timescale", "90000"
    ]

    if encoder == "h264_videotoolbox":

        options += [
            "-b:v", VIDEO_BITRATE
        ]

    else:

        options += [
            "-preset", "fast",
            "-tune", "stillimage",
            "-crf", "18"
        ]

    return options


def probe_video(path):

    result = run([
        "ffprobe",
        "-v", "error",
        "-show_streams",
        "-show_format",
        "-of", "json",
        path
    ])

    return json.loads(result)


def video_stream(path):

    data = probe_video(path)

    return next(
        stream
        for stream in data["streams"]
        if stream["codec_type"] == "video"
    )


def validate_segment(path, frames):

    stream = video_stream(path)

    if (
        stream["codec_name"] != "h264"
        or stream["width"] != WIDTH
        or stream["height"] != HEIGHT
        or stream["pix_fmt"] != "yuv420p"
        or stream["avg_frame_rate"] != f"{FPS}/1"
        or int(stream["nb_frames"]) != frames
    ):

        raise ValueError(
            f"Invalid video segment: {path}"
        )


def render_static(
    image,
    frames,
    destination,
    encoder
):

    run([
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-loop", "1",
        "-framerate", str(FPS),
        "-i", image,
        "-vf", "setsar=1,format=yuv420p",
        "-frames:v", str(frames),
        *encoder_options(encoder),
        "-an",
        destination
    ])

    validate_segment(
        destination,
        frames
    )


def render_dissolve(
    left,
    right,
    frames,
    destination,
    encoder
):

    if frames <= 1:

        render_static(
            right,
            frames,
            destination,
            encoder
        )

        return

    with Image.open(left) as a:

        with Image.open(right) as b:

            command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-f", "rawvideo",
                "-pixel_format", "rgb24",
                "-video_size",
                f"{WIDTH}x{HEIGHT}",
                "-framerate", str(FPS),
                "-i", "pipe:0",
                "-vf", "setsar=1,format=yuv420p",
                "-frames:v", str(frames),
                *encoder_options(encoder),
                "-an",
                str(destination)
            ]

            with tempfile.TemporaryFile() as errors:

                process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=errors
                )

                try:

                    for index in range(frames):

                        alpha = index / (frames - 1)

                        frame = Image.blend(
                            a, b, alpha
                        )

                        process.stdin.write(
                            frame.tobytes()
                        )

                    process.stdin.close()

                    if process.wait() != 0:

                        errors.seek(0)

                        raise RuntimeError(
                            errors.read().decode(
                                errors="replace"
                            )
                        )

                finally:

                    if process.poll() is None:

                        process.kill()
                        process.wait()

    validate_segment(
        destination,
        frames
    )


def render_segments(
    schedule,
    images,
    directory,
    encoder
):

    paths = []

    segments = schedule["segments"]

    for index, segment in enumerate(
        segments, 1
    ):

        path = directory / (
            f"segment_{index:04d}.mp4"
        )

        frames = segment["frames"]

        print(
            f"Rendering {index}/{len(segments)}:"
            f" {segment['type']} |"
            f" {frames / FPS:.2f}s",
            flush=True
        )

        if segment["type"] == "static":

            render_static(
                images[segment["image_index"]],
                frames,
                path,
                encoder
            )

        else:

            render_dissolve(
                images[segment["from_index"]],
                images[segment["to_index"]],
                frames,
                path,
                encoder
            )

        paths.append(path)

    return paths


def mux_video(
    segments,
    audio_path,
    destination,
    directory,
    start_seconds=0,
    duration=None
):

    concat_path = directory / "concat.txt"

    concat_path.write_text(
        "\n".join(
            f"file '{path.name}'"
            for path in segments
        ) + "\n",
        encoding="utf-8"
    )

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", concat_path,
        "-ss", str(start_seconds),
        "-i", audio_path,
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", AUDIO_BITRATE
    ]

    if duration is not None:

        command += [
            "-t", str(duration)
        ]

    command += [
        "-movflags", "+faststart",
        destination
    ]

    run(command)


def validate_output(
    path,
    expected_frames,
    expected_audio_seconds
):

    data = probe_video(path)

    video = next(
        stream
        for stream in data["streams"]
        if stream["codec_type"] == "video"
    )

    audio = next(
        stream
        for stream in data["streams"]
        if stream["codec_type"] == "audio"
    )

    video_duration = float(
        video["duration"]
    )

    audio_duration = float(
        audio["duration"]
    )

    actual_frames = int(
        video["nb_frames"]
    )

    if (
        video["codec_name"] != "h264"
        or video["width"] != WIDTH
        or video["height"] != HEIGHT
        or actual_frames != expected_frames
    ):

        raise ValueError(
            "Final video validation failed."
        )

    if (
        audio["codec_name"] != "aac"
        or audio["channels"] != 2
    ):

        raise ValueError(
            "Final audio validation failed."
        )

    if abs(
        audio_duration - expected_audio_seconds
    ) > 0.05:

        raise ValueError(
            "Unexpected audio duration."
        )

    if abs(
        video_duration - audio_duration
    ) > 0.05:

        raise ValueError(
            "Audio/video synchronization mismatch."
        )

    return {
        "video_frames": actual_frames,
        "video_duration_seconds": video_duration,
        "audio_duration_seconds": audio_duration,
        "duration_difference_seconds": abs(
            video_duration - audio_duration
        ),
        "width": video["width"],
        "height": video["height"],
        "video_codec": video["codec_name"],
        "audio_codec": audio["codec_name"],
        "file_size_bytes": path.stat().st_size
    }


def preview_schedule(
    schedule,
    transition_number,
    context_seconds
):

    transitions = schedule["transitions"]

    if not 1 <= transition_number <= len(transitions):

        raise ValueError(
            "Invalid preview transition number."
        )

    transition = transitions[
        transition_number - 1
    ]

    context = round(
        context_seconds * FPS
    )

    start = max(
        0,
        transition["start_frame"] - context
    )

    end = min(
        schedule["total_video_frames"],
        transition["end_frame"] + context
    )

    segments = []

    for item in schedule["segments"]:

        a = max(
            start,
            item["start_frame"]
        )

        b = min(
            end,
            item["end_frame"]
        )

        if b <= a:

            continue

        if (
            item["type"] == "dissolve"
            and (
                a != item["start_frame"]
                or b != item["end_frame"]
            )
        ):

            raise ValueError(
                "Preview would cut a dissolve."
            )

        segments.append({
            **item,
            "start_frame": a - start,
            "end_frame": b - start,
            "frames": b - a
        })

    return {
        "total_video_frames": end - start,
        "segments": segments,
        "source_start_frame": start,
        "source_end_frame": end
    }


def check_disk(seconds):

    estimated = (
        seconds * 5_000_000 / 8 * 3
    )

    required = (
        MIN_FREE_GIB * 1024 ** 3
        + estimated
    )

    free = shutil.disk_usage(ROOT).free

    print(
        f"Available disk: {free / 1024**3:.2f} GiB"
    )

    print(
        f"Required including reserve:"
        f" {required / 1024**3:.2f} GiB"
    )

    if free < required:

        raise ValueError(
            "Insufficient free disk space."
        )


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "production_record",
        type=Path
    )

    parser.add_argument(
        "--encoder",
        choices=[
            "h264_videotoolbox",
            "libx264"
        ],
        default="h264_videotoolbox"
    )

    parser.add_argument(
        "--dissolve",
        type=float,
        default=DEFAULT_DISSOLVE
    )

    parser.add_argument(
        "--preview",
        type=int,
        default=None,
        metavar="TRANSITION"
    )

    parser.add_argument(
        "--context",
        type=float,
        default=8.0
    )

    parser.add_argument(
        "--dry-run",
        action="store_true"
    )

    args = parser.parse_args()

    try:

        if (
            not math.isfinite(args.context)
            or args.context <= 0
        ):

            raise ValueError(
                "Invalid preview context."
            )

        record, manifest, audio_path = load_production(
            args.production_record
        )

        full_schedule = build_schedule(
            record["timeline"],
            record["sample_rate"],
            record["total_frames"],
            args.dissolve
        )

        schedule = full_schedule

        start_seconds = 0

        expected_audio_seconds = (
            record["total_frames"]
            / record["sample_rate"]
        )

        if args.preview is not None:

            schedule = preview_schedule(
                full_schedule,
                args.preview,
                args.context
            )

            start_seconds = (
                schedule["source_start_frame"]
                / FPS
            )

            expected_audio_seconds = min(
                schedule["total_video_frames"] / FPS,
                expected_audio_seconds - start_seconds
            )

        print("=" * 76)
        print("SYNCIF — VIDEO RENDERER")
        print("=" * 76)

        print("Version:", VERSION)
        print("Title:", record["title"])
        print("Encoder:", args.encoder)
        print("Resolution:", f"{WIDTH}x{HEIGHT}")
        print("FPS:", FPS)
        print("Dissolve:", args.dissolve)
        print("Tracks:", len(manifest["tracks"]))
        print("Source validation: PASSED")

        print()
        print("VIDEO TRANSITION SCHEDULE")

        for item in full_schedule["transitions"]:

            index = item["to_index"]

            print(
                f"{index:2d}. "
                f"{manifest['tracks'][index-1]['title']}"
                f" -> "
                f"{manifest['tracks'][index]['title']}"
                f" | "
                f"{item['center_frame'] / FPS:.3f}s"
            )

        print()

        print(
            "Video frames:",
            schedule["total_video_frames"]
        )

        print(
            "Video segments:",
            len(schedule["segments"])
        )

        print(
            "Expected duration:",
            f"{expected_audio_seconds:.3f}s"
        )

        check_disk(
            expected_audio_seconds
        )

        if args.dry_run:

            print("Dry run: no video generated.")
            return

        production_id = uuid.uuid4().hex

        mode = (
            "preview"
            if args.preview is not None
            else "master"
        )

        stem = (
            f"syncif_video_{mode}_"
            f"{production_id[:8]}"
        )

        output = ROOT / "outputs" / stem

        output.mkdir(
            parents=True,
            exist_ok=False
        )

        destination = output / f"{stem}.mp4"

        try:

            with tempfile.TemporaryDirectory(
                prefix=".video_work_",
                dir=output
            ) as temp:

                directory = Path(temp)

                images = []

                for index, track in enumerate(
                    manifest["tracks"]
                ):

                    image = directory / (
                        f"image_{index:04d}.png"
                    )

                    prepare_image(
                        track["image_path"],
                        image
                    )

                    images.append(image)

                segments = render_segments(
                    schedule,
                    images,
                    directory,
                    args.encoder
                )

                print()
                print(
                    "Combining video and master audio...",
                    flush=True
                )

                mux_video(
                    segments,
                    audio_path,
                    destination,
                    directory,
                    start_seconds=start_seconds,
                    duration=(
                        expected_audio_seconds
                        if args.preview is not None
                        else None
                    )
                )

                validation = validate_output(
                    destination,
                    schedule["total_video_frames"],
                    expected_audio_seconds
                )

            video_record = {
                "production_id": production_id,
                "renderer_version": VERSION,
                "created_at": now(),
                "title": record["title"],
                "mode": mode,
                "audio_production_id": record["production_id"],
                "audio_production_record": str(
                    args.production_record.resolve()
                ),
                "audio_production_record_sha256": sha256(
                    args.production_record.read_bytes()
                ),
                "master_audio_path": str(audio_path),
                "encoder": args.encoder,
                "width": WIDTH,
                "height": HEIGHT,
                "fps": FPS,
                "dissolve_seconds": args.dissolve,
                "schedule": schedule,
                "validation": validation,
                "video_path": str(destination)
            }

            report_path = output / "video_production_record.json"

            report_path.write_text(
                json.dumps(
                    video_record,
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False
                ),
                encoding="utf-8"
            )

        except BaseException:

            shutil.rmtree(
                output,
                ignore_errors=True
            )

            raise

        print()
        print("=" * 76)
        print("VIDEO PRODUCTION COMPLETE")
        print("=" * 76)

        for key, value in validation.items():

            print(f"{key}: {value}")

        print("Video:", destination)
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
