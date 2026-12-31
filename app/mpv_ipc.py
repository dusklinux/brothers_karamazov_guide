"""Async Unix-socket JSON IPC controller and process supervisor for mpv v0.42+."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

type EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]

_OBSERVED_PROPS: tuple[tuple[int, str], ...] = (
    (1, "time-pos"),
    (2, "pause"),
    (3, "volume"),
    (4, "mute"),
    (5, "speed"),
    (6, "duration"),
    (7, "eof-reached"),
    (8, "loop-file"),
    (9, "ab-loop-a"),
    (10, "ab-loop-b"),
)

_BACKOFF_STEPS: tuple[float, ...] = (0.5, 2.0, 5.0)


class MpvController:
    """Supervises an isolated headless mpv instance and streams coalesced IPC events."""

    def __init__(
        self,
        *,
        mpv_bin: str,
        socket_path: Path,
        media_path: Path,
        initial_pos: float,
        initial_volume: float,
        initial_speed: float,
        initial_mute: bool,
        initial_trim_silence: bool = False,
        fallback_duration: float = 0.0,
        on_event: EventCallback | None = None,
    ) -> None:
        self._mpv_bin = mpv_bin
        self._socket_path = socket_path
        self._media_path = media_path
        self._on_event = on_event

        # Live player state (clamp initial_pos against fallback duration)
        safe_pos = max(0.0, float(initial_pos))
        if fallback_duration > 0.5:
            safe_pos = min(safe_pos, fallback_duration - 0.5)
        self.position: float = safe_pos
        self.duration: float = max(0.0, fallback_duration)
        self.paused: bool = True
        self.volume: float = max(0.0, min(150.0, initial_volume))
        self.mute: bool = bool(initial_mute)
        self.speed: float = max(0.5, min(2.5, initial_speed))
        self.trim_silence: bool = bool(initial_trim_silence)
        self.loop_file: bool = False
        self.ab_loop_a: float | None = None
        self.ab_loop_b: float | None = None
        self.file_loaded: bool = False

        # Runtime handles
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._seek_ignore_until: float = 0.0
        self._seek_seq: int = 0
        self._in_flight_seeks: int = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_req_id: int = 1
        self._write_lock = asyncio.Lock()
        self._shutting_down: bool = False

        # 4 Hz time-pos coalescing
        self._last_tick_emit: float = 0.0
        self._trailing_tick_task: asyncio.Task[None] | None = None

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def snapshot(self) -> dict[str, Any]:
        return {
            "position": round(self.position, 3),
            "duration": round(self.duration, 3),
            "paused": self.paused,
            "volume": round(self.volume, 1),
            "mute": self.mute,
            "speed": round(self.speed, 2),
            "trim_silence": self.trim_silence,
            "loop_file": self.loop_file,
            "ab_loop_a": round(self.ab_loop_a, 3) if self.ab_loop_a is not None else None,
            "ab_loop_b": round(self.ab_loop_b, 3) if self.ab_loop_b is not None else None,
            "mpv_alive": self.is_alive,
            "file_loaded": self.file_loaded,
        }

    async def start(self) -> None:
        self._shutting_down = False
        await self._launch_and_connect(start_pos=self.position)
        self._supervisor_task = asyncio.create_task(
            self._supervisor_loop(), name="mpv-supervisor"
        )

    def _build_args(self, start_pos: float) -> list[str]:
        args = [
            self._mpv_bin,
            "--no-video",
            "--force-window=no",
            "--idle=yes",
            "--keep-open=yes",
            "--no-save-position-on-quit",
            "--no-resume-playback",
            "--input-terminal=no",
            "--msg-level=all=warn",
            "--pause=yes",
            f"--volume={self.volume:.1f}",
            f"--speed={self.speed:.2f}",
            f"--mute={'yes' if self.mute else 'no'}",
            f"--script-opts-append=dusky_silence-enabled={'yes' if self.trim_silence else 'no'}",
            f"--input-ipc-server={self._socket_path}",
        ]
        if self.loop_file:
            args.append("--loop-file=inf")
        if self.ab_loop_a is not None:
            args.append(f"--ab-loop-a={self.ab_loop_a:.3f}")
        if self.ab_loop_b is not None:
            args.append(f"--ab-loop-b={self.ab_loop_b:.3f}")
        if start_pos > 0.1:
            args.append(f"--start={start_pos:.3f}")
        args.append(str(self._media_path))
        return args

    async def _launch_and_connect(self, *, start_pos: float) -> None:
        self.file_loaded = False
        self.paused = True
        self._cleanup_socket_file()
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)

        args = self._build_args(start_pos)
        log.info("Launching mpv headless on %s (start=%.2fs)", self._socket_path, start_pos)
        self._proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            # Wait for mpv to create the Unix IPC socket (max 5s).
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 5.0
            while loop.time() < deadline:
                if self._proc.returncode is not None:
                    err = ""
                    if self._proc.stderr is not None:
                        raw = await self._proc.stderr.read()
                        err = raw.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"mpv exited early (code {self._proc.returncode}): {err}")
                if self._socket_path.exists():
                    try:
                        self._reader, self._writer = await asyncio.open_unix_connection(
                            str(self._socket_path)
                        )
                        break
                    except OSError:
                        pass
                await asyncio.sleep(0.025)
            else:
                raise TimeoutError(f"Timed out waiting for mpv IPC socket at {self._socket_path}")

            if self._proc.stderr is not None:
                self._stderr_task = asyncio.create_task(
                    self._drain_stderr(self._proc.stderr), name="mpv-stderr"
                )
            await self._subscribe_properties()
        except Exception:
            await self._close_stream()
            await self._reap_proc()
            self._cleanup_socket_file()
            raise

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while line := await stream.readline():
                msg = line.decode("utf-8", errors="replace").strip()
                if msg:
                    log.debug("mpv stderr: %s", msg)
        except (asyncio.CancelledError, OSError):
            return

    async def _subscribe_properties(self) -> None:
        for prop_id, prop_name in _OBSERVED_PROPS:
            await self._send_raw({"command": ["observe_property", prop_id, prop_name]})

    async def _reap_proc(self, *, wait_first: float = 0.0) -> None:
        if self._proc is None:
            return
        if self._proc.returncode is None and wait_first > 0.0:
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=wait_first)
            except TimeoutError:
                pass
        if self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=1.5)
            except TimeoutError:
                self._proc.kill()
                await self._proc.wait()

    async def _supervisor_loop(self) -> None:
        attempt = 0
        while not self._shutting_down:
            if self._reader is not None:
                try:
                    await self._read_ipc_loop()
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    if not self._shutting_down:
                        log.warning("mpv IPC reader stopped: %s", exc)

            self._fail_pending("mpv disconnected")
            await self._close_stream()

            if self._shutting_down:
                return

            await self._reap_proc(wait_first=1.5)

            delay = _BACKOFF_STEPS[min(attempt, len(_BACKOFF_STEPS) - 1)]
            attempt += 1
            log.warning(
                "mpv exited unexpectedly; restarting paused at %.2fs in %.1fs",
                self.position,
                delay,
            )
            await asyncio.sleep(delay)

            if self._shutting_down:
                return
            try:
                await self._launch_and_connect(start_pos=self.position)
                attempt = 0
                await self._emit("status", {"level": "warn", "message": "mpv restarted; playback paused."})
                await self._emit("discrete", self.snapshot())
            except Exception as exc:
                log.error("mpv restart failed: %s", exc)

    async def _read_ipc_loop(self) -> None:
        assert self._reader is not None
        while not self._shutting_down:
            line = await self._reader.readline()
            if not line:
                return
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue

            if not isinstance(msg, dict):
                continue

            req_id = msg.get("request_id")
            if isinstance(req_id, int) and req_id in self._pending:
                fut = self._pending.pop(req_id)
                if not fut.done():
                    fut.set_result(msg)
                continue

            event = msg.get("event")
            if event == "property-change":
                await self._handle_property_change(msg.get("name"), msg.get("data"))
            elif event == "file-loaded":
                self.file_loaded = True
                await self._emit("discrete", self.snapshot())
            elif event in ("seek", "playback-restart"):
                if event == "playback-restart":
                    if self._in_flight_seeks == 0:
                        self._seek_ignore_until = 0.0
                    self.file_loaded = True
                await self._emit("discrete", self.snapshot())
            elif event == "end-file":
                reason = msg.get("reason")
                if reason == "eof":
                    self.paused = True
                    await self._emit("discrete", self.snapshot())

    async def _handle_property_change(self, name: Any, data: Any) -> None:
        if name == "time-pos":
            if data is None:
                return
            val = max(0.0, float(data))
            if not self.file_loaded:
                # Pre-load guard: ignore spurious near-zero ticks before mpv finishes seeking to --start.
                if val < 0.5 and self.position > 1.0:
                    return
                self.file_loaded = True
            if asyncio.get_running_loop().time() < self._seek_ignore_until:
                return
            self.position = val
            await self._schedule_tick_emit()
            return

        if name == "duration":
            if data is not None and float(data) > 0.0:
                self.duration = float(data)
                await self._emit("discrete", self.snapshot())
            return

        if name == "pause" and isinstance(data, bool):
            self.paused = data
            await self._emit("discrete", self.snapshot())
            return

        if name == "volume" and data is not None:
            self.volume = max(0.0, min(150.0, float(data)))
            await self._emit("discrete", self.snapshot())
            return

        if name == "mute" and isinstance(data, bool):
            self.mute = data
            await self._emit("discrete", self.snapshot())
            return

        if name == "speed" and data is not None:
            self.speed = max(0.5, min(2.5, float(data)))
            await self._emit("discrete", self.snapshot())
            return

        if name == "eof-reached":
            if data is True and not self.paused:
                self.paused = True
                await self._emit("discrete", self.snapshot())
            return

        if name == "loop-file":
            self.loop_file = data in (True, "inf", "force")
            await self._emit("discrete", self.snapshot())
            return

        if name == "ab-loop-a":
            self.ab_loop_a = (
                float(data)
                if isinstance(data, (int, float)) and not isinstance(data, bool)
                else None
            )
            await self._emit("discrete", self.snapshot())
            return

        if name == "ab-loop-b":
            self.ab_loop_b = (
                float(data)
                if isinstance(data, (int, float)) and not isinstance(data, bool)
                else None
            )
            await self._emit("discrete", self.snapshot())
            return

    async def _schedule_tick_emit(self) -> None:
        now = asyncio.get_running_loop().time()
        elapsed = now - self._last_tick_emit
        if elapsed >= 0.25:
            self._last_tick_emit = now
            if self._trailing_tick_task is not None and not self._trailing_tick_task.done():
                self._trailing_tick_task.cancel()
            await self._emit("tick", self.snapshot())
        elif self._trailing_tick_task is None or self._trailing_tick_task.done():
            delay = max(0.02, 0.25 - elapsed)
            self._trailing_tick_task = asyncio.create_task(self._emit_trailing_tick(delay))

    async def _emit_trailing_tick(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            self._last_tick_emit = asyncio.get_running_loop().time()
            await self._emit("tick", self.snapshot())
        except asyncio.CancelledError:
            return

    async def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            try:
                await self._on_event(kind, payload)
            except Exception as exc:
                log.debug("Event callback error (%s): %s", kind, exc)

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        if self._writer is None:
            raise ConnectionError("mpv IPC stream is not connected")
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self._writer.write(encoded)
            await self._writer.drain()

    async def command(self, *args: Any, timeout: float = 2.0) -> dict[str, Any]:
        req_id = self._next_req_id
        self._next_req_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._send_raw({"command": list(args), "request_id": req_id})
            reply = await asyncio.wait_for(fut, timeout=timeout)
            err = reply.get("error")
            if err is not None and err != "success":
                raise RuntimeError(f"mpv command {args[0]!r} failed: {err}")
            return reply
        except Exception:
            self._pending.pop(req_id, None)
            raise

    def clamp_position(self, target_sec: float) -> float:
        upper = max(0.0, self.duration - 0.5) if self.duration > 0.5 else max(0.0, target_sec)
        return max(0.0, min(float(target_sec), upper))

    async def toggle_pause(self) -> dict[str, Any]:
        target = not self.paused
        await self.command("set_property", "pause", target)
        self.paused = target
        return self.snapshot()

    async def set_pause(self, paused: bool) -> dict[str, Any]:
        target = bool(paused)
        await self.command("set_property", "pause", target)
        self.paused = target
        return self.snapshot()

    async def seek_abs(self, target_sec: float) -> dict[str, Any]:
        clamped = self.clamp_position(target_sec)
        self._seek_seq += 1
        seq = self._seek_seq
        prev_pos = self.position
        prev_ignore = self._seek_ignore_until
        self.position = clamped
        self._seek_ignore_until = asyncio.get_running_loop().time() + 0.35
        self._in_flight_seeks += 1
        try:
            await self.command("seek", clamped, "absolute", "exact")
        except Exception:
            if self._seek_seq == seq:
                self.position = prev_pos
                self._seek_ignore_until = prev_ignore
            raise
        finally:
            self._in_flight_seeks = max(0, self._in_flight_seeks - 1)
        return self.snapshot()

    async def seek_rel(self, delta_sec: float) -> dict[str, Any]:
        return await self.seek_abs(self.position + float(delta_sec))

    async def set_volume(self, volume: float) -> dict[str, Any]:
        clamped = max(0.0, min(150.0, float(volume)))
        await self.command("set_property", "volume", clamped)
        self.volume = clamped
        return self.snapshot()

    async def volume_rel(self, delta: float) -> dict[str, Any]:
        return await self.set_volume(self.volume + float(delta))

    async def toggle_mute(self) -> dict[str, Any]:
        target = not self.mute
        await self.command("set_property", "mute", target)
        self.mute = target
        return self.snapshot()

    async def set_speed(self, speed: float) -> dict[str, Any]:
        clamped = round(max(0.5, min(2.5, float(speed))), 2)
        await self.command("set_property", "speed", clamped)
        self.speed = clamped
        return self.snapshot()

    async def toggle_loop(self) -> dict[str, Any]:
        next_loop = not self.loop_file
        await self.command("set_property", "loop-file", "inf" if next_loop else "no")
        self.loop_file = next_loop
        return self.snapshot()

    async def set_trim_silence(self, enabled: bool) -> dict[str, Any]:
        target = bool(enabled)
        try:
            await self.command("change-list", "script-opts", "remove", "dusky_silence-enabled")
        except RuntimeError:
            pass
        await self.command(
            "change-list",
            "script-opts",
            "append",
            f"dusky_silence-enabled={'yes' if target else 'no'}",
        )
        self.trim_silence = target
        return self.snapshot()

    async def toggle_trim_silence(self) -> dict[str, Any]:
        return await self.set_trim_silence(not self.trim_silence)

    async def ab_loop(self) -> dict[str, Any]:
        await self.command("ab-loop")
        return self.snapshot()

    def _fail_pending(self, reason: str) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError(reason))
        self._pending.clear()

    async def _close_stream(self) -> None:
        if self._trailing_tick_task is not None:
            if not self._trailing_tick_task.done():
                self._trailing_tick_task.cancel()
            try:
                await self._trailing_tick_task
            except asyncio.CancelledError:
                pass
            self._trailing_tick_task = None
        if self._stderr_task is not None and not self._stderr_task.done():
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass
        self._stderr_task = None
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except OSError:
                pass
        self._writer = None
        self._reader = None

    def _cleanup_socket_file(self) -> None:
        try:
            if self._socket_path.exists() or self._socket_path.is_socket():
                self._socket_path.unlink()
        except OSError:
            pass

    async def shutdown(self) -> None:
        """Gracefully stop mpv, reap the child process, and unlink our dedicated IPC socket."""
        if self._shutting_down:
            return
        self._shutting_down = True

        if self._trailing_tick_task is not None:
            if not self._trailing_tick_task.done():
                self._trailing_tick_task.cancel()
            try:
                await self._trailing_tick_task
            except asyncio.CancelledError:
                pass
            self._trailing_tick_task = None

        if self._writer is not None:
            try:
                await asyncio.wait_for(self._send_raw({"command": ["quit"]}), timeout=0.8)
            except Exception:
                pass

        if self._supervisor_task is not None:
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except asyncio.CancelledError:
                pass

        self._fail_pending("shutdown")
        await self._close_stream()

        await self._reap_proc(wait_first=2.0)

        self._cleanup_socket_file()
