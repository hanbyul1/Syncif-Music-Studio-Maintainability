import sqlite3
import json
import re
import hashlib
import unicodedata

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter


PROJECT_ROOT = Path(__file__).resolve().parents[1]

with open(PROJECT_ROOT / "config/settings.json", encoding="utf-8") as f:
    SETTINGS = json.load(f)

DB_PATH = PROJECT_ROOT / SETTINGS["database"]["path"]

PARSER_VERSION = "1.0.0"


# ------------------------------------------------------------
# Section aliases
# ------------------------------------------------------------

SECTION_ALIASES = {
    "title": [
        "TITLE", "TITLE (ENGLISH)", "TITLE (KOREAN)"
    ],
    "artist": [
        "ARTIST", "ARTIST NAME"
    ],
    "model": [
        "MODEL", "SUNO MODEL", "PLATFORM / MODEL"
    ],
    "creation_method": [
        "CREATION METHOD"
    ],
    "suno_url": [
        "SUNO URL", "SUNO SONG URL"
    ],
    "suno_song_id": [
        "SUNO SONG ID", "SELECTED SUNO SONG ID"
    ],
    "created_date": [
        "CREATED", "CREATION DATE",
        "CREATION/SELECTION DATE"
    ],
    "duration": [
        "DURATION", "APPROXIMATE DURATION"
    ],
    "language": [
        "LANGUAGE", "LANGUAGE / COUNTRIES",
        "LYRICS LANGUAGE"
    ],
    "vocal": [
        "VOCAL", "VOCALS", "VOCAL AND ARRANGEMENT"
    ],
    "vocal_gender": [
        "VOCAL GENDER", "VOCAL GENDER SETTING"
    ],
    "genre": [
        "GENRE", "GENRE / STYLE"
    ],
    "tempo": [
        "TEMPO", "BPM", "TEMPO / METER"
    ],
    "meter": [
        "METER", "TIME SIGNATURE"
    ],
    "style_prompt": [
        "STYLE", "STYLE PROMPT",
        "STYLE PROMPT (USER SUPPLIED)"
    ],
    "original_style_prompt": [
        "ORIGINAL SUNO STYLE PROMPT"
    ],
    "exclude_styles": [
        "EXCLUDE STYLES",
        "EXCLUDE STYLES (USER SUPPLIED)",
        "NEGATIVE PROMPT",
        "NEGATIVE PROMPT / EXCLUSIONS",
        "EXCLUSIONS"
    ],
    "concept": [
        "CONCEPT", "SONG CONCEPT",
        "CREATIVE CONCEPT", "MOOD / THEME"
    ],
    "instrumentation": [
        "INSTRUMENTATION",
        "INSTRUMENTATION / PRODUCTION"
    ],
    "melodic_direction": [
        "MELODIC DIRECTION"
    ],
    "structure": [
        "STRUCTURE",
        "STRUCTURE (SUPPLIED LYRICS)"
    ],
    "generation_settings": [
        "GENERATION SETTINGS"
    ],
    "production_notes": [
        "PRODUCTION NOTES"
    ],
    "lyrics": [
        "LYRICS"
    ],
    "youtube_description": [
        "YOUTUBE DESCRIPTION"
    ],
    "song_type": [
        "TYPE", "SONG TYPE"
    ],
    "weirdness": [
        "WEIRDNESS"
    ],
    "style_influence": [
        "STYLE INFLUENCE"
    ],
    "other": [
        "PLATFORM",
        "SOURCE NOTES",
        "NOTES",
        "RECORD CREATED",
        "AUDIO FILES VERIFIED",
        "SOURCE AUDIO PRESERVED",
        "DOWNLOADED MASTER FILES",
        "SOURCE ASSETS VERIFIED IN FOLDER",
        "ENGLISH TRANSLATION",
        "SUBSCRIPTION AT CREATION"
    ]
}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def canonical(text):
    text = unicodedata.normalize("NFC", text)
    text = text.casefold()
    return re.sub(r"[\W_]+", "", text)


ALIAS_LOOKUP = {
    canonical(alias): field
    for field, aliases in SECTION_ALIASES.items()
    for alias in aliases
}


# ------------------------------------------------------------
# Database
# ------------------------------------------------------------

