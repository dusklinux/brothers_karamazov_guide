/**
 * Main controller: bootstrap, transport dock, chapter-ticked scrubber,
 * spoiler-masked Chapter Picker, slide-over Atlas + fuzzy decoder,
 * and full Vim + mpv keybindings.
 */

import {
  state,
  bootstrap,
  control,
  fetchPeek,
  savePrefs,
  resetHighWater,
  shutdownApp,
  effectivePosition,
  queueSeekAbsolute,
  queueSeekRelative,
  connectEvents,
} from "./api.js";
import {
  renderStage,
  renderStageRelations,
  selectStageRelation,
  renderCharacterModal,
  renderLookalikeModal,
  renderLocationModal,
  renderPeek,
  clearCardCache,
  resetPeekSig,
  startBackgroundPreload,
  createAvatarMarkup,
  escapeHtml,
} from "./stage.js";

let visibleOrder = [];
const PLAY_SVG = `<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor" aria-hidden="true"><path d="M7.5 5.2v13.6a.9.9 0 0 0 1.38.76l10.6-6.8a.9.9 0 0 0 0-1.52l-10.6-6.8A.9.9 0 0 0 7.5 5.2z"/></svg>`;
const PAUSE_SVG = `<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor" aria-hidden="true"><rect x="6.5" y="5" width="4" height="14" rx="1"/><rect x="13.5" y="5" width="4" height="14" rx="1"/></svg>`;
let lastPlayIconPaused = null;
let toastTimer = null;
let peekInFlight = false;
let peekPendingRefresh = false;
let peekLeadSec = 0.0;
let peekLatestStart = null;
let peekNextStart = null;
let lastPausedState = true;
let lastSpeedState = 1.0;
let lastStageSceneKey = "";
let lastGTap = 0;
let atlasTab = "all";
let atlasSelectedIdx = 0;
let atlasVisibleIds = [];
let mapFocusId = "alexei";
let mapLocked = false;
let mapHoverId = null;
let mapKindFilter = "all";
let mapCircleFilter = "all";
let mapScopeScene = false;
let openMapDropdown = null;
let isDraggingScrubber = false;
let scrubPreviewSec = null;
let ignoreHoverUntil = 0;
let isDraggingVol = false;
let volTimer = null;
let pendingVol = null;
let quizOrder = [];
let quizIdx = 0;
let quizRevealed = false;
let quizDir = 0; // 0 = Portrait -> Name, 1 = Name/Nickname -> Portrait
let quizOnlyUnmastered = false;
let quizMastery = {};
try { quizMastery = JSON.parse(localStorage.getItem("bk_quiz_mastery") || "{}") || {}; } catch { quizMastery = {}; }
const VALID_PALETTES = new Set(["ember", "woodland", "ocean"]);

const $ = (id) => document.getElementById(id);

function fmtClock(sec) {
  const s = Math.max(0, Math.floor(Number(sec || 0)));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
}

function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => el.classList.add("hidden"), 1150);
}

/* --------------------------------------------------------------------------
   Header, Scrubber & Transport
   -------------------------------------------------------------------------- */

function updateHeader() {
  $("header-book").textContent = state.scene.book_label || "The Brothers Karamazov";
  $("header-chapter").textContent = state.scene.chapter_label || "Loading…";
  $("btn-chapters-label").textContent = state.scene.chapter_label || "Chapters";

  const locPill = $("location-pill");
  if (state.scene.location_label && Object.keys(state.locations || {}).length) {
    locPill.classList.remove("hidden");
    locPill.textContent = state.scene.location_label;
  } else {
    locPill.classList.add("hidden");
  }

  const pill = $("coverage-pill");
  const cov = state.coverage || {};
  if (cov.aligned) {
    pill.classList.remove("hidden");
    pill.classList.add("is-aligned");
    const hrs = ((cov.coverage_end_sec || 0) / 3600).toFixed(1);
    pill.textContent = `Synced ${hrs}h · ${cov.accepted_anchors || 0} anchors`;
  } else {
    pill.classList.remove("hidden");
    pill.classList.remove("is-aligned");
    pill.textContent = "Atlas Ready · Tracks Mode";
  }
}

function renderScrubberTicks() {
  const ticksEl = $("scrubber-ticks");
  const dur = Number(state.player.duration || state.coverage.duration_sec || 0);
  if (!dur || !state.chapters.length) {
    ticksEl.innerHTML = "";
    return;
  }
  const seenBooks = new Set();
  const frag = document.createDocumentFragment();
  for (const ch of state.chapters) {
    if (ch.start_sec <= 0) continue;
    const pct = Math.min(100, (ch.start_sec / dur) * 100);
    const tick = document.createElement("div");
    const isBook = ch.book_idx > 0 && !seenBooks.has(ch.book_idx);
    if (isBook) seenBooks.add(ch.book_idx);
    tick.className = `scrubber-tick${isBook ? " is-book" : ""}`;
    tick.style.left = `${pct.toFixed(3)}%`;
    frag.appendChild(tick);
  }
  ticksEl.replaceChildren(frag);
}

function updateTransport(p = state.player) {
  const pos = isDraggingScrubber && scrubPreviewSec !== null ? scrubPreviewSec : effectivePosition();
  const dur = Math.max(0, Number(p.duration || state.coverage.duration_sec || 0));
  const hw = Math.max(0, Number(p.high_water_sec || 0));
  const pct = dur > 0 ? Math.min(100, (pos / dur) * 100) : 0;
  const hwPct = dur > 0 ? Math.min(100, (hw / dur) * 100) : 0;
  const covPct = dur > 0 && state.coverage.aligned ? Math.min(100, ((state.coverage.coverage_end_sec || 0) / dur) * 100) : 0;

  $("time-elapsed").textContent = fmtClock(pos);
  const spd = Math.max(0.25, Number(p.speed || 1));
  const rawRem = Math.max(0, dur - pos);
  const remEl = $("time-remaining");
  remEl.textContent = `-${fmtClock(rawRem / spd)}`;
  remEl.title =
    Math.abs(spd - 1) > 0.001
      ? `Wall-clock time left at ${spd.toFixed(2)}× (raw audio left: ${fmtClock(rawRem)})`
      : "Time remaining";
  $("time-total").textContent = fmtClock(dur);

  $("scrubber-fill").style.width = `${pct.toFixed(3)}%`;
  $("scrubber-thumb").style.left = `${pct.toFixed(3)}%`;
  $("scrubber-highwater").style.left = `${hwPct.toFixed(3)}%`;
  $("scrubber-coverage").style.width = `${covPct.toFixed(3)}%`;
  $("scrubber").setAttribute("aria-valuenow", String(Math.round(pct)));

  const abEl = $("scrubber-ab");
  if (dur > 0 && p.ab_loop_a !== null && p.ab_loop_b !== null && p.ab_loop_b > p.ab_loop_a) {
    abEl.classList.remove("hidden");
    abEl.style.left = `${(p.ab_loop_a / dur) * 100}%`;
    abEl.style.width = `${((p.ab_loop_b - p.ab_loop_a) / dur) * 100}%`;
  } else {
    abEl.classList.add("hidden");
  }

  if (lastPlayIconPaused !== Boolean(p.paused)) {
    lastPlayIconPaused = Boolean(p.paused);
    $("play-icon").innerHTML = lastPlayIconPaused ? PLAY_SVG : PAUSE_SVG;
  }
  const silenceOn = Boolean(p.trim_silence);
  $("btn-silence").classList.toggle("is-active", silenceOn);
  $("btn-silence").setAttribute("aria-pressed", String(silenceOn));
  $("btn-silence").title = silenceOn
    ? "Silence trimming ON — click or press s to keep original pauses"
    : "Silence trimming OFF (original pauses) — click or press s to enable";
  $("btn-loop").classList.toggle("is-active", Boolean(p.loop_file));
  $("btn-ab-loop").classList.toggle("is-active", p.ab_loop_a !== null || p.ab_loop_b !== null);
  $("btn-ab-loop").textContent = p.ab_loop_a !== null && p.ab_loop_b === null ? "A→…" : "A-B";

  const vol = Math.round(Number(p.volume ?? 100));
  if (!isDraggingVol) $("volume-slider").value = String(vol);
  $("volume-val").textContent = p.mute ? "Mute" : `${vol}%`;
  $("btn-mute").classList.toggle("is-active", Boolean(p.mute));
  $("btn-mute").textContent = p.mute ? "Muted" : "Vol";

  const spdNum = Number(Number(p.speed || 1).toFixed(2));
  const spdStr = String(spdNum);
  const spdLabel = $("speed-dd-label");
  if (spdLabel) {
    spdLabel.textContent = Number.isInteger(spdNum) ? `${spdNum}.0×` : `${spdStr}×`;
  }
  const spdMenu = $("speed-dd-menu");
  if (spdMenu) {
    spdMenu.querySelectorAll("[data-speed-pick]").forEach((btn) => {
      btn.classList.toggle("is-selected", Number(btn.dataset.speedPick) === spdNum);
    });
  }
}

/* --------------------------------------------------------------------------
   Spoiler-Masked Chapter Picker
   -------------------------------------------------------------------------- */

function renderChapters() {
  const list = $("chapter-list");
  if (!state.chapters.length) {
    list.innerHTML = `<div class="peek-empty" style="padding:12px">No chapters loaded.</div>`;
    return;
  }
  const frag = document.createDocumentFragment();
  let lastBookKey = null;
  for (const ch of state.chapters) {
    const bookKey = ch.aligned ? `b:${ch.book_idx}` : `t:${ch.book_title}`;
    if (bookKey !== lastBookKey) {
      lastBookKey = bookKey;
      const hdr = document.createElement("div");
      hdr.className = `chapter-book-hdr${ch.masked && ch.book_title === `Book ${ch.book_roman}` ? " is-masked" : ""}`;
      hdr.textContent = ch.book_title || "Chapters";
      frag.appendChild(hdr);
    }
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `chapter-item${ch.masked ? " is-masked" : ""}${ch.chapter_id === state.scene.chapter_id ? " is-current" : ""}`;
    btn.dataset.chId = String(ch.chapter_id);
    btn.innerHTML = `
      <span>${escapeHtml(ch.label)}${ch.masked ? " &#128274;" : ""}</span>
      <span class="chapter-item-time">${fmtClock(ch.start_sec)}</span>
    `;
    btn.addEventListener("click", () => {
      control("jump_chapter", { chapter_id: ch.chapter_id }).catch((e) => showToast(e.message));
      $("chapter-popover").classList.add("hidden");
      showToast(ch.masked ? "Jumped (spoiler-masked)" : ch.label);
    });
    frag.appendChild(btn);
  }
  list.replaceChildren(frag);
}

/* --------------------------------------------------------------------------
   Playhead-Capped Line Peek
   -------------------------------------------------------------------------- */

function toggleChapterPopover() {
  const pop = $("chapter-popover");
  const opening = pop.classList.contains("hidden");
  if (opening) {
    closeStaticDropdowns();
    $("quit-popover").classList.add("hidden");
    if (isAtlasOpen()) closeAtlas();
  }
  pop.classList.toggle("hidden");
  if (opening) {
    renderChapters();
    pop.querySelector(".chapter-item.is-current")?.scrollIntoView({ block: "center" });
  }
}

async function refreshPeek() {
  if (!state.prefs.peek_enabled) return;
  if (peekInFlight) {
    peekPendingRefresh = true;
    return;
  }
  peekInFlight = true;
  try {
    const data = await fetchPeek(state.prefs.peek_paragraph_mode ? 8 : 2);
    if (typeof data?.lead_sec === "number") peekLeadSec = data.lead_sec;
    peekNextStart = typeof data?.next_start_sec === "number" ? data.next_start_sec : null;
    const sents = (data && data.sentences) || [];
    const curSents = sents.filter((s) => !s.upcoming);
    peekLatestStart = curSents.length ? Number(curSents[curSents.length - 1].start_sec) : null;
    renderPeek(data);
  } catch {
    /* ignore transient */
  } finally {
    peekInFlight = false;
    if (peekPendingRefresh) {
      peekPendingRefresh = false;
      refreshPeek();
    }
  }
}

function maybeSyncPeekOnTick(pos) {
  if (!state.prefs.peek_enabled) return;
  const eff = Number(pos) + peekLeadSec;
  if (
    (peekNextStart !== null && eff >= peekNextStart) ||
    (peekLatestStart !== null && eff < peekLatestStart)
  ) {
    refreshPeek();
  }
}

