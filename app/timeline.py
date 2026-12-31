"""Read-only SQLite timeline queries, ffprobe fallback chapters, and spoiler masking."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import sqlite3
from typing import Any

lazy import subprocess
lazy import urllib.parse

log = logging.getLogger(__name__)


_LOCATION_LABELS: frozendict[str, str] = frozendict(
    {
        "town_overview": "Provincial Town",
        "karamazov_house": "Karamazov House",
        "monastery_hermitage": "Monastery & Hermitage",
        "monastery_cell": "Elder Zosima's Cell",
        "katerina_salon": "Katerina's Drawing Room",
        "grushenka_cottage": "Grushenka's Cottage",
        "khokhlakov_estate": "Khokhlakova Estate",
        "snegiryov_cottage": "Snegiryov's Izba",
        "town_tavern": "Provincial Tavern",
        "market_square": "Market Square",
        "country_road": "Country Road",
        "schoolboys_lane": "Schoolboys' Lane",
    }
)


@dataclass(frozen=True, slots=True)
class ChapterRecord:
    chapter_id: int
    book_idx: int
    book_roman: str
    book_title: str
    chapter_num: int
    title: str
    start_sec: float
    end_sec: float
    is_aligned: bool


def _masked_chapter_title(ch: ChapterRecord) -> str:
    if not ch.is_aligned:
        return f"Track {ch.chapter_num:02d}"
    if ch.book_idx == 0:
        return "From the Author"
    if ch.book_roman.upper() == "EPILOGUE":
        return f"Epilogue · Chapter {ch.chapter_num}" if ch.chapter_num > 0 else "Epilogue"
    if ch.chapter_num > 0:
        return f"Book {ch.book_roman} · Chapter {ch.chapter_num}"
    return f"Book {ch.book_roman}"


def _masked_book_title(ch: ChapterRecord) -> str:
    if not ch.is_aligned:
        return "Audiobook Tracks"
    if ch.book_idx == 0:
        return "From the Author"
    if ch.book_roman.upper() == "EPILOGUE":
        return "Epilogue"
    return f"Book {ch.book_roman}"


def _probe_m4b_chapters(m4b_path: Path | None, ffprobe_bin: str) -> tuple[list[ChapterRecord], float]:
    """Fallback chapter loader using ffprobe when timeline.sqlite is not built yet."""
    if m4b_path is None or not m4b_path.is_file():
        return [], 0.0

    cmd = [
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_chapters",
        str(m4b_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        if proc.returncode != 0 or not proc.stdout:
            return [], 0.0
        payload = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        log.warning("ffprobe chapter discovery failed: %s", exc)
        return [], 0.0

    duration = float(payload.get("format", {}).get("duration") or 0.0)
    raw_chapters = payload.get("chapters") or []
    records: list[ChapterRecord] = []
    for idx, item in enumerate(raw_chapters, start=1):
        start = float(item.get("start_time") or 0.0)
        end = float(item.get("end_time") or start)
        records.append(
            ChapterRecord(
                chapter_id=idx,
                book_idx=0,
                book_roman="",
                book_title="Audiobook Tracks",
                chapter_num=idx,
                title=f"Track {idx:02d}",
                start_sec=start,
                end_sec=end,
                is_aligned=False,
            )
        )
    return records, duration


class TimelineStore:
    """Zero-lock read-only timeline engine with live WAL reload and spoiler enforcement."""

    __slots__ = (
        "_db_path",
        "_m4b_path",
        "_ffprobe_bin",
        "_valid_char_ids",
        "_conn",
        "_db_identity",
        "_data_version",
        "_has_mode_col",
        "_has_location_col",
        "_fallback_loaded",
        "_fallback_chapters",
        "_fallback_duration",
        "_chapters",
        "_chapter_starts",
        "_chapters_by_id",
        "_book_first_start",
        "_coverage",
        "_span_cache",
    )

    def __init__(
        self,
        db_path: Path,
        m4b_path: Path | None,
        ffprobe_bin: str,
        valid_char_ids: frozenset[str],
    ) -> None:
        self._db_path = db_path
        self._m4b_path = m4b_path
        self._ffprobe_bin = ffprobe_bin
        self._valid_char_ids = valid_char_ids

        self._conn: sqlite3.Connection | None = None
        self._db_identity: tuple[int, int] | None = None
        self._data_version: int = -1
        self._has_mode_col: bool = False
        self._has_location_col: bool = False
        self._fallback_loaded: bool = False
        self._fallback_chapters: list[ChapterRecord] = []
        self._fallback_duration: float = 0.0

        self._chapters: tuple[ChapterRecord, ...] = ()
        self._chapter_starts: tuple[float, ...] = ()
        self._chapters_by_id: frozendict[int, ChapterRecord] = frozendict()
        self._book_first_start: frozendict[int, float] = frozendict()
        self._coverage: dict[str, Any] = self._empty_coverage()
        self._span_cache: tuple[
            float,
            float,
            int | None,
            str,
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
            str,
        ] | None = None

        if not self._try_open_and_load():
            self._apply_fallback()

    def _ensure_fallback_loaded(self) -> None:
        if self._fallback_loaded:
            return
        self._fallback_loaded = True
        self._fallback_chapters, self._fallback_duration = _probe_m4b_chapters(
            self._m4b_path, self._ffprobe_bin
        )

    def _empty_coverage(self) -> dict[str, Any]:
        return {
            "has_db": False,
            "aligned": False,
            "anchor_count": 0,
            "accepted_anchors": 0,
            "span_count": 0,
            "chapter_count": len(self._fallback_chapters),
            "coverage_start_sec": 0.0,
            "coverage_end_sec": 0.0,
            "duration_sec": self._fallback_duration,
            "aligned_books": [],
        }

    def _close_conn(self) -> None:
        self._span_cache = None
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None
            self._db_identity = None
            self._data_version = -1

    def _open_readonly(self) -> bool:
        try:
            st = self._db_path.stat()
            if not self._db_path.is_file():
                return False
        except OSError:
            return False
        encoded_path = urllib.parse.quote(self._db_path.as_posix(), safe="/")
        uri = f"file:{encoded_path}?mode=ro"
        try:
            conn = sqlite3.connect(
                uri,
                uri=True,
                timeout=5.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.execute("PRAGMA query_only=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            self._conn = conn
            self._db_identity = (st.st_dev, st.st_ino)
            return True
        except sqlite3.Error as exc:
            log.warning("Could not open timeline.sqlite read-only: %s", exc)
            self._conn = None
            self._db_identity = None
            return False

    def _try_open_and_load(self) -> bool:
        if self._conn is None and not self._open_readonly():
            return False
        assert self._conn is not None
        try:
            ver_row = self._conn.execute("PRAGMA data_version;").fetchone()
            ver = int(ver_row[0]) if ver_row else 0
            self._load_metadata_and_chapters()
            self._data_version = ver
            return True
        except sqlite3.Error as exc:
            log.warning("Timeline load error (using fallback chapters): %s", exc)
            self._close_conn()
            self._apply_fallback()
            return False

    def _apply_fallback(self) -> None:
        self._span_cache = None
        self._ensure_fallback_loaded()
        self._chapters = tuple(self._fallback_chapters)
        self._chapter_starts = tuple(c.start_sec for c in self._chapters)
        self._chapters_by_id = frozendict({c.chapter_id: c for c in self._chapters})
        self._book_first_start = frozendict()
        self._coverage = self._empty_coverage()

    def _load_metadata_and_chapters(self) -> None:
        assert self._conn is not None
        conn = self._conn

        conn.execute("BEGIN")
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if not {"books", "chapters", "scene_spans"}.issubset(tables):
                self._apply_fallback()
                return

            span_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(scene_spans)").fetchall()
            }
            self._has_mode_col = "mode" in span_cols
            self._has_location_col = "location_id" in span_cols

            meta_map: dict[str, str] = {}
            if "meta" in tables:
                meta_map = {
                    str(k): str(v)
                    for k, v in conn.execute("SELECT key, value FROM meta").fetchall()
                }

            book_rows = conn.execute(
                "SELECT book_idx, roman, title, is_aligned FROM books ORDER BY book_idx"
            ).fetchall()
            books_by_idx: dict[int, tuple[str, str, bool]] = {
                int(b[0]): (str(b[1] or ""), str(b[2] or ""), bool(b[3])) for b in book_rows
            }
            aligned_books = [int(b[0]) for b in book_rows if bool(b[3])]

            ch_rows = conn.execute(
                """
                SELECT chapter_id, book_idx, chapter_num, title, start_sec, end_sec
                FROM chapters
                WHERE start_sec IS NOT NULL AND end_sec IS NOT NULL
                ORDER BY start_sec, chapter_id
                """
            ).fetchall()

            records: list[ChapterRecord] = []
            for row in ch_rows:
                ch_id, b_idx, ch_num, ch_title, start_s, end_s = (
                    int(row[0]),
                    int(row[1]),
                    int(row[2]),
                    str(row[3] or ""),
                    float(row[4]),
                    float(row[5]),
                )
                roman, b_title, _ = books_by_idx.get(b_idx, (str(b_idx), f"Book {b_idx}", True))
                records.append(
                    ChapterRecord(
                        chapter_id=ch_id,
                        book_idx=b_idx,
                        book_roman=roman,
                        book_title=b_title,
                        chapter_num=ch_num,
                        title=ch_title,
                        start_sec=start_s,
                        end_sec=end_s,
                        is_aligned=True,
                    )
                )

            span_stats = conn.execute(
                "SELECT COUNT(*), MIN(start_sec), MAX(end_sec) FROM scene_spans"
            ).fetchone()
            span_count = int(span_stats[0] or 0) if span_stats else 0
            cov_start = (
                float(span_stats[1] or 0.0) if span_stats and span_stats[1] is not None else 0.0
            )
            cov_end = (
                float(span_stats[2] or 0.0) if span_stats and span_stats[2] is not None else 0.0
            )

            anchor_count = 0
            accepted_anchors = 0
            if "anchors" in tables:
                a_row = conn.execute(
                    """
                    SELECT COUNT(*),
                           SUM(CASE WHEN status = 'accepted' THEN 1 ELSE 0 END)
                    FROM anchors
                    """
                ).fetchone()
                if a_row:
                    anchor_count = int(a_row[0] or 0)
                    accepted_anchors = int(a_row[1] or 0)
        finally:
            if conn.in_transaction:
                conn.execute("COMMIT")

        self._span_cache = None
        duration_sec = float(meta_map.get("m4b_duration") or 0.0)
        if duration_sec <= 0.0:
            self._ensure_fallback_loaded()
            duration_sec = self._fallback_duration

        if records and span_count > 0:
            self._chapters = tuple(records)
            self._chapter_starts = tuple(c.start_sec for c in self._chapters)
            self._chapters_by_id = frozendict({c.chapter_id: c for c in self._chapters})
            book_first: dict[int, float] = {}
            for c in records:
                if c.book_idx not in book_first:
                    book_first[c.book_idx] = c.start_sec
            self._book_first_start = frozendict(book_first)
            self._coverage = {
                "has_db": True,
                "aligned": True,
                "anchor_count": anchor_count,
                "accepted_anchors": accepted_anchors,
                "span_count": span_count,
                "chapter_count": len(records),
                "coverage_start_sec": round(cov_start, 2),
                "coverage_end_sec": round(cov_end, 2),
                "duration_sec": round(duration_sec, 2),
                "aligned_books": aligned_books,
            }
        else:
            self._apply_fallback()
            self._coverage["has_db"] = True
            self._coverage["anchor_count"] = anchor_count
            self._coverage["accepted_anchors"] = accepted_anchors

    def check_reload(self) -> bool:
        """Detect live WAL commits or atomic file replacements via stat + PRAGMA data_version."""
        try:
            st = self._db_path.stat()
            ident = (st.st_dev, st.st_ino)
        except OSError:
            if self._conn is not None:
                self._close_conn()
                self._apply_fallback()
                return True
            return False

        if self._conn is None:
            return self._try_open_and_load()

        if ident != self._db_identity:
            self._close_conn()
            return self._try_open_and_load()

        try:
            row = self._conn.execute("PRAGMA data_version;").fetchone()
            ver = int(row[0]) if row else -1
            if ver != self._data_version:
                self._load_metadata_and_chapters()
                self._data_version = ver
                return True
            return False
        except sqlite3.Error as exc:
            log.warning("PRAGMA data_version check failed; reopening timeline: %s", exc)
            self._close_conn()
            return self._try_open_and_load()

    def _is_book_unlocked(self, book_idx: int, high_water_sec: float) -> bool:
        first_start = self._book_first_start.get(book_idx)
        return first_start is not None and first_start <= (high_water_sec + 0.5)

    def count_unlocked_chapters(self, high_water_sec: float) -> int:
        """Return count of unmasked chapters in O(log N) with zero allocations."""
        if not self._chapters:
            return 0
        if not self._chapters[0].is_aligned:
            return len(self._chapters)
        return bisect_right(self._chapter_starts, high_water_sec + 0.5)

    def coverage_info(self) -> dict[str, Any]:
        return dict(self._coverage)

    def duration_sec(self) -> float:
        return float(self._coverage.get("duration_sec") or self._fallback_duration or 0.0)

    def _format_chapter_entry(
        self,
        ch: ChapterRecord,
        high_water_sec: float,
        *,
        book_unlocked: bool = False,
    ) -> dict[str, Any]:
        if not ch.is_aligned:
            return {
                "chapter_id": ch.chapter_id,
                "book_idx": ch.book_idx,
                "book_roman": "",
                "book_title": "Audiobook Tracks",
                "chapter_num": ch.chapter_num,
                "title": f"Track {ch.chapter_num:02d}",
                "label": f"Track {ch.chapter_num:02d}",
                "start_sec": round(ch.start_sec, 3),
                "end_sec": round(ch.end_sec, 3),
                "masked": False,
                "aligned": False,
            }

        book_label = _masked_book_title(ch)
        full_book_title = (
            f"{book_label}: {ch.book_title}"
            if ch.book_title and ch.book_idx > 0 and ch.book_title.lower() != book_label.lower()
            else book_label
        )
        unlocked = ch.start_sec <= (high_water_sec + 0.5)
        if unlocked:
            prefix = _masked_chapter_title(ch)
            label = f"{prefix} — {ch.title}" if ch.title and ch.title.lower() != prefix.lower() else prefix
            return {
                "chapter_id": ch.chapter_id,
                "book_idx": ch.book_idx,
                "book_roman": ch.book_roman,
                "book_title": full_book_title,
                "chapter_num": ch.chapter_num,
                "title": ch.title or prefix,
                "label": label,
                "start_sec": round(ch.start_sec, 3),
                "end_sec": round(ch.end_sec, 3),
                "masked": False,
                "aligned": True,
            }

        masked_title = _masked_chapter_title(ch)
        return {
            "chapter_id": ch.chapter_id,
            "book_idx": ch.book_idx,
            "book_roman": ch.book_roman,
            "book_title": full_book_title if book_unlocked else book_label,
            "chapter_num": ch.chapter_num,
            "title": masked_title,
            "label": masked_title,
            "start_sec": round(ch.start_sec, 3),
            "end_sec": round(ch.end_sec, 3),
            "masked": True,
            "aligned": True,
        }

    def chapters_for_ui(self, high_water_sec: float) -> list[dict[str, Any]]:
        """Return chapter list strictly masking any unreached chapter titles."""
        unlocked_books = {
            ch.book_idx
            for ch in self._chapters
            if ch.is_aligned and ch.start_sec <= (high_water_sec + 0.5)
        }
        return [
            self._format_chapter_entry(
                ch, high_water_sec, book_unlocked=(ch.book_idx in unlocked_books)
            )
            for ch in self._chapters
        ]

    def find_chapter_index(self, pos_sec: float) -> int:
        if not self._chapter_starts:
            return -1
        idx = bisect_right(self._chapter_starts, pos_sec + 0.05) - 1
        return max(0, min(idx, len(self._chapters) - 1))

    def chapter_at(self, pos_sec: float) -> ChapterRecord | None:
        idx = self.find_chapter_index(pos_sec)
        return self._chapters[idx] if idx >= 0 else None

    def chapter_by_id(self, chapter_id: int) -> ChapterRecord | None:
        return self._chapters_by_id.get(chapter_id)

    def current_chapter_bounds(self, pos_sec: float) -> tuple[float, float] | None:
        ch = self.chapter_at(pos_sec)
        if ch is None:
            return None
        return (ch.start_sec, ch.end_sec)

    def prev_chapter_start(self, pos_sec: float) -> float | None:
        idx = self.find_chapter_index(pos_sec)
        if idx < 0:
            return None
        cur = self._chapters[idx]
        if pos_sec - cur.start_sec > 3.5 or idx == 0:
            return cur.start_sec
        return self._chapters[idx - 1].start_sec

    def next_chapter_start(self, pos_sec: float) -> float | None:
        idx = self.find_chapter_index(pos_sec)
        if idx < 0 or idx + 1 >= len(self._chapters):
            return None
        return self._chapters[idx + 1].start_sec

    def _filter_char_ids(self, raw_json: str | None) -> list[str]:
        if not raw_json:
            return []
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, list):
            return []
        return [
            cid
            for cid in parsed
            if isinstance(cid, str) and cid in self._valid_char_ids
        ]

    def scene_at(self, pos_sec: float, high_water_sec: float = 0.0) -> dict[str, Any]:
        """Return active speaking/in-scene/mentioned characters and masked chapter label."""
        ch = self.chapter_at(pos_sec)
        if ch is not None:
            ch_ui = self._format_chapter_entry(
                ch,
                high_water_sec,
                book_unlocked=self._is_book_unlocked(ch.book_idx, high_water_sec),
            )
            chapter_id: int | None = ch_ui["chapter_id"]
            chapter_label: str = ch_ui["label"]
            book_label: str = ch_ui["book_title"]
        else:
            chapter_id = None
            chapter_label = "The Brothers Karamazov"
            book_label = ""

        cov_end = float(self._coverage.get("coverage_end_sec") or 0.0)
        is_aligned = bool(self._coverage.get("aligned"))

        if not is_aligned or self._conn is None:
            return {
                "in_scene": [],
                "speaking": [],
                "mentioned": [],
                "mode": "narration",
                "location_id": "town_overview",
                "location_label": _LOCATION_LABELS["town_overview"],
                "chapter_id": chapter_id,
                "chapter_label": chapter_label,
                "book_label": book_label,
                "aligned": False,
                "coverage_end_sec": cov_end,
            }

        if pos_sec > cov_end + 15.0:
            return {
                "in_scene": [],
                "speaking": [],
                "mentioned": [],
                "mode": "narration",
                "location_id": "town_overview",
                "location_label": _LOCATION_LABELS["town_overview"],
                "chapter_id": chapter_id,
                "chapter_label": chapter_label,
                "book_label": book_label,
                "aligned": True,
                "coverage_end_sec": cov_end,
            }

        cached = self._span_cache
        if cached is not None and cached[0] <= pos_sec < cached[1]:
            _, _, span_ch_id, raw_mode, speaking_t, in_scene_t, mentioned_t, loc_id = cached
        else:
            try:
                mode_expr = "mode" if self._has_mode_col else "'scene'"
                loc_expr = "location_id" if self._has_location_col else "'town_overview'"
                row = self._conn.execute(
                    f"""
                    SELECT start_sec, chapter_id, {mode_expr}, speaking_ids_json, in_scene_ids_json, mentioned_ids_json, {loc_expr}
                    FROM scene_spans
                    WHERE start_sec <= ?
                    ORDER BY start_sec DESC
                    LIMIT 1
                    """,
                    (pos_sec,),
                ).fetchone()
            except sqlite3.Error as exc:
                log.warning("scene_spans query failed: %s", exc)
                row = None

            if row is None:
                return {
                    "in_scene": [],
                    "speaking": [],
                    "mentioned": [],
                    "mode": "narration",
                    "location_id": "town_overview",
                    "location_label": _LOCATION_LABELS["town_overview"],
                    "chapter_id": chapter_id,
                    "chapter_label": chapter_label,
                    "book_label": book_label,
                    "aligned": True,
                    "coverage_end_sec": cov_end,
                }

            span_start = float(row[0])
            try:
                next_row = self._conn.execute(
                    """
                    SELECT start_sec
                    FROM scene_spans
                    WHERE start_sec > ?
                    ORDER BY start_sec ASC
                    LIMIT 1
                    """,
                    (span_start,),
                ).fetchone()
                next_start = float(next_row[0]) if next_row is not None else float("inf")
            except sqlite3.Error:
                next_start = span_start

            span_ch_id = int(row[1]) if row[1] is not None else None
            speaking_list = self._filter_char_ids(row[3])
            in_scene_list = self._filter_char_ids(row[4])
            mentioned_list = self._filter_char_ids(row[5])
            # Keep mentioned strictly disjoint from in_scene for clean two-tier stage display.
            in_scene_set = set(in_scene_list)
            mentioned_list = [cid for cid in mentioned_list if cid not in in_scene_set]

            raw_mode = str(row[2] or "scene").lower()
            if raw_mode not in ("scene", "focus", "narration"):
                raw_mode = "scene" if in_scene_list else "narration"
            if not in_scene_list and raw_mode != "narration":
                raw_mode = "narration"

            loc_id = str(row[6] or "town_overview")
            if loc_id not in _LOCATION_LABELS:
                loc_id = "town_overview"

            speaking_t = tuple(speaking_list)
            in_scene_t = tuple(in_scene_list)
            mentioned_t = tuple(mentioned_list)
            self._span_cache = (
                span_start,
                next_start,
                span_ch_id,
                raw_mode,
                speaking_t,
                in_scene_t,
                mentioned_t,
                loc_id,
            )

        effective_ch_id = span_ch_id if span_ch_id is not None else chapter_id
        if effective_ch_id is not None and effective_ch_id in self._chapters_by_id:
            span_ch = self._chapters_by_id[effective_ch_id]
            span_ui = self._format_chapter_entry(
                span_ch,
                high_water_sec,
                book_unlocked=self._is_book_unlocked(span_ch.book_idx, high_water_sec),
            )
            chapter_id = span_ui["chapter_id"]
            chapter_label = span_ui["label"]
            book_label = span_ui["book_title"]

        return {
            "in_scene": list(in_scene_t),
            "speaking": list(speaking_t),
            "mentioned": list(mentioned_t),
            "mode": raw_mode,
            "location_id": loc_id,
            "location_label": _LOCATION_LABELS[loc_id],
            "chapter_id": chapter_id,
            "chapter_label": chapter_label,
            "book_label": book_label,
            "aligned": True,
            "coverage_end_sec": cov_end,
        }

    def peek_at(
        self,
        pos_sec: float,
        *,
        limit: int = 2,
        lead_sec: float = 0.0,
    ) -> dict[str, Any]:
        """Return last N spoken sentences capped at pos_sec + lead_sec, plus next boundary timestamp."""
        safe_limit = max(1, min(12, int(limit)))
        safe_lead = max(0.0, min(5.0, float(lead_sec)))
        effective_pos = pos_sec + safe_lead
        if not self._coverage.get("aligned") or self._conn is None:
            return {
                "aligned": False,
                "pos_sec": round(pos_sec, 3),
                "lead_sec": round(safe_lead, 3),
                "next_start_sec": None,
                "sentences": [],
            }

        past_limit = 1 if safe_limit <= 2 else safe_limit
        try:
            rows = self._conn.execute(
                """
                SELECT sent_id, chapter_id, start_sec, end_sec, text, entity_spans_json
                FROM sentences
                WHERE start_sec <= ?
                ORDER BY start_sec DESC, sent_id DESC
                LIMIT ?
                """,
                (effective_pos, past_limit),
            ).fetchall()
            next_row = self._conn.execute(
                """
                SELECT sent_id, chapter_id, start_sec, end_sec, text, entity_spans_json
                FROM sentences
                WHERE start_sec > ?
                ORDER BY start_sec ASC, sent_id ASC
                LIMIT 1
                """,
                (effective_pos,),
            ).fetchone()
        except sqlite3.Error as exc:
            log.warning("sentences peek query failed: %s", exc)
            return {
                "aligned": False,
                "pos_sec": round(pos_sec, 3),
                "lead_sec": round(safe_lead, 3),
                "next_start_sec": None,
                "sentences": [],
            }

        def _format_sent(row: tuple[Any, ...], *, upcoming: bool) -> dict[str, Any]:
            text = str(row[4] or "")
            raw_spans = row[5]
            spans: list[dict[str, Any]] = []
            if raw_spans:
                try:
                    parsed = json.loads(raw_spans)
                    if isinstance(parsed, list):
                        for item in parsed:
                            if not isinstance(item, dict):
                                continue
                            cid = item.get("char_id")
                            if cid not in self._valid_char_ids:
                                continue
                            st = int(item.get("start", 0))
                            en = int(item.get("end", 0))
                            if 0 <= st < en <= len(text):
                                spans.append(
                                    {
                                        "start": st,
                                        "end": en,
                                        "char_id": cid,
                                        "text": str(item.get("text") or text[st:en]),
                                    }
                                )
                except (json.JSONDecodeError, ValueError, TypeError):
                    pass
            return {
                "sent_id": int(row[0]),
                "start_sec": round(float(row[2]), 3),
                "end_sec": round(float(row[3]), 3),
                "text": text,
                "spans": spans,
                "upcoming": upcoming,
            }

        cur_ch_id = int(rows[0][1]) if rows else None
        sentences: list[dict[str, Any]] = []
        for row in reversed(rows):
            if cur_ch_id is not None and int(row[1]) != cur_ch_id:
                continue
            if float(row[2]) > effective_pos:
                continue
            sentences.append(_format_sent(row, upcoming=False))

        # Include exactly 1 upcoming line from the same chapter (never leaks across chapter boundaries).
        if next_row is not None and (cur_ch_id is None or int(next_row[1]) == cur_ch_id):
            sentences.append(_format_sent(next_row, upcoming=True))

        return {
            "aligned": True,
            "pos_sec": round(pos_sec, 3),
            "lead_sec": round(safe_lead, 3),
            "next_start_sec": round(float(next_row[2]), 3) if next_row is not None else None,
            "sentences": sentences,
        }

    def close(self) -> None:
        self._close_conn()
