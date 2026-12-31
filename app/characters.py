"""Spoiler-free Character Atlas registry with dynamic portrait discovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

PORTRAIT_EXTS: tuple[str, ...] = (".webp", ".jpg", ".jpeg", ".png")
_EXT_PRIORITY: frozendict[str, int] = frozendict(
    {ext: idx for idx, ext in enumerate(PORTRAIT_EXTS)}
)


def _freeze_value(value: Any) -> Any:
    if isinstance(value, dict):
        return frozendict({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_value(item) for item in value)
    return value


def _scan_portraits(portraits_dir: Path) -> frozendict[str, str]:
    """Scan web/portraits/ and map stem -> best filename by extension preference."""
    if not portraits_dir.is_dir():
        return frozendict()

    found: dict[str, tuple[int, str]] = {}
    try:
        with os.scandir(portraits_dir) as entries:
            for entry in entries:
                if not entry.is_file():
                    continue
                stem, ext = os.path.splitext(entry.name)
                ext_low = ext.lower()
                prio = _EXT_PRIORITY.get(ext_low)
                if prio is None:
                    continue
                prev = found.get(stem)
                if prev is None or prio < prev[0]:
                    found[stem] = (prio, entry.name)
    except OSError:
        return frozendict()

    return frozendict({stem: filename for stem, (_, filename) in found.items()})


class CharacterRegistry:
    """Immutable-view registry backed strictly by the 44 spoiler-free entries in characters.json."""

    __slots__ = (
        "_characters_path",
        "_portraits_dir",
        "_raw_characters",
        "_portrait_map",
        "meta",
        "circles",
        "circles_by_id",
        "lookalikes",
        "lookalikes_by_id",
        "naming_rules",
        "characters",
        "by_id",
        "valid_ids",
        "all_aliases",
        "_raw_relationships",
    )

    def __init__(self, characters_path: Path, portraits_dir: Path) -> None:
        self._characters_path = characters_path
        self._portraits_dir = portraits_dir

        with characters_path.open("r", encoding="utf-8") as fh:
            raw: dict[str, Any] = json.load(fh)

        self.meta: frozendict[str, Any] = _freeze_value(raw.get("meta", {}))
        self.circles: tuple[frozendict[str, Any], ...] = tuple(
            _freeze_value(c) for c in raw.get("circles", ())
        )
        self.circles_by_id: frozendict[str, frozendict[str, Any]] = frozendict(
            {c["id"]: c for c in self.circles}
        )
        self.lookalikes: tuple[frozendict[str, Any], ...] = tuple(
            _freeze_value(g) for g in raw.get("lookalikes", ())
        )
        self.lookalikes_by_id: frozendict[str, frozendict[str, Any]] = frozendict(
            {g["id"]: g for g in self.lookalikes}
        )
        self.naming_rules: tuple[frozendict[str, Any], ...] = tuple(
            _freeze_value(r) for r in raw.get("naming_rules", ())
        )

        self._raw_characters: tuple[frozendict[str, Any], ...] = tuple(
            _freeze_value(ch) for ch in raw.get("characters", ())
        )
        self._portrait_map: frozendict[str, str] = frozendict()
        self.characters: tuple[frozendict[str, Any], ...] = ()
        self.by_id: frozendict[str, frozendict[str, Any]] = frozendict()
        self.valid_ids: frozenset[str] = frozenset(ch["id"] for ch in self._raw_characters)
        self.all_aliases: frozendict[str, tuple[str, ...]] = self._build_alias_map()
        self._raw_relationships: tuple[frozendict[str, Any], ...] = self._parse_relationships(
            raw.get("relationships", ())
        )

        self.refresh_portraits(force=True)

    def _parse_relationships(self, raw_rels: Any) -> tuple[frozendict[str, Any], ...]:
        """Parse optional time-gated relationship edges (sorted ascending by from_sec)."""
        if not isinstance(raw_rels, list):
            return ()
        out: list[frozendict[str, Any]] = []
        for item in raw_rels:
            if not isinstance(item, dict):
                continue
            a = item.get("a")
            b = item.get("b")
            if a not in self.valid_ids or b not in self.valid_ids or a == b:
                continue
            kind = str(item.get("kind") or "social").strip().lower()
            raw_stages = item.get("stages")
            if not isinstance(raw_stages, list) or not raw_stages:
                continue
            stages = sorted(
                (
                    frozendict(
                        {
                            "from_sec": max(0.0, float(st.get("from_sec", 0.0))),
                            "a_to_b": str(st.get("a_to_b") or ""),
                            "b_to_a": str(st.get("b_to_a") or ""),
                            "label": str(st.get("label") or ""),
                            "context": str(st.get("context") or ""),
                        }
                    )
                    for st in raw_stages
                    if isinstance(st, dict)
                ),
                key=lambda s: s["from_sec"],
            )
            if stages:
                out.append(frozendict({"a": a, "b": b, "kind": kind, "stages": tuple(stages)}))
        return tuple(out)

    def active_relationships(self, high_water_sec: float = 0.0) -> tuple[frozendict[str, Any], ...]:
        """Return only the latest unlocked stage (from_sec <= high_water_sec) per edge — zero spoilers."""
        hw = max(0.0, float(high_water_sec))
        active: list[frozendict[str, Any]] = []
        for edge in self._raw_relationships:
            unlocked = None
            for st in edge["stages"]:
                if st["from_sec"] <= hw:
                    unlocked = st
                else:
                    break
            if unlocked is not None:
                active.append(
                    frozendict(
                        {
                            "a": edge["a"],
                            "b": edge["b"],
                            "kind": edge["kind"],
                            "from_sec": unlocked["from_sec"],
                            "a_to_b": unlocked["a_to_b"],
                            "b_to_a": unlocked["b_to_a"],
                            "label": unlocked["label"],
                            "context": unlocked["context"],
                        }
                    )
                )
        return tuple(active)

    def relationships_signature(self, high_water_sec: float = 0.0) -> tuple[tuple[str, str, float], ...]:
        """Lightweight signature used to push SSE updates only when a relationship stage evolves."""
        hw = max(0.0, float(high_water_sec))
        sig: list[tuple[str, str, float]] = []
        for edge in self._raw_relationships:
            from_sec = -1.0
            for st in edge["stages"]:
                if st["from_sec"] <= hw:
                    from_sec = st["from_sec"]
                else:
                    break
            if from_sec >= 0.0:
                sig.append((edge["a"], edge["b"], from_sec))
        return tuple(sig)

    def _build_alias_map(self) -> frozendict[str, tuple[str, ...]]:
        """Collect deduplicated searchable aliases per character using Python 3.15 unpacking."""
        alias_map: dict[str, tuple[str, ...]] = {}
        for ch in self._raw_characters:
            match = ch.get("match") or frozendict()
            groups: tuple[tuple[str, ...], ...] = (
                (ch["display_name"], ch["short_name"]),
                (ch["patronymic"],) if ch.get("patronymic") else (),
                tuple(ch.get("nicknames") or ()),
                tuple(ch.get("variants") or ()),
                tuple(match.get("strong") or ()),
                tuple(match.get("first") or ()),
                tuple(match.get("titles") or ()),
            )
            flattened = [*group for group in groups]
            deduped = tuple(dict.fromkeys(s.strip() for s in flattened if s and s.strip()))
            alias_map[ch["id"]] = deduped
        return frozendict(alias_map)

    def refresh_portraits(self, *, force: bool = False) -> bool:
        """Rescan web/portraits/ so newly dropped images activate with zero restart or JSON edit."""
        scanned = _scan_portraits(self._portraits_dir)
        if not force and scanned == self._portrait_map:
            return False

        self._portrait_map = scanned
        updated: list[frozendict[str, Any]] = []
        for ch in self._raw_characters:
            cid = ch["id"]
            filename: str | None = scanned.get(cid)
            if filename is None:
                declared = ch.get("portrait")
                if isinstance(declared, str) and declared:
                    candidate = self._portraits_dir / Path(declared).name
                    if candidate.is_file():
                        filename = candidate.name

            circle_meta = self.circles_by_id.get(ch["circle"], frozendict())
            enriched = ch | {
                "portrait": filename,
                "portrait_url": f"/portraits/{filename}" if filename else None,
                "circle_name": circle_meta.get("name", ch["circle"]),
                "circle_short": circle_meta.get("short", ch["circle"]),
                "circle_color": circle_meta.get("color", "#7e828c"),
            }
            updated.append(enriched)

        self.characters = tuple(updated)
        self.by_id = frozendict({ch["id"]: ch for ch in self.characters})
        return True

    def portrait_count(self) -> int:
        return sum(1 for ch in self.characters if ch.get("portrait_url"))

    def to_bootstrap_payload(self, high_water_sec: float = 0.0) -> dict[str, Any]:
        """Serialize registry for /api/bootstrap (frozendict encodes natively in Python 3.15)."""
        return {
            "meta": self.meta,
            "circles": self.circles,
            "lookalikes": self.lookalikes,
            "naming_rules": self.naming_rules,
            "characters": self.characters,
            "relationships": self.active_relationships(high_water_sec),
            "portrait_count": self.portrait_count(),
            "total_characters": len(self.characters),
        }
