"""Pure Python 3.15 stdlib async HTTP/1.1 + SSE server for the Karamazov companion."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any

lazy import argparse
lazy import math
lazy import mimetypes
lazy import signal
lazy import urllib.parse

from app.characters import CharacterRegistry
from app.config import AppConfig, add_common_cli_args, load_config, resolve_executable
from app.mpv_ipc import MpvController
from app.state import StateStore
from app.timeline import TimelineStore

log = logging.getLogger("karamazov.server")

_MAX_HEADER_BYTES = 16_384
_MAX_BODY_BYTES = 65_536
_SSE_KEEPALIVE_SEC = 15.0
_STATE_FLUSH_INTERVAL_SEC = 5.0
_TIMELINE_RELOAD_INTERVAL_SEC = 3.0
_HIGH_WATER_STREAK_SEC = 3.0

_STATUS_TEXT: frozendict[int, str] = frozendict(
    {
        200: "OK",
        204: "No Content",
        304: "Not Modified",
        400: "Bad Request",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        413: "Content Too Large",
        500: "Internal Server Error",
        503: "Service Unavailable",
    }
)

_MIME_OVERRIDES: frozendict[str, str] = frozendict(
    {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".webp": "image/webp",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
    }
)


def _guess_content_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _format_sse(event: str, payload: Any) -> bytes:
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return f"event: {event}\ndata: {data}\n\n".encode("utf-8")


def _parse_finite_float(raw: Any, name: str) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"{name}: bool not allowed")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"{name}: must be finite")
    return val


def _parse_strict_int(raw: Any, name: str) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{name}: bool not allowed")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        return int(raw.strip())
    raise ValueError(f"{name}: expected integer")


class CompanionServer:
    """Coordinates mpv IPC, SQLite state, read-only timeline, and HTTP/SSE clients."""

    def __init__(self, cfg: AppConfig) -> None:
        if cfg.audiobook_m4b is None or not cfg.audiobook_m4b.is_file():
            raise FileNotFoundError(
                "Audiobook .m4b not found. Pass --m4b or set KARAMAZOV_M4B / data/config.json."
            )
        if resolve_executable(cfg.mpv_bin) is None:
            raise FileNotFoundError(f"mpv executable not found: {cfg.mpv_bin}")

        self.cfg = cfg
        self._web_root: Path = cfg.web_dir.resolve()
        self.characters = CharacterRegistry(cfg.characters_json, cfg.portraits_dir)
        self.state_store = StateStore(cfg.state_db)
        self.saved = self.state_store.load()
        self.timeline = TimelineStore(
            cfg.timeline_db,
            cfg.audiobook_m4b,
            cfg.ffprobe_bin,
            self.characters.valid_ids,
        )

        self.mpv = MpvController(
            mpv_bin=cfg.mpv_bin,
            socket_path=cfg.mpv_socket,
            media_path=cfg.audiobook_m4b,
            initial_pos=self.saved.position_sec,
            initial_volume=self.saved.volume,
            initial_speed=self.saved.speed,
            initial_mute=self.saved.mute,
            initial_trim_silence=self.saved.trim_silence,
            fallback_duration=self.timeline.duration_sec(),
            on_event=self._on_mpv_event,
        )

        self.high_water_sec: float = self.saved.high_water_sec
        self.peek_enabled: bool = self.saved.peek_enabled
        self.peek_paragraph_mode: bool = self.saved.peek_paragraph_mode
        self._unlocked_chapter_count: int = self._count_unlocked_chapters(self.high_water_sec)

        # Anti-accidental-scrub high-water progression state
        self._play_streak_start: float | None = None
        self._last_play_pos: float = self.saved.position_sec
        self._state_dirty: bool = False

        # Last broadcast scene/state keys to avoid redundant SSE pushes and SQLite flushes
        self._last_scene_sig: tuple[Any, ...] | None = None
        self._last_rel_sig = self.characters.relationships_signature(self.high_water_sec)
        self._next_rel_unlock_sec: float | None = self.characters.next_relationship_unlock_sec(
            self.high_water_sec
        )
        self._last_flushed_state: tuple[Any, ...] = self._state_tuple()
        self._last_discrete_sig: tuple[Any, ...] | None = None
        self._locations_mtime_ns: int = -1
        self._locations_cache: dict[str, str] = {}

        # Active SSE subscriber queues
        self._sse_clients: set[asyncio.Queue[tuple[str, bytes]]] = set()
        self._http_server: asyncio.Server | None = None
        self._bg_tasks: list[asyncio.Task[None]] = []
        self._shutdown_event = asyncio.Event()
        self._stopping: bool = False

    def _count_unlocked_chapters(self, hw: float) -> int:
        return self.timeline.count_unlocked_chapters(hw)

    def _player_payload(self) -> dict[str, Any]:
        snap = self.mpv.snapshot()
        snap["high_water_sec"] = round(self.high_water_sec, 3)
        return snap

    def _broadcast(self, event: str, payload: Any) -> None:
        if not self._sse_clients:
            return
        frame = _format_sse(event, payload)
        for queue in list(self._sse_clients):
            if queue.full():
                # Shed oldest frame so a slow browser tab never stalls mpv or live tabs.
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait((event, frame))
            except asyncio.QueueFull:
                pass

    def _state_tuple(self) -> tuple[Any, ...]:
        return (
            round(self.mpv.position, 3),
            round(self.high_water_sec, 3),
            round(self.mpv.volume, 1),
            self.mpv.mute,
            round(self.mpv.speed, 2),
            self.peek_enabled,
            self.peek_paragraph_mode,
            self.mpv.trim_silence,
        )

    def _discrete_sig(self) -> tuple[Any, ...]:
        return (
            self.mpv.paused,
            round(self.mpv.volume, 1),
            self.mpv.mute,
            round(self.mpv.speed, 2),
            self.mpv.trim_silence,
            self.mpv.loop_file,
            round(self.mpv.ab_loop_a, 3) if self.mpv.ab_loop_a is not None else None,
            round(self.mpv.ab_loop_b, 3) if self.mpv.ab_loop_b is not None else None,
            self.mpv.file_loaded,
            round(self.mpv.duration, 3),
        )

    def _scan_locations(self) -> dict[str, str]:
        loc_dir = self.cfg.web_dir / "locations"
        try:
            st = loc_dir.stat()
        except OSError:
            self._locations_mtime_ns = -1
            self._locations_cache = {}
            return {}
        if st.st_mtime_ns == self._locations_mtime_ns:
            return dict(self._locations_cache)

        ext_prio = {".webp": 0, ".jpg": 1, ".jpeg": 2, ".png": 3}
        best: dict[str, tuple[int, str]] = {}
        try:
            with os.scandir(loc_dir) as entries:
                for entry in entries:
                    if not entry.is_file():
                        continue
                    stem, ext = os.path.splitext(entry.name)
                    prio = ext_prio.get(ext.lower())
                    if prio is None:
                        continue
                    prev = best.get(stem)
                    if prev is None or prio < prev[0]:
                        best[stem] = (prio, entry.name)
        except OSError:
            return dict(self._locations_cache)

        self._locations_mtime_ns = st.st_mtime_ns
        self._locations_cache = {stem: f"locations/{name}" for stem, (_, name) in sorted(best.items())}
        return dict(self._locations_cache)

    def _broadcast_scene_if_changed(self, *, force: bool = False) -> dict[str, Any]:
        scene = self.timeline.scene_at(self.mpv.position, self.high_water_sec)
        sig = (
            tuple(scene["in_scene"]),
            tuple(scene["speaking"]),
            tuple(scene["mentioned"]),
            scene["mode"],
            scene.get("location_id"),
            scene["chapter_id"],
            scene["chapter_label"],
            scene["aligned"],
        )
        if force or sig != self._last_scene_sig:
            self._last_scene_sig = sig
            self._broadcast("scene", scene)
        return scene

    def _broadcast_relationships_if_changed(self) -> None:
        sig = self.characters.relationships_signature(self.high_water_sec)
        if sig != self._last_rel_sig:
            self._last_rel_sig = sig
            self._broadcast(
                "relationships_updated",
                {"relationships": self.characters.active_relationships(self.high_water_sec)},
            )

    def _update_high_water(self, pos: float, paused: bool) -> tuple[bool, bool]:
        """Advance high-water monotonically only after 3s of continuous forward playback."""
        now = time.monotonic()
        if paused:
            self._play_streak_start = None
            self._last_play_pos = pos
            return False, False

        delta = pos - self._last_play_pos
        self._last_play_pos = pos

        if delta == 0.0:
            return False, False

        max_step = max(8.0, 4.0 * self.mpv.speed)
        if 0.0 < delta <= max_step:
            if self._play_streak_start is None:
                self._play_streak_start = now
                return False, False
            if now - self._play_streak_start >= _HIGH_WATER_STREAK_SEC and pos > self.high_water_sec:
                self.high_water_sec = pos
                self._state_dirty = True
                chapters_unlocked = False
                unlocked = self._count_unlocked_chapters(self.high_water_sec)
                if unlocked != self._unlocked_chapter_count:
                    self._unlocked_chapter_count = unlocked
                    chapters_unlocked = True
                rel_unlocked = False
                if (
                    self._next_rel_unlock_sec is not None
                    and self.high_water_sec >= self._next_rel_unlock_sec
                ):
                    self._next_rel_unlock_sec = self.characters.next_relationship_unlock_sec(
                        self.high_water_sec
                    )
                    rel_unlocked = True
                return chapters_unlocked, rel_unlocked
        else:
            # User jumped/scrubbed: require 3s continuous playback before unlocking future titles.
            self._play_streak_start = None

        return False, False

    def _flush_state(self, *, force: bool = False) -> None:
        if not force and not self._state_dirty:
            return
        cur = self._state_tuple()
        if cur == self._last_flushed_state:
            self._state_dirty = False
            return
        self.saved = self.state_store.update(
            position_sec=self.mpv.position,
            high_water_sec=self.high_water_sec,
            volume=self.mpv.volume,
            mute=self.mpv.mute,
            speed=self.mpv.speed,
            peek_enabled=self.peek_enabled,
            peek_paragraph_mode=self.peek_paragraph_mode,
            trim_silence=self.mpv.trim_silence,
        )
        self._last_flushed_state = cur
        self._state_dirty = False

    async def _on_mpv_event(self, kind: str, payload: dict[str, Any]) -> None:
        if kind == "status":
            self._broadcast("status", payload)
            return

        self._state_dirty = True
        chapters_unlocked, rel_unlocked = self._update_high_water(self.mpv.position, self.mpv.paused)
        discrete_changed = False
        if kind == "discrete":
            sig = self._discrete_sig()
            discrete_changed = sig != self._last_discrete_sig
            self._last_discrete_sig = sig

        self._broadcast("tick", self._player_payload())
        self._broadcast_scene_if_changed(force=discrete_changed)

        if chapters_unlocked:
            self._broadcast(
                "chapters_updated",
                {
                    "high_water_sec": round(self.high_water_sec, 3),
                    "chapters": self.timeline.chapters_for_ui(self.high_water_sec),
                },
            )
            self._broadcast_relationships_if_changed()
            self._broadcast_scene_if_changed(force=True)
            self._flush_state(force=True)
        elif rel_unlocked:
            self._broadcast_relationships_if_changed()
            self._flush_state(force=True)
        elif discrete_changed:
            self._flush_state(force=True)

    async def _state_flush_loop(self) -> None:
        while not self._stopping:
            await asyncio.sleep(_STATE_FLUSH_INTERVAL_SEC)
            self._flush_state(force=False)

    def _check_timeline_reload(self) -> bool:
        if not self.timeline.check_reload():
            return False
        log.info("Detected live timeline.sqlite update; refreshing chapters & scene.")
        self._unlocked_chapter_count = self._count_unlocked_chapters(self.high_water_sec)
        self._broadcast(
            "timeline_updated",
            {"coverage": self.timeline.coverage_info()},
        )
        self._broadcast(
            "chapters_updated",
            {
                "high_water_sec": round(self.high_water_sec, 3),
                "chapters": self.timeline.chapters_for_ui(self.high_water_sec),
            },
        )
        self._broadcast_scene_if_changed(force=True)
        return True

    async def _timeline_reload_loop(self) -> None:
        while not self._stopping:
            await asyncio.sleep(_TIMELINE_RELOAD_INTERVAL_SEC)
            self._check_timeline_reload()

    async def start(self) -> None:
        await self.mpv.start()
        self._http_server = await asyncio.start_server(
            self._handle_client,
            host=self.cfg.host,
            port=self.cfg.port,
            reuse_address=True,
        )
        self._bg_tasks = [
            asyncio.create_task(self._state_flush_loop(), name="state-flush"),
            asyncio.create_task(self._timeline_reload_loop(), name="timeline-reload"),
        ]
        log.info(
            "Companion server listening on http://%s:%d (portraits=%d/%d, aligned=%s)",
            self.cfg.host,
            self.cfg.port,
            self.characters.portrait_count(),
            len(self.characters.characters),
            self.timeline.coverage_info()["aligned"],
        )

    async def wait_for_shutdown(self) -> None:
        await self._shutdown_event.wait()

    def request_shutdown(self) -> None:
        self._shutdown_event.set()

    async def shutdown(self) -> None:
        # 1. Notify live SSE tabs BEFORE flipping _stopping so frames flush cleanly.
        self._broadcast("shutdown", {"reason": "user_requested"})
        await asyncio.sleep(0.05)
        self._stopping = True

        for task in self._bg_tasks:
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)

        # 2. Save exact state and stop mpv IMMEDIATELY so audio ceases right away.
        self._flush_state(force=True)
        await self.mpv.shutdown()

        # 3. Close HTTP server without blocking up to 10s on idle browser sockets.
        if self._http_server is not None:
            self._http_server.close()
            if hasattr(self._http_server, "close_clients"):
                self._http_server.close_clients()
            try:
                await asyncio.wait_for(self._http_server.wait_closed(), timeout=1.0)
            except TimeoutError:
                if hasattr(self._http_server, "abort_clients"):
                    self._http_server.abort_clients()

        self.timeline.close()
        self.state_store.close()
        log.info("Companion server shut down cleanly.")

    # ------------------------------------------------------------------
    # HTTP/1.1 + SSE Request Handling
    # ------------------------------------------------------------------

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, OSError):
            await self._close_writer(writer)
            return

        if len(raw_head) > _MAX_HEADER_BYTES:
            await self._send_json(writer, 413, {"error": "headers too large"})
            await self._close_writer(writer)
            return

        lines = raw_head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            await self._send_json(writer, 400, {"error": "malformed request line"})
            await self._close_writer(writer)
            return

        method = parts[0].upper()
        raw_target = parts[1]
        parsed_url = urllib.parse.urlsplit(raw_target)
        path = urllib.parse.unquote(parsed_url.path)

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line:
                break
            colon = line.find(":")
            if colon > 0:
                headers[line[:colon].strip().lower()] = line[colon + 1 :].strip()

        if method == "OPTIONS":
            await self._send_empty(writer, 204, extra_headers={"Allow": "GET, HEAD, POST, OPTIONS"})
            await self._close_writer(writer)
            return

        if method not in ("GET", "HEAD", "POST"):
            await self._send_json(writer, 405, {"error": "method not allowed"})
            await self._close_writer(writer)
            return

        body = b""
        if method == "POST":
            try:
                content_len = int(headers.get("content-length", "0"))
            except ValueError:
                await self._send_json(writer, 400, {"error": "invalid content-length"})
                await self._close_writer(writer)
                return
            if content_len < 0 or content_len > _MAX_BODY_BYTES:
                await self._send_json(writer, 413, {"error": "body too large"})
                await self._close_writer(writer)
                return
            if content_len > 0:
                try:
                    body = await asyncio.wait_for(reader.readexactly(content_len), timeout=10.0)
                except (asyncio.IncompleteReadError, TimeoutError, OSError):
                    await self._close_writer(writer)
                    return

        sse_started = False
        try:
            if path == "/api/events" and method == "GET":
                sse_started = True
                await self._handle_sse(reader, writer)
                return

            if path == "/favicon.ico" and method in ("GET", "HEAD"):
                await self._send_empty(writer, 204)
                return

            if path.startswith("/api/"):
                await self._route_api(writer, method, path, body, query=parsed_url.query)
                return

            if method in ("GET", "HEAD"):
                await self._serve_static(writer, method, path, headers)
                return

            await self._send_json(writer, 405, {"error": "method not allowed"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log.exception("Unhandled HTTP error on %s %s: %s", method, path, exc)
            if not sse_started and not writer.is_closing():
                try:
                    await self._send_json(writer, 500, {"error": str(exc)})
                except OSError:
                    pass
        finally:
            await self._close_writer(writer)

    async def _route_api(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        body: bytes,
        *,
        query: str = "",
    ) -> None:
        if path == "/api/health" and method in ("GET", "HEAD"):
            cov = self.timeline.coverage_info()
            payload = {
                "ok": True,
                "pid": os.getpid(),
                "mpv_alive": self.mpv.is_alive,
                "mpv_loaded": self.mpv.file_loaded,
                "port": self.cfg.port,
                "aligned": cov["aligned"],
            }
            await self._send_json(writer, 200, payload, head_only=(method == "HEAD"))
            return

        if path == "/api/bootstrap" and method in ("GET", "HEAD"):
            self.characters.refresh_portraits()
            self._check_timeline_reload()
            payload = {
                "player": self._player_payload(),
                "scene": self.timeline.scene_at(self.mpv.position, self.high_water_sec),
                "chapters": self.timeline.chapters_for_ui(self.high_water_sec),
                "coverage": self.timeline.coverage_info(),
                "prefs": {
                    "peek_enabled": self.peek_enabled,
                    "peek_paragraph_mode": self.peek_paragraph_mode,
                },
                "characters_data": self.characters.to_bootstrap_payload(self.high_water_sec),
                "locations": self._scan_locations(),
            }
            await self._send_json(writer, 200, payload, head_only=(method == "HEAD"))
            return

        if path == "/api/peek" and method in ("GET", "HEAD"):
            # Strictly clamped to current mpv playhead — ignores any client timestamp input.
            qs = urllib.parse.parse_qs(query)
            raw_limit = (qs.get("limit") or ["2"])[0]
            try:
                limit = max(1, min(12, int(raw_limit)))
            except ValueError:
                limit = 2
            lead_sec = 0.0 if self.mpv.paused else max(1.2, min(2.5, 1.5 * self.mpv.speed))
            payload = self.timeline.peek_at(self.mpv.position, limit=limit, lead_sec=lead_sec)
            await self._send_json(writer, 200, payload, head_only=(method == "HEAD"))
            return

        if method != "POST":
            await self._send_json(writer, 405, {"error": "method not allowed"})
            return

        data: dict[str, Any] = {}
        if body:
            try:
                parsed = json.loads(body.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("JSON body must be an object")
                data = parsed
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                await self._send_json(writer, 400, {"error": f"invalid JSON: {exc}"})
                return

        if path == "/api/control":
            await self._handle_control(writer, data)
            return

        if path == "/api/prefs":
            dirty = False
            if "peek_enabled" in data:
                self.peek_enabled = bool(data["peek_enabled"])
                dirty = True
            if "peek_paragraph_mode" in data:
                self.peek_paragraph_mode = bool(data["peek_paragraph_mode"])
                dirty = True
            if dirty:
                self._flush_state(force=True)
            await self._send_json(
                writer,
                200,
                {
                    "ok": True,
                    "peek_enabled": self.peek_enabled,
                    "peek_paragraph_mode": self.peek_paragraph_mode,
                },
            )
            return

        if path == "/api/highwater/reset":
            target = self.mpv.position
            if "position" in data and data["position"] is not None:
                try:
                    req_pos = _parse_finite_float(data["position"], "position")
                except (ValueError, TypeError) as exc:
                    await self._send_json(writer, 400, {"error": f"invalid {exc}"})
                    return
                # Never allow setting high-water ahead of current playhead via reset.
                target = max(0.0, min(self.mpv.position, req_pos))
            self.saved = self.state_store.reset_high_water(target)
            self.high_water_sec = self.saved.high_water_sec
            self._last_flushed_state = self._state_tuple()
            self._play_streak_start = None
            self._unlocked_chapter_count = self._count_unlocked_chapters(self.high_water_sec)
            self._next_rel_unlock_sec = self.characters.next_relationship_unlock_sec(
                self.high_water_sec
            )
            chapters = self.timeline.chapters_for_ui(self.high_water_sec)
            self._broadcast(
                "chapters_updated",
                {"high_water_sec": round(self.high_water_sec, 3), "chapters": chapters},
            )
            self._broadcast_relationships_if_changed()
            scene = self._broadcast_scene_if_changed(force=True)
            self._broadcast("tick", self._player_payload())
            await self._send_json(
                writer,
                200,
                {
                    "ok": True,
                    "high_water_sec": round(self.high_water_sec, 3),
                    "chapters": chapters,
                    "scene": scene,
                },
            )
            return

        if path == "/api/shutdown":
            await self._send_json(writer, 200, {"ok": True, "stopping": True})
            asyncio.get_running_loop().call_soon(self.request_shutdown)
            return

        await self._send_json(writer, 404, {"error": "unknown API endpoint"})

    async def _handle_control(self, writer: asyncio.StreamWriter, data: dict[str, Any]) -> None:
        action = str(data.get("action") or "").strip()
        if not action:
            await self._send_json(writer, 400, {"error": "missing action"})
            return

        seek_performed = False
        try:
            match action:
                case "toggle_pause":
                    await self.mpv.toggle_pause()
                    self._play_streak_start = None
                case "set_pause":
                    await self.mpv.set_pause(bool(data.get("paused", True)))
                    self._play_streak_start = None
                case "seek_rel":
                    await self.mpv.seek_rel(_parse_finite_float(data.get("delta", 0.0), "delta"))
                    seek_performed = True
                case "seek_abs":
                    await self.mpv.seek_abs(_parse_finite_float(data.get("position", 0.0), "position"))
                    seek_performed = True
                case "volume_rel":
                    await self.mpv.volume_rel(_parse_finite_float(data.get("delta", 0.0), "delta"))
                case "set_volume":
                    await self.mpv.set_volume(_parse_finite_float(data.get("volume", 100.0), "volume"))
                case "toggle_mute":
                    await self.mpv.toggle_mute()
                case "set_speed":
                    await self.mpv.set_speed(_parse_finite_float(data.get("speed", 1.0), "speed"))
                case "toggle_loop":
                    await self.mpv.toggle_loop()
                case "toggle_trim_silence":
                    await self.mpv.toggle_trim_silence()
                case "set_trim_silence":
                    await self.mpv.set_trim_silence(bool(data.get("enabled", False)))
                case "ab_loop":
                    await self.mpv.ab_loop()
                case "jump_chapter":
                    target_sec: float | None = None
                    if "chapter_id" in data and data["chapter_id"] is not None:
                        ch = self.timeline.chapter_by_id(
                            _parse_strict_int(data["chapter_id"], "chapter_id")
                        )
                        if ch is not None:
                            target_sec = ch.start_sec
                    if target_sec is None and "start_sec" in data and data["start_sec"] is not None:
                        target_sec = _parse_finite_float(data["start_sec"], "start_sec")
                    if target_sec is None:
                        await self._send_json(writer, 404, {"error": "chapter not found"})
                        return
                    await self.mpv.seek_abs(target_sec)
                    seek_performed = True
                case "prev_chapter":
                    prev_start = self.timeline.prev_chapter_start(self.mpv.position)
                    if prev_start is not None:
                        await self.mpv.seek_abs(prev_start)
                        seek_performed = True
                case "next_chapter":
                    next_start = self.timeline.next_chapter_start(self.mpv.position)
                    if next_start is not None:
                        await self.mpv.seek_abs(next_start)
                        seek_performed = True
                case "chapter_start":
                    bounds = self.timeline.current_chapter_bounds(self.mpv.position)
                    await self.mpv.seek_abs(bounds[0] if bounds else 0.0)
                    seek_performed = True
                case "chapter_end":
                    bounds = self.timeline.current_chapter_bounds(self.mpv.position)
                    if bounds is not None:
                        await self.mpv.seek_abs(max(bounds[0], bounds[1] - 2.0))
                        seek_performed = True
                case _:
                    await self._send_json(writer, 400, {"error": f"unsupported action: {action}"})
                    return
        except (ValueError, TypeError) as exc:
            await self._send_json(writer, 400, {"error": f"invalid parameter: {exc}"})
            return
        except (ConnectionError, TimeoutError, RuntimeError) as exc:
            await self._send_json(writer, 503, {"error": f"mpv unavailable: {exc}"})
            return

        if seek_performed:
            self._play_streak_start = None
            self._last_play_pos = self.mpv.position

        self._last_discrete_sig = self._discrete_sig()
        if action in ("volume_rel", "set_volume"):
            self._state_dirty = True
        else:
            self._flush_state(force=True)
        player = self._player_payload()
        self._broadcast("tick", player)
        scene = self._broadcast_scene_if_changed(force=seek_performed)

        await self._send_json(writer, 200, {"ok": True, "player": player, "scene": scene})

    async def _handle_sse(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        header = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: keep-alive\r\n"
            "X-Accel-Buffering: no\r\n\r\n"
        ).encode("ascii")
        writer.write(header)
        writer.write(_format_sse("tick", self._player_payload()))
        writer.write(_format_sse("scene", self.timeline.scene_at(self.mpv.position, self.high_water_sec)))
        queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue(maxsize=64)
        self._sse_clients.add(queue)
        await asyncio.wait_for(writer.drain(), timeout=5.0)

        eof_task: asyncio.Task[bytes] = asyncio.create_task(reader.read(1))
        get_task: asyncio.Task[tuple[str, bytes]] | None = None
        try:
            while True:
                if self._stopping and queue.empty():
                    break
                get_task = asyncio.create_task(queue.get())
                done, pending = await asyncio.wait(
                    {get_task, eof_task},
                    timeout=_SSE_KEEPALIVE_SEC,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    get_task.cancel()
                    try:
                        await get_task
                    except asyncio.CancelledError:
                        pass
                    get_task = None
                    if self._stopping:
                        break
                    writer.write(b": keepalive\n\n")
                    await asyncio.wait_for(writer.drain(), timeout=5.0)
                    continue
                if eof_task in done:
                    if get_task in pending:
                        get_task.cancel()
                        try:
                            await get_task
                        except asyncio.CancelledError:
                            pass
                    get_task = None
                    break
                event, frame = get_task.result()
                get_task = None
                writer.write(frame)
                await asyncio.wait_for(writer.drain(), timeout=5.0)
                if event == "shutdown":
                    break
        except (BrokenPipeError, ConnectionResetError, TimeoutError, asyncio.CancelledError, OSError):
            pass
        finally:
            if get_task is not None and not get_task.done():
                get_task.cancel()
                try:
                    await get_task
                except asyncio.CancelledError:
                    pass
            if not eof_task.done():
                eof_task.cancel()
                try:
                    await eof_task
                except (asyncio.CancelledError, OSError):
                    pass
            self._sse_clients.discard(queue)

    async def _serve_static(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        req_path: str,
        headers: dict[str, str],
    ) -> None:
        rel = "index.html" if req_path in ("", "/") else req_path.lstrip("/")
        candidate = (self._web_root / rel).resolve()

        if not candidate.is_relative_to(self._web_root):
            await self._send_json(writer, 403, {"error": "forbidden"})
            return
        if not candidate.is_file():
            await self._send_json(writer, 404, {"error": "not found"})
            return

        st = candidate.stat()
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        is_media = candidate.parent.name in ("portraits", "locations") or candidate.name == "cover.jpg"
        cache_ctrl = "public, max-age=86400" if is_media else "no-cache"

        if headers.get("if-none-match") == etag:
            await self._send_empty(
                writer,
                304,
                extra_headers={"ETag": etag, "Cache-Control": cache_ctrl},
            )
            return

        content = b"" if method == "HEAD" else candidate.read_bytes()
        content_len = st.st_size if method == "HEAD" else len(content)
        ctype = _guess_content_type(candidate)
        resp_headers = (
            f"HTTP/1.1 200 OK\r\n"
            f"Content-Type: {ctype}\r\n"
            f"Content-Length: {content_len}\r\n"
            f"ETag: {etag}\r\n"
            f"Cache-Control: {cache_ctrl}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(resp_headers)
        if method != "HEAD":
            writer.write(content)
        await writer.drain()

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: Any,
        *,
        head_only: bool = False,
    ) -> None:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        reason = _STATUS_TEXT.get(status, "OK")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(raw)}\r\n"
            f"Cache-Control: no-store\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(header)
        if not head_only:
            writer.write(raw)
        await writer.drain()

    async def _send_empty(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        reason = _STATUS_TEXT.get(status, "OK")
        lines = [f"HTTP/1.1 {status} {reason}"]
        if extra_headers:
            for k, v in extra_headers.items():
                lines.append(f"{k}: {v}")
        lines.append("Connection: close")
        lines.append("")
        lines.append("")
        writer.write("\r\n".join(lines).encode("ascii"))
        await writer.drain()

    @staticmethod
    async def _close_writer(writer: asyncio.StreamWriter) -> None:
        try:
            writer.close()
            await writer.wait_closed()
        except OSError:
            pass


async def _run(cfg: AppConfig) -> None:
    server = CompanionServer(cfg)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, server.request_shutdown)

    try:
        await server.start()
        await server.wait_for_shutdown()
    finally:
        await server.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="karamazov-server",
        description="Brothers Karamazov spoiler-free audiobook companion server",
    )
    add_common_cli_args(parser)
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity (default: INFO)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    cfg = load_config(
        config_file=args.config,
        audiobook_m4b=args.m4b,
        epub_path=args.epub,
        host=args.host,
        port=args.port,
        mpv_socket=args.mpv_socket,
    )

    try:
        asyncio.run(_run(cfg))
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        log.error("Fatal error: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