def initialize_database(conn):

    conn.execute("""
        CREATE TABLE IF NOT EXISTS song_metadata (
            song_id TEXT PRIMARY KEY,
            title TEXT,
            artist TEXT,
            suno_song_id TEXT,
            suno_url TEXT,
            model TEXT,
            created_date TEXT,
            language TEXT,
            duration_text TEXT,
            prompt_bpm REAL,
            meter TEXT,
            genre TEXT,
            vocal_gender TEXT,
            vocal_description TEXT,
            is_instrumental INTEGER,
            style_prompt TEXT,
            original_style_prompt TEXT,
            exclude_styles TEXT,
            concept TEXT,
            instrumentation TEXT,
            melodic_direction TEXT,
            structure TEXT,
            generation_settings TEXT,
            production_notes TEXT,
            lyrics_text TEXT,
            youtube_description TEXT,
            raw_creation_record TEXT,
            parsed_sections_json TEXT,
            source_fingerprint TEXT,
            parser_version TEXT,
            parsed_at TEXT,
            FOREIGN KEY (song_id) REFERENCES songs(id)
        )
    """)

    conn.commit()


# ------------------------------------------------------------
# Source file reading
# ------------------------------------------------------------

def read_text(path):

    if not path:
        return None

    return Path(path).read_text(
        encoding="utf-8-sig"
    ).strip()


def get_song_files(conn, song_id):

    return dict(conn.execute("""
        SELECT file_type, file_path
        FROM song_files
        WHERE song_id = ?
    """, (song_id,)).fetchall())


# ------------------------------------------------------------
# Creation Record parsing
# ------------------------------------------------------------

def parse_sections(text):

    sections = {}
    current = None

    if not text:
        return sections

    for raw_line in text.splitlines():

        line = raw_line.strip()

        if not line:
            if current:
                sections[current].append("")
            continue

        # Bracketed headings: [STYLE]
        bracket = re.fullmatch(r"\[(.+)\]", line)

        if bracket:
            key = ALIAS_LOOKUP.get(
                canonical(bracket.group(1))
            )

            if key:
                current = key
                sections.setdefault(key, [])
                continue

        # Inline fields: Title: Evermore
        if ":" in line:

            heading, value = line.split(":", 1)

            key = ALIAS_LOOKUP.get(
                canonical(heading)
            )

            if key:
                current = key
                sections.setdefault(key, [])

                if value.strip():
                    sections[key].append(value.strip())

                continue

        # Standalone headings: STYLE PROMPT
        key = ALIAS_LOOKUP.get(canonical(line))

        if key:
            current = key
            sections.setdefault(key, [])
            continue

        # Unknown uppercase headings terminate the
        # preceding section instead of contaminating it.
        if (
            len(line) <= 100
            and line == line.upper()
            and any(c.isalpha() for c in line)
            and re.fullmatch(
                r"[\w\s/()&_-]+", line
            )
        ):
            current = None
            continue

        if current:
            sections[current].append(line)

    return {
        key: "\n".join(value).strip()
        for key, value in sections.items()
        if "\n".join(value).strip()
    }


# ------------------------------------------------------------
# Individual metadata extraction
# ------------------------------------------------------------

def extract_bpm(sections):

    candidates = [
        sections.get("tempo"),
        sections.get("style_prompt"),
        sections.get("generation_settings")
    ]

    for text in candidates:

        if not text:
            continue

        match = re.search(
            r"\b(\d{2,3}(?:\.\d+)?)\s*BPM\b",
            text,
            re.IGNORECASE
        )

        if match:

            bpm = float(match.group(1))

            if 30 <= bpm <= 300:
                return bpm

    return None


def extract_meter(sections):

    candidates = [
        sections.get("meter"),
        sections.get("tempo"),
        sections.get("style_prompt"),
        sections.get("generation_settings")
    ]

    for text in candidates:

        if not text:
            continue

        match = re.search(
            r"\b(\d{1,2}/(?:4|8|16|2))\b",
            text
        )

        if match:
            return match.group(1)

    return None


def extract_suno_id(sections, raw):

    text = " ".join([
        sections.get("suno_song_id", ""),
        sections.get("suno_url", "")
    ])

    match = re.search(
        r"\b[0-9a-f]{8}-"
        r"[0-9a-f]{4}-"
        r"[0-9a-f]{4}-"
        r"[0-9a-f]{4}-"
        r"[0-9a-f]{12}\b",
        text,
        re.IGNORECASE
    )

    if match:
        return match.group(0).lower()

    return None


