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
  renderCharacterModal,
  renderLookalikeModal,
  renderPeek,
  preloadPortraits,
  createAvatarMarkup,
  escapeHtml,
} from "./stage.js";

let visibleOrder = [];
let toastTimer = null;
let peekPollTimer = null;
let lastGTap = 0;
let atlasTab = "all";
let atlasSelectedIdx = 0;
let atlasVisibleIds = [];
let isDraggingScrubber = false;
let isDraggingVol = false;
let volTimer = null;
let pendingVol = null;
let peekRefreshTimer = null;
let quizOrder = [];
let quizIdx = 0;
let quizRevealed = false;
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
  const pos = effectivePosition();
  const dur = Math.max(0, Number(p.duration || state.coverage.duration_sec || 0));
  const hw = Math.max(0, Number(p.high_water_sec || 0));
  const pct = dur > 0 ? Math.min(100, (pos / dur) * 100) : 0;
  const hwPct = dur > 0 ? Math.min(100, (hw / dur) * 100) : 0;
  const covPct = dur > 0 && state.coverage.aligned ? Math.min(100, ((state.coverage.coverage_end_sec || 0) / dur) * 100) : 0;

  $("time-elapsed").textContent = fmtClock(pos);
  $("time-remaining").textContent = `-${fmtClock(Math.max(0, dur - pos))}`;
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

  $("play-icon").innerHTML = p.paused ? "&#9654;" : "&#10074;&#10074;";
  $("btn-loop").classList.toggle("is-active", Boolean(p.loop_file));
  $("btn-ab-loop").classList.toggle("is-active", p.ab_loop_a !== null || p.ab_loop_b !== null);
  $("btn-ab-loop").textContent = p.ab_loop_a !== null && p.ab_loop_b === null ? "A→…" : "A-B";

  const vol = Math.round(Number(p.volume ?? 100));
  if (!isDraggingVol) $("volume-slider").value = String(vol);
  $("volume-val").textContent = p.mute ? "Mute" : `${vol}%`;
  $("btn-mute").classList.toggle("is-active", Boolean(p.mute));
  $("btn-mute").textContent = p.mute ? "Muted" : "Vol";

  const spdStr = String(Number(Number(p.speed || 1).toFixed(2)));
  const sel = $("speed-select");
  if (![...sel.options].some((o) => o.value === spdStr)) {
    const opt = document.createElement("option");
    opt.value = spdStr;
    opt.textContent = `${spdStr}×`;
    sel.appendChild(opt);
  }
  sel.value = spdStr;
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
  pop.classList.toggle("hidden");
  if (opening) {
    renderChapters();
    pop.querySelector(".chapter-item.is-current")?.scrollIntoView({ block: "center" });
  }
}

function schedulePeekRefresh() {
  if (!state.prefs.peek_enabled) return;
  clearTimeout(peekRefreshTimer);
  peekRefreshTimer = window.setTimeout(refreshPeek, 180);
}