function applyPeekVisibility() {
  const on = Boolean(state.prefs.peek_enabled);
  const para = Boolean(state.prefs.peek_paragraph_mode);
  $("peek-bar").classList.toggle("hidden", !on);
  $("peek-bar").classList.toggle("is-paragraph", para);
  $("btn-peek").classList.toggle("is-active", on);
  const modeBtn = $("btn-peek-mode");
  if (modeBtn) {
    modeBtn.innerHTML = para ? `Paragraph <kbd>p</kbd>` : `2 lines <kbd>p</kbd>`;
  }
  peekLatestStart = null;
  peekNextStart = null;
  if (on) {
    refreshPeek();
  }
}

function togglePeekMode() {
  const next = !state.prefs.peek_paragraph_mode;
  savePrefs({ peek_enabled: true, peek_paragraph_mode: next }).catch(() => {});
  applyPeekVisibility();
  showToast(next ? "Spoken text: Paragraph view" : "Spoken text: 2 lines");
}

function togglePeek() {
  const next = !state.prefs.peek_enabled;
  savePrefs({ peek_enabled: next }).catch(() => {});
  applyPeekVisibility();
  showToast(next ? "Line Peek ON (playhead-capped)" : "Line Peek OFF");
}

/* --------------------------------------------------------------------------
   Slide-Over Character Atlas & Instant Fuzzy Name Decoder
   -------------------------------------------------------------------------- */

function foldFuzzy(s) {
  return String(s || "")
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/iu|yu/g, "u")
    .replace(/ey|ei|ay|ai|y/g, "i")
    .replace(/ph/g, "f")
    .replace(/(.)\1+/g, "$1")
    .trim();
}

/* Compact subsequence fuzzy matcher (adapted from storytold_learning_manual/assets/matcher.js) */
function subsequenceMatch(rawText, token) {
  const low = String(rawText || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  if (token.length < 2) return null;
  let best = null;
  for (let start = low.indexOf(token[0]); start >= 0; start = low.indexOf(token[0], start + 1)) {
    let at = start;
    const positions = [at];
    for (let i = 1; i < token.length; i++) {
      at = low.indexOf(token[i], at + 1);
      if (at < 0) break;
      positions.push(at);
    }
    if (positions.length !== token.length) continue;
    const span = at - start + 1;
    if (span > token.length * 3 + 4) continue;
    const boundaryBonus = !start || /[^a-z0-9]/.test(low[start - 1]) ? 25 : 0;
    const score = 220 - (span - token.length) * 6 - Math.min(start, 40) + boundaryBonus;
    if (!best || score > best.score) best = { score, positions };
  }
  return best;
}

function buildFoldedMap(s) {
  const normChars = [];
  const normSpans = [];
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (/[\u0300-\u036f]/.test(ch)) {
      if (normSpans.length) normSpans[normSpans.length - 1][1] = i + 1;
      continue;
    }
    const base = ch.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
    for (const bc of base) {
      normChars.push(bc);
      normSpans.push([i, i + 1]);
    }
  }
  const foldChars = [];
  const foldSpans = [];
  let idx = 0;
  while (idx < normChars.length) {
    const pair = idx + 1 < normChars.length ? normChars[idx] + normChars[idx + 1] : "";
    let outCh = normChars[idx];
    let step = 1;
    if (pair === "iu" || pair === "yu") { outCh = "u"; step = 2; }
    else if (pair === "ey" || pair === "ei" || pair === "ay" || pair === "ai") { outCh = "i"; step = 2; }
    else if (pair === "ph") { outCh = "f"; step = 2; }
    else if (outCh === "y") { outCh = "i"; }
    const origStart = normSpans[idx][0];
    const origEnd = normSpans[idx + step - 1][1];
    if (foldChars.length && foldChars[foldChars.length - 1] === outCh) {
      foldSpans[foldSpans.length - 1][1] = origEnd;
    } else {
      foldChars.push(outCh);
      foldSpans.push([origStart, origEnd]);
    }
    idx += step;
  }
  return { normStr: normChars.join(""), normSpans, foldStr: foldChars.join(""), foldSpans };
}

function highlightText(rawText, query) {
  const q = String(query || "").trim().toLowerCase();
  const s = String(rawText || "");
  if (!q || !s) return escapeHtml(s);
  const tokens = [...new Set(q.split(/\s+/).filter(Boolean))];
  const { normStr, normSpans, foldStr, foldSpans } = buildFoldedMap(s);
  const marks = new Uint8Array(s.length);
  let anyMarked = false;

  const markRange = (spans, startIdx, len) => {
    for (let k = startIdx; k < startIdx + len && k < spans.length; k++) {
      const [a, b] = spans[k];
      for (let p = a; p < b; p++) { marks[p] = 1; anyMarked = true; }
    }
  };

  for (const tok of tokens) {
    const tNorm = tok.normalize("NFD").replace(/[\u0300-\u036f]/g, "");
    const idx = normStr.indexOf(tNorm);
    if (idx >= 0) {
      markRange(normSpans, idx, tNorm.length);
      continue;
    }
    const tf = foldFuzzy(tok);
    const fIdx = tf.length >= 2 ? foldStr.indexOf(tf) : -1;
    if (fIdx >= 0) {
      markRange(foldSpans, fIdx, tf.length);
      continue;
    }
    const sub = subsequenceMatch(normStr, tNorm);
    if (sub) {
      for (const pos of sub.positions) markRange(normSpans, pos, 1);
    }
  }
  if (!anyMarked) return escapeHtml(s);
  let out = "";
  let inMark = false;
  for (let i = 0; i < s.length; i++) {
    const want = marks[i] === 1;
    if (want && !inMark) { out += "<mark>"; inMark = true; }
    else if (!want && inMark) { out += "</mark>"; inMark = false; }
    out += escapeHtml(s[i]);
  }
  if (inMark) out += "</mark>";
  return out;
}

function fuzzyScore(char, qRaw) {
  const q = qRaw.toLowerCase().trim();
  if (!q) return 1;
  const qf = foldFuzzy(q);
  const tokens = [...new Set(q.split(/\s+/).filter(Boolean))];
  const fields = [
    [char.display_name, 140, true],
    [char.short_name, 130, true],
    [char.patronymic || "", 80, true],
    ...(char.nicknames || []).map((n) => [n, 120, true]),
    ...(char.variants || []).map((v) => [v, 90, true]),
    [char.hook || "", 20, false],
    [char.role || "", 10, false],
    ...(char.connections || []).map((c) => [c, 15, false]),
  ];

  // Exact/phrase single-field match scores highest
  let total = 0;
  for (const tok of tokens) {
    const tf = foldFuzzy(tok);
    let tokBest = 0;
    for (const [raw, bonus, allowSub] of fields) {
      if (!raw) continue;
      const low = raw.toLowerCase();
      if (low === tok) { tokBest = Math.max(tokBest, 1000 + bonus); break; }
      if (low.startsWith(tok)) tokBest = Math.max(tokBest, 800 + bonus - low.length);
      else if (low.includes(tok)) tokBest = Math.max(tokBest, 520 + bonus - low.indexOf(tok));
      else if (tf.length >= 2 && foldFuzzy(low).includes(tf)) {
        tokBest = Math.max(tokBest, 400 + bonus);
      } else if (allowSub && tok.length >= 2) {
        const sub = subsequenceMatch(low, tok);
        if (sub) tokBest = Math.max(tokBest, sub.score + bonus);
      }
    }
    if (tokBest === 0) return 0; // Multi-token AND semantics (from storytold matcher.js)
    total += tokBest;
  }

  // Whole-phrase bonus
  if (tokens.length > 1) {
    const fullLow = `${char.display_name} ${(char.nicknames || []).join(" ")}`.toLowerCase();
    if (fullLow.includes(q) || (qf.length >= 3 && foldFuzzy(fullLow).includes(qf))) total += 600;
  }
  return total;
}

function saveQuizMastery() {
  try { localStorage.setItem("bk_quiz_mastery", JSON.stringify(quizMastery)); } catch { /* ignore */ }
}

function markQuizKnown() {
  const cid = quizOrder[quizIdx];
  if (!cid) return;
  quizMastery[cid] = 1;
  saveQuizMastery();
  if (quizOnlyUnmastered) {
    quizOrder.splice(quizIdx, 1);
    quizIdx = quizOrder.length ? quizIdx % quizOrder.length : 0;
    quizRevealed = false;
  } else if (quizOrder.length) {
    quizIdx = (quizIdx + 1) % quizOrder.length;
    quizRevealed = false;
  }
}

function initQuiz(shuffle = false) {
  let chars = [...(state.charactersData.characters || [])];
  if (quizOnlyUnmastered) {
    chars = chars.filter((c) => !quizMastery[c.id]);
  }
  // Prioritize characters with bespoke portraits first so quiz is immediately visual
  chars.sort((a, b) => (b.portrait_url ? 1 : 0) - (a.portrait_url ? 1 : 0) || (b.priority || 0) - (a.priority || 0));
  if (shuffle) {
    for (let i = chars.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [chars[i], chars[j]] = [chars[j], chars[i]];
    }
  }
  quizOrder = chars.map((c) => c.id);
  quizIdx = 0;
  quizRevealed = false;
}

function renderAtlasTabs() {
  const nav = $("atlas-tabs");
  const isMap = atlasTab === "map" && !$("atlas-search").value.trim();
  const drawer = $("atlas-drawer");
  if (drawer) drawer.classList.toggle("is-map-mode", isMap);
  const preview = $("atlas-preview");
  if (preview) preview.classList.toggle("is-map-mode", isMap);
  const footer = drawer?.querySelector(".atlas-footer");
  if (footer) {
    footer.innerHTML = isMap
      ? `<span><kbd>u</kbd> unlock</span><span><kbd>x</kbd> scene</span><span><kbd>Enter</kbd> full card</span><span><kbd>/</kbd> search</span><span><kbd>Esc</kbd> close</span>`
      : `<span><kbd>j</kbd>/<kbd>k</kbd> move</span><span><kbd>Enter</kbd> inspect</span><span><kbd>/</kbd> search</span><span><kbd>Esc</kbd> close</span>`;
  }
  const circleTabs = isMap
    ? []
    : (state.charactersData.circles || []).map((c) => ({ id: `circle:${c.id}`, label: c.short }));
  const tabs = [
    { id: "all", label: "All (44)" },
    { id: "map", label: "Map" },
    ...circleTabs,
    { id: "lookalikes", label: "Look-Alikes" },
    { id: "rules", label: "Name Rules" },
    { id: "quiz", label: "Self-Test" },
  ];
  nav.innerHTML = tabs
    .map((t) => `<button type="button" class="atlas-tab${atlasTab === t.id ? " is-active" : ""}" data-atlas-tab="${t.id}">${escapeHtml(t.label)}</button>`)
    .join("");
}