def extract_suno_url(sections, raw):

    match = re.search(
        r"https?://(?:www\.)?suno\.com/song/"
        r"[0-9a-f-]{36}",
        sections.get("suno_url", "") + "\n" + (raw or ""),
        re.IGNORECASE
    )

    return match.group(0) if match else None


def extract_model(sections):

    text = sections.get("model")

    if not text:
        return None

    match = re.search(
        r"\bv\d+(?:\.\d+)?(?:-all)?\b",
        text,
        re.IGNORECASE
    )

    return match.group(0).lower() if match else text


def extract_instrumental(sections):

    song_type = sections.get("song_type", "").lower()
    vocal = sections.get("vocal", "").lower()
    language = sections.get("language", "").lower()
    style = sections.get("style_prompt", "").lower()

    if "instrumental" in song_type:
        return 1

    if re.search(
        r"\b(entirely instrumental|instrumental only|"
        r"no human voice|no vocals)\b",
        vocal
    ):
        return 1

    if vocal.strip() == "none":
        return 1

    if "instrumental" in language:
        return 1

    if re.search(
        r"\b(entirely instrumental|instrumental only)\b",
        style
    ):
        return 1

    if re.search(
        r"\b(vocal|singer|singing|baritone|contralto|alto)\b",
        vocal
    ):
        return 0

    return None


def extract_vocal_gender(sections, instrumental):

    if instrumental == 1:
        return "instrumental"

    text = sections.get("vocal_gender", "")

    if not text:
        text = sections.get("vocal", "")

    text = text.lower()

    # Remove simple explicitly negated gender terms.
    text = re.sub(
        r"\b(?:no|without|not)\s+(?:male|female)"
        r"(?:\s+vocals?)?\b",
        "",
        text
    )

    female = bool(re.search(r"\bfemale\b", text))
    male = bool(re.search(r"\bmale\b", text))

    if female and male:
        return "mixed"

    if female:
        return "female"

    if male:
        return "male"

    return None


# ------------------------------------------------------------
# Incremental metadata fingerprint
# ------------------------------------------------------------

def metadata_fingerprint(files):

    source_types = [
        "creation_record",
        "lyrics",
        "youtube_description"
    ]

    digest = hashlib.sha256()
    digest.update(PARSER_VERSION.encode())

    for file_type in source_types:

        path = files.get(file_type)

        digest.update(file_type.encode())

        if path:
            digest.update(path.encode())
            digest.update(Path(path).read_bytes())

    return digest.hexdigest()


# ------------------------------------------------------------
# Parse one song
# ------------------------------------------------------------

def parse_song(song_id, folder_title, files, fingerprint):

    raw = read_text(files.get("creation_record"))
    lyrics = read_text(files.get("lyrics"))
    description = read_text(
        files.get("youtube_description")
    )

    sections = parse_sections(raw)

    instrumental = extract_instrumental(sections)

    return {
        "song_id": song_id,
        "title": sections.get("title") or folder_title,
        "artist": sections.get("artist"),
        "suno_song_id": extract_suno_id(sections, raw),
        "suno_url": extract_suno_url(sections, raw),
        "model": extract_model(sections),
        "created_date": sections.get("created_date"),
        "language": sections.get("language"),
        "duration_text": sections.get("duration"),
        "prompt_bpm": extract_bpm(sections),
        "meter": extract_meter(sections),
        "genre": sections.get("genre"),
        "vocal_gender": extract_vocal_gender(
            sections, instrumental
        ),
        "vocal_description": sections.get("vocal"),
        "is_instrumental": instrumental,
        "style_prompt": sections.get("style_prompt"),
        "original_style_prompt": sections.get(
            "original_style_prompt"
        ),
        "exclude_styles": sections.get("exclude_styles"),
        "concept": sections.get("concept"),
        "instrumentation": sections.get("instrumentation"),
        "melodic_direction": sections.get("melodic_direction"),
        "structure": sections.get("structure"),
        "generation_settings": sections.get(
            "generation_settings"
        ),
        "production_notes": sections.get("production_notes"),
        "lyrics_text": lyrics,
        "youtube_description": description,
        "raw_creation_record": raw,
        "parsed_sections_json": json.dumps(
            sections, ensure_ascii=False
        ),
        "source_fingerprint": fingerprint,
        "parser_version": PARSER_VERSION,
        "parsed_at": utc_now()
    }