async function refreshPeek() {
  if (!state.prefs.peek_enabled) return;
  try {
    const data = await fetchPeek(state.prefs.peek_paragraph_mode ? 8 : 2);
    renderPeek(data);
  } catch {
    /* ignore transient */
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
  clearInterval(peekPollTimer);
  if (on) {
    refreshPeek();
    peekPollTimer = window.setInterval(refreshPeek, 1500);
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

function highlightText(rawText, query) {
  const q = String(query || "").trim().toLowerCase();
  const s = String(rawText || "");
  if (!q) return escapeHtml(s);
  const tokens = [...new Set(q.split(/\s+/).filter(Boolean))];
  const marks = new Set();
  const low = s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  for (const tok of tokens) {
    const idx = low.indexOf(tok);
    if (idx >= 0) {
      for (let i = idx; i < idx + tok.length; i++) marks.add(i);
    } else {
      const sub = subsequenceMatch(s, tok);
      if (sub) for (const pos of sub.positions) marks.add(pos);
    }
  }
  if (!marks.size) return escapeHtml(s);
  let out = "";
  let inMark = false;
  for (let i = 0; i < s.length; i++) {
    const want = marks.has(i);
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
    [char.display_name, 140],
    [char.short_name, 130],
    [char.patronymic || "", 80],
    ...(char.nicknames || []).map((n) => [n, 120]),
    ...(char.variants || []).map((v) => [v, 90]),
    [char.hook || "", 20],
    [char.role || "", 10],
    ...(char.connections || []).map((c) => [c, 15]),
  ];
  let best = 0;
  for (const [raw, bonus] of fields) {
    if (!raw) continue;
    const low = raw.toLowerCase();
    if (low === q) return 1000 + bonus;
    if (low.startsWith(q)) best = Math.max(best, 800 + bonus - low.length);
    else if (low.includes(q)) best = Math.max(best, 520 + bonus - low.indexOf(q));
    else if (qf.length >= 2 && foldFuzzy(low).includes(qf)) {
      best = Math.max(best, 400 + bonus);
    } else if (bonus >= 80 && tokens.length === 1) {
      const sub = subsequenceMatch(low, tokens[0]);
      if (sub) best = Math.max(best, sub.score + bonus);
    }
  }
  return best;
}

function initQuiz(shuffle = false) {
  const chars = [...(state.charactersData.characters || [])];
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
  const tabs = [
    { id: "all", label: "All (44)" },
    ...(state.charactersData.circles || []).map((c) => ({ id: `circle:${c.id}`, label: c.short })),
    { id: "lookalikes", label: "Look-Alikes" },
    { id: "rules", label: "Name Rules" },
    { id: "quiz", label: "Self-Test" },
  ];
  nav.innerHTML = tabs
    .map((t) => `<button type="button" class="atlas-tab${atlasTab === t.id ? " is-active" : ""}" data-atlas-tab="${t.id}">${escapeHtml(t.label)}</button>`)
    .join("");
}

function renderAtlasBody() {
  const body = $("atlas-body");
  const countEl = $("atlas-match-count");
  const q = $("atlas-search").value.trim();

  if (!q && atlasTab === "quiz") {
    atlasVisibleIds = [];
    if (!quizOrder.length) initQuiz(false);
    const char = state.charMap.get(quizOrder[quizIdx]);
    if (!char) return;
    const circle = state.circleMap.get(char.circle) || { color: "#b09662", name: char.circle };
    countEl.textContent = `${quizIdx + 1}/${quizOrder.length}`;
    body.innerHTML = `
      <div class="quiz-card" style="--circle-color:${circle.color}">
        <div class="quiz-top">
          <span class="circle-badge">${escapeHtml(circle.name)}</span>
          <span class="tabular">Card ${quizIdx + 1} of ${quizOrder.length}</span>
        </div>
        <div class="quiz-portrait">${createAvatarMarkup(char, "card")}</div>
        <p style="margin:0;font-size:12px;color:var(--text-muted)">Who is this? Recall full name &amp; nicknames before revealing.</p>
        <div class="quiz-answer${quizRevealed ? "" : " is-hidden"}">
          <h3 class="char-name" style="margin:0;font-size:21px">${escapeHtml(char.display_name)}</h3>
          <div class="nick-row" style="justify-content:center">${(char.nicknames || []).map((n) => `<span class="nick-pill">${escapeHtml(n)}</span>`).join("")}</div>
          <p class="char-hook" style="text-align:left;max-width:100%">${escapeHtml(char.hook || "")}</p>
        </div>
        <div class="quiz-actions">
          <button type="button" class="btn-subtle" data-quiz="prev">Prev (k)</button>
          <button type="button" class="btn-amber" data-quiz="toggle">${quizRevealed ? "Hide (h)" : "Reveal (l / Enter)"}</button>
          <button type="button" class="btn-subtle" data-quiz="next">Next (j)</button>
          <button type="button" class="btn-ghost" data-quiz="shuffle">Shuffle (s)</button>
        </div>
      </div>
    `;
    return;
  }

  if (!q && atlasTab === "lookalikes") {
    atlasVisibleIds = [];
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
    countEl.textContent = "4 rules";
    body.innerHTML = (state.charactersData.naming_rules || []).map((r) => `
      <div class="ref-card is-rule">
        <h3>${escapeHtml(r.rule)}</h3>
        <p>${escapeHtml(r.detail)}</p>
        <p style="color:#e6cfa9;font-family:var(--font-serif);font-style:italic">${escapeHtml(r.example)}</p>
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
}

function openAtlas(focusSearch = true) {
  $("atlas-backdrop").classList.remove("hidden");
  $("atlas-drawer").classList.remove("hidden");
  renderAtlasTabs();
  renderAtlasBody();
  if (focusSearch) {
    window.setTimeout(() => $("atlas-search").focus(), 20);
  }
}

function closeAtlas() {
  $("atlas-backdrop").classList.add("hidden");
  $("atlas-drawer").classList.add("hidden");
  $("atlas-search").blur();
}

function isAtlasOpen() {
  return !$("atlas-drawer").classList.contains("hidden");
}

function moveAtlasSelection(delta) {
  if (!atlasVisibleIds.length) return;
  atlasSelectedIdx = (atlasSelectedIdx + delta + atlasVisibleIds.length) % atlasVisibleIds.length;
  const rows = $("atlas-body").querySelectorAll(".atlas-row");
  rows.forEach((r, i) => r.classList.toggle("is-selected", i === atlasSelectedIdx));
  rows[atlasSelectedIdx]?.scrollIntoView({ block: "nearest" });
}

function applyPalette(name) {
  const p = VALID_PALETTES.has(name) ? name : "ember";
  document.documentElement.dataset.palette = p;
  const sel = $("palette-select");
  if (sel) sel.value = p;
  try { localStorage.setItem("bk_palette", p); } catch { /* ignore */ }
}

function toggleZenMode(force = null) {
  const shell = $("app");
  const next = force !== null ? Boolean(force) : !shell.classList.contains("is-zen");
  shell.classList.toggle("is-zen", next);
  $("btn-zen").classList.toggle("is-active", next);
  $("btn-zen-exit").classList.toggle("hidden", !next);
  try { localStorage.setItem("bk_zen", next ? "1" : "0"); } catch { /* ignore */ }
  showToast(next ? "Zen mode ON (f or Esc to restore)" : "Zen mode OFF");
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
      queueSeekAbsolute(sec, () => updateTransport());
    }
  });

  scrub.addEventListener("pointerleave", () => {
    if (!isDraggingScrubber) tooltip.classList.add("hidden");
  });

  scrub.addEventListener("pointerdown", (ev) => {
    isDraggingScrubber = true;
    scrub.setPointerCapture(ev.pointerId);
    const { sec } = posFromEvent(ev);
    queueSeekAbsolute(sec, () => updateTransport());
  });

  scrub.addEventListener("pointerup", (ev) => {
    if (!isDraggingScrubber) return;
    isDraggingScrubber = false;
    scrub.releasePointerCapture(ev.pointerId);
    const { sec } = posFromEvent(ev);
    queueSeekAbsolute(sec, () => updateTransport());
    schedulePeekRefresh();
  });

  const cancelDrag = () => {
    if (!isDraggingScrubber) return;
    isDraggingScrubber = false;
    tooltip.classList.add("hidden");
  };
  scrub.addEventListener("pointercancel", cancelDrag);
  scrub.addEventListener("lostpointercapture", cancelDrag);
}

/* --------------------------------------------------------------------------
   Keyboard Router — Full Vim + mpv Bindings
   -------------------------------------------------------------------------- */

function bindKeyboard() {
  document.addEventListener("keydown", (ev) => {
    const active = document.activeElement;
    const isTextInput =
      active &&
      ((active.tagName === "INPUT" && active.type !== "range" && active.type !== "button" && active.type !== "checkbox") ||
        active.tagName === "TEXTAREA");
    const modalOpen = !$("modal-backdrop").classList.contains("hidden");
    const shortcutsOpen = !$("shortcuts-backdrop").classList.contains("hidden");
    const quitOpen = !$("quit-popover").classList.contains("hidden");

    if (ev.key === "Escape") {
      ev.preventDefault();
      lastGTap = 0;
      if (modalOpen) {
        $("modal-backdrop").classList.add("hidden");
      } else if (shortcutsOpen) {
        $("shortcuts-backdrop").classList.add("hidden");
      } else if (quitOpen) {
        $("quit-popover").classList.add("hidden");
      } else if (isTextInput) {
        active.blur();
      } else if (isAtlasOpen() || !$("chapter-popover").classList.contains("hidden")) {
        closeAllOverlays();
      } else if ($("app").classList.contains("is-zen")) {
        toggleZenMode(false);
      } else {
        closeAllOverlays();
      }
      return;
    }

    if (ev.key !== "g") lastGTap = 0;

    if (modalOpen || shortcutsOpen || quitOpen) {
      if (ev.key === "?" && shortcutsOpen) {
        ev.preventDefault();
        $("shortcuts-backdrop").classList.add("hidden");
      }
      return;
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
    if (isAtlasOpen()) {
      if (atlasTab === "quiz" && !$("atlas-search").value.trim()) {
        if (ev.key === "j" || ev.key === "ArrowDown") { ev.preventDefault(); quizIdx = (quizIdx + 1) % quizOrder.length; quizRevealed = false; renderAtlasBody(); return; }
        if (ev.key === "k" || ev.key === "ArrowUp") { ev.preventDefault(); quizIdx = (quizIdx - 1 + quizOrder.length) % quizOrder.length; quizRevealed = false; renderAtlasBody(); return; }
        if (ev.key === "l" || ev.key === "Enter" || ev.key === "ArrowRight") { ev.preventDefault(); quizRevealed = true; renderAtlasBody(); return; }
        if (ev.key === "h" || ev.key === "ArrowLeft") { ev.preventDefault(); quizRevealed = false; renderAtlasBody(); return; }
        if (ev.key === "s") { ev.preventDefault(); initQuiz(true); renderAtlasBody(); return; }
      }
      if (ev.key === "j" || ev.key === "ArrowDown") { ev.preventDefault(); moveAtlasSelection(1); return; }
      if (ev.key === "k" || ev.key === "ArrowUp") { ev.preventDefault(); moveAtlasSelection(-1); return; }
      if (ev.key === "Enter" && atlasVisibleIds[atlasSelectedIdx]) {
        ev.preventDefault();
        renderCharacterModal(atlasVisibleIds[atlasSelectedIdx]);
        return;
      }
      if (ev.key === "/" || ev.key === "a") { ev.preventDefault(); $("atlas-search").focus(); return; }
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
        queueSeekRelative(ev.shiftKey ? -30 : -5, () => { updateTransport(); schedulePeekRefresh(); });
        showToast(ev.shiftKey ? "−30s" : "−5s");
        break;
      case "H":
        ev.preventDefault();
        queueSeekRelative(-30, () => { updateTransport(); schedulePeekRefresh(); });
        showToast("−30s");
        break;
      case "l":
      case "ArrowRight":
        ev.preventDefault();
        queueSeekRelative(ev.shiftKey ? 30 : 5, () => { updateTransport(); schedulePeekRefresh(); });
        showToast(ev.shiftKey ? "+30s" : "+5s");
        break;
      case "L":
        ev.preventDefault();
        queueSeekRelative(30, () => { updateTransport(); schedulePeekRefresh(); });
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
  $("btn-back-30").addEventListener("click", () => queueSeekRelative(-30, () => { updateTransport(); schedulePeekRefresh(); }));
  $("btn-back-5").addEventListener("click", () => queueSeekRelative(-5, () => { updateTransport(); schedulePeekRefresh(); }));
  $("btn-fwd-5").addEventListener("click", () => queueSeekRelative(5, () => { updateTransport(); schedulePeekRefresh(); }));
  $("btn-fwd-30").addEventListener("click", () => queueSeekRelative(30, () => { updateTransport(); schedulePeekRefresh(); }));
  $("btn-prev-ch").addEventListener("click", () => control("prev_chapter").catch(() => {}));
  $("btn-next-ch").addEventListener("click", () => control("next_chapter").catch(() => {}));
  $("btn-loop").addEventListener("click", () => control("toggle_loop").catch(() => {}));
  $("btn-ab-loop").addEventListener("click", () => control("ab_loop").catch(() => {}));
  $("btn-mute").addEventListener("click", () => control("toggle_mute").catch(() => {}));
  const volSlider = $("volume-slider");
  volSlider.addEventListener("pointerdown", () => { isDraggingVol = true; });
  volSlider.addEventListener("pointerup", () => { isDraggingVol = false; });
  volSlider.addEventListener("pointercancel", () => { isDraggingVol = false; });
  volSlider.addEventListener("change", (ev) => ev.target.blur());
  volSlider.addEventListener("input", (ev) => {
    const v = Number(ev.target.value);
    $("volume-val").textContent = `${v}%`;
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
  $("speed-select").addEventListener("change", (ev) => {
    adjustSpeed(0, Number(ev.target.value));
    ev.target.blur();
  });

  $("palette-select").addEventListener("change", (ev) => {
    applyPalette(ev.target.value);
    ev.target.blur();
    showToast(`Palette: ${ev.target.options[ev.target.selectedIndex].text}`);
  });
  $("btn-zen").addEventListener("click", () => toggleZenMode());
  $("btn-zen-exit").addEventListener("click", () => toggleZenMode(false));

  $("btn-peek").addEventListener("click", togglePeek);
  $("btn-peek-close").addEventListener("click", togglePeek);
  $("btn-peek-mode").addEventListener("click", togglePeekMode);
  $("btn-atlas").addEventListener("click", () => openAtlas(true));
  $("btn-atlas-close").addEventListener("click", closeAtlas);
  $("atlas-backdrop").addEventListener("click", closeAtlas);
  $("atlas-search").addEventListener("input", () => {
    atlasSelectedIdx = 0;
    renderAtlasBody();
  });
  $("atlas-body").addEventListener("click", (ev) => {
    const qbtn = ev.target.closest("[data-quiz]");
    if (!qbtn) return;
    const act = qbtn.dataset.quiz;
    if (act === "prev") { quizIdx = (quizIdx - 1 + quizOrder.length) % quizOrder.length; quizRevealed = false; }
    else if (act === "next") { quizIdx = (quizIdx + 1) % quizOrder.length; quizRevealed = false; }
    else if (act === "toggle") { quizRevealed = !quizRevealed; }
    else if (act === "shuffle") { initQuiz(true); }
    renderAtlasBody();
  });
  $("atlas-tabs").addEventListener("click", (ev) => {
    const tab = ev.target.closest("[data-atlas-tab]");
    if (!tab) return;
    atlasTab = tab.dataset.atlasTab;
    atlasSelectedIdx = 0;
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

  $("btn-quit").addEventListener("click", () => $("quit-popover").classList.toggle("hidden"));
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
      else if (trig.dataset.trigger === "toggle-peek") togglePeek();
    }
    // Dismiss popovers on outside click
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
    preloadPortraits();
    updateHeader();
    renderScrubberTicks();
    updateTransport();
    visibleOrder = renderStage(state.scene);
    renderChapters();
    applyPeekVisibility();

    connectEvents({
      onTick: () => updateTransport(),
      onScene: (scene) => {
        visibleOrder = renderStage(scene);
        updateHeader();
        if (!$("chapter-popover").classList.contains("hidden")) renderChapters();
        if (state.prefs.peek_enabled) refreshPeek();
      },
      onReconnect: async () => {
        try {
          await bootstrap();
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
      onTimeline: () => {
        updateHeader();
        renderScrubberTicks();
        renderChapters();
        visibleOrder = renderStage(state.scene);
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
