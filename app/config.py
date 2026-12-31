"""Runtime path discovery and configuration resolution for the companion app."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any

lazy import argparse
lazy import shutil


@dataclass(frozen=True, slots=True)
class AppConfig:
    project_dir: Path
    data_dir: Path
    web_dir: Path
    portraits_dir: Path
    characters_json: Path
    timeline_db: Path
    state_db: Path
    audiobook_m4b: Path | None
    epub_path: Path | None
    mpv_bin: str
    ffprobe_bin: str
    host: str
    port: int
    mpv_socket: Path


def _default_project_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _default_mpv_socket(port: int = 8790) -> Path:
    suffix = "" if port == 8790 else f"-{port}"
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        runtime_path = Path(xdg_runtime)
        if runtime_path.is_dir() and os.access(runtime_path, os.W_OK):
            return runtime_path / f"karamazov-mpv{suffix}.sock"
    return Path(f"/tmp/karamazov-mpv-{os.getuid()}{suffix}.sock")


def _default_state_db(data_dir: Path) -> Path:
    default = data_dir / "state.sqlite"
    if default.exists():
        if os.access(default, os.W_OK) and os.access(data_dir, os.W_OK):
            return default
    elif data_dir.is_dir() and os.access(data_dir, os.W_OK):
        return default
    elif not data_dir.exists() and os.access(data_dir.parent, os.W_OK):
        return default
    xdg_state = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg_state).expanduser() if xdg_state else Path.home() / ".local" / "state"
    return (base / "karamazov" / "state.sqlite").resolve()


def _candidate_asset_dirs(project_dir: Path) -> list[Path]:
    """Build ordered, deduplicated search directories with zero hardcoded usernames."""
    home = Path.home()
    raw: list[Path] = [project_dir / "data", project_dir, project_dir.parent]
    extra_homes = [home / "Documents", home / "Audiobooks", home / "Downloads"]
    roots_to_scan: list[Path] = [project_dir.parent]
    for candidate in extra_homes:
        if candidate.is_dir():
            raw.append(candidate)
            if candidate not in roots_to_scan:
                roots_to_scan.append(candidate)

    for root in roots_to_scan:
        try:
            for entry in sorted(root.iterdir()):
                if not entry.is_dir() or entry == project_dir:
                    continue
                low = entry.name.lower()
                if "karamazov" in low or "dostoyevsky" in low or "dostoevsky" in low:
                    raw.append(entry)
        except OSError:
            continue

    seen: set[Path] = set()
    unique: list[Path] = []
    for path in raw:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved not in seen and resolved.is_dir():
            seen.add(resolved)
            unique.append(resolved)
    return unique


def _discover_file(
    dirs: list[Path],
    suffix: str,
    prefer_terms: tuple[str, ...] = (),
) -> Path | None:
    """Find the best matching file by extension across candidate directories."""
    matches: list[tuple[int, Path]] = []
    for dir_idx, directory in enumerate(dirs):
        try:
            for entry in sorted(directory.iterdir()):
                if entry.is_file() and entry.suffix.lower() == suffix:
                    matches.append((dir_idx, entry))
        except OSError:
            continue

    if not matches:
        return None
    if not prefer_terms:
        return matches[0][1]

    def _score(item: tuple[int, Path]) -> tuple[int, int, int]:
        dir_idx, path = item
        low = path.name.lower()
        hits = sum(1 for term in prefer_terms if term in low)
        return (hits, -dir_idx, len(path.name))

    return max(matches, key=_score)[1]


def _read_json_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {}
    try:
        with config_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _resolve_path(
    cli_val: str | None,
    env_key: str,
    cfg: dict[str, Any],
    cfg_key: str,
    fallback: Path | None,
) -> Path | None:
    for raw in (cli_val, os.environ.get(env_key), cfg.get(cfg_key)):
        if raw is not None:
            cleaned = str(raw).strip()
            if cleaned:
                return Path(cleaned).expanduser().resolve()
    return fallback


def _resolve_str(
    cli_val: str | None,
    env_key: str,
    cfg: dict[str, Any],
    cfg_key: str,
    default: str,
) -> str:
    for raw in (cli_val, os.environ.get(env_key), cfg.get(cfg_key)):
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    return default


def _resolve_int(
    cli_val: int | None,
    env_key: str,
    cfg: dict[str, Any],
    cfg_key: str,
    default: int,
    *,
    min_val: int = 1,
    max_val: int = 65535,
) -> int:
    val: int | None = None
    if cli_val is not None:
        if isinstance(cli_val, bool):
            raise ValueError(f"{cfg_key} must be an integer, not bool")
        val = int(cli_val)
    else:
        env_raw = os.environ.get(env_key)
        if env_raw and env_raw.strip():
            val = int(env_raw.strip())
        else:
            cfg_raw = cfg.get(cfg_key)
            if cfg_raw is not None and not isinstance(cfg_raw, bool):
                val = int(cfg_raw)
    if val is None:
        return default
    if not (min_val <= val <= max_val):
        raise ValueError(f"{cfg_key} out of range ({min_val}..{max_val}): {val}")
    return val


def load_config(
    *,
    project_dir: Path | None = None,
    config_file: str | Path | None = None,
    audiobook_m4b: str | None = None,
    epub_path: str | None = None,
    host: str | None = None,
    port: int | None = None,
    mpv_socket: str | None = None,
) -> AppConfig:
    """Resolve configuration via precedence: CLI -> KARAMAZOV_* env -> config.json -> discovery."""
    root = (project_dir or _default_project_dir()).resolve()
    data_dir = root / "data"
    web_dir = root / "web"
    portraits_dir = web_dir / "portraits"

    cfg_path_raw = config_file or os.environ.get("KARAMAZOV_CONFIG")
    cfg_path = Path(cfg_path_raw).expanduser().resolve() if cfg_path_raw else data_dir / "config.json"
    cfg = _read_json_config(cfg_path)

    asset_dirs = _candidate_asset_dirs(root)
    resolved_port = _resolve_int(port, "KARAMAZOV_PORT", cfg, "port", 8790)

    m4b = _resolve_path(
        audiobook_m4b,
        "KARAMAZOV_M4B",
        cfg,
        "audiobook_m4b",
        _discover_file(asset_dirs, ".m4b", ("karamazov", "penguin")),
    )
    epub = _resolve_path(
        epub_path,
        "KARAMAZOV_EPUB",
        cfg,
        "epub_path",
        _discover_file(asset_dirs, ".epub", ("karamazov", "mcduff", "penguin")),
    )
    sock = _resolve_path(
        mpv_socket,
        "KARAMAZOV_MPV_SOCKET",
        cfg,
        "mpv_socket",
        _default_mpv_socket(resolved_port),
    )
    assert sock is not None

    state_db = _resolve_path(
        None,
        "KARAMAZOV_STATE_DB",
        cfg,
        "state_db",
        _default_state_db(data_dir),
    )
    assert state_db is not None

    return AppConfig(
        project_dir=root,
        data_dir=data_dir,
        web_dir=web_dir,
        portraits_dir=portraits_dir,
        characters_json=data_dir / "characters.json",
        timeline_db=data_dir / "timeline.sqlite",
        state_db=state_db,
        audiobook_m4b=m4b,
        epub_path=epub,
        mpv_bin=_resolve_str(None, "KARAMAZOV_MPV_BIN", cfg, "mpv_bin", "mpv"),
        ffprobe_bin=_resolve_str(None, "KARAMAZOV_FFPROBE_BIN", cfg, "ffprobe_bin", "ffprobe"),
        host=_resolve_str(host, "KARAMAZOV_HOST", cfg, "host", "127.0.0.1"),
        port=resolved_port,
        mpv_socket=sock,
    )


def resolve_executable(name_or_path: str) -> str | None:
    """Resolve an executable from PATH or explicit filesystem path."""
    path = Path(name_or_path).expanduser()
    if path.is_file() and os.access(path, os.X_OK):
        return str(path.resolve())
    return shutil.which(name_or_path)


def add_common_cli_args(parser: argparse.ArgumentParser) -> None:
    """Attach standard runtime override flags to a CLI parser."""
    parser.add_argument("--config", default=None, help="Path to optional config.json")
    parser.add_argument("--m4b", default=None, help="Path to audiobook .m4b file")
    parser.add_argument("--epub", default=None, help="Path to matching David McDuff .epub file")
    parser.add_argument("--host", default=None, help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="HTTP port (default: 8790)")
    parser.add_argument("--mpv-socket", default=None, help="Dedicated mpv Unix IPC socket path")
