from __future__ import annotations

import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

from paths import BASE_DIR, DB_PATH


# ----------------------------------------------------------------------
# Database location
# ----------------------------------------------------------------------

VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")
PDF_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    path = Path(db_path).expanduser() if db_path is not None else DB_PATH
    if not path.is_absolute():
        path = (BASE_DIR / path).resolve()
    else:
        path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def normalize_song_key(text: str) -> str:
    """Normalize a search phrase for a stable song lookup key."""
    text = unicodedata.normalize("NFKC", str(text)).casefold()
    text = re.sub(r"\btopic\b", "", text, flags=re.IGNORECASE)
    return re.sub(r"[\W_]+", "", text)


def make_song_key(artist: str, title: str) -> str:
    return f"{normalize_song_key(artist)}::{normalize_song_key(title)}"


def validate_video_id(video_id: str) -> str:
    value = str(video_id).strip()
    if not VIDEO_ID_PATTERN.fullmatch(value):
        raise ValueError(
            "YouTube 영상 ID는 11자리 영문자·숫자·밑줄·하이픈으로 구성되어야 합니다."
        )
    return value


def validate_pdf_sha256(pdf_sha256: str) -> str:
    value = str(pdf_sha256).strip().lower()
    if not PDF_SHA256_PATTERN.fullmatch(value):
        raise ValueError("PDF SHA-256 값이 올바르지 않습니다.")
    return value


# ----------------------------------------------------------------------
# Schema and backwards-compatible migration
# ----------------------------------------------------------------------

def initialize_database(db_path: str | Path | None = None) -> Path:
    """Create/update YouTube tables without touching score-layout tables or data."""
    path = resolve_db_path(db_path)
    with sqlite3.connect(str(path), timeout=15) as conn:
        conn.execute("PRAGMA foreign_keys = ON")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS youtube_tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lookup_key TEXT NOT NULL UNIQUE,
                search_query TEXT NOT NULL,
                video_id TEXT NOT NULL,
                video_title TEXT NOT NULL,
                channel_id TEXT,
                channel_title TEXT,
                artist TEXT,
                title TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Older BassSync databases created artist/title after updated_at.
        # SQLite allows either column order, so only add truly missing columns.
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(youtube_tracks)")
        }
        migrations = {
            "artist": "ALTER TABLE youtube_tracks ADD COLUMN artist TEXT",
            "title": "ALTER TABLE youtube_tracks ADD COLUMN title TEXT",
            "updated_at": (
                "ALTER TABLE youtube_tracks "
                "ADD COLUMN updated_at TEXT DEFAULT CURRENT_TIMESTAMP"
            ),
        }
        for column, sql in migrations.items():
            if column not in columns:
                conn.execute(sql)

        # A score is linked to a video by the exact source PDF hash, not merely
        # by artist/title. This keeps alternate arrangements independently linkable.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS score_video_links (
                pdf_sha256 TEXT PRIMARY KEY,
                project_name TEXT,
                source_pdf TEXT,
                artist TEXT,
                title TEXT,
                search_query TEXT,
                video_id TEXT NOT NULL,
                video_title TEXT,
                channel_id TEXT,
                channel_title TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_score_video_links_video_id "
            "ON score_video_links(video_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_youtube_tracks_artist_title "
            "ON youtube_tracks(artist, title)"
        )
    return path


# ----------------------------------------------------------------------
# Project-specific score <-> video link
# ----------------------------------------------------------------------

def save_project_video(
    pdf_sha256: str,
    video_id: str,
    *,
    project_name: str | None = None,
    source_pdf: str | None = None,
    artist: str | None = None,
    title: str | None = None,
    search_query: str | None = None,
    video_title: str | None = None,
    channel_id: str | None = None,
    channel_title: str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Insert or replace the video linked to one exact PDF project."""
    score_hash = validate_pdf_sha256(pdf_sha256)
    checked_video_id = validate_video_id(video_id)
    path = initialize_database(db_path)

    with sqlite3.connect(str(path), timeout=15) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            INSERT INTO score_video_links (
                pdf_sha256, project_name, source_pdf, artist, title,
                search_query, video_id, video_title, channel_id, channel_title
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(pdf_sha256) DO UPDATE SET
                project_name = COALESCE(excluded.project_name, score_video_links.project_name),
                source_pdf = COALESCE(excluded.source_pdf, score_video_links.source_pdf),
                artist = COALESCE(excluded.artist, score_video_links.artist),
                title = COALESCE(excluded.title, score_video_links.title),
                search_query = COALESCE(excluded.search_query, score_video_links.search_query),
                video_id = excluded.video_id,
                video_title = CASE
                    WHEN excluded.video_id != score_video_links.video_id
                    THEN excluded.video_title
                    ELSE COALESCE(excluded.video_title, score_video_links.video_title)
                END,
                channel_id = CASE
                    WHEN excluded.video_id != score_video_links.video_id
                    THEN excluded.channel_id
                    ELSE COALESCE(excluded.channel_id, score_video_links.channel_id)
                END,
                channel_title = CASE
                    WHEN excluded.video_id != score_video_links.video_id
                    THEN excluded.channel_title
                    ELSE COALESCE(excluded.channel_title, score_video_links.channel_title)
                END,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                score_hash,
                project_name,
                source_pdf,
                artist,
                title,
                search_query,
                checked_video_id,
                video_title,
                channel_id,
                channel_title,
            ),
        )
        row = conn.execute(
            "SELECT * FROM score_video_links WHERE pdf_sha256 = ?",
            (score_hash,),
        ).fetchone()
    return dict(row)


def get_project_video(
    pdf_sha256: str,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    score_hash = validate_pdf_sha256(pdf_sha256)
    path = initialize_database(db_path)
    with sqlite3.connect(str(path), timeout=15) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM score_video_links WHERE pdf_sha256 = ?",
            (score_hash,),
        ).fetchone()
    return dict(row) if row else None


def get_all_project_videos(
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    path = initialize_database(db_path)
    with sqlite3.connect(str(path), timeout=15) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM score_video_links
            ORDER BY updated_at DESC, project_name COLLATE NOCASE
            """
        ).fetchall()
    return [dict(row) for row in rows]


