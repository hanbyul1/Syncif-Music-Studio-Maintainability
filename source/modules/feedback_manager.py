import argparse
import json
import sqlite3
import unicodedata

from pathlib import Path
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parent.parent

SETTINGS = json.loads(
    (ROOT / "config/settings.json").read_text(
        encoding="utf-8"
    )
)

DB_PATH = ROOT / SETTINGS["database"]["path"]

VERSION = "1.0.0"

VALID_STATUSES = (
    "favorite",
    "approved",
    "rejected",
    "unreviewed"
)


def now():
    return datetime.now(timezone.utc).isoformat()


def normalize(text):
    text = unicodedata.normalize(
        "NFKC", str(text)
    ).casefold()

    return "".join(
        c for c in text if c.isalnum()
    )


def connect():

    conn = sqlite3.connect(DB_PATH)

    conn.row_factory = sqlite3.Row

    conn.execute("PRAGMA foreign_keys = ON")

    return conn


def create_tables(conn):

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS song_feedback (
            playlist_id TEXT NOT NULL,
            song_id TEXT NOT NULL,

            status TEXT NOT NULL CHECK (
                status IN (
                    'favorite',
                    'approved',
                    'rejected'
                )
            ),

            notes TEXT,

            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,

            PRIMARY KEY (
                playlist_id,
                song_id
            ),

            FOREIGN KEY (playlist_id)
                REFERENCES reference_playlists(playlist_id),

            FOREIGN KEY (song_id)
                REFERENCES songs(id)
        );

        CREATE TABLE IF NOT EXISTS feedback_history (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,

            playlist_id TEXT NOT NULL,
            song_id TEXT NOT NULL,

            old_status TEXT,
            new_status TEXT NOT NULL,

            old_notes TEXT,
            new_notes TEXT,

            changed_at TEXT NOT NULL,

            FOREIGN KEY (playlist_id)
                REFERENCES reference_playlists(playlist_id),

            FOREIGN KEY (song_id)
                REFERENCES songs(id)
        );

        CREATE INDEX IF NOT EXISTS idx_feedback_status
        ON song_feedback (
            playlist_id,
            status
        );

        CREATE INDEX IF NOT EXISTS idx_feedback_history
        ON feedback_history (
            playlist_id,
            song_id,
            changed_at
        );
    """)

    conn.commit()


def resolve_playlist(conn, name):

    rows = conn.execute("""
        SELECT playlist_id, name
        FROM reference_playlists
    """).fetchall()

    exact = [
        row for row in rows
        if row["playlist_id"] == name
    ]

    if not exact:
        exact = [
            row for row in rows
            if normalize(row["name"]) == normalize(name)
        ]

    if len(exact) != 1:
        raise ValueError(
            f"Playlist not found or ambiguous: {name}"
        )

    return exact[0]


def resolve_song(conn, title):

    rows = conn.execute("""
        SELECT id, title, status
        FROM songs
        WHERE status NOT IN (
            'excluded',
            'missing',
            'unavailable'
        )
    """).fetchall()

    exact = [
        row for row in rows
        if row["id"] == title
    ]

    if not exact:
        exact = [
            row for row in rows
            if normalize(row["title"]) == normalize(title)
        ]

    if len(exact) == 1:
        return exact[0]

    if len(exact) > 1:
        names = ", ".join(
            row["title"] for row in exact
        )

        raise ValueError(
            f"Ambiguous song: {names}"
        )

    raise ValueError(
        f"Song not found: {title}"
    )


def get_feedback(conn, playlist_id):

    rows = conn.execute("""
        SELECT
            song_id,
            status,
            notes,
            updated_at
        FROM song_feedback
        WHERE playlist_id = ?
    """, (playlist_id,)).fetchall()

    return {
        row["song_id"]: dict(row)
        for row in rows
    }


def set_feedback(
    conn,
    playlist_id,
    song_id,
    status,
    notes=None
):

    if status not in VALID_STATUSES:
        raise ValueError(
            f"Invalid status: {status}"
        )

    with conn:

        old = conn.execute("""
            SELECT status, notes
            FROM song_feedback
            WHERE playlist_id = ?
              AND song_id = ?
        """, (
            playlist_id,
            song_id
        )).fetchone()

        old_status = (
            old["status"]
            if old else "unreviewed"
        )

        old_notes = (
            old["notes"]
            if old else None
        )

        new_notes = (
            notes
            if notes is not None
            else old_notes
        )

        if status == "unreviewed":
            new_notes = None

        if (
            old_status == status
            and old_notes == new_notes
        ):
            return False

        timestamp = now()

        if status == "unreviewed":

            conn.execute("""
                DELETE FROM song_feedback
                WHERE playlist_id = ?
                  AND song_id = ?
            """, (
                playlist_id,
                song_id
            ))

        else:

            conn.execute("""
                INSERT INTO song_feedback (
                    playlist_id,
                    song_id,
                    status,
                    notes,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)

                ON CONFLICT (
                    playlist_id,
                    song_id
                )
                DO UPDATE SET
                    status = excluded.status,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
            """, (
                playlist_id,
                song_id,
                status,
                new_notes,
                timestamp,
                timestamp
            ))

        conn.execute("""
            INSERT INTO feedback_history (
                playlist_id,
                song_id,
                old_status,
                new_status,
                old_notes,
                new_notes,
                changed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            playlist_id,
            song_id,
            old_status,
            status,
            old_notes,
            new_notes,
            timestamp
        ))

    return True


