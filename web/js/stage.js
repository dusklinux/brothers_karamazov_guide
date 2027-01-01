/**
 * Two-tier reactive character stage, antique monogram medallions,
 * character detail modal, look-alike comparison, and playhead-capped Line Peek.
 */

import { state, getRelationBetween } from "./api.js";

const cardNodeCache = new Map();
const mentionNodeCache = new Map();
let currentStageKey = "";
let currentMentionKey = "";
let currentRelKey = "";
let selectedRelPair = "";
let lastPeekSig = "";
let backgroundPreloadStarted = false;

const FLUID_EASE = "cubic-bezier(0.22, 1, 0.36, 1)";
const REDUCED_MOTION = () =>
  typeof window !== "undefined" &&
  window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

export function startBackgroundPreload() {
  if (backgroundPreloadStarted) return;
  backgroundPreloadStarted = true;
  const urls = [];
  for (const rel of Object.values(state.locations || {})) {
    const u = `/${rel}`;
    if (u !== currentBgUrl) urls.push(u);
  }
  for (const char of state.charMap.values()) {
    if (char.portrait_url) urls.push(char.portrait_url);
  }
  if (!urls.length) return;

  let cursor = 0;
  const CONCURRENCY = 2;
  const schedule = (fn, timeout) => {
    if (typeof window.requestIdleCallback === "function") {
      window.requestIdleCallback(fn, { timeout });
    } else {
      window.setTimeout(fn, 35);
    }
  };
  const loadNext = () => {
    if (cursor >= urls.length) return;
    const url = urls[cursor++];
    const img = new Image();
    img.decoding = "async";
    const done = () => schedule(loadNext, 500);
    img.onload = done;
    img.onerror = done;
    img.src = url;
  };
  for (let i = 0; i < Math.min(CONCURRENCY, urls.length); i++) {
    schedule(loadNext, 600);
  }
}

function animateFlip(oldRects, entries) {
  if (REDUCED_MOTION()) return;
  // Gentle fade-scale entrance for newly added cards
  for (const node of entries) {
    if (typeof node.animate === "function") {
      node.animate(
        [
          { opacity: 0, transform: "translateY(12px) scale(0.975)" },
          { opacity: 1, transform: "translateY(0) scale(1)" },
        ],
        { duration: 400, easing: FLUID_EASE, fill: "backwards" }
      );
    }
  }
  // Pure translation FLIP glide for persisting cards (zero portrait aspect distortion)
  for (const [cid, prevRect] of oldRects.entries()) {
    const node = cardNodeCache.get(cid);
    if (!node || typeof node.animate !== "function") continue;
    const nextRect = node.getBoundingClientRect();
    const dx = prevRect.left - nextRect.left;
    const dy = prevRect.top - nextRect.top;
    if (Math.abs(dx) < 1 && Math.abs(dy) < 1) {
      continue;
    }
    node.animate(
      [
        { transform: `translate(${dx}px, ${dy}px)` },
        { transform: "translate(0, 0)" },
      ],
      { duration: 420, easing: FLUID_EASE }
    );
  }
}

function circleOf(char) {
  return state.circleMap.get(char.circle) || { id: char.circle, name: char.circle, short: char.circle, color: "#b09662" };
}

