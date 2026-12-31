"""Persistent SQLite WAL store for playback position, high-water mark, and UI prefs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import time

UNCHANGED = sentinel("UNCHANGED")


@dataclass(frozen=True, slots=True)
class PlaybackState:
    position_sec: float
    high_water_sec: float
    volume: float
    mute: bool
    speed: float
    peek_enabled: bool
    peek_paragraph_mode: bool
    trim_silence: bool
    updated_at: float

    def to_dict(self) -> dict[str, float | bool]:
        return {
            "position_sec": round(self.position_sec, 3),
            "high_water_sec": round(self.high_water_sec, 3),
            "volume": round(self.volume, 1),
            "mute": self.mute,
            "speed": round(self.speed, 2),
            "peek_enabled": self.peek_enabled,
            "peek_paragraph_mode": self.peek_paragraph_mode,
            "trim_silence": self.trim_silence,
            "updated_at": self.updated_at,
        }


class StateStore:
    """Single-row atomic playback state persisted in data/state.sqlite (WAL mode)."""

    __slots__ = ("_db_path", "_conn")

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS playback_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                position_sec REAL NOT NULL DEFAULT 0.0,
                high_water_sec REAL NOT NULL DEFAULT 0.0,
                volume REAL NOT NULL DEFAULT 100.0,
                mute INTEGER NOT NULL DEFAULT 0,
                speed REAL NOT NULL DEFAULT 1.0,
                peek_enabled INTEGER NOT NULL DEFAULT 0,
                peek_paragraph_mode INTEGER NOT NULL DEFAULT 0,
                trim_silence INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0.0
            )
            """
        )
        # Idempotent migration for existing state.sqlite files
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(playback_state)").fetchall()}
        if "peek_paragraph_mode" not in cols:
            self._conn.execute(
                "ALTER TABLE playback_state ADD COLUMN peek_paragraph_mode INTEGER NOT NULL DEFAULT 0"
            )
        if "trim_silence" not in cols:
            self._conn.execute(
                "ALTER TABLE playback_state ADD COLUMN trim_silence INTEGER NOT NULL DEFAULT 0"
            )
        self._conn.execute(
            """
            INSERT OR IGNORE INTO playback_state
                (id, position_sec, high_water_sec, volume, mute, speed, peek_enabled, peek_paragraph_mode, trim_silence, updated_at)
            VALUES (1, 0.0, 0.0, 100.0, 0, 1.0, 0, 0, 0, ?)
            """,
            (time.time(),),
        )

    def load(self) -> PlaybackState:
        row = self._conn.execute(
            """
            SELECT position_sec, high_water_sec, volume, mute, speed, peek_enabled, peek_paragraph_mode, trim_silence, updated_at
            FROM playback_state
            WHERE id = 1
            """
        ).fetchone()
        if row is None:
            return PlaybackState(0.0, 0.0, 100.0, False, 1.0, False, False, False, time.time())
        return PlaybackState(
            position_sec=max(0.0, float(row[0])),
            high_water_sec=max(0.0, float(row[1])),
            volume=max(0.0, min(150.0, float(row[2]))),
            mute=bool(row[3]),
            speed=max(0.5, min(2.5, float(row[4]))),
            peek_enabled=bool(row[5]),
            peek_paragraph_mode=bool(row[6]),
            trim_silence=bool(row[7]),
            updated_at=float(row[8]),
        )

    def update(
        self,
        *,
        position_sec: float | UNCHANGED = UNCHANGED,
        high_water_sec: float | UNCHANGED = UNCHANGED,
        volume: float | UNCHANGED = UNCHANGED,
        mute: bool | UNCHANGED = UNCHANGED,
        speed: float | UNCHANGED = UNCHANGED,
        peek_enabled: bool | UNCHANGED = UNCHANGED,
        peek_paragraph_mode: bool | UNCHANGED = UNCHANGED,
        trim_silence: bool | UNCHANGED = UNCHANGED,
    ) -> PlaybackState:
        """Atomically update any subset of state fields; high_water_sec stays monotonic."""
        now = time.time()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self.load()
            new_pos = cur.position_sec if position_sec is UNCHANGED else max(0.0, float(position_sec))
            new_hw = (
                cur.high_water_sec
                if high_water_sec is UNCHANGED
                else max(cur.high_water_sec, max(0.0, float(high_water_sec)))
            )
            new_vol = (
                cur.volume
                if volume is UNCHANGED
                else max(0.0, min(150.0, float(volume)))
            )
            new_mute = cur.mute if mute is UNCHANGED else bool(mute)
            new_spd = (
                cur.speed
                if speed is UNCHANGED
                else max(0.5, min(2.5, float(speed)))
            )
            new_peek = cur.peek_enabled if peek_enabled is UNCHANGED else bool(peek_enabled)
            new_para = (
                cur.peek_paragraph_mode
                if peek_paragraph_mode is UNCHANGED
                else bool(peek_paragraph_mode)
            )
            new_trim = cur.trim_silence if trim_silence is UNCHANGED else bool(trim_silence)

            self._conn.execute(
                """
                UPDATE playback_state
                SET position_sec = ?,
                    high_water_sec = ?,
                    volume = ?,
                    mute = ?,
                    speed = ?,
                    peek_enabled = ?,
                    peek_paragraph_mode = ?,
                    trim_silence = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (
                    new_pos,
                    new_hw,
                    new_vol,
                    1 if new_mute else 0,
                    new_spd,
                    1 if new_peek else 0,
                    1 if new_para else 0,
                    1 if new_trim else 0,
                    now,
                ),
            )
            self._conn.execute("COMMIT")
            return PlaybackState(
                position_sec=new_pos,
                high_water_sec=new_hw,
                volume=new_vol,
                mute=new_mute,
                speed=new_spd,
                peek_enabled=new_peek,
                peek_paragraph_mode=new_para,
                trim_silence=new_trim,
                updated_at=now,
            )
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def reset_high_water(self, pos_sec: float) -> PlaybackState:
        """Explicitly lower/set high_water_sec (anti-accidental-scrub spoiler safeguard)."""
        clamped = max(0.0, float(pos_sec))
        now = time.time()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "UPDATE playback_state SET high_water_sec = ?, updated_at = ? WHERE id = 1",
                (clamped, now),
            )
            self._conn.execute("COMMIT")
            return self.load()
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self._conn.close()