def save_metadata(conn, metadata):

    columns = list(metadata.keys())

    placeholders = ", ".join("?" for _ in columns)

    updates = ", ".join(
        f"{column} = excluded.{column}"
        for column in columns
        if column != "song_id"
    )

    conn.execute(
        f"""
        INSERT INTO song_metadata (
            {", ".join(columns)}
        )
        VALUES ({placeholders})
        ON CONFLICT(song_id)
        DO UPDATE SET {updates}
        """,
        [metadata[column] for column in columns]
    )


# ------------------------------------------------------------
# Main parser
# ------------------------------------------------------------

def run_parser():

    conn = sqlite3.connect(DB_PATH)

    conn.execute("PRAGMA foreign_keys = ON")

    initialize_database(conn)

    songs = conn.execute("""
        SELECT id, title, status
        FROM songs
        WHERE status NOT IN (
            'excluded', 'missing', 'unavailable'
        )
        ORDER BY title COLLATE NOCASE
    """).fetchall()

    counts = Counter()
    errors = []

    print("=" * 60)
    print("SYNCIF MUSIC STUDIO — METADATA PARSER")
    print("=" * 60)
    print(f"Parser version: {PARSER_VERSION}")
    print(f"Songs: {len(songs)}")
    print()

    for song_id, title, status in songs:

        try:

            files = get_song_files(conn, song_id)

            fingerprint = metadata_fingerprint(files)

            previous = conn.execute("""
                SELECT source_fingerprint
                FROM song_metadata
                WHERE song_id = ?
            """, (song_id,)).fetchone()

            if previous and previous[0] == fingerprint:

                counts["unchanged"] += 1
                continue

            metadata = parse_song(
                song_id,
                title,
                files,
                fingerprint
            )

            save_metadata(conn, metadata)

            action = "updated" if previous else "new"

            counts[action] += 1

            bpm = metadata["prompt_bpm"]
            gender = metadata["vocal_gender"]

            print(
                f"[{action.upper()}] {title}"
                f" | BPM: {bpm}"
                f" | Vocal: {gender}"
            )

        except Exception as exc:

            counts["errors"] += 1

            errors.append({
                "song_id": song_id,
                "title": title,
                "error": str(exc)
            })

            print(f"[ERROR] {title}: {exc}")

    conn.commit()

    fields = [
        "raw_creation_record",
        "suno_song_id",
        "model",
        "language",
        "duration_text",
        "prompt_bpm",
        "meter",
        "genre",
        "vocal_gender",
        "vocal_description",
        "is_instrumental",
        "style_prompt",
        "exclude_styles",
        "concept",
        "production_notes",
        "lyrics_text",
        "youtube_description"
    ]

    coverage = {}

    total = conn.execute("""
        SELECT COUNT(*)
        FROM song_metadata m
        JOIN songs s ON s.id = m.song_id
        WHERE s.status NOT IN (
            'excluded', 'missing', 'unavailable'
        )
    """).fetchone()[0]

    print()
    print("=" * 60)
    print("METADATA SUMMARY")
    print("=" * 60)

    print(f"Eligible songs:   {len(songs)}")
    print(f"Metadata records: {total}")
    print(f"New:              {counts['new']}")
    print(f"Updated:          {counts['updated']}")
    print(f"Unchanged:        {counts['unchanged']}")
    print(f"Errors:           {counts['errors']}")

    print()
    print("FIELD COVERAGE")
    print("-" * 60)

    for field in fields:

        count = conn.execute(f"""
            SELECT COUNT(m.{field})
            FROM song_metadata m
            JOIN songs s ON s.id = m.song_id
            WHERE s.status NOT IN (
                'excluded', 'missing', 'unavailable'
            )
        """).fetchone()[0]

        percentage = count / total * 100 if total else 0

        coverage[field] = {
            "count": count,
            "percentage": round(percentage, 2)
        }

        print(
            f"{field:25s}"
            f"{count:4d}/{total:<4d}"
            f"{percentage:6.1f}%"
        )

    report_path = PROJECT_ROOT / "logs/metadata_parse.json"

    report_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    report_path.write_text(
        json.dumps({
            "parsed_at": utc_now(),
            "parser_version": PARSER_VERSION,
            "eligible_songs": len(songs),
            "metadata_records": total,
            "summary": dict(counts),
            "coverage": coverage,
            "errors": errors
        }, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    conn.close()

    print()
    print(f"Database: {DB_PATH}")
    print(f"Report:   {report_path}")
    print("=" * 60)


if __name__ == "__main__":
    run_parser()