function renderAtlasPreview(charId, { isHover = false } = {}) {
  const el = $("atlas-preview");
  if (!el) return;
  const char = charId ? state.charMap.get(charId) : null;
  if (!isAtlasOpen() || !char) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  const circle = state.circleMap.get(char.circle) || { color: "#b09662", name: char.circle };
  const allRels = (state.charRels.get(char.id) || []).filter((r) =>
    !(atlasTab === "map" && !$("atlas-search").value.trim() && mapKindFilter !== "all") || r.kind === mapKindFilter
  );
  const nicks = (char.nicknames || []).slice(0, 6);
  const variants = (char.variants || []).join(" · ");
  const isMap = atlasTab === "map" && !$("atlas-search").value.trim();
  const isLockedChar = isMap && mapLocked && char.id === mapFocusId;
  const pillText = isLockedChar
    ? "Locked"
    : (isHover
      ? (isMap
        ? (mapLocked ? "Preview · Click to switch" : "Explore · Click to lock")
        : "Preview · Click to inspect")
      : "Selected");

  el.classList.remove("hidden");
  el.style.setProperty("--circle-color", circle.color);
  el.innerHTML = `
    <div class="preview-top">
      <div class="preview-portrait">
        ${createAvatarMarkup(char, "card")}
      </div>
      <div class="preview-head-info">
        <div class="card-badges">
          <span class="circle-badge">${escapeHtml(circle.name)}</span>
          ${char.age ? `<span class="age-badge">${escapeHtml(char.age)}</span>` : ""}
          <span class="preview-mode-pill${isLockedChar ? " is-locked" : ""}">${pillText}</span>
        </div>
        <h2 class="preview-name">${escapeHtml(char.display_name)}</h2>
        ${variants ? `<div class="char-variants">Variants: ${escapeHtml(variants)}</div>` : ""}
        ${nicks.length ? `<div class="nick-row">${nicks.map((n) => `<span class="nick-pill">${escapeHtml(n)}</span>`).join("")}</div>` : ""}
      </div>
    </div>
    <div class="preview-body">
      ${char.hook ? `<p class="char-hook">${escapeHtml(char.hook)}</p>` : ""}
      ${char.role ? `<p class="preview-role">${escapeHtml(char.role)}</p>` : ""}
      ${allRels.length ? `
        <div class="preview-rels">
          <div class="preview-rels-title">Connections (${allRels.length})</div>
          <div class="preview-conn-list">
            ${allRels.map((r) => {
              const forward = r.a === char.id;
              const oid = forward ? r.b : r.a;
              const other = state.charMap.get(oid);
              if (!other) return "";
              const myRole = forward ? r.a_to_b : r.b_to_a;
              const theirRole = forward ? r.b_to_a : r.a_to_b;
              return `
                <button type="button" class="map-conn-row kind-${escapeHtml(r.kind)}" data-preview-focus="${escapeHtml(oid)}">
                  <div class="map-conn-top">
                    <strong>${escapeHtml(other.short_name)}</strong>
                    <span class="rel-kind-badge kind-${escapeHtml(r.kind)}">${escapeHtml(r.kind)}</span>
                  </div>
                  <div class="map-conn-roles">${escapeHtml(myRole)} ⟷ ${escapeHtml(theirRole)}</div>
                  ${r.context ? `<div class="map-conn-ctx">${escapeHtml(r.context)}</div>` : ""}
                </button>
              `;
            }).join("")}
          </div>
        </div>
      ` : `<p class="map-empty">No connections match the current filter.</p>`}
    </div>
    <div class="preview-actions">
      <button type="button" class="btn-amber" data-open-char="${escapeHtml(char.id)}">Open Full Card</button>
    </div>
  `;
}

function applyMapHighlight(hoverId) {
  const svg = $("atlas-body").querySelector(".rel-map-svg");
  if (!svg) return;
  // When locked, branches NEVER change on hover — only show a gentle peek ring on the hovered dot.
  const branchTarget = mapLocked ? mapFocusId : (hoverId || mapFocusId);
  const peekHover = mapLocked && hoverId && hoverId !== mapFocusId ? hoverId : null;
  const neighbors = new Set();
  svg.querySelectorAll(".map-edge").forEach((edge) => {
    const a = edge.dataset.edgeA;
    const b = edge.dataset.edgeB;
    const isHit = branchTarget && (a === branchTarget || b === branchTarget);
    if (isHit) {
      neighbors.add(a);
      neighbors.add(b);
    }
    edge.classList.toggle("is-active", Boolean(isHit));
    edge.classList.toggle("is-dim", Boolean(branchTarget && !isHit));
  });
  const totalNodes = svg.querySelectorAll(".map-node").length;
  svg.querySelectorAll(".map-node").forEach((node) => {
    const id = node.dataset.mapNode;
    const isFocus = id === branchTarget;
    const isLockedNode = mapLocked && id === mapFocusId;
    const isPeek = id === peekHover;
    const isNbr = neighbors.has(id);
    const isStage = node.dataset.onStage === "1";
    node.classList.toggle("is-focus", isFocus);
    node.classList.toggle("is-locked", isLockedNode);
    node.classList.toggle("is-peek-hover", isPeek);
    node.classList.toggle("is-nbr", isNbr && !isFocus);
    node.classList.toggle("is-dim", Boolean(branchTarget && !isFocus && !isNbr && !isStage && !isPeek));
    const txt = node.querySelector("text");
    if (txt) {
      txt.style.opacity = isFocus || isNbr || isStage || isPeek || totalNodes <= 10 ? "1" : "0";
    }
  });
  resolveMapLabelCollisions(svg, branchTarget);
}

function resolveMapLabelCollisions(svg, focusId) {
  svg.querySelectorAll(".label-leader").forEach((el) => el.remove());
  const vb = svg.viewBox?.baseVal;
  const W = vb && vb.width ? vb.width : 600;
  const H = vb && vb.height ? vb.height : 468;

  const visible = [];
  svg.querySelectorAll(".map-node").forEach((node) => {
    const txt = node.querySelector("text");
    if (!txt || txt.style.opacity === "0") return;
    const bx = Number(txt.dataset.bx);
    const by = Number(txt.dataset.by);
    txt.setAttribute("x", bx.toFixed(1));
    txt.setAttribute("y", by.toFixed(1));
    visible.push({ node, txt, bx, by });
  });

  const items = [];
  for (const { node, txt, bx, by } of visible) {
    let bb;
    try {
      bb = txt.getBBox();
    } catch {
      continue;
    }
    if (!bb || !bb.width) continue;
    const anchor = txt.getAttribute("text-anchor") || "start";
    const leftOff = anchor === "end" ? -bb.width : (anchor === "middle" ? -bb.width / 2 : 0);
    items.push({
      node,
      txt,
      id: node.dataset.mapNode,
      nx: Number(node.dataset.nx),
      ny: Number(node.dataset.ny),
      bx,
      by,
      x: bx,
      y: by,
      w: bb.width + 6,
      h: bb.height + 3,
      leftOff,
      topOff: bb.y - by,
      fixed: node.dataset.mapNode === focusId,
    });
  }

  const boundsOf = (it) => ({
    l: it.x + it.leftOff - 3,
    r: it.x + it.leftOff + it.w - 3,
    t: it.y + it.topOff - 1.5,
    b: it.y + it.topOff + it.h - 1.5,
  });

  // Sort left-to-right then run fast relaxation passes to eliminate every overlap cleanly
  items.sort((a, b) => a.bx - b.bx || a.by - b.by);
  for (let pass = 0; pass < 12; pass++) {
    let moved = false;
    for (let i = 0; i < items.length; i++) {
      for (let j = i + 1; j < items.length; j++) {
        const A = items[i];
        const B = items[j];
        const ba = boundsOf(A);
        const bb = boundsOf(B);
        const ox = Math.min(ba.r, bb.r) - Math.max(ba.l, bb.l);
        const oy = Math.min(ba.b, bb.b) - Math.max(ba.t, bb.t);
        if (ox <= 0 || oy <= 0) continue;
        moved = true;

        // Separate monotonically along live vertical positions (zero pass-to-pass oscillation)
        const dir = A.y === B.y ? (A.ny <= B.ny ? -1 : 1) : (A.y < B.y ? -1 : 1);
        const push = oy + 1.5;
        if (A.fixed && !B.fixed) {
          B.y -= dir * push;
        } else if (B.fixed && !A.fixed) {
          A.y += dir * push;
        } else {
          A.y += dir * (push * 0.52);
          B.y -= dir * (push * 0.52);
        }
        // Subtle horizontal spread only if vertically cramped near SVG top/bottom border
        if (A.y < 14 || B.y < 14 || A.y > H - 10 || B.y > H - 10) {
          const sx = Math.min(ox * 0.5 + 2, 14);
          if (!A.fixed) A.x -= sx;
          if (!B.fixed) B.x += sx;
        }
      }
    }
    // Clamp all labels comfortably inside viewBox bounds
    for (const it of items) {
      const b = boundsOf(it);
      if (b.l < 4) it.x += 4 - b.l;
      if (b.r > W - 4) it.x -= b.r - (W - 4);
      if (b.t < 4) it.y += 4 - b.t;
      if (b.b > H - 4) it.y -= b.b - (H - 4);
    }
    if (!moved) break;
  }

  const NS = "http://www.w3.org/2000/svg";
  for (const it of items) {
    it.txt.setAttribute("x", it.x.toFixed(1));
    it.txt.setAttribute("y", it.y.toFixed(1));
    const dist = Math.hypot(it.x - it.bx, it.y - it.by);
    if (dist >= 7.5) {
      const b = boundsOf(it);
      const tx = Math.max(b.l + 2, Math.min(b.r - 2, it.nx));
      const ty = Math.max(b.t + 2, Math.min(b.b - 2, it.ny));
      const line = document.createElementNS(NS, "line");
      line.setAttribute("class", "label-leader");
      line.setAttribute("x1", it.nx.toFixed(1));
      line.setAttribute("y1", it.ny.toFixed(1));
      line.setAttribute("x2", tx.toFixed(1));
      line.setAttribute("y2", ty.toFixed(1));
      svg.insertBefore(line, svg.querySelector(".map-node"));
    }
  }
}

function syncMapDropdownUI() {
  const body = $("atlas-body");
  if (!body) return;
  body.querySelectorAll(".themed-dd[data-dd]").forEach((dd) => {
    const isOpen = dd.dataset.dd === openMapDropdown;
    dd.classList.toggle("is-open", isOpen);
    const btn = dd.querySelector(".themed-dd-btn");
    const menu = dd.querySelector(".themed-dd-menu");
    if (btn) btn.setAttribute("aria-expanded", String(isOpen));
    if (menu) menu.classList.toggle("hidden", !isOpen);
  });
}

function syncMapLockUI() {
  const unlockBtn = $("atlas-body")?.querySelector("[data-map-unlock]");
  if (unlockBtn) unlockBtn.classList.toggle("hidden", !mapLocked);
  applyMapHighlight(mapHoverId);
  renderAtlasPreview(mapHoverId || mapFocusId, {
    isHover: Boolean(mapHoverId && (mapHoverId !== mapFocusId || !mapLocked)),
  });
}