def delete_project_video(
    pdf_sha256: str,
    db_path: str | Path | None = None,
) -> bool:
    score_hash = validate_pdf_sha256(pdf_sha256)
    path = initialize_database(db_path)
    with sqlite3.connect(str(path), timeout=15) as conn:
        cursor = conn.execute(
            "DELETE FROM score_video_links WHERE pdf_sha256 = ?",
            (score_hash,),
        )
    return cursor.rowcount > 0


# ----------------------------------------------------------------------
# YouTube search-result cache (legacy API kept compatible)
# ----------------------------------------------------------------------

def save_search_result(
    search_query: str,
    item: dict[str, Any],
    artist: str | None = None,
    title: str | None = None,
    *,
    pdf_sha256: str | None = None,
    project_name: str | None = None,
    source_pdf: str | None = None,
    db_path: str | Path | None = None,
) -> str:
    """Save a selected search result and optionally link it to a PDF project."""
    try:
        snippet = item["snippet"]
        video_id = validate_video_id(item["id"]["videoId"])
    except (KeyError, TypeError) as exc:
        raise ValueError("YouTube 검색 결과의 영상 ID/제목 정보가 올바르지 않습니다.") from exc

    video_title = str(snippet.get("title") or "(제목 없음)")
    channel_id = snippet.get("channelId")
    channel_title = snippet.get("channelTitle")
    query = str(search_query).strip()
    if not query:
        raise ValueError("YouTube 검색어가 비어 있습니다.")

    if artist and title:
        lookup_key = make_song_key(artist, title)
    else:
        lookup_key = normalize_song_key(query)
    if not lookup_key:
        raise ValueError("검색 결과를 저장할 조회 키를 만들 수 없습니다.")

    path = initialize_database(db_path)
    with sqlite3.connect(str(path), timeout=15) as conn:
        conn.execute(
            """
            INSERT INTO youtube_tracks (
                lookup_key, search_query, video_id, video_title,
                channel_id, channel_title, artist, title, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(lookup_key) DO UPDATE SET
                search_query = excluded.search_query,
                video_id = excluded.video_id,
                video_title = excluded.video_title,
                channel_id = excluded.channel_id,
                channel_title = excluded.channel_title,
                artist = COALESCE(excluded.artist, youtube_tracks.artist),
                title = COALESCE(excluded.title, youtube_tracks.title),
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                lookup_key,
                query,
                video_id,
                video_title,
                channel_id,
                channel_title,
                artist,
                title,
            ),
        )

    if pdf_sha256:
        save_project_video(
            pdf_sha256,
            video_id,
            project_name=project_name,
            source_pdf=source_pdf,
            artist=artist,
            title=title,
            search_query=query,
            video_title=video_title,
            channel_id=channel_id,
            channel_title=channel_title,
            db_path=path,
        )
    return video_id


def update_song_metadata(video_id: str, artist: str, title: str) -> bool:
    checked_video_id = validate_video_id(video_id)
    path = initialize_database()
    lookup_key = make_song_key(artist, title)
    with sqlite3.connect(str(path), timeout=15) as conn:
        conflict = conn.execute(
            "SELECT video_id FROM youtube_tracks WHERE lookup_key = ? AND video_id != ?",
            (lookup_key, checked_video_id),
        ).fetchone()
        if conflict:
            raise ValueError("해당 가수와 곡 제목이 다른 영상 ID에 이미 연결되어 있습니다.")
        cursor = conn.execute(
            """
            UPDATE youtube_tracks
            SET lookup_key = ?, artist = ?, title = ?, updated_at = CURRENT_TIMESTAMP
            WHERE video_id = ?
            """,
            (lookup_key, artist, title, checked_video_id),
        )
    return cursor.rowcount > 0


def get_video_id(
    artist: str,
    title: str,
    db_path: str | Path | None = None,
) -> str | None:
    path = initialize_database(db_path)
    lookup_key = make_song_key(artist, title)
    with sqlite3.connect(str(path), timeout=15) as conn:
        row = conn.execute(
            "SELECT video_id FROM youtube_tracks WHERE lookup_key = ?",
            (lookup_key,),
        ).fetchone()
    return str(row[0]) if row else None


def get_all_songs(db_path: str | Path | None = None) -> list[tuple[Any, ...]]:
    path = initialize_database(db_path)
    with sqlite3.connect(str(path), timeout=15) as conn:
        return conn.execute(
            """
            SELECT artist, title, video_id, video_title, channel_title
            FROM youtube_tracks
            ORDER BY id
            """
        ).fetchall()


def main() -> int:
    path = initialize_database()
    print("BassSync 데이터베이스 준비 완료")
    print(f"DB 위치: {path}")
    print("\n저장된 YouTube 검색 결과:")
    for row in get_all_songs():
        print(row)
    print("\n악보 프로젝트별 영상 연결:")
    for row in get_all_project_videos():
        print(
            f"{row.get('project_name') or row['pdf_sha256'][:12]} | "
            f"{row.get('video_id')} | {row.get('video_title') or ''}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())