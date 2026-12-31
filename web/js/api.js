/**
 * API client, SSE event stream with backoff, and 75ms optimistic seek coalescer.
 */

export const state = {
  player: {
    position: 0,
    duration: 0,
    paused: true,
    volume: 100,
    mute: false,
    speed: 1.0,
    trim_silence: false,
    loop_file: false,
    ab_loop_a: null,
    ab_loop_b: null,
    high_water_sec: 0,
    mpv_alive: false,
    file_loaded: false,
  },
  scene: {
    in_scene: [],
    speaking: [],
    mentioned: [],
    mode: "narration",
    location_id: "town_overview",
    location_label: "Provincial Town",
    chapter_id: null,
    chapter_label: "The Brothers Karamazov",
    book_label: "",
    aligned: false,
    coverage_end_sec: 0,
  },
  chapters: [],
  coverage: {},
  prefs: { peek_enabled: false, peek_paragraph_mode: false },
  charactersData: { meta: {}, circles: [], lookalikes: [], naming_rules: [], characters: [], relationships: [] },
  locations: {},
  charMap: new Map(),
  circleMap: new Map(),
  lookalikeMap: new Map(),
  relationships: [],
  relMap: new Map(),
  charRels: new Map(),
  optimisticPos: null,
  seekLockUntil: 0,
};

let seekTimer = null;
let pendingSeekPos = null;
let pendingSeekCb = null;
let seekSeq = 0;
let eventSource = null;
let reconnectDelay = 500;
let stopped = false;
let hasConnectedOnce = false;

async function jsonReq(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const err = await res.json();
      if (err && err.error) msg = err.error;
    } catch {
      /* ignore */
    }
    throw new Error(msg);
  }
  return res.json();
}

export async function bootstrap() {
  const data = await jsonReq("/api/bootstrap");
  applyBootstrap(data);
  return data;
}

export function applyBootstrap(data) {
  state.player = { ...state.player, ...(data.player || {}) };
  state.scene = { ...state.scene, ...(data.scene || {}) };
  state.chapters = Array.isArray(data.chapters) ? data.chapters : [];
  state.coverage = data.coverage || {};
  state.prefs = { ...state.prefs, ...(data.prefs || {}) };
  state.charactersData = data.characters_data || state.charactersData;
  state.locations = data.locations || state.locations;

  state.circleMap = new Map(
    (state.charactersData.circles || []).map((c) => [c.id, c])
  );
  state.charMap = new Map(
    (state.charactersData.characters || []).map((c) => [c.id, c])
  );
  state.lookalikeMap = new Map(
    (state.charactersData.lookalikes || []).map((g) => [g.id, g])
  );
  setRelationships(state.charactersData.relationships || []);
}

export function setRelationships(list) {
  const arr = Array.isArray(list) ? list : [];
  state.relationships = arr;
  const rmap = new Map();
  const cmap = new Map();
  for (const r of arr) {
    if (!r || !r.a || !r.b) continue;
    const key = r.a < r.b ? `${r.a}|${r.b}` : `${r.b}|${r.a}`;
    rmap.set(key, r);
    if (!cmap.has(r.a)) cmap.set(r.a, []);
    if (!cmap.has(r.b)) cmap.set(r.b, []);
    cmap.get(r.a).push(r);
    cmap.get(r.b).push(r);
  }
  state.relMap = rmap;
  state.charRels = cmap;
}

export function getRelationBetween(id1, id2) {
  if (!id1 || !id2 || id1 === id2) return null;
  const key = id1 < id2 ? `${id1}|${id2}` : `${id2}|${id1}`;
  const r = state.relMap.get(key);
  if (!r) return null;
  const forward = r.a === id1;
  return {
    from: id1,
    to: id2,
    from_label: forward ? r.a_to_b : r.b_to_a,
    to_label: forward ? r.b_to_a : r.a_to_b,
    label: r.label,
    kind: r.kind || "social",
    context: r.context || "",
  };
}

export function cancelPendingSeek() {
  if (seekTimer !== null) {
    clearTimeout(seekTimer);
    seekTimer = null;
  }
  pendingSeekPos = null;
  pendingSeekCb = null;
  seekSeq += 1;
  state.optimisticPos = null;
  state.seekLockUntil = 0;
}

const JUMP_ACTIONS = new Set([
  "jump_chapter",
  "prev_chapter",
  "next_chapter",
  "chapter_start",
  "chapter_end",
]);

export function control(action, payload = {}) {
  if (JUMP_ACTIONS.has(action)) cancelPendingSeek();
  return jsonReq("/api/control", {
    method: "POST",
    body: JSON.stringify({ action, ...payload }),
  });
}

