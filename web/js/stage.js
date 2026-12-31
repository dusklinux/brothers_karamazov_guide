/**
 * Two-tier reactive character stage, antique monogram medallions,
 * character detail modal, look-alike comparison, and playhead-capped Line Peek.
 */

import { state } from "./api.js";

const cardNodeCache = new Map();
let currentStageKey = "";
let currentMentionKey = "";
let lastPeekSig = "";

function circleOf(char) {
  return state.circleMap.get(char.circle) || { id: char.circle, name: char.circle, short: char.circle, color: "#b09662" };
}

export function createAvatarMarkup(char, size = "card") {
  const circle = circleOf(char);
  if (char.portrait_url) {
    return `<img class="portrait-img" src="${escapeHtml(char.portrait_url)}" alt="${escapeHtml(char.display_name)}" loading="lazy" decoding="async">`;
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

function linkifyConnections(text, selfId) {
  const escaped = escapeHtml(text);
  // Match known character short keywords cleanly
  const targets = [
    ["Alyosha", "alexei"], ["Aleksey", "alexei"], ["Dmitry", "dmitry"], ["Mitya", "dmitry"],
    ["Ivan", "ivan"], ["Fyodor", "fyodor"], ["Smerdyakov", "smerdyakov"], ["Grushenka", "grushenka"],
    ["Katya", "katerina"], ["Katerina", "katerina"], ["Zosima", "zosima"], ["Grigory", "grigory"],
    ["Marfa", "marfa"], ["Lizaveta", "lizaveta"], ["Miusov", "miusov"], ["Kalganov", "kalganov"],
    ["Polyonov", "polyonov"], ["Adelaida", "adelaida"], ["Sofya", "sofya"], ["Samsonov", "samsonov"],
    ["Fenya", "fenya"], ["Foma", "foma"], ["Lise", "lise"], ["Khokhlakova", "khokhlakova"],
    ["Ferapont", "ferapont"], ["Paisy", "paisy"], ["Iosif", "iosif"], ["Rakitin", "rakitin"],
    ["Snegiryov", "snegiryov"], ["Arina", "arina"], ["Varvara", "varvara"], ["Nina", "nina"],
    ["Ilyusha", "ilyusha"], ["Kolya", "kolya"], ["Krasotkina", "anna_krasotkina"], ["Agafya", "agafya"],
  ];
  let out = escaped;
  const used = new Set();
  for (const [label, cid] of targets) {
    if (cid === selfId || !state.charMap.has(cid) || used.has(cid)) continue;
    const re = label === "Katerina"
      ? /\bKaterina\b(?!\s+(?:Osipovna|Khokhlakova))/
      : new RegExp(`\\b${label}\\b`);
    if (re.test(out)) {
      used.add(cid);
      out = out.replace(re, `<button type="button" class="inline-char-link" data-open-char="${cid}">${label}</button>`);
    }
  }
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

export function renderStage(scene) {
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
      grid.innerHTML = `
        <article class="narration-card">
          <img class="narration-cover" src="/cover.jpg" alt="The Brothers Karamazov cover">
          <span class="narration-badge">${scene.aligned ? "Narration" : "Listening Mode"}</span>
          <h1 class="narration-title">${escapeHtml(scene.chapter_label || "The Brothers Karamazov")}</h1>
          <p class="narration-sub">${escapeHtml(subtitle)}</p>
          <div class="narration-actions">
            <button type="button" class="btn-amber" data-trigger="open-atlas">Open Character Atlas (/)</button>
            <button type="button" class="btn-ghost" data-trigger="toggle-peek">Line Peek (t)</button>
          </div>
        </article>
      `;
    }
  } else {
    metaRow.classList.remove("hidden");
    const isFocus = scene.mode === "focus";
    modeBadge.textContent = isFocus ? "Focus · Narration" : (speakingSet.size > 0 ? "Dialogue · In Scene" : "In Scene");
    modeBadge.classList.toggle("mode-focus", isFocus);

    const newKey = inSceneIds.join(",");
    if (newKey !== currentStageKey) {
      currentStageKey = newKey;
      const frag = document.createDocumentFragment();
      const nextCache = new Map();
      inSceneIds.forEach((cid, idx) => {
        const char = state.charMap.get(cid);
        const isHero = inSceneIds.length === 1;
        let node = cardNodeCache.get(cid);
        if (!node || node.classList.contains("is-hero") !== isHero) {
          node = buildCharacterCard(char, { isHero, keyNum: idx + 1 });
        } else {
          const kb = node.querySelector(".key-badge");
          if (kb) {
            kb.textContent = String(idx + 1);
            kb.title = `Press ${idx + 1} to inspect`;
          }
        }
        node.classList.toggle("is-speaking", speakingSet.has(cid));
        nextCache.set(cid, node);
        frag.appendChild(node);
      });
      cardNodeCache.clear();
      nextCache.forEach((v, k) => cardNodeCache.set(k, v));
      grid.replaceChildren(frag);
    } else {
      // Zero-flicker in-place speaking indicator update
      inSceneIds.forEach((cid) => {
        const node = cardNodeCache.get(cid);
        if (node) node.classList.toggle("is-speaking", speakingSet.has(cid));
      });
    }
  }

  // Tier 2: Mentioned Strip
  if (mentionedIds.length === 0) {
    mentionedSection.classList.add("hidden");
    currentMentionKey = "";
    mentionedStrip.innerHTML = "";
  } else {
    mentionedSection.classList.remove("hidden");
    const mKey = `${inSceneIds.length}:${mentionedIds.join(",")}`;
    if (mKey !== currentMentionKey) {
      currentMentionKey = mKey;
      const frag = document.createDocumentFragment();
      mentionedIds.forEach((cid, idx) => {
        const char = state.charMap.get(cid);
        const circle = circleOf(char);
        const kNum = inSceneIds.length + idx + 1;
        const btn = document.createElement("button");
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
          ${kNum <= 9 ? `<span class="mention-key">${kNum}</span>` : ""}
        `;
        frag.appendChild(btn);
      });
      mentionedStrip.replaceChildren(frag);
    }
  }

  return [...inSceneIds, ...mentionedIds];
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

export function renderPeek(data) {
  const container = document.getElementById("peek-content");
  const sents = (data && data.sentences) || [];
  if (!sents.length) {
    const emptyKey = `empty:${Boolean(data && data.aligned)}`;
    if (lastPeekSig === emptyKey) return;
    lastPeekSig = emptyKey;
    container.innerHTML = `<span class="peek-empty">${data && data.aligned ? "No spoken sentence before this timestamp yet." : "Line peek activates once timeline alignment finishes."}</span>`;
    return;
  }

  const sig = sents.map((s) => s.sent_id).join(",");
  if (sig === lastPeekSig) return;
  lastPeekSig = sig;

  const frag = document.createDocumentFragment();
  sents.forEach((s, idx) => {
    const p = document.createElement("div");
    p.className = `peek-sent${idx === sents.length - 1 ? " is-latest" : " is-earlier"}`;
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
    frag.appendChild(p);
  });
  container.replaceChildren(frag);
  container.scrollTop = container.scrollHeight;
}
