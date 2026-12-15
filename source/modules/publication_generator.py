import argparse
import csv
import hashlib
import json
import math
import re
import shutil
import sqlite3
import tempfile

from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps


ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "database/music_library.sqlite3"

VERSION = "1.0.0"

WIDTH = 1920
HEIGHT = 1080
MAX_THUMBNAIL_BYTES = 2_000_000

ARTIST = "SYNCIF"

DEFAULT_HASHTAGS = [
    "#SYNCIF",
    "#RelaxingMusic",
    "#GentleFlow",
    "#CalmMusic",
    "#ContinuousMusic"
]

FORBIDDEN_HASHTAGS = {
    "#ai",
    "#suno"
}


def now():

    return datetime.now(
        timezone.utc
    ).isoformat()


def sha256_file(path):

    digest = hashlib.sha256()

    with Path(path).open("rb") as source:

        for block in iter(
            lambda: source.read(1024 * 1024),
            b""
        ):

            digest.update(block)

    return digest.hexdigest()


def read_json(path):

    return json.loads(
        Path(path).read_text(
            encoding="utf-8"
        )
    )


def write_text(path, text):

    Path(path).write_text(
        text.rstrip() + "\n",
        encoding="utf-8"
    )


def write_json(path, data):

    write_text(
        path,
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
            allow_nan=False
        )
    )


def round_seconds(seconds):

    if (
        not math.isfinite(seconds)
        or seconds < 0
    ):

        raise ValueError(
            "Invalid timestamp"
        )

    return math.floor(seconds + 0.5)


def format_timestamp(seconds):

    seconds = round_seconds(seconds)

    hours, remainder = divmod(
        seconds, 3600
    )

    minutes, seconds = divmod(
        remainder, 60
    )

    if hours:

        return (
            f"{hours}:"
            f"{minutes:02d}:"
            f"{seconds:02d}"
        )

    return f"{minutes:02d}:{seconds:02d}"


def format_duration(seconds):

    seconds = round_seconds(seconds)

    hours, remainder = divmod(
        seconds, 3600
    )

    minutes, seconds = divmod(
        remainder, 60
    )

    parts = []

    if hours:

        parts.append(
            f"{hours}h"
        )

    if minutes:

        parts.append(
            f"{minutes}m"
        )

    if seconds or not parts:

        parts.append(
            f"{seconds}s"
        )

    return " ".join(parts)


def duration_label(seconds):

    minutes = round_seconds(
        seconds / 60
    )

    nearest_hour = max(
        1,
        round_seconds(seconds / 3600)
    )

    if abs(
        seconds - nearest_hour * 3600
    ) <= 120:

        if nearest_hour == 1:

            return "1 Hour"

        return f"{nearest_hour} Hours"

    return f"{minutes} Minutes"