export function fetchPeek(limit = 2) {
  return jsonReq(`/api/peek?limit=${encodeURIComponent(String(limit))}`);
}

export function savePrefs(patch) {
  state.prefs = { ...state.prefs, ...patch };
  return jsonReq("/api/prefs", {
    method: "POST",
    body: JSON.stringify(patch),
  });
}

export function resetHighWater() {
  return jsonReq("/api/highwater/reset", { method: "POST", body: "{}" });
}

export function shutdownApp() {
  stopped = true;
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  return jsonReq("/api/shutdown", { method: "POST", body: "{}" });
}

export function effectivePosition() {
  if (state.optimisticPos !== null && performance.now() < state.seekLockUntil) {
    return state.optimisticPos;
  }
  return Number(state.player.position || 0);
}

function dispatchSeek(pos, onOptimistic) {
  const seq = ++seekSeq;
  control("seek_abs", { position: pos }).catch(() => {
    if (seq === seekSeq) {
      state.optimisticPos = null;
      state.seekLockUntil = 0;
      onOptimistic?.(Number(state.player.position || 0));
    }
  });
}

function scheduleSeekFlush() {
  seekTimer = window.setTimeout(() => {
    seekTimer = null;
    if (pendingSeekPos !== null) {
      const trailing = pendingSeekPos;
      const cb = pendingSeekCb;
      pendingSeekPos = null;
      pendingSeekCb = null;
      dispatchSeek(trailing, cb);
      scheduleSeekFlush();
    }
  }, 75);
}

/**
 * Optimistic seek coalescer: updates UI immediately, fires first tap right away,
 * then coalesces held/repeated seeks into one seek_abs per 75ms.
 */
export function queueSeekAbsolute(targetSec, onOptimistic) {
  const dur = Number(state.player.duration || state.coverage.duration_sec || 0);
  const clamped = Math.max(0, dur > 0 ? Math.min(targetSec, Math.max(0, dur - 0.5)) : targetSec);
  state.optimisticPos = clamped;
  state.seekLockUntil = performance.now() + 350;
  pendingSeekPos = clamped;
  pendingSeekCb = onOptimistic || null;
  if (onOptimistic) onOptimistic(clamped);

  if (seekTimer === null) {
    const sendNow = pendingSeekPos;
    const cb = pendingSeekCb;
    pendingSeekPos = null;
    pendingSeekCb = null;
    dispatchSeek(sendNow, cb);
    scheduleSeekFlush();
  }
}

export function queueSeekRelative(deltaSec, onOptimistic) {
  const base = effectivePosition();
  queueSeekAbsolute(base + deltaSec, onOptimistic);
}

export function connectEvents(handlers) {
  if (stopped) return;
  if (eventSource) eventSource.close();

  const es = new EventSource("/api/events");
  eventSource = es;

  es.onopen = () => {
    reconnectDelay = 500;
    handlers.onOpen?.();
    if (hasConnectedOnce) {
      handlers.onReconnect?.();
    }
    hasConnectedOnce = true;
  };

  es.addEventListener("tick", (ev) => {
    try {
      const payload = JSON.parse(ev.data);
      const now = performance.now();
      const locked = now < state.seekLockUntil;
      state.player = {
        ...state.player,
        ...payload,
        position: locked && state.optimisticPos !== null ? state.optimisticPos : payload.position,
      };
      if (!locked) state.optimisticPos = null;
      handlers.onTick?.(state.player);
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("scene", (ev) => {
    try {
      state.scene = { ...state.scene, ...JSON.parse(ev.data) };
      handlers.onScene?.(state.scene);
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("chapters_updated", (ev) => {
    try {
      const data = JSON.parse(ev.data);
      state.chapters = Array.isArray(data) ? data : data.chapters || state.chapters;
      handlers.onChapters?.(state.chapters);
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("relationships_updated", (ev) => {
    try {
      const data = JSON.parse(ev.data);
      setRelationships(data.relationships || []);
      handlers.onRelationships?.(state.relationships);
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("timeline_updated", (ev) => {
    try {
      const data = JSON.parse(ev.data);
      if (data.coverage) state.coverage = data.coverage;
      if (data.chapters) state.chapters = data.chapters;
      handlers.onTimeline?.(data);
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("status", (ev) => {
    try {
      handlers.onStatus?.(JSON.parse(ev.data));
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("shutdown", () => {
    stopped = true;
    es.close();
    handlers.onShutdown?.();
  });

  es.onerror = () => {
    es.close();
    eventSource = null;
    if (stopped) return;
    window.setTimeout(() => connectEvents(handlers), reconnectDelay);
    reconnectDelay = Math.min(5000, reconnectDelay * 1.6);
  };
}