export function createAvatarMarkup(char, size = "card") {
  const circle = circleOf(char);
  if (char.portrait_url) {
    return `<img class="portrait-img" src="${escapeHtml(char.portrait_url)}" alt="${escapeHtml(char.display_name)}" decoding="async">`;
  }
  if (size === "mini") {
    return `<span style="color:${circle.color}">${escapeHtml(char.initials || "?")}</span>`;
  }
  return `
    <div class="medallion" style="--circle-color:${circle.color}">
      <span class="medallion-initials">${escapeHtml(char.initials || "?")}</span>
      <span class="medallion-circle">${escapeHtml(circle.short)}</span>
    </div>
  `;
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const CONNECTION_LINK_MAP = new Map([
  ["Mme. Khokhlakova", "khokhlakova"], ["Madame Khokhlakova", "khokhlakova"], ["Khokhlakova", "khokhlakova"],
  ["Lt.-Col. Verkhovtsev", "verkhovtsev"], ["Verkhovtsev", "verkhovtsev"],
  ["Father Superior", "abbot"], ["Abbot", "abbot"],
  ["Anna Krasotkina", "anna_krasotkina"], ["Krasotkina", "anna_krasotkina"],
  ["Herzenstube", "herzenstube"], ["Perkhotin", "perkhotin"], ["Prokhorovna", "prokhorovna"],
  ["Smerdyakov", "smerdyakov"], ["Grushenka", "grushenka"], ["Snegiryov", "snegiryov"],
  ["Katerina", "katerina"], ["Adelaida", "adelaida"], ["Samsonov", "samsonov"],
  ["Ferapont", "ferapont"], ["Polyonov", "polyonov"], ["Kalganov", "kalganov"],
  ["Lizaveta", "lizaveta"], ["Maksimov", "maksimov"], ["Alyosha", "alexei"],
  ["Aleksey", "alexei"], ["Grigory", "grigory"], ["Ilyusha", "ilyusha"],
  ["Varvara", "varvara"], ["Rakitin", "rakitin"], ["Porfiry", "porfiry"],
  ["Afanasy", "afanasy"], ["Dmitry", "dmitry"], ["Fyodor", "fyodor"],
  ["Zosima", "zosima"], ["Miusov", "miusov"], ["Agafya", "agafya"],
  ["Markel", "markel"], ["Mitya", "dmitry"], ["Katya", "katerina"],
  ["Marfa", "marfa"], ["Sofya", "sofya"], ["Fenya", "fenya"],
  ["Paisy", "paisy"], ["Iosif", "iosif"], ["Arina", "arina"],
  ["Kolya", "kolya"], ["Ivan", "ivan"], ["Foma", "foma"],
  ["Lise", "lise"], ["Nina", "nina"],
]);

const CONNECTION_LINK_RE = new RegExp(
  `\\b(?:${[...CONNECTION_LINK_MAP.keys()]
    .sort((a, b) => b.length - a.length)
    .map((k) => k.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
    .join("|")})\\b`,
  "g"
);

function linkifyConnections(text, selfId) {
  const raw = String(text ?? "");
  const used = new Set();
  let out = "";
  let cursor = 0;
  CONNECTION_LINK_RE.lastIndex = 0;
  let m;
  while ((m = CONNECTION_LINK_RE.exec(raw)) !== null) {
    const label = m[0];
    const cid = CONNECTION_LINK_MAP.get(label);
    if (
      !cid ||
      cid === selfId ||
      !state.charMap.has(cid) ||
      used.has(cid) ||
      (label === "Katerina" && /^\s+(?:Osipovna|Khokhlakova)\b/.test(raw.slice(m.index + label.length)))
    ) {
      continue;
    }
    used.add(cid);
    out += escapeHtml(raw.slice(cursor, m.index));
    out += `<button type="button" class="inline-char-link" data-open-char="${cid}">${escapeHtml(label)}</button>`;
    cursor = m.index + label.length;
  }
  out += escapeHtml(raw.slice(cursor));
  return out;
}

function buildCharacterCard(char, { isHero = false, keyNum = null, isModal = false } = {}) {
  const circle = circleOf(char);
  const el = document.createElement("article");
  el.className = `char-card${isHero ? " is-hero" : ""}`;
  el.dataset.charId = char.id;
  el.style.setProperty("--circle-color", circle.color);

  const nicks = (char.nicknames || []).filter((n) => n && n.toLowerCase() !== char.display_name.toLowerCase());
  const variants = char.variants || [];
  const lookalikeGroup = char.lookalike_group ? state.lookalikeMap.get(char.lookalike_group) : null;

  const connHtml = (char.connections || [])
    .map((conn) => `<li>${linkifyConnections(conn, char.id)}</li>`)
    .join("");

  el.innerHTML = `
    <div class="portrait-frame">
      ${keyNum !== null ? `<span class="key-badge" title="Press ${keyNum} to inspect">${keyNum}</span>` : ""}
      <span class="speaking-pill">Speaking</span>
      ${createAvatarMarkup(char, "card")}
    </div>
    <div class="card-body">
      <div class="card-head">
        <div class="card-badges">
          <span class="circle-badge">${escapeHtml(circle.name)}</span>
          ${char.age ? `<span class="age-badge">${escapeHtml(char.age)}</span>` : ""}
          ${lookalikeGroup ? `<button type="button" class="lookalike-btn" data-open-lookalike="${escapeHtml(lookalikeGroup.id)}" title="${escapeHtml(lookalikeGroup.note)}">&#9888; Look-alike</button>` : ""}
        </div>
        <h3 class="char-name">${escapeHtml(char.display_name)}</h3>
        ${variants.length ? `<div class="char-variants">Variants: ${escapeHtml(variants.join(" · "))}</div>` : ""}
      </div>
      ${nicks.length ? `<div class="nick-row">${nicks.map((n) => `<span class="nick-pill">${escapeHtml(n)}</span>`).join("")}</div>` : ""}
      ${char.hook ? `<p class="char-hook">${escapeHtml(char.hook)}</p>` : ""}
      <p class="char-role">${escapeHtml(char.role || "")}</p>
      ${connHtml ? `<ul class="char-connections">${connHtml}</ul>` : ""}
    </div>
  `;

  if (!isModal) {
    el.addEventListener("click", (ev) => {
      if (ev.target.closest("[data-open-char], [data-open-lookalike]")) return;
      el.dispatchEvent(new CustomEvent("inspect-char", { detail: char.id, bubbles: true }));
    });
    el.style.cursor = "pointer";
  }

  return el;
}

let activeBgLayer = 0;
let currentBgUrl = "";
let bgSwapRaf = 0;
let bgSwapToken = 0;
const LOCATION_FALLBACKS = {
  monastery_cell: "monastery_hermitage",
  market_square: "town_overview",
  country_road: "town_overview",
  schoolboys_lane: "town_overview",
};

export function resolveLocationUrl(locId) {
  const locs = state.locations || {};
  if (locId && locs[locId]) return `/${locs[locId]}`;
  const fb = LOCATION_FALLBACKS[locId];
  if (fb && locs[fb]) return `/${locs[fb]}`;
  if (locs.town_overview) return `/${locs.town_overview}`;
  return "";
}

export function updateBackdrop(locId) {
  const url = resolveLocationUrl(locId);
  if (!url || url === currentBgUrl) return;
  currentBgUrl = url;
  const la = document.getElementById("bg-layer-a");
  const lb = document.getElementById("bg-layer-b");
  if (!la || !lb) return;
  if (bgSwapRaf) {
    cancelAnimationFrame(bgSwapRaf);
    bgSwapRaf = 0;
  }
  const token = ++bgSwapToken;
  const commitSwap = () => {
    if (token !== bgSwapToken) return;
    const incoming = activeBgLayer === 0 ? lb : la;
    const outgoing = activeBgLayer === 0 ? la : lb;
    incoming.style.backgroundImage = `url("${url}")`;
    // Wait one frame so browser applies image before opacity transition
    bgSwapRaf = requestAnimationFrame(() => {
      bgSwapRaf = 0;
      if (token !== bgSwapToken) return;
      incoming.classList.add("is-active");
      outgoing.classList.remove("is-active");
      activeBgLayer = 1 - activeBgLayer;
    });
  };
  const img = new Image();
  img.decoding = "async";
  img.src = url;
  if (typeof img.decode === "function") {
    img.decode().then(commitSwap, commitSwap);
  } else {
    commitSwap();
  }
}

export function renderLocationModal(locId, label) {
  const url = resolveLocationUrl(locId);
  if (!url) return false;
  const content = document.getElementById("modal-content");
  content.innerHTML = `
    <div style="padding:18px 20px">
      <h2 class="modal-heading" style="margin-bottom:10px">${escapeHtml(label || "Location")}</h2>
      <img class="location-modal-img" src="${escapeHtml(url)}" alt="${escapeHtml(label || "Location")}">
    </div>
  `;
  document.getElementById("modal-backdrop").classList.remove("hidden");
  return true;
}

export function renderStage(scene) {
  updateBackdrop(scene.location_id || "town_overview");
  const grid = document.getElementById("stage-grid");
  const metaRow = document.getElementById("stage-status-bar");
  const modeBadge = document.getElementById("stage-mode-badge");
  const mentionedSection = document.getElementById("mentioned-section");
  const mentionedStrip = document.getElementById("mentioned-strip");

  const inSceneIds = (scene.in_scene || []).filter((id) => state.charMap.has(id)).slice(0, 4);
  const speakingSet = new Set(scene.speaking || []);
  const mentionedIds = (scene.mentioned || []).filter((id) => state.charMap.has(id) && !inSceneIds.includes(id)).slice(0, 6);

  grid.dataset.count = String(inSceneIds.length);

  if (inSceneIds.length === 0) {
    metaRow.classList.add("hidden");
    const narrKey = `narr:${scene.chapter_label}:${scene.aligned}`;
    if (currentStageKey !== narrKey) {
      currentStageKey = narrKey;
      cardNodeCache.clear();
      const subtitle = scene.aligned
        ? "No character dialogue in this passage — listen freely, or press / anytime to look up a Russian name."
        : "Alignment is building in the background — play right away and press / anytime for the 44-character Spoiler-Free Atlas.";
      const narr = document.createElement("article");
      narr.className = "narration-card";
      narr.innerHTML = `
        <img class="narration-cover" src="/cover.jpg" alt="The Brothers Karamazov cover">
        <span class="narration-badge">${scene.aligned ? "Narration" : "Listening Mode"}</span>
        <h1 class="narration-title">${escapeHtml(scene.chapter_label || "The Brothers Karamazov")}</h1>
        <p class="narration-sub">${escapeHtml(subtitle)}</p>
        <div class="narration-actions">
          <button type="button" class="btn-amber" data-trigger="open-atlas">Open Character Atlas (/)</button>
          <button type="button" class="btn-ghost" data-trigger="toggle-peek">Line Peek (t)</button>
        </div>
      `;
      grid.replaceChildren(narr);
      animateFlip(new Map(), [narr]);
    }
  } else {
    metaRow.classList.remove("hidden");
    const isFocus = scene.mode === "focus";
    const hasPrimaryFocus = isFocus && inSceneIds.length > 1 && speakingSet.size === 0;
    modeBadge.textContent = isFocus ? "Focus · Narration" : (speakingSet.size > 0 ? "Dialogue · In Scene" : "In Scene");
    modeBadge.classList.toggle("mode-focus", isFocus);
    grid.classList.toggle("has-speaker", speakingSet.size > 0 && inSceneIds.length > 1);
    grid.classList.toggle("has-primary-focus", hasPrimaryFocus);

    const newKey = inSceneIds.join(",");
    if (newKey !== currentStageKey) {
      // Snapshot current positions before mutating the grid (FLIP First)
      const oldRects = new Map();
      for (const [cid, node] of cardNodeCache.entries()) {
        if (inSceneIds.includes(cid) && node.isConnected) {
          if (typeof node.getAnimations === "function") {
            for (const anim of node.getAnimations()) anim.cancel();
          }
          oldRects.set(cid, node.getBoundingClientRect());
        }
      }

      currentStageKey = newKey;
      const frag = document.createDocumentFragment();
      const nextCache = new Map();
      const entering = [];
      inSceneIds.forEach((cid, idx) => {
        const char = state.charMap.get(cid);
        const isHero = inSceneIds.length === 1;
        let node = cardNodeCache.get(cid);
        if (!node) {
          node = buildCharacterCard(char, { isHero, keyNum: idx + 1 });
          entering.push(node);
        } else {
          node.classList.toggle("is-hero", isHero);
          const kb = node.querySelector(".key-badge");
          if (kb) {
            kb.textContent = String(idx + 1);
            kb.title = `Press ${idx + 1} to inspect`;
          }
        }
        node.classList.toggle("is-speaking", speakingSet.has(cid));
        node.classList.toggle("is-primary", hasPrimaryFocus && idx === 0);
        nextCache.set(cid, node);
        frag.appendChild(node);
      });
      cardNodeCache.clear();
      nextCache.forEach((v, k) => cardNodeCache.set(k, v));
      grid.replaceChildren(frag);
      animateFlip(oldRects, entering);
    } else {
      // Zero-flicker in-place speaking & primary focus indicator update
      inSceneIds.forEach((cid, idx) => {
        const node = cardNodeCache.get(cid);
        if (node) {
          node.classList.toggle("is-speaking", speakingSet.has(cid));
          node.classList.toggle("is-primary", hasPrimaryFocus && idx === 0);
        }
      });
    }
  }

  renderStageRelations(inSceneIds);

  // Tier 2: Mentioned Strip (reuse existing pills & gently fade in newcomers)
  if (mentionedIds.length === 0) {
    mentionedSection.classList.add("hidden");
    currentMentionKey = "";
    mentionNodeCache.clear();
    mentionedStrip.innerHTML = "";
  } else {
    mentionedSection.classList.remove("hidden");
    const mKey = `${inSceneIds.length}:${mentionedIds.join(",")}`;
    if (mKey !== currentMentionKey) {
      currentMentionKey = mKey;
      const frag = document.createDocumentFragment();
      const nextMentions = new Map();
      const enteringPills = [];
      mentionedIds.forEach((cid, idx) => {
        const char = state.charMap.get(cid);
        const circle = circleOf(char);
        const kNum = inSceneIds.length + idx + 1;
        let btn = mentionNodeCache.get(cid);
        if (!btn) {
          btn = document.createElement("button");
          btn.type = "button";
          btn.className = "mention-pill";
          btn.style.setProperty("--circle-color", circle.color);
          btn.dataset.openChar = cid;
          const nickHint = (char.nicknames || []).slice(0, 2).join(", ");
          btn.innerHTML = `
            <span class="mention-avatar">${createAvatarMarkup(char, "mini")}</span>
            <span class="mention-text">
              <span class="mention-name">${escapeHtml(char.short_name)}</span>
              ${nickHint ? `<span class="mention-sub">${escapeHtml(nickHint)}</span>` : ""}
            </span>
            <span class="mention-key">${kNum <= 9 ? kNum : ""}</span>
          `;
          enteringPills.push(btn);
        } else {
          const mk = btn.querySelector(".mention-key");
          if (mk) mk.textContent = kNum <= 9 ? String(kNum) : "";
        }
        nextMentions.set(cid, btn);
        frag.appendChild(btn);
      });
      mentionNodeCache.clear();
      nextMentions.forEach((v, k) => mentionNodeCache.set(k, v));
      mentionedStrip.replaceChildren(frag);
      if (!REDUCED_MOTION()) {
        for (const pill of enteringPills) {
          pill.animate?.(
            [
              { opacity: 0, transform: "translateY(6px) scale(0.96)" },
              { opacity: 1, transform: "translateY(0) scale(1)" },
            ],
            { duration: 280, easing: FLUID_EASE, fill: "backwards" }
          );
        }
      }
    }
  }

  return [...inSceneIds, ...mentionedIds];
}

const REL_KIND_LABELS = {
  family: "Family",
  romance: "Romance",
  rivalry: "Rivalry",
  mentor: "Mentor",
  friendship: "Friendship",
  service: "Service",
  social: "Social",
};

function shortLabel(char) {
  if (!char) return "";
  return String(char.short_name || char.display_name || char.id).split(" (")[0];
}

function canonicalPairKey(a, b) {
  return a < b ? `${a}|${b}` : `${b}|${a}`;
}

export function renderStageRelations(inSceneIds, force = false) {
  const el = document.getElementById("stage-relations");
  if (!el) return;
  const ids = Array.isArray(inSceneIds) ? inSceneIds : [];
  if (ids.length < 2) {
    el.classList.add("hidden");
    currentRelKey = "";
    selectedRelPair = "";
    el.innerHTML = "";
    return;
  }

  const pairs = [];
  const seenPairs = new Set();
  for (let i = 0; i < ids.length; i++) {
    for (let j = i + 1; j < ids.length; j++) {
      const pk = canonicalPairKey(ids[i], ids[j]);
      if (seenPairs.has(pk)) continue;
      const rel = getRelationBetween(ids[i], ids[j]);
      if (rel) {
        seenPairs.add(pk);
        pairs.push(rel);
      }
    }
  }
  if (!pairs.length) {
    el.classList.add("hidden");
    currentRelKey = "";
    selectedRelPair = "";
    el.innerHTML = "";
    return;
  }

  // Include left-to-right stage order so swapping cards flips the bridge to match tiles above;
  // selectedRelPair still uses canonicalPairKey so the chosen pair stays selected across reorders.
  const relKey = pairs
    .map((p) => `${p.from}|${p.to}|${p.label}`)
    .join(";");
  if (!force && relKey === currentRelKey) return;
  currentRelKey = relKey;

  const validKeys = pairs.map((p) => canonicalPairKey(p.from, p.to));
  if (!validKeys.includes(selectedRelPair)) selectedRelPair = validKeys[0];
  const active = pairs.find((p) => canonicalPairKey(p.from, p.to) === selectedRelPair) || pairs[0];
  const aChar = state.charMap.get(active.from);
  const bChar = state.charMap.get(active.to);
  const kindText = REL_KIND_LABELS[active.kind] || active.kind;

  const pillsHtml = pairs.length > 1
    ? `<div class="rel-pills">${pairs.map((p) => {
        const pk = canonicalPairKey(p.from, p.to);
        const pa = shortLabel(state.charMap.get(p.from));
        const pb = shortLabel(state.charMap.get(p.to));
        return `<button type="button" class="rel-pill kind-${escapeHtml(p.kind)}${pk === selectedRelPair ? " is-active" : ""}" data-rel-pair="${escapeHtml(pk)}">${escapeHtml(pa)} ⟷ ${escapeHtml(pb)} · <span>${escapeHtml(p.label)}</span></button>`;
      }).join("")}</div>`
    : "";

  el.classList.remove("hidden");
  el.innerHTML = `
    ${pillsHtml}
    <div class="rel-bridge kind-${escapeHtml(active.kind)}">
      <div class="rel-bridge-main">
        <button type="button" class="rel-actor" data-open-char="${escapeHtml(active.from)}">${escapeHtml(shortLabel(aChar))}</button>
        <span class="rel-role-tag">${escapeHtml(active.from_label)}</span>
        <span class="rel-arrow" aria-hidden="true">⟷</span>
        <span class="rel-role-tag">${escapeHtml(active.to_label)}</span>
        <button type="button" class="rel-actor" data-open-char="${escapeHtml(active.to)}">${escapeHtml(shortLabel(bChar))}</button>
        <span class="rel-kind-badge kind-${escapeHtml(active.kind)}">${escapeHtml(kindText)}</span>
        <button type="button" class="rel-map-btn" data-trigger="open-map" data-map-focus="${escapeHtml(active.from)}" title="Open full interactive Character Relationship Map (M)">Map <kbd>M</kbd></button>
      </div>
      ${active.context ? `<p class="rel-context">${escapeHtml(active.context)}</p>` : ""}
    </div>
  `;
}

export function selectStageRelation(pairKey, inSceneIds) {
  selectedRelPair = pairKey;
  renderStageRelations(inSceneIds, true);
}

export function renderCharacterModal(charId) {
  const char = state.charMap.get(charId);
  if (!char) return false;
  const content = document.getElementById("modal-content");
  const card = buildCharacterCard(char, { isHero: true, isModal: true });
  card.style.border = "none";
  card.style.boxShadow = "none";
  content.replaceChildren(card);
  document.getElementById("modal-backdrop").classList.remove("hidden");
  return true;
}

export function renderLookalikeModal(groupId) {
  const group = state.lookalikeMap.get(groupId);
  if (!group) return false;
  const content = document.getElementById("modal-content");
  const membersHtml = (group.members || [])
    .map((cid) => state.charMap.get(cid))
    .filter(Boolean)
    .map((c) => {
      const circle = circleOf(c);
      return `
        <article class="char-card" style="--circle-color:${circle.color}">
          <div class="portrait-frame" style="max-height:190px">
            ${createAvatarMarkup(c, "card")}
          </div>
          <div class="card-body">
            <span class="circle-badge">${escapeHtml(circle.short)}</span>
            <h3 class="char-name" style="font-size:18px">${escapeHtml(c.display_name)}</h3>
            <div class="nick-row">${(c.nicknames || []).slice(0, 4).map((n) => `<span class="nick-pill">${escapeHtml(n)}</span>`).join("")}</div>
            <p class="char-hook" style="font-size:12.5px">${escapeHtml(c.hook || "")}</p>
            <button type="button" class="btn-subtle" data-open-char="${c.id}">Full card</button>
          </div>
        </article>
      `;
    })
    .join("");

  content.innerHTML = `
    <div style="padding:22px 24px">
      <h2 class="modal-heading" style="color:#e6a090">&#9888; ${escapeHtml(group.title)}</h2>
      <p class="modal-sub">${escapeHtml(group.note)}</p>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px">${membersHtml}</div>
    </div>
  `;
  document.getElementById("modal-backdrop").classList.remove("hidden");
  return true;
}

const peekNodeCache = new Map();

export function clearCardCache() {
  currentStageKey = "";
  currentMentionKey = "";
  currentRelKey = "";
  cardNodeCache.clear();
  mentionNodeCache.clear();
}

export function resetPeekSig() {
  lastPeekSig = "";
  peekNodeCache.clear();
}

function buildPeekNode(s) {
  const p = document.createElement("div");
  p.className = "peek-sent";
  const text = s.text || "";
  const spans = [...(s.spans || [])].sort((a, b) => a.start - b.start);
  let cursor = 0;
  for (const sp of spans) {
    if (sp.start < cursor || sp.end > text.length) continue;
    if (sp.start > cursor) {
      p.appendChild(document.createTextNode(text.slice(cursor, sp.start)));
    }
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "peek-mention";
    btn.dataset.openChar = sp.char_id;
    btn.title = state.charMap.get(sp.char_id)?.short_name || sp.char_id;
    btn.textContent = text.slice(sp.start, sp.end);
    p.appendChild(btn);
    cursor = sp.end;
  }
  if (cursor < text.length) {
    p.appendChild(document.createTextNode(text.slice(cursor)));
  }
  return p;
}

export function renderPeek(data) {
  const container = document.getElementById("peek-content");
  const sents = (data && data.sentences) || [];
  if (!sents.length) {
    const emptyKey = `empty:${Boolean(data && data.aligned)}`;
    if (lastPeekSig === emptyKey) return;
    lastPeekSig = emptyKey;
    peekNodeCache.clear();
    container.innerHTML = `<span class="peek-empty">${data && data.aligned ? "No spoken sentence before this timestamp yet." : "Line peek activates once timeline alignment finishes."}</span>`;
    return;
  }

  const sig = sents.map((s) => `${s.sent_id}:${s.upcoming ? 1 : 0}`).join(",");
  if (sig === lastPeekSig) return;
  lastPeekSig = sig;

  // Snapshot vertical positions of persisting lines for smooth FLIP upward roll
  const oldTops = new Map();
  for (const [sid, node] of peekNodeCache.entries()) {
    if (node.isConnected) {
      if (typeof node.getAnimations === "function") {
        for (const anim of node.getAnimations()) anim.cancel();
      }
      oldTops.set(sid, node.getBoundingClientRect().top);
    }
  }

  let currentIdx = -1;
  for (let i = sents.length - 1; i >= 0; i--) {
    if (!sents[i].upcoming) {
      currentIdx = i;
      break;
    }
  }

  const frag = document.createDocumentFragment();
  const nextCache = new Map();
  const entering = [];

  sents.forEach((s, idx) => {
    let node = peekNodeCache.get(s.sent_id);
    if (!node) {
      node = buildPeekNode(s);
      entering.push(node);
    }
    const roleClass = s.upcoming
      ? "is-upcoming"
      : idx === currentIdx
        ? "is-current"
        : "is-earlier";
    node.classList.remove("is-earlier", "is-current", "is-upcoming", "is-latest");
    node.classList.add(roleClass);
    nextCache.set(s.sent_id, node);
    frag.appendChild(node);
  });

  peekNodeCache.clear();
  for (const [k, v] of nextCache) peekNodeCache.set(k, v);

  container.replaceChildren(frag);

  // FLIP glide persisting lines smoothly from their previous row to their new row
  if (!REDUCED_MOTION()) {
    for (const [sid, prevTop] of oldTops.entries()) {
      const node = peekNodeCache.get(sid);
      if (!node || typeof node.animate !== "function") continue;
      const dy = prevTop - node.getBoundingClientRect().top;
      if (Math.abs(dy) < 1) continue;
      node.animate(
        [
          { transform: `translateY(${dy}px)` },
          { transform: "translateY(0)" },
        ],
        { duration: 400, easing: FLUID_EASE }
      );
    }
    for (const node of entering) {
      if (typeof node.animate !== "function") continue;
      const targetOpacity = node.classList.contains("is-upcoming") ? 0.66 : 1;
      node.animate(
        [
          { opacity: 0, transform: "translateY(10px)" },
          { opacity: targetOpacity, transform: "translateY(0)" },
        ],
        { duration: 380, easing: FLUID_EASE, fill: "backwards" }
      );
    }
  }

  container.scrollTo({
    top: container.scrollHeight,
    behavior: REDUCED_MOTION() ? "auto" : "smooth",
  });
}
