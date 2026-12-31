# The Brothers Karamazov — Spoiler-Free Audiobook Companion

Dark-mode, local reactive web companion for the 43-hour Penguin Classics audiobook (*David McDuff* translation, narrated by *Luke Thompson*), backed by headless `mpv` over IPC.

## Quick Start

```bash
./karamazov              # Launch server + headless mpv and open browser
./karamazov --no-open    # Start without opening a browser tab
./karamazov --status     # Check running status
./karamazov --stop       # Save position, stop mpv, exit cleanly
```

Default URL: `http://127.0.0.1:8790` (override with `--port PORT` or `KARAMAZOV_PORT`).
Closing the browser tab leaves playback running in the background so reopening reconnects seamlessly.

## Full GPU Timeline Alignment

Uses your local `dusky_granite` (`dusky_worker`) on the **NVIDIA GeForce RTX 3050 Ti Laptop GPU** via temporary scoped Vulkan/EGL manifests (zero system changes, zero `sudo`), falling back automatically to Intel Iris Xe Vulkan or CPU.

```bash
./karamazov --align                     # Full 43h alignment (resumable, ~60s anchors)
./karamazov --align --compile-only      # Recompile scene spans from cached anchors (~2s)
./karamazov --align --step 30           # Denser 30s anchor grid
```

`data/timeline.sqlite` updates atomically under WAL, so the live web UI refreshes automatically without stopping playback.

## Vim & mpv Keyboard Shortcuts

| Key | Action |
| --- | --- |
| `Space` | Play / Pause |
| `h` / `Left` | Seek `-5s` |
| `l` / `Right` | Seek `+5s` |
| `H` / `Shift+Left` | Seek `-30s` |
| `L` / `Shift+Right` | Seek `+30s` |
| `j` / `Down` | Volume `-5` (or navigate down in Atlas) |
| `k` / `Up` | Volume `+5` (or navigate up in Atlas) |
| `J` / `PgDn` | Previous chapter |
| `K` / `PgUp` | Next chapter |
| `gg` / `G` | Chapter start / end |
| `[` / `]` / `=` | Speed `-0.1×` / `+0.1×` / `1.0×` |
| `m` | Toggle mute |
| `r` / `b` | Toggle file loop / A-B loop |
| `/` or `a` | Open & search Character Atlas / Name Decoder |
| `1`–`9` | Inspect visible stage / mentioned character card |
| `t` / `p` | Toggle playhead-capped spoken text / switch 2 lines ↔ Paragraph view |
| `f` | Toggle Zen focus mode (hide top/bottom bars) |
| `c` | Toggle spoiler-masked Chapters popover |
| `?` / `Esc` | Shortcut legend / Close active overlay |

## Complete Illustrated Cast & Locations

- **44 / 44 bespoke character portraits** (`#141210` dark-mode charcoal & sepia ink etchings) in `web/portraits/`.
- **12 / 12 atmospheric widescreen locations** (`1600×900` JPG) in `web/locations/` with silky dual-buffer `950ms` backdrop cross-fades and a clickable top-bar location pill.

*(To replace or add artwork later, drop `{id}.jpg`/`.webp`/`.png` into `web/portraits/` or `web/locations/` and refresh — auto-discovered with zero code edits.)*

*(Publisher cover art `web/cover.jpg`, the `.m4b` audiobook, `.epub`, `.pdf`, `data/timeline.sqlite*`, and `data/state.sqlite*` are intentionally gitignored so only original code, character metadata, and generated portraits are backed up. On a fresh clone, optionally copy your audiobook cover to `web/cover.jpg` and run `./karamazov --align`.)*

## Spoiler-Free Guarantee

- `data/characters.json` contains **only** the 44 spoiler-free entries from the Character Atlas PDF (late-book officials intentionally omitted).
- EPUB alignment strictly whitelists Dostoyevsky's narrative files (excluding introduction, chronology, notes, and footnotes).
- Chapter titles beyond your furthest listened timestamp (`high_water_sec`) are masked server-side; use **Reset lock to now** in the Chapters popover after an accidental scrub.
- Line Peek (`t`) is off by default and strictly capped at `start_sec <= current_playhead`.
