"""Async SQLite repository for metadata caching, queue persistence, history, and settings."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import aiosqlite

from flacify.core.paths import make_dedup_key
from flacify.models import Album, DownloadStatus, QueueItem, SearchResult

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS search_cache (
    cache_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS metadata_cache (
    entity_key TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS download_queue (
    id TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS download_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    norm_title TEXT NOT NULL,
    norm_artist TEXT NOT NULL,
    duration_s INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    year TEXT,
    source TEXT NOT NULL,
    file_path TEXT NOT NULL,
    sample_rate INTEGER,
    bit_depth INTEGER,
    downloaded_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_history_dedup
ON download_history (norm_title, norm_artist);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class SQLiteRepository:
    """Async SQLite persistence layer for Flacify."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        """Open connection and initialize schema if needed."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(_SCHEMA_SQL)
        await self._conn.commit()

    async def close(self) -> None:
        """Close the database connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("SQLiteRepository not initialized; call await repo.init() first")
        return self._conn

    # ------------------------------------------------------------------
    # Search Cache
    # ------------------------------------------------------------------

    async def get_cached_search(self, cache_key: str) -> SearchResult | None:
        conn = self._require_conn()
        now = time.time()
        async with conn.execute(
            "SELECT payload_json, expires_at FROM search_cache WHERE cache_key = ?",
            (cache_key,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        if float(row["expires_at"]) < now:
            await conn.execute("DELETE FROM search_cache WHERE cache_key = ?", (cache_key,))
            await conn.commit()
            return None
        return SearchResult.model_validate_json(row["payload_json"])

    async def set_cached_search(
        self, cache_key: str, result: SearchResult, ttl_seconds: int = 1800
    ) -> None:
        conn = self._require_conn()
        expires_at = time.time() + ttl_seconds
        await conn.execute(
            """
            INSERT INTO search_cache (cache_key, source, payload_json, expires_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                source = excluded.source,
                payload_json = excluded.payload_json,
                expires_at = excluded.expires_at
            """,
            (cache_key, result.source.value, result.model_dump_json(), expires_at),
        )
        await conn.commit()

    # ------------------------------------------------------------------
    # Metadata Cache
    # ------------------------------------------------------------------

    async def get_cached_metadata(
        self, entity_key: str, max_age_seconds: int = 86400
    ) -> Album | None:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT payload_json, updated_at FROM metadata_cache WHERE entity_key = ?",
            (entity_key,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        if time.time() - float(row["updated_at"]) > max_age_seconds:
            return None
        return Album.model_validate_json(row["payload_json"])

    async def set_cached_metadata(
        self, entity_key: str, entity_type: str, album: Album
    ) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO metadata_cache (entity_key, entity_type, payload_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(entity_key) DO UPDATE SET
                entity_type = excluded.entity_type,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (entity_key, entity_type, album.model_dump_json(), time.time()),
        )
        await conn.commit()

    async def clear_caches(self) -> None:
        """Clear search and album metadata caches."""
        conn = self._require_conn()
        await conn.execute("DELETE FROM search_cache")
        await conn.execute("DELETE FROM metadata_cache")
        await conn.commit()

    # ------------------------------------------------------------------
    # Queue Persistence
    # ------------------------------------------------------------------

    async def upsert_queue_item(self, item: QueueItem) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO download_queue (id, payload_json, status, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                payload_json = excluded.payload_json,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (item.id, item.model_dump_json(), item.status.value, time.time()),
        )
        await conn.commit()

    async def delete_queue_item(self, item_id: str) -> None:
        conn = self._require_conn()
        await conn.execute("DELETE FROM download_queue WHERE id = ?", (item_id,))
        await conn.commit()

    async def load_unfinished_queue(self) -> list[QueueItem]:
        conn = self._require_conn()
        unfinished_statuses = (
            DownloadStatus.PENDING.value,
            DownloadStatus.DOWNLOADING.value,
            DownloadStatus.CONVERTING.value,
            DownloadStatus.TAGGING.value,
            DownloadStatus.PAUSED.value,
        )
        placeholders = ",".join("?" for _ in unfinished_statuses)
        async with conn.execute(
            f"SELECT payload_json FROM download_queue WHERE status IN ({placeholders}) ORDER BY updated_at ASC",
            unfinished_statuses,
        ) as cur:
            rows = await cur.fetchall()
        items: list[QueueItem] = []
        for row in rows:
            item = QueueItem.model_validate_json(row["payload_json"])
            if item.status in {
                DownloadStatus.DOWNLOADING,
                DownloadStatus.CONVERTING,
                DownloadStatus.TAGGING,
            }:
                item.status = DownloadStatus.PENDING
            items.append(item)
        return items

    # ------------------------------------------------------------------
    # Download History & Duplicate Detection
    # ------------------------------------------------------------------

    async def find_duplicate(
        self, title: str, artist: str, duration_s: int
    ) -> dict[str, Any] | None:
        conn = self._require_conn()
        norm_title, norm_artist = make_dedup_key(title, artist)
        async with conn.execute(
            """
            SELECT * FROM download_history
            WHERE norm_title = ? AND norm_artist = ?
            ORDER BY downloaded_at DESC
            """,
            (norm_title, norm_artist),
        ) as cur:
            rows = await cur.fetchall()
        for row in rows:
            stored_dur = int(row["duration_s"] or 0)
            if duration_s <= 0 or stored_dur <= 0 or abs(stored_dur - duration_s) <= 3:
                return dict(row)
        return None

    async def record_download(
        self,
        *,
        title: str,
        artist: str,
        album: str,
        year: str | None,
        duration_s: int,
        source: str,
        file_path: str,
        sample_rate: int | None = None,
        bit_depth: int | None = None,
    ) -> None:
        conn = self._require_conn()
        norm_title, norm_artist = make_dedup_key(title, artist)
        await conn.execute(
            """
            INSERT INTO download_history (
                norm_title, norm_artist, duration_s, title, artist, album,
                year, source, file_path, sample_rate, bit_depth, downloaded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                norm_title,
                norm_artist,
                int(duration_s),
                title,
                artist,
                album,
                year,
                source,
                file_path,
                sample_rate,
                bit_depth,
                time.time(),
            ),
        )
        await conn.commit()

    async def get_recent_history(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM download_history ORDER BY downloaded_at DESC LIMIT ?",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Settings Overrides
    # ------------------------------------------------------------------

    async def get_settings_overrides(self) -> dict[str, Any]:
        conn = self._require_conn()
        async with conn.execute("SELECT key, value FROM app_settings") as cur:
            rows = await cur.fetchall()
        overrides: dict[str, Any] = {}
        for row in rows:
            try:
                overrides[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                overrides[row["key"]] = row["value"]
        return overrides

    async def save_setting(self, key: str, value: Any) -> None:
        conn = self._require_conn()
        serialized = json.dumps(value)
        await conn.execute(
            """
            INSERT INTO app_settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, serialized),
        )
        await conn.commit()