def feedback_summary(conn, playlist_id):

    rows = conn.execute("""
        SELECT f.status, COUNT(*) AS count
        FROM song_feedback f
        JOIN songs s ON s.id = f.song_id
        WHERE f.playlist_id = ?
          AND s.status NOT IN (
              'excluded',
              'missing',
              'unavailable'
          )
        GROUP BY f.status
    """, (playlist_id,)).fetchall()

    total = conn.execute("""
        SELECT COUNT(*)
        FROM songs
        WHERE status NOT IN (
            'excluded',
            'missing',
            'unavailable'
        )
    """).fetchone()[0]

    summary = {
        "favorite": 0,
        "approved": 0,
        "rejected": 0
    }

    for row in rows:
        summary[row["status"]] = row["count"]

    summary["unreviewed"] = (
        total - sum(summary.values())
    )

    summary["total"] = total

    return summary


def list_feedback(
    conn,
    playlist_id,
    status=None
):

    sql = """
        SELECT
            s.id AS song_id,
            s.title,
            s.status AS local_status,

            COALESCE(
                f.status,
                'unreviewed'
            ) AS feedback_status,

            f.notes,
            f.updated_at

        FROM songs s

        LEFT JOIN song_feedback f
            ON f.song_id = s.id
            AND f.playlist_id = ?

        WHERE s.status NOT IN (
            'excluded',
            'missing',
            'unavailable'
        )
    """

    params = [playlist_id]

    if status is not None:

        sql += """
            AND COALESCE(
                f.status,
                'unreviewed'
            ) = ?
        """

        params.append(status)

    sql += """
        ORDER BY
            CASE COALESCE(
                f.status,
                'unreviewed'
            )
                WHEN 'favorite' THEN 1
                WHEN 'approved' THEN 2
                WHEN 'rejected' THEN 3
                ELSE 4
            END,
            s.title COLLATE NOCASE
    """

    return [
        dict(row)
        for row in conn.execute(
            sql, params
        ).fetchall()
    ]


def get_history(conn, playlist_id, song_id):

    return [
        dict(row)
        for row in conn.execute("""
            SELECT *
            FROM feedback_history
            WHERE playlist_id = ?
              AND song_id = ?
            ORDER BY event_id
        """, (
            playlist_id,
            song_id
        )).fetchall()
    ]


def main():

    parser = argparse.ArgumentParser(
        description="SYNCIF Feedback Manager"
    )

    parser.add_argument(
        "--playlist",
        default="Gentle Flow"
    )

    commands = parser.add_subparsers(
        dest="command",
        required=True
    )

    commands.add_parser("init")
    commands.add_parser("summary")

    set_parser = commands.add_parser("set")

    set_parser.add_argument(
        "song"
    )

    set_parser.add_argument(
        "status",
        choices=VALID_STATUSES
    )

    set_parser.add_argument(
        "--notes",
        default=None
    )

    list_parser = commands.add_parser("list")

    list_parser.add_argument(
        "--status",
        choices=VALID_STATUSES
    )

    list_parser.add_argument(
        "--limit",
        type=int,
        default=50
    )

    history_parser = commands.add_parser(
        "history"
    )

    history_parser.add_argument(
        "song"
    )

    export_parser = commands.add_parser(
        "export"
    )

    export_parser.add_argument(
        "--status",
        choices=VALID_STATUSES
    )

    args = parser.parse_args()

    conn = connect()

    try:

        create_tables(conn)

        playlist = resolve_playlist(
            conn,
            args.playlist
        )

        playlist_id = playlist["playlist_id"]

        print("=" * 72)
        print("SYNCIF — FEEDBACK MANAGER")
        print("=" * 72)
        print("Version: ", VERSION)
        print("Playlist:", playlist["name"])
        print()

        if args.command in (
            "init",
            "summary"
        ):

            summary = feedback_summary(
                conn,
                playlist_id
            )

            for key, value in summary.items():
                print(
                    f"{key.capitalize():15s}"
                    f"{value:6d}"
                )

        elif args.command == "set":

            song = resolve_song(
                conn,
                args.song
            )

            changed = set_feedback(
                conn,
                playlist_id,
                song["id"],
                args.status,
                args.notes
            )

            print("Song:    ", song["title"])
            print("Feedback:", args.status)
            print("Changed: ", changed)

        elif args.command == "list":

            rows = list_feedback(
                conn,
                playlist_id,
                args.status
            )

            for i, row in enumerate(
                rows[:max(0, args.limit)],
                start=1
            ):

                print(
                    f"{i:3d}. "
                    f"[{row['feedback_status']}] "
                    f"{row['title']}"
                )

                if row["notes"]:
                    print(
                        "     Notes:",
                        row["notes"]
                    )

            print()
            print("Total matching:", len(rows))

        elif args.command == "history":

            song = resolve_song(
                conn,
                args.song
            )

            history = get_history(
                conn,
                playlist_id,
                song["id"]
            )

            print("Song:", song["title"])

            print(json.dumps(
                history,
                ensure_ascii=False,
                indent=2
            ))

        elif args.command == "export":

            rows = list_feedback(
                conn,
                playlist_id,
                args.status
            )

            slug = "".join(
                c if c.isalnum() else "_"
                for c in playlist["name"].lower()
            )

            path = (
                ROOT / "playlists"
                / f"{slug}_feedback.json"
            )

            payload = {
                "version": VERSION,
                "playlist_id": playlist_id,
                "playlist_name": playlist["name"],
                "exported_at": now(),
                "summary": feedback_summary(
                    conn,
                    playlist_id
                ),
                "songs": rows
            }

            path.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            path.write_text(
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    indent=2
                ),
                encoding="utf-8"
            )

            print("Exported:", len(rows))
            print("JSON:", path)

    except ValueError as exc:

        parser.exit(
            1,
            f"Error: {exc}\n"
        )

    finally:

        conn.close()


if __name__ == "__main__":
    main()