def load_production(record_path):

    record_path = Path(
        record_path
    ).resolve()

    video = read_json(record_path)

    if video["mode"] != "master":

        raise ValueError(
            "Publication requires a master video"
        )

    video_path = Path(
        video["video_path"]
    )

    if not video_path.is_file():

        raise ValueError(
            "Master video is missing"
        )

    if video_path.stat().st_size != (
        video["validation"]["file_size_bytes"]
    ):

        raise ValueError(
            "Master video size changed"
        )

    audio_record_path = Path(
        video["audio_production_record"]
    )

    if sha256_file(
        audio_record_path
    ) != video[
        "audio_production_record_sha256"
    ]:

        raise ValueError(
            "Audio production record changed"
        )

    audio = read_json(
        audio_record_path
    )

    if audio["mode"] != "master":

        raise ValueError(
            "Invalid audio production mode"
        )

    if audio["production_id"] != (
        video["audio_production_id"]
    ):

        raise ValueError(
            "Audio production ID mismatch"
        )

    manifest_path = Path(
        audio["manifest_path"]
    )

    if sha256_file(
        manifest_path
    ) != audio["manifest_sha256"]:

        raise ValueError(
            "Playlist manifest changed"
        )

    manifest = read_json(
        manifest_path
    )

    if manifest["generation_id"] != (
        audio["generation_id"]
    ):

        raise ValueError(
            "Generation ID mismatch"
        )

    if manifest.get("optimization_id") != (
        audio.get("optimization_id")
    ):

        raise ValueError(
            "Optimization ID mismatch"
        )

    tracks = manifest["tracks"]
    timeline = audio["timeline"]

    if not tracks:

        raise ValueError(
            "Empty track list"
        )

    if len(tracks) != len(timeline):

        raise ValueError(
            "Track count mismatch"
        )

    if len(
        video["schedule"]["transitions"]
    ) != len(tracks) - 1:

        raise ValueError(
            "Transition count mismatch"
        )

    for track, item in zip(
        tracks,
        timeline
    ):

        if track["song_id"] != (
            item["song_id"]
        ):

            raise ValueError(
                "Track order mismatch"
            )

    duration = float(
        audio["actual_duration_seconds"]
    )

    if (
        not math.isfinite(duration)
        or duration <= 0
    ):

        raise ValueError(
            "Invalid production duration"
        )

    if abs(
        duration
        - video["validation"][
            "audio_duration_seconds"
        ]
    ) > 0.05:

        raise ValueError(
            "Audio duration mismatch"
        )

    return {
        "video_record_path": record_path,
        "video": video,
        "audio": audio,
        "manifest": manifest,
        "video_path": video_path,
        "duration": duration
    }


def load_metadata(song_ids):

    result = {}

    with sqlite3.connect(
        DB_PATH.resolve().as_uri()
        + "?mode=ro",
        uri=True
    ) as conn:

        conn.row_factory = sqlite3.Row

        for song_id in song_ids:

            row = conn.execute(
                """
                SELECT
                    s.id AS song_id,
                    s.title AS library_title,
                    m.artist,
                    m.suno_song_id,
                    m.suno_url,
                    m.model,
                    m.created_date,
                    m.language,
                    m.prompt_bpm,
                    m.genre,
                    m.vocal_gender,
                    m.vocal_description,
                    m.is_instrumental,
                    m.concept,
                    m.style_prompt
                FROM songs s
                LEFT JOIN song_metadata m
                    ON m.song_id = s.id
                WHERE s.id = ?
                """,
                (song_id,)
            ).fetchone()

            result[song_id] = (
                dict(row)
                if row is not None
                else {}
            )

    return result


def build_chapters(
    tracks,
    transitions,
    fps,
    duration
):

    if not tracks or fps <= 0:

        raise ValueError(
            "Invalid chapter source"
        )

    if len(transitions) != len(tracks) - 1:

        raise ValueError(
            "Invalid chapter transition count"
        )

    chapters = [{
        "position": 1,
        "song_id": tracks[0]["song_id"],
        "title": tracks[0]["title"],
        "seconds_exact": 0.0,
        "seconds": 0,
        "timestamp": "00:00"
    }]

    for index, transition in enumerate(
        transitions,
        1
    ):

        if (
            transition["from_index"] != index - 1
            or transition["to_index"] != index
        ):

            raise ValueError(
                "Transition order mismatch"
            )

        exact = (
            transition["center_frame"] / fps
        )

        seconds = round_seconds(exact)

        chapters.append({
            "position": index + 1,
            "song_id": tracks[index]["song_id"],
            "title": tracks[index]["title"],
            "seconds_exact": exact,
            "seconds": seconds,
            "timestamp": format_timestamp(
                seconds
            )
        })

    for left, right in zip(
        chapters,
        chapters[1:]
    ):

        if right["seconds"] - (
            left["seconds"]
        ) < 10:

            raise ValueError(
                "Chapter interval below 10 seconds"
            )

    if duration - chapters[-1]["seconds"] < 10:

        raise ValueError(
            "Final chapter below 10 seconds"
        )

    return chapters


def chapter_text(chapters):

    return "\n".join(
        f"{item['timestamp']} "
        f"{item['title']}"
        for item in chapters
    )