function renderRelationshipMap(body, countEl) {
  const allChars = state.charactersData.characters || [];
  const sceneSet = new Set((state.scene.in_scene || []).filter((id) => state.charMap.has(id)));
  const sceneEmpty = mapScopeScene && sceneSet.size === 0;
  const rels = sceneEmpty
    ? []
    : (state.relationships || []).filter((r) => {
        if (mapKindFilter !== "all" && r.kind !== mapKindFilter) return false;
        if (mapScopeScene && !(sceneSet.has(r.a) && sceneSet.has(r.b))) return false;
        return true;
      });

  let nodes = sceneEmpty
    ? []
    : (mapScopeScene ? allChars.filter((c) => sceneSet.has(c.id)) : allChars);
  if (!mapScopeScene && mapCircleFilter !== "all") {
    nodes = nodes.filter((c) => c.circle === mapCircleFilter);
  }
  const nodeIds = new Set(nodes.map((c) => c.id));
  const visibleRels = rels.filter((r) => nodeIds.has(r.a) && nodeIds.has(r.b));
  if (!nodeIds.has(mapFocusId)) {
    mapLocked = false;
    mapHoverId = null;
    mapFocusId = (nodes.find((c) => sceneSet.has(c.id)) || nodes[0] || {}).id || "";
  }

  countEl.textContent = `${visibleRels.length} links`;

  // Semantic visual encoding: color + line weight + dash pattern
  const KIND_STYLE = {
    family:     { color: "#e0b26c", widthIdle: 1.25, widthActive: 2.7, dash: "",        label: "Family" },
    romance:    { color: "#e07a8a", widthIdle: 1.2,  widthActive: 2.5, dash: "",        label: "Romance" },
    rivalry:    { color: "#e86f4c", widthIdle: 1.2,  widthActive: 2.5, dash: "5 3",     label: "Rivalry" },
    mentor:     { color: "#6ec4b4", widthIdle: 1.05, widthActive: 2.2, dash: "",        label: "Mentor" },
    friendship: { color: "#7da8f0", widthIdle: 1.0,  widthActive: 2.0, dash: "",        label: "Friendship" },
    service:    { color: "#bba374", widthIdle: 0.95, widthActive: 1.9, dash: "2 2.5",   label: "Service" },
    social:     { color: "#8c877f", widthIdle: 0.8,  widthActive: 1.6, dash: "1.5 3",   label: "Social" },
  };

  // Compute significance score = narrative priority + live connection degree (works for any audiobook!)
  const degMap = new Map();
  for (const r of state.relationships || []) {
    degMap.set(r.a, (degMap.get(r.a) || 0) + 1);
    degMap.set(r.b, (degMap.get(r.b) || 0) + 1);
  }
  const sigOf = (c) => {
    const prio = Number(c.priority || 40);
    const deg = degMap.get(c.id) || 0;
    return prio * 0.65 + Math.min(deg, 14) * 4.5;
  };
  const maxSig = Math.max(1, ...allChars.map(sigOf));
  const minSig = Math.min(...allChars.map(sigOf));
  const normSig = (c) => Math.max(0, Math.min(1, (sigOf(c) - minSig) / Math.max(1, maxSig - minSig)));

  // Tight viewBox with horizontal room for long names so the circle fills the full canvas
  const W = 600;
  const H = 468;
  const CX = W / 2;
  const CY = H / 2;
  const R = mapScopeScene && nodes.length <= 4 ? 132 : 196;
  const circles = state.charactersData.circles || [];
  const ordered = [];
  for (const cir of circles) {
    for (const c of nodes) if (c.circle === cir.id) ordered.push(c);
  }
  for (const c of nodes) if (!ordered.includes(c)) ordered.push(c);

  // Split high-significance hubs into an inner core ring when viewing the full cast
  const innerIds = new Set();
  if (!mapScopeScene && mapCircleFilter === "all" && ordered.length > 14) {
    [...ordered]
      .sort((a, b) => sigOf(b) - sigOf(a))
      .slice(0, 6)
      .forEach((c) => innerIds.add(c.id));
  }
  const outerList = ordered.filter((c) => !innerIds.has(c.id));
  const innerList = ordered.filter((c) => innerIds.has(c.id));

  const pos = new Map();
  const arcSegments = [];
  const nOuter = Math.max(1, outerList.length);
  const circleRanges = new Map();

  outerList.forEach((c, idx) => {
    const angle = (idx / nOuter) * Math.PI * 2 - Math.PI / 2;
    pos.set(c.id, {
      x: CX + Math.cos(angle) * R,
      y: CY + Math.sin(angle) * R,
      ang: angle,
    });
    if (!circleRanges.has(c.circle)) circleRanges.set(c.circle, [angle, angle]);
    else circleRanges.get(c.circle)[1] = angle;
  });

  innerList.forEach((c, idx) => {
    const angle = (idx / Math.max(1, innerList.length)) * Math.PI * 2 - Math.PI / 3;
    pos.set(c.id, {
      x: CX + Math.cos(angle) * (R * 0.44),
      y: CY + Math.sin(angle) * (R * 0.44),
      ang: angle,
    });
  });

  // Subtle colored circle arcs around outer ring for instant faction comprehension
  if (!mapScopeScene && mapCircleFilter === "all" && outerList.length > 8) {
    const arcR = R + 12;
    for (const [cid, [a0, a1]] of circleRanges.entries()) {
      const cir = state.circleMap.get(cid);
      if (!cir || a1 - a0 < 0.01) continue;
      const sx = CX + Math.cos(a0) * arcR;
      const sy = CY + Math.sin(a0) * arcR;
      const ex = CX + Math.cos(a1) * arcR;
      const ey = CY + Math.sin(a1) * arcR;
      const large = a1 - a0 > Math.PI ? 1 : 0;
      arcSegments.push(`<path d="M ${sx.toFixed(1)} ${sy.toFixed(1)} A ${arcR} ${arcR} 0 ${large} 1 ${ex.toFixed(1)} ${ey.toFixed(1)}" fill="none" stroke="${cir.color}" stroke-width="2.4" stroke-opacity="0.42" stroke-linecap="round"/>`);
    }
  }

  const edgesSvg = visibleRels.map((r) => {
    const pa = pos.get(r.a);
    const pb = pos.get(r.b);
    if (!pa || !pb) return "";
    const st = KIND_STYLE[r.kind] || KIND_STYLE.social;
    const mx = (pa.x + pb.x) / 2;
    const my = (pa.y + pb.y) / 2;
    const cx = mx + (CX - mx) * 0.24;
    const cy = my + (CY - my) * 0.24;
    const dashAttr = st.dash ? ` stroke-dasharray="${st.dash}"` : "";
    return `<path class="map-edge kind-${escapeHtml(r.kind)}" data-edge-a="${escapeHtml(r.a)}" data-edge-b="${escapeHtml(r.b)}" style="--edge-w-idle:${st.widthIdle};--edge-w-active:${st.widthActive}" d="M ${pa.x.toFixed(1)} ${pa.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${pb.x.toFixed(1)} ${pb.y.toFixed(1)}" fill="none" stroke="${st.color}"${dashAttr} />`;
  }).join("");

  const nodesSvg = ordered.map((c) => {
    const p = pos.get(c.id);
    const cir = state.circleMap.get(c.circle) || { color: "#b09662" };
    const isStage = sceneSet.has(c.id);
    const isHub = innerIds.has(c.id);
    const s = normSig(c);
    const rad = isHub ? 8.2 + s * 2.6 : 4.2 + s * 4.4;
    const labelText = String(c.short_name || c.id).split(" (")[0].replace(/^(Capt\.|Lt\.-Col\.|Mme\.|Father|Elder|Dr\.)\s+/, "");
    const lx = p.x + Math.cos(p.ang) * (rad + (isHub ? 6 : 8));
    const ly = p.y + Math.sin(p.ang) * (rad + (isHub ? 6 : 8)) + 3;
    const anchor = Math.cos(p.ang) >= 0.15 ? "start" : (Math.cos(p.ang) <= -0.15 ? "end" : "middle");
    return `
      <g class="map-node${isHub ? " is-hub" : ""}" data-map-node="${escapeHtml(c.id)}" data-on-stage="${isStage ? "1" : "0"}" data-nx="${p.x.toFixed(1)}" data-ny="${p.y.toFixed(1)}">
        <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${Math.max(14, rad + 6).toFixed(1)}" fill="transparent"/>
        ${isStage ? `<circle class="stage-ring" cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${(rad + 4).toFixed(1)}" fill="none" stroke="var(--accent-amber)" stroke-width="1.4" stroke-dasharray="2.5 2"/>` : ""}
        <circle class="node-dot" cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${rad.toFixed(1)}" fill="${cir.color}" stroke="var(--bg-portrait)" stroke-width="${isHub ? 1.6 : 1.1}"/>
        <text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" data-bx="${lx.toFixed(1)}" data-by="${ly.toFixed(1)}" text-anchor="${anchor}" fill="var(--text-primary)" font-size="${isHub ? 10.5 : 10}">${escapeHtml(labelText)}</text>
      </g>
    `;
  }).join("");

  const kinds = ["all", "family", "romance", "rivalry", "mentor", "friendship", "service", "social"];
  const activeCircleObj = circles.find((cir) => cir.id === mapCircleFilter);
  const circleBtnLabel = activeCircleObj
    ? `<span class="cir-dot" style="background:${activeCircleObj.color}"></span>${escapeHtml(activeCircleObj.short)}`
    : "Circle: All";
  const activeKindStyle = KIND_STYLE[mapKindFilter];
  const typeBtnLabel = activeKindStyle
    ? `<span class="edge-swatch" style="border-top:2px ${activeKindStyle.dash ? "dashed" : "solid"} ${activeKindStyle.color}"></span>${activeKindStyle.label}`
    : "Type: All";

  const circleMenuHtml = `
    <div class="themed-dd${openMapDropdown === "circle" ? " is-open" : ""}" data-dd="circle">
      <button type="button" class="themed-dd-btn" data-dd-toggle="circle" aria-expanded="${openMapDropdown === "circle"}"${mapScopeScene ? " disabled" : ""}>
        <span class="dd-btn-label">${circleBtnLabel}</span>
        <span class="dd-caret" aria-hidden="true">&#9662;</span>
      </button>
      <div class="themed-dd-menu${openMapDropdown === "circle" ? "" : " hidden"}" role="listbox">
        <button type="button" class="themed-dd-item${mapCircleFilter === "all" ? " is-selected" : ""}" data-dd-pick="circle" data-dd-val="all">All Circles</button>
        ${circles.map((cir) => `<button type="button" class="themed-dd-item${mapCircleFilter === cir.id ? " is-selected" : ""}" data-dd-pick="circle" data-dd-val="${escapeHtml(cir.id)}"><span class="cir-dot" style="background:${cir.color}"></span>${escapeHtml(cir.short)}</button>`).join("")}
      </div>
    </div>
  `;

  const typeMenuHtml = `
    <div class="themed-dd${openMapDropdown === "kind" ? " is-open" : ""}" data-dd="kind">
      <button type="button" class="themed-dd-btn" data-dd-toggle="kind" aria-expanded="${openMapDropdown === "kind"}">
        <span class="dd-btn-label">${typeBtnLabel}</span>
        <span class="dd-caret" aria-hidden="true">&#9662;</span>
      </button>
      <div class="themed-dd-menu${openMapDropdown === "kind" ? "" : " hidden"}" role="listbox">
        ${kinds.map((k) => {
          const st = KIND_STYLE[k];
          const sw = st ? `<span class="edge-swatch" style="border-top:2px ${st.dash ? "dashed" : "solid"} ${st.color}"></span>` : "";
          const lbl = k === "all" ? "All Types" : st.label;
          return `<button type="button" class="themed-dd-item${mapKindFilter === k ? " is-selected" : ""}" data-dd-pick="kind" data-dd-val="${k}">${sw}${lbl}</button>`;
        }).join("")}
      </div>
    </div>
  `;

  const mapCanvasHtml = sceneEmpty
    ? `<div class="map-scene-empty">
         <p class="map-empty">No characters are on stage during this narration passage.</p>
         <button type="button" class="btn-subtle" data-map-scope="all">Show All 44 Characters</button>
       </div>`
    : `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" class="rel-map-svg" role="img" aria-label="Character relationship map">
         <circle cx="${CX}" cy="${CY}" r="${R}" fill="none" stroke="rgba(255,255,255,0.05)" stroke-dasharray="3 4"/>
         ${innerList.length ? `<circle cx="${CX}" cy="${CY}" r="${(R * 0.44).toFixed(1)}" fill="none" stroke="color-mix(in srgb, var(--accent-amber) 18%, transparent)" stroke-dasharray="2 4"/>` : ""}
         ${arcSegments.join("")}
         ${edgesSvg}
         ${nodesSvg}
       </svg>`;

  body.innerHTML = `
    <div class="map-toolbar">
      <button type="button" class="map-chip${!mapScopeScene ? " is-active" : ""}" data-map-scope="all">All</button>
      <button type="button" class="map-chip${mapScopeScene ? " is-active" : ""}" data-map-scope="scene"${sceneSet.size ? "" : " disabled"}>Scene (${sceneSet.size})</button>
      ${circleMenuHtml}
      ${typeMenuHtml}
      <span class="map-count-pill tabular">${visibleRels.length} links</span>
      <button type="button" class="map-unlock-btn${mapLocked ? "" : " hidden"}" data-map-unlock="1" title="Release lock (u)">Unlock</button>
    </div>
    <div class="map-svg-wrap is-full">
      ${mapCanvasHtml}
      <div class="map-legend" role="group" aria-label="Filter relationship types">
        <button type="button" class="legend-btn${mapKindFilter === "family" ? " is-active" : (mapKindFilter !== "all" ? " is-dim" : "")}" data-legend-kind="family" style="--lg-c:var(--rel-family)" title="Toggle Family only"><i class="lg-solid" style="border-color:var(--rel-family)"></i>family</button>
        <button type="button" class="legend-btn${mapKindFilter === "romance" ? " is-active" : (mapKindFilter !== "all" ? " is-dim" : "")}" data-legend-kind="romance" style="--lg-c:var(--rel-romance)" title="Toggle Romance only"><i class="lg-solid" style="border-color:var(--rel-romance)"></i>romance</button>
        <button type="button" class="legend-btn${mapKindFilter === "rivalry" ? " is-active" : (mapKindFilter !== "all" ? " is-dim" : "")}" data-legend-kind="rivalry" style="--lg-c:var(--rel-rivalry)" title="Toggle Rivalry only"><i class="lg-dash"></i>rivalry</button>
        <button type="button" class="legend-btn${mapKindFilter === "mentor" ? " is-active" : (mapKindFilter !== "all" ? " is-dim" : "")}" data-legend-kind="mentor" style="--lg-c:var(--rel-mentor)" title="Toggle Mentor only"><i class="lg-solid" style="border-color:var(--rel-mentor)"></i>mentor</button>
        <button type="button" class="legend-btn${mapKindFilter === "friendship" ? " is-active" : (mapKindFilter !== "all" ? " is-dim" : "")}" data-legend-kind="friendship" style="--lg-c:var(--rel-friendship)" title="Toggle Friendship only"><i class="lg-solid" style="border-color:var(--rel-friendship)"></i>friend</button>
        <button type="button" class="legend-btn${mapKindFilter === "service" ? " is-active" : (mapKindFilter !== "all" ? " is-dim" : "")}" data-legend-kind="service" style="--lg-c:var(--rel-service)" title="Toggle Service only"><i class="lg-dot"></i>service</button>
        <button type="button" class="legend-btn${mapKindFilter === "social" ? " is-active" : (mapKindFilter !== "all" ? " is-dim" : "")}" data-legend-kind="social" style="--lg-c:var(--rel-social)" title="Toggle Social only"><i class="lg-dot" style="border-color:var(--rel-social)"></i>social</button>
        <button type="button" class="legend-btn${mapScopeScene ? " is-active" : ""}" data-legend-scene="1" style="--lg-c:var(--accent-amber)"${sceneSet.size ? "" : " disabled"} title="Toggle Current Scene filter (x)"><i class="lg-ring"></i>scene</button>
      </div>
    </div>
  `;

  if (sceneEmpty) {
    renderAtlasPreview(null);
  } else {
    applyMapHighlight(mapHoverId);
    renderAtlasPreview(mapHoverId || mapFocusId, { isHover: Boolean(mapHoverId && mapHoverId !== mapFocusId) });
  }
}

function openAtlasMap(focusId) {
  $("atlas-search").value = "";
  if (focusId && state.charMap.has(focusId)) {
    const ch = state.charMap.get(focusId);
    if (mapCircleFilter !== "all" && ch && ch.circle !== mapCircleFilter) {
      mapCircleFilter = "all";
    }
    mapFocusId = focusId;
    mapLocked = true;
  }
  atlasTab = "map";
  mapScopeScene = false;
  openAtlas(false);
}

function renderAtlasBody() {
  const body = $("atlas-body");
  const countEl = $("atlas-match-count");
  const q = $("atlas-search").value.trim();

  if (!q && atlasTab === "map") {
    atlasVisibleIds = [];
    renderRelationshipMap(body, countEl);
    return;
  }

  if (!q && atlasTab === "quiz") {
    atlasVisibleIds = [];
    renderAtlasPreview(null);
    const totalChars = (state.charactersData.characters || []).length;
    const masteredCount = (state.charactersData.characters || []).filter((c) => quizMastery[c.id]).length;
    if (!quizOrder.length) initQuiz(false);
    if (!quizOrder.length) {
      countEl.textContent = `${masteredCount}/${totalChars}`;
      body.innerHTML = `
        <div class="quiz-card">
          <h3 class="char-name" style="margin:0;font-size:20px">&#10003; All ${totalChars} characters mastered!</h3>
          <p style="margin:0;font-size:12.5px;color:var(--text-secondary)">Reset mastery or turn off the unmastered filter to practice again.</p>
          <div class="quiz-actions">
            <button type="button" class="btn-amber" data-quiz="filter">Show All Cards</button>
            <button type="button" class="btn-ghost" data-quiz="reset">Reset Mastery</button>
          </div>
        </div>
      `;
      return;
    }
    const char = state.charMap.get(quizOrder[quizIdx]);
    if (!char) return;
    const circle = state.circleMap.get(char.circle) || { color: "#b09662", name: char.circle };
    const isKnown = Boolean(quizMastery[char.id]);
    countEl.textContent = `${masteredCount}/${totalChars}`;
    const frontHtml = quizDir === 0
      ? `<div class="quiz-portrait">${createAvatarMarkup(char, "card")}</div>
         <p style="margin:0;font-size:12px;color:var(--text-muted)">Portrait → Recall full name &amp; nicknames.</p>`
      : `<div style="padding:18px 14px;border:1px solid var(--border-strong);border-radius:var(--radius-md);background:var(--bg-subtle);width:100%">
           <div class="char-name" style="font-size:22px;margin:0">${escapeHtml(char.display_name)}</div>
           <div class="nick-row" style="justify-content:center;margin-top:8px">${(char.nicknames || []).slice(0, 5).map((n) => `<span class="nick-pill">${escapeHtml(n)}</span>`).join("")}</div>
         </div>
         <p style="margin:0;font-size:12px;color:var(--text-muted)">Name → Recall face, circle &amp; memory hook.</p>`;
    const backHtml = quizDir === 0
      ? `<h3 class="char-name" style="margin:0;font-size:21px">${escapeHtml(char.display_name)}</h3>
         <div class="nick-row" style="justify-content:center">${(char.nicknames || []).map((n) => `<span class="nick-pill">${escapeHtml(n)}</span>`).join("")}</div>
         <p class="char-hook" style="text-align:left;max-width:100%">${escapeHtml(char.hook || "")}</p>`
      : `<div class="quiz-portrait" style="width:min(190px,62%)">${createAvatarMarkup(char, "card")}</div>
         <p class="char-hook" style="text-align:left;max-width:100%">${escapeHtml(char.hook || "")}</p>`;
    body.innerHTML = `
      <div class="quiz-card" style="--circle-color:${circle.color}">
        <div class="quiz-top">
          <span class="circle-badge">${escapeHtml(circle.name)}</span>
          <span class="tabular">Card ${quizIdx + 1}/${quizOrder.length} · &#10003; ${masteredCount}/${totalChars}</span>
        </div>
        ${frontHtml}
        <div class="quiz-answer${quizRevealed ? "" : " is-hidden"}">${backHtml}</div>
        <div class="quiz-actions">
          <button type="button" class="btn-subtle" data-quiz="prev">Prev (k)</button>
          <button type="button" class="btn-amber" data-quiz="toggle">${quizRevealed ? "Hide (h)" : "Reveal (l)"}</button>
          <button type="button" class="btn-subtle" data-quiz="next">Next (j)</button>
        </div>
        <div class="quiz-actions">
          <button type="button" class="${isKnown ? "btn-amber" : "btn-subtle"}" data-quiz="known">${isKnown ? "&#10003; Mastered (1)" : "&#10003; Got it (1)"}</button>
          <button type="button" class="btn-ghost" data-quiz="again">&#8635; Review (2)</button>
          <button type="button" class="btn-ghost" data-quiz="dir">Swap (d)</button>
          <button type="button" class="btn-ghost" data-quiz="filter">${quizOnlyUnmastered ? "All Cards" : "Unmastered Only"}</button>
          <button type="button" class="btn-ghost" data-quiz="shuffle">Shuffle (s)</button>
        </div>
      </div>
    `;
    return;
  }

  if (!q && atlasTab === "lookalikes") {
    atlasVisibleIds = [];
    renderAtlasPreview(null);
    countEl.textContent = "4 traps";
    body.innerHTML = (state.charactersData.lookalikes || []).map((g) => {
      const members = (g.members || []).map((cid) => state.charMap.get(cid)).filter(Boolean).map((c) => {
        const circle = state.circleMap.get(c.circle) || { color: "#b09662" };
        return `
          <button type="button" class="lookalike-mini" data-open-char="${c.id}">
            <span class="mention-avatar" style="--circle-color:${circle.color}">${createAvatarMarkup(c, "mini")}</span>
            <span class="mention-text">
              <span class="mention-name">${escapeHtml(c.short_name)}</span>
              <span class="mention-sub">${escapeHtml(c.patronymic || (c.nicknames || [])[0] || "")}</span>
            </span>
          </button>
        `;
      }).join("");
      return `
        <div class="ref-card">
          <h3>&#9888; ${escapeHtml(g.title)}</h3>
          <p>${escapeHtml(g.note)}</p>
          <div class="lookalike-members">${members}</div>
        </div>
      `;
    }).join("");
    return;
  }

  if (!q && atlasTab === "rules") {
    atlasVisibleIds = [];
    renderAtlasPreview(null);
    countEl.textContent = "4 rules";
    body.innerHTML = (state.charactersData.naming_rules || []).map((r) => `
      <div class="ref-card is-rule">
        <h3>${escapeHtml(r.rule)}</h3>
        <p>${escapeHtml(r.detail)}</p>
        <p style="color:var(--accent-amber);font-family:var(--font-serif);font-style:italic">${escapeHtml(r.example)}</p>
      </div>
    `).join("");
    return;
  }

  let chars = state.charactersData.characters || [];
  if (!q && atlasTab.startsWith("circle:")) {
    const cid = atlasTab.slice(7);
    chars = chars.filter((c) => c.circle === cid);
  }
  const ranked = chars
    .map((c) => ({ c, sc: fuzzyScore(c, q) }))
    .filter((x) => x.sc > 0)
    .sort((a, b) => (q ? b.sc - a.sc : (b.c.priority || 0) - (a.c.priority || 0)));

  atlasVisibleIds = ranked.map((x) => x.c.id);
  atlasSelectedIdx = Math.max(0, Math.min(atlasSelectedIdx, Math.max(0, atlasVisibleIds.length - 1)));
  countEl.textContent = `${ranked.length}`;

  if (!ranked.length) {
    renderAtlasPreview(null);
    body.innerHTML = `<div class="peek-empty" style="padding:18px;text-align:center">No matches for "${escapeHtml(q)}"</div>`;
    return;
  }

  const frag = document.createDocumentFragment();
  ranked.forEach(({ c }, idx) => {
    const circle = state.circleMap.get(c.circle) || { color: "#b09662", short: "" };
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `atlas-row${idx === atlasSelectedIdx ? " is-selected" : ""}`;
    btn.style.setProperty("--circle-color", circle.color);
    btn.dataset.openChar = c.id;
    btn.dataset.idx = String(idx);
    const nicks = (c.nicknames || []).slice(0, 5).join(" · ");
    btn.innerHTML = `
      <span class="atlas-row-avatar">${createAvatarMarkup(c, "mini")}</span>
      <span class="atlas-row-info">
        <div class="atlas-row-name">${highlightText(c.display_name, q)}</div>
        ${nicks ? `<div class="atlas-row-nicks">${highlightText(nicks, q)}</div>` : ""}
        <div class="atlas-row-hook">${escapeHtml(c.hook || "")}</div>
      </span>
    `;
    frag.appendChild(btn);
  });
  body.replaceChildren(frag);
  renderAtlasPreview(atlasVisibleIds[atlasSelectedIdx] || null, { isHover: false });
}

function openAtlas(focusSearch = true) {
  $("modal-backdrop").classList.add("hidden");
  $("shortcuts-backdrop").classList.add("hidden");
  $("chapter-popover").classList.add("hidden");
  $("quit-popover").classList.add("hidden");
  closeStaticDropdowns();
  if (focusSearch && atlasTab === "map") {
    atlasTab = "all";
  }
  $("atlas-backdrop").classList.remove("hidden");
  $("atlas-drawer").classList.remove("hidden");
  renderAtlasTabs();
  renderAtlasBody();
  if (focusSearch) {
    window.setTimeout(() => $("atlas-search").focus(), 20);
  }
}

function closeAtlas() {
  mapHoverId = null;
  openMapDropdown = null;
  $("atlas-drawer").classList.remove("is-map-mode");
  $("atlas-backdrop").classList.add("hidden");
  $("atlas-drawer").classList.add("hidden");
  $("atlas-preview").classList.add("hidden");
  $("atlas-search").blur();
}

function isAtlasOpen() {
  return !$("atlas-drawer").classList.contains("hidden");
}

function moveAtlasSelection(delta) {
  if (!atlasVisibleIds.length) return;
  ignoreHoverUntil = performance.now() + 180;
  atlasSelectedIdx = (atlasSelectedIdx + delta + atlasVisibleIds.length) % atlasVisibleIds.length;
  const rows = $("atlas-body").querySelectorAll(".atlas-row");
  rows.forEach((r, i) => r.classList.toggle("is-selected", i === atlasSelectedIdx));
  rows[atlasSelectedIdx]?.scrollIntoView({ block: "nearest" });
  renderAtlasPreview(atlasVisibleIds[atlasSelectedIdx] || null, { isHover: false });
}

function applyPalette(name) {
  const p = VALID_PALETTES.has(name) ? name : "ember";
  document.documentElement.dataset.palette = p;
  const lbl = $("palette-dd-label");
  if (lbl) lbl.textContent = p[0].toUpperCase() + p.slice(1);
  const menu = $("palette-dd-menu");
  if (menu) {
    menu.querySelectorAll("[data-palette-pick]").forEach((btn) => {
      btn.classList.toggle("is-selected", btn.dataset.palettePick === p);
    });
  }
  try { localStorage.setItem("bk_palette", p); } catch { /* ignore */ }
}

function getOpenStaticDropdownId() {
  for (const id of ["speed-dd", "palette-dd"]) {
    const menu = $(`${id}-menu`);
    if (menu && !menu.classList.contains("hidden")) return id;
  }
  return null;
}

function closeStaticDropdowns() {
  for (const id of ["speed-dd", "palette-dd"]) {
    const wrap = $(id);
    const btn = $(`${id}-btn`);
    const menu = $(`${id}-menu`);
    if (wrap) wrap.classList.remove("is-open");
    if (btn) btn.setAttribute("aria-expanded", "false");
    if (menu) menu.classList.add("hidden");
  }
}

function toggleBackdropOnly(force = null) {
  const shell = $("app");
  const next = force !== null ? Boolean(force) : !shell.classList.contains("is-backdrop-only");
  shell.classList.toggle("is-backdrop-only", next);
  $("btn-backdrop").classList.toggle("is-active", next);
  $("btn-backdrop-exit").classList.toggle("hidden", !next);
  if (next) {
    const label = state.scene?.location_label || "Place background";
    showToast(`${label} — press i or Esc to show characters`);
  } else {
    showToast("Characters shown");
  }
}

function toggleZenMode(force = null) {
  const shell = $("app");
  const next = force !== null ? Boolean(force) : !shell.classList.contains("is-zen");
  shell.classList.toggle("is-zen", next);
  $("btn-zen").classList.toggle("is-active", next);
  $("btn-zen-exit").classList.toggle("hidden", !next);
  try { localStorage.setItem("bk_zen", next ? "1" : "0"); } catch { /* ignore */ }
  showToast(next ? "Zen mode ON (f or Esc to restore bars)" : "Zen mode OFF");
}

function closeAllOverlays() {
  $("modal-backdrop").classList.add("hidden");
  $("shortcuts-backdrop").classList.add("hidden");
  $("chapter-popover").classList.add("hidden");
  $("quit-popover").classList.add("hidden");
  closeAtlas();
}

function adjustSpeed(delta, exact = null) {
  const cur = Number(state.player.speed || 1);
  const next = exact !== null ? exact : Math.max(0.5, Math.min(2.5, Math.round((cur + delta) * 20) / 20));
  control("set_speed", { speed: next }).catch((e) => showToast(e.message));
  showToast(`Speed ${next.toFixed(2)}×`);
}

/* --------------------------------------------------------------------------
   Scrubber Pointer Interaction
   -------------------------------------------------------------------------- */

function bindScrubber() {
  const scrub = $("scrubber");
  const tooltip = $("scrubber-tooltip");

  function posFromEvent(ev) {
    const rect = scrub.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (ev.clientX - rect.left) / Math.max(1, rect.width)));
    const dur = Number(state.player.duration || state.coverage.duration_sec || 0);
    return { ratio, sec: ratio * dur };
  }

  function findChapterLabelAt(sec) {
    let best = null;
    for (const ch of state.chapters) {
      if (ch.start_sec <= sec) best = ch;
      else break;
    }
    return best ? best.label : "";
  }

  scrub.addEventListener("pointermove", (ev) => {
    const { ratio, sec } = posFromEvent(ev);
    tooltip.classList.remove("hidden");
    tooltip.style.left = `${(ratio * 100).toFixed(2)}%`;
    const lbl = findChapterLabelAt(sec);
    tooltip.textContent = lbl ? `${fmtClock(sec)} · ${lbl}` : fmtClock(sec);
    if (isDraggingScrubber) {
      scrubPreviewSec = sec;
      updateTransport();
    }
  });

  scrub.addEventListener("pointerleave", () => {
    if (!isDraggingScrubber) tooltip.classList.add("hidden");
  });

  scrub.addEventListener("pointerdown", (ev) => {
    isDraggingScrubber = true;
    scrub.setPointerCapture(ev.pointerId);
    const { ratio, sec } = posFromEvent(ev);
    scrubPreviewSec = sec;
    tooltip.classList.remove("hidden");
    tooltip.style.left = `${(ratio * 100).toFixed(2)}%`;
    const lbl = findChapterLabelAt(sec);
    tooltip.textContent = lbl ? `${fmtClock(sec)} · ${lbl}` : fmtClock(sec);
    updateTransport();
  });

  scrub.addEventListener("pointerup", (ev) => {
    if (!isDraggingScrubber) return;
    isDraggingScrubber = false;
    scrubPreviewSec = null;
    if (scrub.hasPointerCapture?.(ev.pointerId)) scrub.releasePointerCapture(ev.pointerId);
    const rect = scrub.getBoundingClientRect();
    if (ev.clientX < rect.left || ev.clientX > rect.right || ev.clientY < rect.top || ev.clientY > rect.bottom) {
      tooltip.classList.add("hidden");
    }
    const { sec } = posFromEvent(ev);
    queueSeekAbsolute(sec, () => updateTransport());
  });

  const cancelDrag = () => {
    if (!isDraggingScrubber) return;
    isDraggingScrubber = false;
    scrubPreviewSec = null;
    tooltip.classList.add("hidden");
    updateTransport();
  };
  scrub.addEventListener("pointercancel", cancelDrag);
  scrub.addEventListener("lostpointercapture", cancelDrag);
}

/* --------------------------------------------------------------------------
   Keyboard Router — Full Vim + mpv Bindings
   -------------------------------------------------------------------------- */

function bindKeyboard() {
  document.addEventListener("keydown", (ev) => {
    if (ev.isComposing) return;
    // Universal Ctrl+K Atlas search (borrowed from storytold_learning_manual)
    if ((ev.ctrlKey || ev.metaKey) && !ev.altKey && !ev.shiftKey && ev.key.toLowerCase() === "k") {
      ev.preventDefault();
      openAtlas(true);
      return;
    }
    // Alt+Shift+F Zen focus alias (borrowed from storytold_learning_manual)
    if (ev.altKey && ev.shiftKey && !ev.ctrlKey && !ev.metaKey && ev.key.toLowerCase() === "f") {
      ev.preventDefault();
      toggleZenMode();
      return;
    }
    const active = document.activeElement;
    const isTextInput =
      active &&
      ((active.tagName === "INPUT" && active.type !== "range" && active.type !== "button" && active.type !== "checkbox") ||
        active.tagName === "TEXTAREA" ||
        active.tagName === "SELECT");
    const modalOpen = !$("modal-backdrop").classList.contains("hidden");
    const shortcutsOpen = !$("shortcuts-backdrop").classList.contains("hidden");
    const quitOpen = !$("quit-popover").classList.contains("hidden");

    if (ev.key === "Escape") {
      ev.preventDefault();
      lastGTap = 0;
      const openStaticDd = getOpenStaticDropdownId();
      if (modalOpen) {
        $("modal-backdrop").classList.add("hidden");
      } else if (shortcutsOpen) {
        $("shortcuts-backdrop").classList.add("hidden");
      } else if (quitOpen) {
        $("quit-popover").classList.add("hidden");
      } else if (openStaticDd) {
        closeStaticDropdowns();
        $(`${openStaticDd}-btn`)?.focus();
      } else if (openMapDropdown) {
        openMapDropdown = null;
        syncMapDropdownUI();
      } else if (isTextInput) {
        active.blur();
      } else if (isAtlasOpen() || !$("chapter-popover").classList.contains("hidden")) {
        closeAllOverlays();
      } else if ($("app").classList.contains("is-backdrop-only")) {
        toggleBackdropOnly(false);
      } else if ($("app").classList.contains("is-zen")) {
        toggleZenMode(false);
      } else {
        closeAllOverlays();
      }
      return;
    }

    if (ev.key !== "g") lastGTap = 0;

    if (shortcutsOpen || quitOpen) {
      if (ev.key === "?" && shortcutsOpen) {
        ev.preventDefault();
        $("shortcuts-backdrop").classList.add("hidden");
      }
      return;
    }

    if (modalOpen) {
      const allowWhileModal =
        !isTextInput &&
        !ev.ctrlKey &&
        !ev.metaKey &&
        !ev.altKey &&
        (ev.key === " " ||
          ev.key === "h" ||
          ev.key === "H" ||
          ev.key === "l" ||
          ev.key === "L" ||
          ev.key === "ArrowLeft" ||
          ev.key === "ArrowRight" ||
          ev.key === "m" ||
          ev.key === "s" ||
          ev.key === "[" ||
          ev.key === "]" ||
          ev.key === "=");
      if (!allowWhileModal) return;
    }

    // Allow Enter/Arrow navigation inside Atlas search box
    if (isTextInput) {
      if (active.id === "atlas-search") {
        if (ev.key === "ArrowDown") { ev.preventDefault(); moveAtlasSelection(1); }
        else if (ev.key === "ArrowUp") { ev.preventDefault(); moveAtlasSelection(-1); }
        else if (ev.key === "Enter" && atlasVisibleIds[atlasSelectedIdx]) {
          ev.preventDefault();
          active.blur();
          renderCharacterModal(atlasVisibleIds[atlasSelectedIdx]);
        }
      }
      return;
    }

    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;

    // Atlas navigation mode when drawer is open
    if (isAtlasOpen() && !modalOpen) {
      if (atlasTab === "map" && !$("atlas-search").value.trim()) {
        if (ev.key === "u") { ev.preventDefault(); mapLocked = false; mapHoverId = null; syncMapLockUI(); showToast("Map unlocked (free explore)"); return; }
        if (ev.key === "x") { ev.preventDefault(); mapScopeScene = !mapScopeScene; renderAtlasBody(); return; }
        if (ev.key === "Enter" && mapFocusId) { ev.preventDefault(); renderCharacterModal(mapFocusId); return; }
        if (ev.key === "M") { ev.preventDefault(); closeAtlas(); return; }
      }
      if (atlasTab === "quiz" && !$("atlas-search").value.trim() && quizOrder.length) {
        if (ev.key === "j" || ev.key === "ArrowDown") { ev.preventDefault(); quizIdx = (quizIdx + 1) % quizOrder.length; quizRevealed = false; renderAtlasBody(); return; }
        if (ev.key === "k" || ev.key === "ArrowUp") { ev.preventDefault(); quizIdx = (quizIdx - 1 + quizOrder.length) % quizOrder.length; quizRevealed = false; renderAtlasBody(); return; }
        if (ev.key === "l" || ev.key === "Enter" || ev.key === "ArrowRight") { ev.preventDefault(); quizRevealed = true; renderAtlasBody(); return; }
        if (ev.key === "h" || ev.key === "ArrowLeft") { ev.preventDefault(); quizRevealed = false; renderAtlasBody(); return; }
        if (ev.key === "1") { ev.preventDefault(); markQuizKnown(); renderAtlasBody(); return; }
        if (ev.key === "2") { ev.preventDefault(); const cid = quizOrder[quizIdx]; delete quizMastery[cid]; saveQuizMastery(); quizRevealed = true; renderAtlasBody(); return; }
        if (ev.key === "d") { ev.preventDefault(); quizDir = 1 - quizDir; quizRevealed = false; renderAtlasBody(); return; }
        if (ev.key === "s") { ev.preventDefault(); initQuiz(true); renderAtlasBody(); return; }
      }
      if (ev.key === "j" || ev.key === "ArrowDown") { ev.preventDefault(); moveAtlasSelection(1); return; }
      if (ev.key === "k" || ev.key === "ArrowUp") { ev.preventDefault(); moveAtlasSelection(-1); return; }
      if (ev.key === "Enter" && atlasVisibleIds[atlasSelectedIdx]) {
        ev.preventDefault();
        renderCharacterModal(atlasVisibleIds[atlasSelectedIdx]);
        return;
      }
      if (ev.key === "/" || ev.key === "a") {
        ev.preventDefault();
        if (atlasTab === "map") {
          atlasTab = "all";
          renderAtlasTabs();
          renderAtlasBody();
        }
        $("atlas-search").focus();
        return;
      }
      if (ev.key === "G") {
        ev.preventDefault();
        atlasSelectedIdx = Math.max(0, atlasVisibleIds.length - 1);
        moveAtlasSelection(0);
        return;
      }
      if (ev.key === "g") {
        const now = performance.now();
        if (now - lastGTap < 450) {
          atlasSelectedIdx = 0;
          moveAtlasSelection(0);
          lastGTap = 0;
        } else {
          lastGTap = now;
        }
        return;
      }
    }

    // Global Vim + mpv playback & navigation keys
    switch (ev.key) {
      case " ":
        ev.preventDefault();
        control("toggle_pause").catch(() => {});
        break;
      case "h":
      case "ArrowLeft":
        ev.preventDefault();
        queueSeekRelative(ev.shiftKey ? -30 : -5, () => updateTransport());
        showToast(ev.shiftKey ? "−30s" : "−5s");
        break;
      case "H":
        ev.preventDefault();
        queueSeekRelative(-30, () => updateTransport());
        showToast("−30s");
        break;
      case "l":
      case "ArrowRight":
        ev.preventDefault();
        queueSeekRelative(ev.shiftKey ? 30 : 5, () => updateTransport());
        showToast(ev.shiftKey ? "+30s" : "+5s");
        break;
      case "L":
        ev.preventDefault();
        queueSeekRelative(30, () => updateTransport());
        showToast("+30s");
        break;
      case "j":
      case "ArrowDown":
        ev.preventDefault();
        control("volume_rel", { delta: -5 })
          .then((r) => showToast(`Vol ${Math.round(r.player.volume)}%`))
          .catch(() => {});
        break;
      case "k":
      case "ArrowUp":
        ev.preventDefault();
        control("volume_rel", { delta: 5 })
          .then((r) => showToast(`Vol ${Math.round(r.player.volume)}%`))
          .catch(() => {});
        break;
      case "J":
      case "PageDown":
        ev.preventDefault();
        control("prev_chapter").catch(() => {});
        showToast("Previous chapter");
        break;
      case "K":
      case "PageUp":
        ev.preventDefault();
        control("next_chapter").catch(() => {});
        showToast("Next chapter");
        break;
      case "g": {
        const now = performance.now();
        if (now - lastGTap < 450) {
          ev.preventDefault();
          control("chapter_start").catch(() => {});
          showToast("Chapter start (gg)");
          lastGTap = 0;
        } else {
          lastGTap = now;
        }
        break;
      }
      case "G":
        ev.preventDefault();
        control("chapter_end").catch(() => {});
        showToast("Chapter end (G)");
        break;
      case "m":
        ev.preventDefault();
        control("toggle_mute").catch(() => {});
        break;
      case "s":
        ev.preventDefault();
        control("toggle_trim_silence")
          .then((r) => showToast(r.player.trim_silence ? "Silence trim ON" : "Silence trim OFF (natural pauses)"))
          .catch(() => {});
        break;
      case "r":
        ev.preventDefault();
        control("toggle_loop")
          .then((r) => showToast(r.player.loop_file ? "Loop ON" : "Loop OFF"))
          .catch(() => {});
        break;
      case "b":
        ev.preventDefault();
        control("ab_loop").catch(() => {});
        showToast("A-B loop toggled");
        break;
      case "[":
        ev.preventDefault();
        adjustSpeed(-0.1);
        break;
      case "]":
        ev.preventDefault();
        adjustSpeed(0.1);
        break;
      case "=":
        ev.preventDefault();
        adjustSpeed(0, 1.0);
        break;
      case "t":
        ev.preventDefault();
        togglePeek();
        break;
      case "f":
        ev.preventDefault();
        toggleZenMode();
        break;
      case "p":
        ev.preventDefault();
        togglePeekMode();
        break;
      case "/":
      case "a":
        ev.preventDefault();
        openAtlas(true);
        break;
      case "M":
        ev.preventDefault();
        openAtlasMap((state.scene.in_scene || [])[0] || mapFocusId);
        break;
      case "q":
        ev.preventDefault();
        $("atlas-search").value = "";
        atlasTab = "quiz";
        openAtlas(false);
        break;
      case "i":
        ev.preventDefault();
        toggleBackdropOnly();
        break;
      case "w":
        ev.preventDefault();
        renderLocationModal(state.scene.location_id || "town_overview", state.scene.location_label || "Provincial Town");
        break;
      case "v": {
        ev.preventDefault();
        const order = ["ember", "woodland", "ocean"];
        const cur = document.documentElement.dataset.palette || "ember";
        const next = order[(order.indexOf(cur) + 1) % order.length];
        applyPalette(next);
        showToast(`Palette: ${next[0].toUpperCase() + next.slice(1)}`);
        break;
      }
      case "c":
        ev.preventDefault();
        toggleChapterPopover();
        break;
      case "?":
        ev.preventDefault();
        $("shortcuts-backdrop").classList.toggle("hidden");
        break;
      default:
        if (/^[1-9]$/.test(ev.key)) {
          const idx = Number(ev.key) - 1;
          const cid = visibleOrder[idx];
          if (cid) {
            ev.preventDefault();
            renderCharacterModal(cid);
          }
        }
        break;
    }
  });
}

/* --------------------------------------------------------------------------
   Wire Controls & Startup
   -------------------------------------------------------------------------- */

function bindUI() {
  $("btn-play").addEventListener("click", () => control("toggle_pause").catch(() => {}));
  $("btn-back-30").addEventListener("click", () => queueSeekRelative(-30, () => updateTransport()));
  $("btn-back-5").addEventListener("click", () => queueSeekRelative(-5, () => updateTransport()));
  $("btn-fwd-5").addEventListener("click", () => queueSeekRelative(5, () => updateTransport()));
  $("btn-fwd-30").addEventListener("click", () => queueSeekRelative(30, () => updateTransport()));
  $("btn-prev-ch").addEventListener("click", () => control("prev_chapter").catch(() => {}));
  $("btn-next-ch").addEventListener("click", () => control("next_chapter").catch(() => {}));
  $("btn-silence").addEventListener("click", () => {
    control("toggle_trim_silence")
      .then((r) => showToast(r.player.trim_silence ? "Silence trim ON" : "Silence trim OFF (natural pauses)"))
      .catch(() => {});
  });
  $("btn-loop").addEventListener("click", () => control("toggle_loop").catch(() => {}));
  $("btn-ab-loop").addEventListener("click", () => control("ab_loop").catch(() => {}));
  $("btn-mute").addEventListener("click", () => control("toggle_mute").catch(() => {}));
  const volSlider = $("volume-slider");
  const endVolDrag = (ev) => {
    isDraggingVol = false;
    if (ev?.pointerId !== undefined && volSlider.hasPointerCapture?.(ev.pointerId)) {
      volSlider.releasePointerCapture(ev.pointerId);
    }
  };
  volSlider.addEventListener("pointerdown", (ev) => {
    isDraggingVol = true;
    volSlider.setPointerCapture?.(ev.pointerId);
  });
  volSlider.addEventListener("pointerup", endVolDrag);
  volSlider.addEventListener("pointercancel", endVolDrag);
  volSlider.addEventListener("lostpointercapture", () => { isDraggingVol = false; });
  volSlider.addEventListener("change", (ev) => ev.target.blur());
  volSlider.addEventListener("input", (ev) => {
    const v = Number(ev.target.value);
    if (!state.player.mute) $("volume-val").textContent = `${v}%`;
    pendingVol = v;
    if (volTimer === null) {
      volTimer = window.setTimeout(() => {
        volTimer = null;
        if (pendingVol !== null) {
          const send = pendingVol;
          pendingVol = null;
          control("set_volume", { volume: send }).catch(() => {});
        }
      }, 60);
    }
  });
  const toggleStaticDd = (id) => {
    const wrap = $(id);
    const btn = $(`${id}-btn`);
    const menu = $(`${id}-menu`);
    if (!wrap || !menu) return;
    const willOpen = menu.classList.contains("hidden");
    closeStaticDropdowns();
    if (willOpen) {
      $("chapter-popover").classList.add("hidden");
      $("quit-popover").classList.add("hidden");
      wrap.classList.add("is-open");
      if (btn) btn.setAttribute("aria-expanded", "true");
      menu.classList.remove("hidden");
    }
  };
  $("speed-dd-btn").addEventListener("click", (ev) => {
    ev.stopPropagation();
    toggleStaticDd("speed-dd");
  });
  $("speed-dd-menu").addEventListener("click", (ev) => {
    const pick = ev.target.closest("[data-speed-pick]");
    if (!pick) return;
    ev.stopPropagation();
    adjustSpeed(0, Number(pick.dataset.speedPick));
    closeStaticDropdowns();
  });
  $("palette-dd-btn").addEventListener("click", (ev) => {
    ev.stopPropagation();
    toggleStaticDd("palette-dd");
  });
  $("palette-dd-menu").addEventListener("click", (ev) => {
    const pick = ev.target.closest("[data-palette-pick]");
    if (!pick) return;
    ev.stopPropagation();
    applyPalette(pick.dataset.palettePick);
    closeStaticDropdowns();
    showToast(`Palette: ${pick.textContent.trim()}`);
  });
  document.addEventListener("click", (ev) => {
    if (!ev.target.closest("[data-static-dd]")) closeStaticDropdowns();
  });
  $("btn-backdrop").addEventListener("click", () => toggleBackdropOnly());
  $("btn-backdrop-exit").addEventListener("click", () => toggleBackdropOnly(false));
  $("btn-zen").addEventListener("click", () => toggleZenMode());
  $("btn-zen-exit").addEventListener("click", () => toggleZenMode(false));

  $("btn-peek").addEventListener("click", togglePeek);
  $("location-pill").addEventListener("click", () => {
    renderLocationModal(state.scene.location_id || "town_overview", state.scene.location_label || "Provincial Town");
  });
  $("btn-peek-close").addEventListener("click", togglePeek);
  $("btn-peek-mode").addEventListener("click", togglePeekMode);
  $("btn-atlas").addEventListener("click", () => openAtlas(true));
  $("btn-atlas-close").addEventListener("click", closeAtlas);
  $("atlas-backdrop").addEventListener("click", closeAtlas);
  $("atlas-search").addEventListener("input", () => {
    atlasSelectedIdx = 0;
    renderAtlasBody();
  });
  $("atlas-body").addEventListener("pointerover", (ev) => {
    const q = $("atlas-search").value.trim();
    if (atlasTab === "map" && !q) {
      const node = ev.target.closest("[data-map-node]");
      const nextId = node ? node.dataset.mapNode : null;
      if (nextId === mapHoverId) return;
      mapHoverId = nextId;
      applyMapHighlight(mapHoverId);
      renderAtlasPreview(mapHoverId || mapFocusId, {
        isHover: Boolean(mapHoverId && (mapHoverId !== mapFocusId || !mapLocked)),
      });
      return;
    }
    if (!q && (atlasTab === "quiz" || atlasTab === "rules")) return;
    if (performance.now() < ignoreHoverUntil) return;
    const row = ev.target.closest("[data-open-char]");
    const nextId = row ? row.dataset.openChar : null;
    if (nextId === mapHoverId) return;
    mapHoverId = nextId;
    if (nextId) {
      renderAtlasPreview(nextId, { isHover: true });
    } else if (atlasTab !== "lookalikes" || q) {
      renderAtlasPreview(atlasVisibleIds[atlasSelectedIdx] || null, { isHover: false });
    }
  });
  $("atlas-body").addEventListener("pointerleave", () => {
    const q = $("atlas-search").value.trim();
    if (atlasTab === "map" && !q) {
      if (!mapHoverId) return;
      mapHoverId = null;
      applyMapHighlight(null);
      renderAtlasPreview(mapFocusId, { isHover: false });
      return;
    }
    mapHoverId = null;
    if (!q && (atlasTab === "quiz" || atlasTab === "rules" || atlasTab === "lookalikes")) return;
    renderAtlasPreview(atlasVisibleIds[atlasSelectedIdx] || null, { isHover: false });
  });
  $("atlas-preview").addEventListener("click", (ev) => {
    const pf = ev.target.closest("[data-preview-focus]");
    if (pf) {
      const targetId = pf.dataset.previewFocus;
      const inMap = atlasTab === "map" && !$("atlas-search").value.trim();
      if (inMap) {
        if (mapLocked && targetId === mapFocusId) {
          mapLocked = false;
          mapHoverId = null;
          syncMapLockUI();
        } else {
          mapFocusId = targetId;
          mapLocked = true;
          mapHoverId = null;
          const hasNode = Boolean(
            $("atlas-body").querySelector(`.map-node[data-map-node="${CSS.escape(targetId)}"]`)
          );
          if (!hasNode) {
            mapCircleFilter = "all";
            mapScopeScene = false;
            renderAtlasBody();
          } else {
            syncMapLockUI();
          }
        }
      } else {
        mapHoverId = null;
        const foundIdx = atlasVisibleIds.indexOf(targetId);
        if (foundIdx >= 0) {
          atlasSelectedIdx = foundIdx;
          const rows = $("atlas-body").querySelectorAll(".atlas-row");
          rows.forEach((r, i) => r.classList.toggle("is-selected", i === atlasSelectedIdx));
          rows[atlasSelectedIdx]?.scrollIntoView({ block: "nearest" });
        }
        renderAtlasPreview(targetId, { isHover: false });
      }
    }
  });
  $("atlas-body").addEventListener("dblclick", (ev) => {
    const mapNode = ev.target.closest("[data-map-node]");
    if (mapNode) {
      renderCharacterModal(mapNode.dataset.mapNode);
    }
  });
  $("atlas-body").addEventListener("click", (ev) => {
    const ddToggle = ev.target.closest("[data-dd-toggle]");
    if (ddToggle) {
      ev.stopPropagation();
      const name = ddToggle.dataset.ddToggle;
      openMapDropdown = openMapDropdown === name ? null : name;
      syncMapDropdownUI();
      return;
    }
    const ddPick = ev.target.closest("[data-dd-pick]");
    if (ddPick) {
      ev.stopPropagation();
      if (ddPick.dataset.ddPick === "circle") mapCircleFilter = ddPick.dataset.ddVal;
      else if (ddPick.dataset.ddPick === "kind") mapKindFilter = ddPick.dataset.ddVal;
      openMapDropdown = null;
      renderAtlasBody();
      return;
    }
    const lgKind = ev.target.closest("[data-legend-kind]");
    if (lgKind) {
      const k = lgKind.dataset.legendKind;
      mapKindFilter = mapKindFilter === k ? "all" : k;
      openMapDropdown = null;
      renderAtlasBody();
      return;
    }
    if (ev.target.closest("[data-legend-scene]")) {
      mapScopeScene = !mapScopeScene;
      if (mapScopeScene) mapCircleFilter = "all";
      openMapDropdown = null;
      renderAtlasBody();
      return;
    }
    if (ev.target.closest("[data-map-unlock]")) {
      mapLocked = false;
      mapHoverId = null;
      syncMapLockUI();
      return;
    }
    const mapNode = ev.target.closest("[data-map-node]");
    if (mapNode) {
      const clickedId = mapNode.dataset.mapNode;
      if (mapLocked && clickedId === mapFocusId) {
        // Clicking the locked character again releases the lock back to free explore mode.
        mapLocked = false;
      } else {
        mapFocusId = clickedId;
        mapLocked = true;
      }
      mapHoverId = null;
      syncMapLockUI();
      return;
    }
    const mapScope = ev.target.closest("[data-map-scope]");
    if (mapScope) {
      mapScopeScene = mapScope.dataset.mapScope === "scene";
      if (mapScopeScene) mapCircleFilter = "all";
      openMapDropdown = null;
      renderAtlasBody();
      return;
    }
    const qbtn = ev.target.closest("[data-quiz]");
    if (!qbtn) return;
    const act = qbtn.dataset.quiz;
    const curId = quizOrder[quizIdx];
    if (act === "prev" && quizOrder.length) { quizIdx = (quizIdx - 1 + quizOrder.length) % quizOrder.length; quizRevealed = false; }
    else if (act === "next" && quizOrder.length) { quizIdx = (quizIdx + 1) % quizOrder.length; quizRevealed = false; }
    else if (act === "toggle") { quizRevealed = !quizRevealed; }
    else if (act === "known" && curId) {
      markQuizKnown();
    }
    else if (act === "again" && curId) { delete quizMastery[curId]; saveQuizMastery(); quizRevealed = true; }
    else if (act === "dir") { quizDir = 1 - quizDir; quizRevealed = false; }
    else if (act === "filter") { quizOnlyUnmastered = !quizOnlyUnmastered; initQuiz(false); }
    else if (act === "reset") { quizMastery = {}; saveQuizMastery(); quizOnlyUnmastered = false; initQuiz(false); }
    else if (act === "shuffle") { initQuiz(true); }
    renderAtlasBody();
  });
  $("atlas-tabs").addEventListener("click", (ev) => {
    const tab = ev.target.closest("[data-atlas-tab]");
    if (!tab) return;
    $("atlas-search").value = "";
    atlasTab = tab.dataset.atlasTab;
    atlasSelectedIdx = 0;
    mapHoverId = null;
    openMapDropdown = null;
    renderAtlasTabs();
    renderAtlasBody();
  });

  $("btn-chapters").addEventListener("click", toggleChapterPopover);
  $("btn-hw-reset").addEventListener("click", async () => {
    try {
      const res = await resetHighWater();
      if (res.chapters) state.chapters = res.chapters;
      if (res.high_water_sec !== undefined) state.player.high_water_sec = res.high_water_sec;
      renderChapters();
      updateTransport();
      showToast("Future chapter titles re-locked");
    } catch (e) {
      showToast(e.message);
    }
  });

  $("btn-shortcuts").addEventListener("click", () => $("shortcuts-backdrop").classList.remove("hidden"));
  $("btn-shortcuts-close").addEventListener("click", () => $("shortcuts-backdrop").classList.add("hidden"));
  $("shortcuts-backdrop").addEventListener("click", (ev) => {
    if (ev.target.id === "shortcuts-backdrop") $("shortcuts-backdrop").classList.add("hidden");
  });

  $("btn-modal-close").addEventListener("click", () => $("modal-backdrop").classList.add("hidden"));
  $("modal-backdrop").addEventListener("click", (ev) => {
    if (ev.target.id === "modal-backdrop") $("modal-backdrop").classList.add("hidden");
  });

  $("btn-quit").addEventListener("click", () => {
    const opening = $("quit-popover").classList.contains("hidden");
    if (opening) {
      closeStaticDropdowns();
      $("chapter-popover").classList.add("hidden");
    }
    $("quit-popover").classList.toggle("hidden");
  });
  $("btn-quit-cancel").addEventListener("click", () => $("quit-popover").classList.add("hidden"));
  $("btn-quit-confirm").addEventListener("click", async () => {
    $("quit-popover").classList.add("hidden");
    try {
      await shutdownApp();
    } catch {
      /* ignore */
    }
    $("shutdown-overlay").classList.remove("hidden");
  });

  // Delegated character/look-alike inspection clicks anywhere on page
  document.addEventListener("click", (ev) => {
    const chBtn = ev.target.closest("[data-open-char]");
    if (chBtn) {
      renderCharacterModal(chBtn.dataset.openChar);
      return;
    }
    const laBtn = ev.target.closest("[data-open-lookalike]");
    if (laBtn) {
      renderLookalikeModal(laBtn.dataset.openLookalike);
      return;
    }
    const trig = ev.target.closest("[data-trigger]");
    if (trig) {
      if (trig.dataset.trigger === "open-atlas") openAtlas(true);
      else if (trig.dataset.trigger === "open-map") openAtlasMap(trig.dataset.mapFocus || "");
      else if (trig.dataset.trigger === "toggle-peek") togglePeek();
      return;
    }
    const relPill = ev.target.closest("[data-rel-pair]");
    if (relPill) {
      selectStageRelation(relPill.dataset.relPair, state.scene.in_scene || []);
      return;
    }
    // Dismiss popovers and Map dropdowns on outside click
    if (openMapDropdown && !ev.target.closest(".themed-dd[data-dd]")) {
      openMapDropdown = null;
      syncMapDropdownUI();
    }
    if (!ev.target.closest(".chapter-picker-wrap")) $("chapter-popover").classList.add("hidden");
    if (!ev.target.closest(".quit-wrap")) $("quit-popover").classList.add("hidden");
  });

  document.addEventListener("inspect-char", (ev) => renderCharacterModal(ev.detail));

  bindScrubber();
  bindKeyboard();
}

async function init() {
  try { applyPalette(localStorage.getItem("bk_palette") || "ember"); } catch { applyPalette("ember"); }
  bindUI();
  try {
    if (localStorage.getItem("bk_zen") === "1") {
      $("app").classList.add("is-zen");
      $("btn-zen").classList.add("is-active");
      $("btn-zen-exit").classList.remove("hidden");
    }
  } catch { /* ignore */ }
  try {
    await bootstrap();
    lastPausedState = Boolean(state.player.paused);
    lastSpeedState = Number(state.player.speed || 1);
    lastStageSceneKey = (state.scene.in_scene || []).join(",");
    updateHeader();
    renderScrubberTicks();
    updateTransport();
    visibleOrder = renderStage(state.scene);
    renderChapters();
    applyPeekVisibility();

    const preloadFallback = window.setTimeout(startBackgroundPreload, 1500);
    connectEvents({
      onOpen: () => {
        clearTimeout(preloadFallback);
        startBackgroundPreload();
      },
      onTick: (p) => {
        const wasPaused = lastPausedState;
        const nextPaused = Boolean(p.paused);
        const nextSpeed = Number(p.speed || 1);
        const speedChanged = Math.abs(nextSpeed - lastSpeedState) > 0.001;
        lastPausedState = nextPaused;
        lastSpeedState = nextSpeed;
        updateTransport(p);
        if (state.prefs.peek_enabled) {
          if (wasPaused !== nextPaused || (!nextPaused && speedChanged)) refreshPeek();
          else maybeSyncPeekOnTick(p.position);
        }
      },
      onScene: (scene) => {
        visibleOrder = renderStage(scene);
        updateHeader();
        if (!$("chapter-popover").classList.contains("hidden")) renderChapters();
        const stageKey = (scene.in_scene || []).join(",");
        if (stageKey !== lastStageSceneKey) {
          lastStageSceneKey = stageKey;
          if (isAtlasOpen() && atlasTab === "map" && !$("atlas-search").value.trim()) {
            renderAtlasBody();
          }
        }
        if (state.prefs.peek_enabled) refreshPeek();
      },
      onReconnect: async () => {
        try {
          await bootstrap();
          clearCardCache();
          resetPeekSig();
          lastPausedState = Boolean(state.player.paused);
          lastSpeedState = Number(state.player.speed || 1);
          lastStageSceneKey = (state.scene.in_scene || []).join(",");
          updateHeader();
          renderScrubberTicks();
          updateTransport();
          visibleOrder = renderStage(state.scene);
          renderChapters();
          applyPeekVisibility();
        } catch {
          /* ignore */
        }
      },
      onChapters: () => {
        renderScrubberTicks();
        renderChapters();
      },
      onRelationships: () => {
        renderStageRelations(state.scene.in_scene || [], true);
        if (isAtlasOpen()) {
          const q = $("atlas-search").value.trim();
          if (atlasTab === "map" && !q) {
            renderAtlasBody();
          } else if (q || atlasTab === "all" || atlasTab.startsWith("circle:")) {
            renderAtlasPreview(mapHoverId || atlasVisibleIds[atlasSelectedIdx] || null, {
              isHover: Boolean(mapHoverId),
            });
          }
        }
      },
      onTimeline: () => {
        resetPeekSig();
        updateHeader();
        renderScrubberTicks();
        renderChapters();
        visibleOrder = renderStage(state.scene);
        if (state.prefs.peek_enabled) refreshPeek();
        showToast("Timeline alignment updated live");
      },
      onStatus: (st) => {
        if (st && st.message) showToast(st.message);
      },
      onShutdown: () => $("shutdown-overlay").classList.remove("hidden"),
    });
  } catch (err) {
    $("header-chapter").textContent = `Connection error: ${err.message}`;
  }
}

init();
