"""The writer: every INSERT/UPDATE in the project goes through this class.

Keeping SQL in one place is what makes the raw/derived split hold. `sync` only
calls the raw-layer methods; `index` only calls the derived-layer ones.
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .models import Chunk, EpisodeRef, RawEpisode, TranscriptDoc, TranscriptRef


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(data) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


class Storage:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ------------------------------------------------------------- raw: feeds --

    def get_feed_cache(self, feed_url: str) -> Tuple[Optional[str], Optional[str]]:
        """Conditional-GET validators from the last successful fetch."""
        row = self.conn.execute(
            "SELECT etag, last_modified FROM feeds WHERE feed_url = ?", (feed_url,)
        ).fetchone()
        return (row["etag"], row["last_modified"]) if row else (None, None)

    def upsert_feed(
        self,
        feed_url: str,
        meta=None,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        status: Optional[int] = None,
        error: Optional[str] = None,
    ) -> int:
        now = utc_now()
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO feeds (feed_url, created_at) VALUES (?, ?)",
                (feed_url, now),
            )
            if meta is not None:
                self.conn.execute(
                    """
                    UPDATE feeds SET
                        title = ?, description = ?, link = ?, image_url = ?,
                        language = ?, raw_channel_xml = ?, etag = ?, last_modified = ?,
                        last_fetched_at = ?, last_status = ?, last_error = ?
                    WHERE feed_url = ?
                    """,
                    (
                        meta.title,
                        meta.description,
                        meta.link,
                        meta.image_url,
                        meta.language,
                        meta.raw_channel_xml,
                        etag,
                        last_modified,
                        now,
                        status,
                        error,
                        feed_url,
                    ),
                )
            else:
                self.conn.execute(
                    "UPDATE feeds SET last_fetched_at = ?, last_status = ?, last_error = ? "
                    "WHERE feed_url = ?",
                    (now, status, error, feed_url),
                )
        return self.conn.execute(
            "SELECT id FROM feeds WHERE feed_url = ?", (feed_url,)
        ).fetchone()["id"]

    def save_snapshot(
        self,
        feed_id: int,
        body: bytes,
        http_status: Optional[int] = None,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> bool:
        """Store the feed bytes verbatim. Returns True if these bytes are new."""
        if not body:
            return False
        digest = sha256(body)
        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO feed_snapshots
                    (feed_id, fetched_at, http_status, etag, last_modified, body_hash, body)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (feed_id, utc_now(), http_status, etag, last_modified, digest, body),
            )
        return cursor.rowcount > 0

    # ---------------------------------------------------------- raw: episodes --

    def upsert_episode(self, feed_id: int, episode: RawEpisode) -> Tuple[int, str]:
        """Insert or update one episode, deduped on (feed_id, guid).

        Returns (episode_id, "inserted" | "updated" | "unchanged").
        """
        now = utc_now()
        item_hash = sha256(episode.raw_item_xml)
        published_at = None
        published_ts = None
        if episode.published_at is not None:
            moment = episode.published_at
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            published_at = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            published_ts = int(moment.timestamp())

        existing = self.conn.execute(
            "SELECT id, item_hash FROM raw_episodes WHERE feed_id = ? AND guid = ?",
            (feed_id, episode.guid),
        ).fetchone()

        if existing is None:
            with self.conn:
                cursor = self.conn.execute(
                    """
                    INSERT INTO raw_episodes (
                        feed_id, guid, title, description, published_at, published_ts,
                        audio_url, audio_type, audio_bytes, link, duration_s,
                        episode_number, season, raw_item_xml, item_hash,
                        first_seen_at, last_seen_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        feed_id,
                        episode.guid,
                        episode.title,
                        episode.description,
                        published_at,
                        published_ts,
                        episode.audio_url,
                        episode.audio_type,
                        episode.audio_bytes,
                        episode.link,
                        episode.duration_s,
                        episode.episode_number,
                        episode.season,
                        episode.raw_item_xml,
                        item_hash,
                        now,
                        now,
                    ),
                )
            return int(cursor.lastrowid), "inserted"

        episode_id = int(existing["id"])
        if existing["item_hash"] == item_hash:
            with self.conn:
                self.conn.execute(
                    "UPDATE raw_episodes SET last_seen_at = ? WHERE id = ?", (now, episode_id)
                )
            return episode_id, "unchanged"

        with self.conn:
            self.conn.execute(
                """
                UPDATE raw_episodes SET
                    title = ?, description = ?, published_at = ?, published_ts = ?,
                    audio_url = ?, audio_type = ?, audio_bytes = ?, link = ?,
                    duration_s = ?, episode_number = ?, season = ?,
                    raw_item_xml = ?, item_hash = ?, last_seen_at = ?
                WHERE id = ?
                """,
                (
                    episode.title,
                    episode.description,
                    published_at,
                    published_ts,
                    episode.audio_url,
                    episode.audio_type,
                    episode.audio_bytes,
                    episode.link,
                    episode.duration_s,
                    episode.episode_number,
                    episode.season,
                    episode.raw_item_xml,
                    item_hash,
                    now,
                    episode_id,
                ),
            )
        return episode_id, "updated"

    def save_transcript_refs(self, episode_id: int, refs: Sequence[TranscriptRef]) -> int:
        if not refs:
            return 0
        with self.conn:
            cursor = self.conn.executemany(
                """
                INSERT OR IGNORE INTO transcript_refs (episode_id, url, mime_type, language, rel)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(episode_id, r.url, r.mime_type, r.language, r.rel) for r in refs],
            )
        return cursor.rowcount or 0

    # -------------------------------------------------------- raw: transcripts --

    def save_transcript(self, episode_id: int, doc: TranscriptDoc) -> Tuple[int, bool]:
        """Store a transcript body verbatim.

        Returns (transcript_id, is_new). An identical body already on file is
        reused, which is what keeps a resync from re-indexing everything.
        """
        digest = sha256(doc.body)
        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO raw_transcripts (
                    episode_id, source, url, mime_type, language, rel,
                    body, body_hash, etag, last_modified, fetched_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    episode_id,
                    doc.source,
                    doc.url,
                    doc.mime_type,
                    doc.language,
                    doc.rel,
                    doc.body,
                    digest,
                    doc.etag,
                    doc.last_modified,
                    utc_now(),
                ),
            )
            is_new = cursor.rowcount > 0
        row = self.conn.execute(
            "SELECT id FROM raw_transcripts WHERE episode_id = ? AND source = ? AND body_hash = ?",
            (episode_id, doc.source, digest),
        ).fetchone()
        return int(row["id"]), is_new

    def set_transcript_status(
        self, episode_id: int, state: str, detail: Optional[str] = None
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO transcript_status (episode_id, state, detail, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(episode_id) DO UPDATE SET
                    state = excluded.state, detail = excluded.detail,
                    updated_at = excluded.updated_at
                """,
                (episode_id, state, detail, utc_now()),
            )

    def episodes_needing_transcript(
        self,
        source: str = "rss",
        feed_id: Optional[int] = None,
        limit: Optional[int] = None,
        force: bool = False,
    ) -> List[EpisodeRef]:
        """Episodes that declare a transcript we have not downloaded yet.

        Also picks up episodes whose feed now declares a *different* transcript
        URL than the one on file.
        """
        sql = [
            "SELECT e.id, e.guid, e.title, e.audio_url FROM raw_episodes e",
            "WHERE EXISTS (SELECT 1 FROM transcript_refs r WHERE r.episode_id = e.id)",
        ]
        params: List = []
        if not force:
            sql.append(
                """
                AND NOT EXISTS (
                    SELECT 1 FROM raw_transcripts t
                    WHERE t.episode_id = e.id AND t.source = ?
                      AND (t.url IS NULL OR t.url IN (
                            SELECT r2.url FROM transcript_refs r2 WHERE r2.episode_id = e.id))
                )
                """
            )
            params.append(source)
        if feed_id is not None:
            sql.append("AND e.feed_id = ?")
            params.append(feed_id)
        # SQLite sorts NULL below every value, so DESC already puts undated
        # episodes last -- no NULLS LAST, which older SQLite builds reject.
        sql.append("ORDER BY e.published_ts DESC, e.id DESC")
        if limit:
            sql.append("LIMIT ?")
            params.append(limit)

        rows = self.conn.execute(" ".join(sql), params).fetchall()
        return [
            EpisodeRef(
                id=int(row["id"]),
                guid=row["guid"],
                title=row["title"],
                audio_url=row["audio_url"],
                transcripts=self.transcript_refs(int(row["id"])),
            )
            for row in rows
        ]

    def transcript_refs(self, episode_id: int) -> List[TranscriptRef]:
        rows = self.conn.execute(
            "SELECT url, mime_type, language, rel FROM transcript_refs WHERE episode_id = ?",
            (episode_id,),
        ).fetchall()
        return [
            TranscriptRef(
                url=row["url"],
                mime_type=row["mime_type"],
                language=row["language"],
                rel=row["rel"],
            )
            for row in rows
        ]

    # ---------------------------------------------------------------- derived --

    def transcripts_needing_index(
        self, chunker_version: str, rebuild: bool = False
    ) -> List[sqlite3.Row]:
        """Newest transcript per episode whose chunks are missing or stale.

        "Stale" means it was chunked by a different chunker version, so
        changing ChunkParams re-chunks everything without touching the network.
        """
        sql = """
            SELECT t.id, t.episode_id, t.body, t.mime_type, t.url, t.source
            FROM raw_transcripts t
            LEFT JOIN index_state s ON s.transcript_id = t.id
            WHERE t.id = (
                SELECT MAX(t2.id) FROM raw_transcripts t2 WHERE t2.episode_id = t.episode_id
            )
        """
        params: List = []
        if not rebuild:
            sql += " AND (s.transcript_id IS NULL OR s.chunker_version <> ?)"
            params.append(chunker_version)
        sql += " ORDER BY t.episode_id"
        return self.conn.execute(sql, params).fetchall()

    def replace_chunks(
        self, episode_id: int, transcript_id: int, chunks: Sequence[Chunk]
    ) -> int:
        """Swap in a fresh set of chunks for an episode.

        Chunks from any *other* transcript of the same episode are dropped, so
        an episode never returns the same moment twice after a re-transcribe.
        The FTS index follows automatically through the triggers.
        """
        with self.conn:
            self.conn.execute(
                "DELETE FROM chunks WHERE episode_id = ? AND transcript_id <> ?",
                (episode_id, transcript_id),
            )
            self.conn.execute("DELETE FROM chunks WHERE transcript_id = ?", (transcript_id,))
            self.conn.execute(
                "DELETE FROM index_state WHERE transcript_id IN ("
                "  SELECT id FROM raw_transcripts WHERE episode_id = ? AND id <> ?)",
                (episode_id, transcript_id),
            )
            if chunks:
                self.conn.executemany(
                    """
                    INSERT INTO chunks (
                        episode_id, transcript_id, seq, start_ms, end_ms,
                        speaker, text, word_count
                    ) VALUES (?,?,?,?,?,?,?,?)
                    """,
                    [
                        (
                            episode_id,
                            transcript_id,
                            chunk.seq,
                            chunk.start_ms,
                            chunk.end_ms,
                            chunk.speaker,
                            chunk.text,
                            chunk.word_count,
                        )
                        for chunk in chunks
                    ],
                )
        return len(chunks)

    def set_index_state(
        self,
        transcript_id: int,
        chunker_version: str,
        chunk_count: int,
        cue_count: int,
        has_timing: bool,
        status: str,
        error: Optional[str] = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO index_state (
                    transcript_id, chunker_version, chunk_count, cue_count,
                    has_timing, status, error, indexed_at
                ) VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(transcript_id) DO UPDATE SET
                    chunker_version = excluded.chunker_version,
                    chunk_count = excluded.chunk_count,
                    cue_count = excluded.cue_count,
                    has_timing = excluded.has_timing,
                    status = excluded.status,
                    error = excluded.error,
                    indexed_at = excluded.indexed_at
                """,
                (
                    transcript_id,
                    chunker_version,
                    chunk_count,
                    cue_count,
                    1 if has_timing else 0,
                    status,
                    error,
                    utc_now(),
                ),
            )

    # ------------------------------------------------------------------ misc --

    def feed_ids(self) -> Dict[str, int]:
        return {
            row["feed_url"]: int(row["id"])
            for row in self.conn.execute("SELECT id, feed_url FROM feeds")
        }

    def stats(self) -> Dict[str, int]:
        def scalar(sql: str, params: Iterable = ()) -> int:
            return int(self.conn.execute(sql, tuple(params)).fetchone()[0])

        return {
            "feeds": scalar("SELECT COUNT(*) FROM feeds"),
            "episodes": scalar("SELECT COUNT(*) FROM raw_episodes"),
            "episodes_with_transcript_refs": scalar(
                "SELECT COUNT(DISTINCT episode_id) FROM transcript_refs"
            ),
            "transcripts": scalar("SELECT COUNT(*) FROM raw_transcripts"),
            "indexed_episodes": scalar("SELECT COUNT(DISTINCT episode_id) FROM chunks"),
            "chunks": scalar("SELECT COUNT(*) FROM chunks"),
            "timed_chunks": scalar("SELECT COUNT(*) FROM chunks WHERE start_ms IS NOT NULL"),
            "snapshots": scalar("SELECT COUNT(*) FROM feed_snapshots"),
        }