def clean_hashtags(tags):

    result = []
    seen = set()

    for tag in tags:

        tag = tag.strip()

        if not tag.startswith("#"):

            tag = "#" + tag

        normalized = tag.casefold()

        if normalized in FORBIDDEN_HASHTAGS:

            continue

        if not re.fullmatch(
            r"#[\w]+",
            tag
        ):

            continue

        if normalized not in seen:

            result.append(tag)
            seen.add(normalized)

    return result


def build_youtube_title(
    title,
    duration,
    category
):

    result = (
        f"{title} | "
        f"{duration_label(duration)} "
        f"of {category} | "
        f"{ARTIST}"
    )

    if len(result) > 100:

        raise ValueError(
            "YouTube title exceeds 100 characters"
        )

    return result


def build_description(
    title,
    duration,
    chapters,
    introduction,
    hashtags
):

    parts = [
        title,
        "",
        introduction.strip(),
        "",
        f"Artist: {ARTIST}",
        f"Duration: {format_duration(duration)}",
        f"Tracks: {len(chapters)}",
        "",
        "TRACK LIST",
        "",
        chapter_text(chapters),
        "",
        "Music and artwork by SYNCIF.",
        "",
        " ".join(
            clean_hashtags(hashtags)
        )
    ]

    result = "\n".join(parts).strip()

    if len(result) > 5000:

        raise ValueError(
            "YouTube description exceeds 5000 characters"
        )

    for tag in re.findall(
        r"#[\w]+",
        result
    ):

        if tag.casefold() in FORBIDDEN_HASHTAGS:

            raise ValueError(
                f"Forbidden hashtag: {tag}"
            )

    return result


def build_tracklist(
    production,
    chapters,
    metadata
):

    tracks = production[
        "manifest"
    ]["tracks"]

    timeline = production[
        "audio"
    ]["timeline"]

    result = []

    for track, timing, chapter in zip(
        tracks,
        timeline,
        chapters
    ):

        song_id = track["song_id"]

        meta = metadata.get(
            song_id,
            {}
        )

        result.append({
            "position": chapter["position"],
            "title": track["title"],
            "artist": meta.get("artist") or ARTIST,
            "song_id": song_id,
            "chapter": chapter["timestamp"],
            "chapter_seconds": chapter["seconds"],
            "chapter_seconds_exact": chapter[
                "seconds_exact"
            ],
            "audio_start_seconds": timing[
                "start_seconds"
            ],
            "audio_end_seconds": timing[
                "end_seconds"
            ],
            "original_duration_seconds": track[
                "duration_seconds"
            ],
            "crossfade_in_seconds": timing[
                "crossfade_in_seconds"
            ],
            "crossfade_out_seconds": timing[
                "crossfade_out_seconds"
            ],
            "language": meta.get("language"),
            "vocal_gender": meta.get("vocal_gender"),
            "prompt_bpm": meta.get("prompt_bpm"),
            "suno_song_id": meta.get("suno_song_id"),
            "suno_url": meta.get("suno_url"),
            "model": meta.get("model"),
            "created_date": meta.get("created_date"),
            "is_reference": track.get("is_reference"),
            "similarity_score": track.get(
                "similarity_score"
            ),
            "audio_path": track["audio_path"],
            "image_path": track["image_path"]
        })

    return result


def save_tracklist_csv(path, rows):

    with Path(path).open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as output:

        writer = csv.DictWriter(
            output,
            fieldnames=list(rows[0])
        )

        writer.writeheader()
        writer.writerows(rows)


def tracklist_text(rows):

    lines = []

    for row in rows:

        lines.extend([
            (
                f"{row['position']:02d}. "
                f"{row['title']}"
            ),
            f"    Chapter: {row['chapter']}",
            (
                "    Original duration: "
                + format_duration(
                    row["original_duration_seconds"]
                )
            ),
            (
                "    Audio start: "
                f"{row['audio_start_seconds']:.3f}s"
            ),
            (
                "    Audio end: "
                f"{row['audio_end_seconds']:.3f}s"
            ),
            (
                "    Crossfade in/out: "
                f"{row['crossfade_in_seconds']:.2f}s / "
                f"{row['crossfade_out_seconds']:.2f}s"
            ),
            ""
        ])

    return "\n".join(lines)


def get_font(size, bold=False):

    candidates = (
        [
            "/System/Library/Fonts/Supplemental/"
            "Arial Bold.ttf",
            "/System/Library/Fonts/Supplemental/"
            "Arial.ttf"
        ]
        if bold else
        [
            "/System/Library/Fonts/Supplemental/"
            "Arial.ttf"
        ]
    )

    candidates.extend([
        "/System/Library/Fonts/Helvetica.ttc",
        "DejaVuSans.ttf"
    ])

    for candidate in candidates:

        try:

            return ImageFont.truetype(
                candidate,
                size
            )

        except OSError:

            continue

    return ImageFont.load_default(
        size=size
    )


def fit_font(
    draw,
    text,
    max_width,
    initial_size,
    bold=False
):

    size = initial_size

    while size >= 24:

        font = get_font(
            size,
            bold
        )

        box = draw.textbbox(
            (0, 0),
            text,
            font=font
        )

        if box[2] - box[0] <= max_width:

            return font

        size -= 4

    raise ValueError(
        "Thumbnail title is too long"
    )


def abstract_background():

    image = Image.new(
        "RGB",
        (WIDTH, HEIGHT)
    )

    draw = ImageDraw.Draw(image)

    top = (14, 31, 40)
    bottom = (45, 77, 78)

    for y in range(HEIGHT):

        fraction = y / (HEIGHT - 1)

        color = tuple(
            round(
                a + (b - a) * fraction
            )
            for a, b in zip(top, bottom)
        )

        draw.line(
            (0, y, WIDTH, y),
            fill=color
        )

    overlay = Image.new(
        "RGBA",
        image.size,
        (0, 0, 0, 0)
    )

    painter = ImageDraw.Draw(
        overlay
    )

    for index in range(9):

        points = []

        for x in range(
            -20,
            WIDTH + 21,
            8
        ):

            y = (
                750
                + index * 28
                + 70 * math.sin(
                    x / 380
                    + index * 0.18
                )
            )

            points.append(
                (x, y)
            )

        painter.line(
            points,
            fill=(180, 210, 200, 45),
            width=2
        )

    return Image.alpha_composite(
        image.convert("RGBA"),
        overlay
    ).convert("RGB")


def load_thumbnail_image(path):

    with Image.open(path) as source:

        image = ImageOps.exif_transpose(
            source
        ).convert("RGB")

        return ImageOps.fit(
            image,
            (WIDTH, HEIGHT),
            method=Image.Resampling.LANCZOS
        )


def add_thumbnail_text(
    image,
    title,
    duration,
    track_count
):

    draw = ImageDraw.Draw(image)

    parts = re.split(
        r"\s+[—–]\s+",
        title,
        maxsplit=1
    )

    main_title = parts[0]

    subtitle = (
        parts[1]
        if len(parts) > 1
        else ""
    )

    title_font = fit_font(
        draw,
        main_title,
        1600,
        140,
        bold=True
    )

    draw.text(
        (WIDTH // 2, 375),
        main_title,
        font=title_font,
        fill=(245, 242, 231),
        anchor="mm"
    )

    if subtitle:

        draw.text(
            (WIDTH // 2, 510),
            subtitle.upper(),
            font=fit_font(
                draw,
                subtitle.upper(),
                1500,
                52
            ),
            fill=(191, 215, 208),
            anchor="mm"
        )

    draw.text(
        (WIDTH // 2, 635),
        (
            f"{duration_label(duration)}"
            f"  ·  {track_count} Tracks"
        ),
        font=get_font(42),
        fill=(220, 230, 222),
        anchor="mm"
    )

    draw.text(
        (WIDTH // 2, 955),
        ARTIST,
        font=get_font(48, bold=True),
        fill=(245, 242, 231),
        anchor="mm"
    )

    return image


def save_thumbnail(image, path):

    for quality in (
        94, 90, 85, 80, 75, 65, 55, 45
    ):

        image.save(
            path,
            format="JPEG",
            quality=quality,
            optimize=True
        )

        if Path(path).stat().st_size <= (
            MAX_THUMBNAIL_BYTES
        ):

            return

    raise ValueError(
        "Thumbnail exceeds size limit"
    )


def build_thumbnail(
    destination,
    production,
    mode,
    cover_track=1,
    custom_path=None
):

    title = production["video"]["title"]

    tracks = production[
        "manifest"
    ]["tracks"]

    duration = production["duration"]

    if mode == "abstract":

        image = abstract_background()

    elif mode == "cover":

        if not 1 <= cover_track <= len(tracks):

            raise ValueError(
                "Invalid thumbnail cover track"
            )

        track = tracks[cover_track - 1]

        source = Path(
            track["image_path"]
        )

        stat = source.stat()

        if (
            stat.st_size != track["image_size"]
            or stat.st_mtime_ns
            != track["image_modified_ns"]
        ):

            raise ValueError(
                "Thumbnail source image changed"
            )

        image = load_thumbnail_image(
            source
        )

        image = Image.blend(
            image,
            Image.new(
                "RGB",
                image.size,
                (0, 0, 0)
            ),
            0.55
        )

    elif mode == "custom":

        if not custom_path:

            raise ValueError(
                "Custom thumbnail path required"
            )

        image = load_thumbnail_image(
            custom_path
        )

    else:

        raise ValueError(
            "Unknown thumbnail mode"
        )

    if mode != "custom":

        image = add_thumbnail_text(
            image,
            title,
            duration,
            len(tracks)
        )

    save_thumbnail(
        image,
        destination
    )


def build_creation_record(
    production,
    rows,
    youtube_title
):

    video = production["video"]
    audio = production["audio"]
    manifest = production["manifest"]

    lines = [
        (
            video["title"].upper()
            + " — CREATION RECORD"
        ),
        "",
        "TITLE",
        video["title"],
        "",
        "ARTIST",
        ARTIST,
        "",
        "CREATION METHOD",
        "SYNCIF Music Studio",
        "",
        "CREATED",
        video["created_at"],
        "",
        "DURATION",
        format_duration(
            production["duration"]
        ),
        "",
        "TRACK COUNT",
        str(len(rows)),
        "",
        "REFERENCE PLAYLIST",
        str(
            manifest.get(
                "reference_playlist_name",
                ""
            )
        ),
        "",
        "SELECTION MODE",
        str(
            manifest.get(
                "selection_mode",
                ""
            )
        ),
        "",
        "RECOMMENDATION MODE",
        str(
            manifest.get(
                "recommendation_mode",
                ""
            )
        ),
        "",
        "REFERENCE TRACKS",
        str(
            manifest.get(
                "reference_count",
                ""
            )
        ),
        "",
        "NEW TRACKS",
        str(
            manifest.get(
                "new_track_count",
                ""
            )
        ),
        "",
        "AUDIO MIXER",
        audio["mixer_version"],
        "",
        "TRANSITION METHOD",
        audio["method"],
        "",
        "MASTER LOUDNESS",
        (
            str(
                audio["master_validation"]
                ["after"]["integrated_lufs"]
            )
            + " LUFS"
        ),
        "",
        "MASTER TRUE PEAK",
        (
            str(
                audio["master_validation"]
                ["after"]["true_peak_dbtp"]
            )
            + " dBTP"
        ),
        "",
        "VIDEO RENDERER",
        video["renderer_version"],
        "",
        "VIDEO FORMAT",
        (
            f"{video['width']}x{video['height']}, "
            f"{video['fps']} FPS"
        ),
        "",
        "IMAGE TRANSITION",
        (
            f"{video['dissolve_seconds']}s "
            "dissolve"
        ),
        "",
        "YOUTUBE TITLE",
        youtube_title,
        "",
        "GENERATION ID",
        audio["generation_id"],
        "",
        "OPTIMIZATION ID",
        str(audio.get("optimization_id")),
        "",
        "AUDIO PRODUCTION ID",
        audio["production_id"],
        "",
        "VIDEO PRODUCTION ID",
        video["production_id"],
        "",
        "PUBLICATION GENERATOR",
        VERSION,
        "",
        "TRACK LIST",
        ""
    ]

    lines.extend(
        f"{row['chapter']} {row['title']}"
        for row in rows
    )

    return "\n".join(lines)


def default_introduction(title):

    if title.casefold().startswith(
        "gentle flow"
    ):

        return (
            "A continuous collection of gentle, "
            "melodic songs from SYNCIF, brought "
            "together for quiet moments, reading, "
            "working, or simply enjoying the music.\n\n"
            "Each song retains its own character "
            "while flowing into the next through "
            "carefully arranged transitions."
        )

    return (
        "A continuous collection of songs "
        "from SYNCIF, arranged as a single "
        "extended listening experience.\n\n"
        "Individual songs are connected through "
        "carefully arranged musical transitions."
    )


def default_hashtags(title):

    if title.casefold().startswith(
        "gentle flow"
    ):

        return DEFAULT_HASHTAGS

    return [
        "#SYNCIF",
        "#MusicCollection",
        "#ContinuousMusic"
    ]


def validate_outputs(
    directory,
    track_count
):

    expected = [
        "youtube_title.txt",
        "youtube_description.txt",
        "youtube_chapters.txt",
        "tracklist.txt",
        "tracklist.csv",
        "thumbnail.jpg",
        "creation_record.txt"
    ]

    result = {}

    for name in expected:

        path = directory / name

        if (
            not path.is_file()
            or path.stat().st_size == 0
        ):

            raise ValueError(
                f"Missing publication file: {name}"
            )

        result[name] = {
            "size_bytes": path.stat().st_size,
            "sha256": sha256_file(path)
        }

    with Image.open(
        directory / "thumbnail.jpg"
    ) as image:

        image.load()

        if image.size != (WIDTH, HEIGHT):

            raise ValueError(
                "Thumbnail resolution mismatch"
            )

    with (
        directory / "tracklist.csv"
    ).open(
        encoding="utf-8-sig",
        newline=""
    ) as source:

        rows = list(
            csv.DictReader(source)
        )

    if len(rows) != track_count:

        raise ValueError(
            "CSV track count mismatch"
        )

    return result


def main():

    parser = argparse.ArgumentParser(
        description=(
            "SYNCIF Publication Generator"
        )
    )

    parser.add_argument(
        "video_record"
    )

    parser.add_argument(
        "--category",
        default="Relaxing Music"
    )

    parser.add_argument(
        "--introduction-file"
    )

    parser.add_argument(
        "--hashtag",
        action="append"
    )

    parser.add_argument(
        "--thumbnail-mode",
        choices=[
            "abstract",
            "cover",
            "custom"
        ],
        default="abstract"
    )

    parser.add_argument(
        "--cover-track",
        type=int,
        default=1
    )

    parser.add_argument(
        "--custom-thumbnail"
    )

    parser.add_argument(
        "--dry-run",
        action="store_true"
    )

    args = parser.parse_args()

    try:

        production = load_production(
            args.video_record
        )

        video = production["video"]
        manifest = production["manifest"]
        duration = production["duration"]

        title = video["title"]
        tracks = manifest["tracks"]

        chapters = build_chapters(
            tracks,
            video["schedule"]["transitions"],
            video["fps"],
            duration
        )

        metadata = load_metadata([
            track["song_id"]
            for track in tracks
        ])

        rows = build_tracklist(
            production,
            chapters,
            metadata
        )

        introduction = (
            Path(
                args.introduction_file
            ).read_text(
                encoding="utf-8"
            )
            if args.introduction_file
            else default_introduction(title)
        )

        hashtags = (
            args.hashtag
            or default_hashtags(title)
        )

        youtube_title = build_youtube_title(
            title,
            duration,
            args.category
        )

        description = build_description(
            title,
            duration,
            chapters,
            introduction,
            hashtags
        )

        output = (
            production["video_record_path"].parent
            / "publication"
        )

        print("=" * 76)
        print("SYNCIF — PUBLICATION GENERATOR")
        print("=" * 76)

        print("Version:", VERSION)
        print("Title:", title)
        print("Tracks:", len(rows))
        print(
            "Duration:",
            format_duration(duration)
        )
        print(
            "Thumbnail:",
            args.thumbnail_mode
        )
        print("Source validation: PASSED")

        print()
        print("YOUTUBE TITLE")
        print(youtube_title)

        print()
        print("YOUTUBE CHAPTERS")
        print(chapter_text(chapters))

        print()
        print(
            "Metadata rows:",
            sum(
                bool(item)
                for item in metadata.values()
            ),
            "/",
            len(rows)
        )

        if args.dry_run:

            print()
            print(
                "Dry run: no files generated."
            )

            return

        if output.exists():

            raise ValueError(
                "Publication directory already exists. "
                "Rename it before regenerating."
            )

        temporary = Path(
            tempfile.mkdtemp(
                prefix=".publication_",
                dir=output.parent
            )
        )

        try:

            write_text(
                temporary / "youtube_title.txt",
                youtube_title
            )

            write_text(
                temporary / "youtube_description.txt",
                description
            )

            write_text(
                temporary / "youtube_chapters.txt",
                chapter_text(chapters)
            )

            write_text(
                temporary / "tracklist.txt",
                tracklist_text(rows)
            )

            save_tracklist_csv(
                temporary / "tracklist.csv",
                rows
            )

            build_thumbnail(
                temporary / "thumbnail.jpg",
                production,
                args.thumbnail_mode,
                args.cover_track,
                args.custom_thumbnail
            )

            write_text(
                temporary / "creation_record.txt",
                build_creation_record(
                    production,
                    rows,
                    youtube_title
                )
            )

            files = validate_outputs(
                temporary,
                len(rows)
            )

            record = {
                "publication_version": VERSION,
                "created_at": now(),
                "title": title,
                "artist": ARTIST,
                "youtube_title": youtube_title,
                "duration_seconds": duration,
                "track_count": len(rows),
                "video_production_id": video[
                    "production_id"
                ],
                "audio_production_id": video[
                    "audio_production_id"
                ],
                "video_record_path": str(
                    production["video_record_path"]
                ),
                "video_record_sha256": sha256_file(
                    production["video_record_path"]
                ),
                "video_path": str(
                    production["video_path"]
                ),
                "video_sha256": sha256_file(
                    production["video_path"]
                ),
                "chapter_policy": (
                    "video_transition_center"
                ),
                "chapter_rounding": (
                    "nearest_second_half_up"
                ),
                "thumbnail_mode": args.thumbnail_mode,
                "cover_track": (
                    args.cover_track
                    if args.thumbnail_mode == "cover"
                    else None
                ),
                "custom_thumbnail": (
                    str(
                        Path(
                            args.custom_thumbnail
                        ).resolve()
                    )
                    if args.custom_thumbnail
                    else None
                ),
                "hashtags": clean_hashtags(
                    hashtags
                ),
                "chapters": chapters,
                "tracks": rows,
                "metadata_snapshot": metadata,
                "files": files
            }

            write_json(
                temporary / "publication_record.json",
                record
            )

            temporary.rename(output)

        except BaseException:

            shutil.rmtree(
                temporary,
                ignore_errors=True
            )

            raise

        print()
        print("=" * 76)
        print("PUBLICATION GENERATION COMPLETE")
        print("=" * 76)

        for path in sorted(
            output.iterdir()
        ):

            print(
                f"{path.name:30s} "
                f"{path.stat().st_size:,} bytes"
            )

        print()
        print("Output:", output)

    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        sqlite3.Error
    ) as exc:

        parser.exit(
            1,
            f"Error: {exc}\n"
        )


if __name__ == "__main__":

    main()
