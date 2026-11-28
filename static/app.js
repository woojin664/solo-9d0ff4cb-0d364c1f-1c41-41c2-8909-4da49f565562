(() => {
  "use strict";

  const MAX_EVENTS = 300;

  const els = {
    totalInput: document.getElementById("total-input"),
    totalForm: document.getElementById("total-form"),
    resetBtn: document.getElementById("reset-btn"),
    toast: document.getElementById("toast"),
    stats: document.getElementById("stats"),
    tileGrid: document.getElementById("tile-grid"),
    outScope: document.getElementById("out-scope"),
    outScopeGrid: document.getElementById("out-scope-grid"),
    scopeNote: document.getElementById("scope-note"),
    podList: document.getElementById("pod-list"),
    artifactList: document.getElementById("artifact-list"),
    artifactCount: document.getElementById("artifact-count"),
    revokedList: document.getElementById("revoked-list"),
    eventList: document.getElementById("event-list"),
    slotText: document.getElementById("slot-text"),
    slotDots: document.getElementById("slot-dots"),
  };

  // Local scene.  It is assembled from a full /api/state read on first load
  // and then patched with incremental operation snapshots.
  let state = null;
  let sceneId = null;
  let runId = null;
  let rev = 0;
  let pods = new Map();
  let events = [];
  let busy = false;
  let toastTimer = null;

  const caches = {
    pods: new Map(),
    tiles: new Map(),
    outTiles: new Map(),
    artifacts: new Map(),
    revoked: new Map(),
    events: new Map(),
  };

  const esc = (value) =>
    String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[ch]);

  const shortTime = (iso) => {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  };

  function showToast(message, kind) {
    if (!message) return;
    els.toast.textContent = message;
    els.toast.className = `toast ${kind || "info"}`;
    els.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { els.toast.hidden = true; }, 6000);
  }

  // ------------------------------------------------------------- delta merge

  function mergeEvents(incoming) {
    if (!incoming.length) return;
    const seen = new Set(events.map((e) => e.seq));
    for (const event of incoming) {
      if (!seen.has(event.seq)) { events.push(event); seen.add(event.seq); }
    }
    events.sort((a, b) => b.seq - a.seq);
    if (events.length > MAX_EVENTS) events = events.slice(0, MAX_EVENTS);
  }

  function applyPayload(payload) {
    if (!payload || typeof payload !== "object") return;
    // A different process / reset means this is a new scene, not an update.
    const sceneChanged =
      sceneId !== null && (payload.scene_id !== sceneId || payload.run_id !== runId);

    if (payload.full || sceneId === null) {
      // Ignore a delayed full scene that is older than what this page holds
      // for the same drill.  A reset or restart produces a new scene and is
      // always applied.
      if (sceneId !== null && !sceneChanged && payload.rev < rev) return;
      // A full scene (first load, reset, restart or journal overflow)
      // replaces the local list wholesale.  Identical pod ids from an old
      // scene must not keep their old cards, so caches/DOM are cleared below.
      sceneId = payload.scene_id;
      runId = payload.run_id;
      rev = payload.rev;
      state = {
        total: payload.total,
        max_total: payload.max_total,
        max_slots: payload.max_slots,
        scope: payload.scope,
        tiles: payload.tiles,
        out_of_scope_tiles: payload.out_of_scope_tiles,
        artifacts: payload.artifacts,
        revoked: payload.revoked,
        stats: payload.stats,
      };
      pods = new Map(payload.pods.map((pod) => [pod.id, pod]));
      events = [...(payload.events || [])].sort((a, b) => b.seq - a.seq).slice(0, MAX_EVENTS);
      renderAll(true);
      return;
    }

    if (sceneChanged) {
      // Should not happen: the server sends a full scene for an old revision.
      // Recover by asking for one instead of mixing two drills.
      fullRefresh();
      return;
    }
    // A delta computed from a revision this page has already moved past is
    // safe to drop: a newer payload covering a later revision has already
    // been applied and therefore includes every change up to this one.
    if (payload.rev < rev) return;

    rev = payload.rev;
    Object.assign(state, {
      total: payload.total,
      max_total: payload.max_total,
      max_slots: payload.max_slots,
      scope: payload.scope,
      tiles: payload.tiles,
      out_of_scope_tiles: payload.out_of_scope_tiles,
      artifacts: payload.artifacts,
      revoked: payload.revoked,
      stats: payload.stats,
    });
    for (const pod of payload.pods || []) pods.set(pod.id, pod);
    mergeEvents(payload.events || []);
    renderAll(false);
  }

  function orderedPods() {
    return [...pods.values()].sort((a, b) => (b.seq || 0) - (a.seq || 0));
  }

  // ------------------------------------------------------------- networking

  function withSince(path) {
    if (rev <= 0) return path;
    const sep = path.includes("?") ? "&" : "?";
    const parts = [`since=${encodeURIComponent(rev)}`];
    if (runId) parts.push(`run_id=${encodeURIComponent(runId)}`);
    return `${path}${sep}${parts.join("&")}`;
  }

  async function api(path, options = {}) {
    const url = options.full ? path : withSince(path);
    const res = await fetch(url, {
      method: options.method || "GET",
      headers: { "Content-Type": "application/json" },
      body: options.body ? JSON.stringify(options.body) : undefined,
    });
    let data = null;
    try { data = await res.json(); } catch { /* ignore */ }
    if (data) {
      // Write responses and errors wrap the scene under ``state``;
      // GET /api/state is the scene itself.  Require a revision so an error
      // body is never mistaken for a scene.
      const payload = data.state || (url.startsWith("/api/state") ? data : null);
      if (payload && typeof payload.rev === "number") applyPayload(payload);
    }
    if (!res.ok) {
      const msg = (data && data.message) || `请求失败（HTTP ${res.status}）`;
      throw new Error(msg);
    }
    return data;
  }

  async function refresh() {
    try {
      await api("/api/state", { full: true });
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function fullRefresh() {
    try {
      await api("/api/state", { full: true });
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function run(action, successFallback) {
    if (busy) return;
    busy = true;
    setControlsEnabled(false);
    try {
      const data = await action();
      showToast((data && data.message) || successFallback, (data && data.kind) || "success");
      if (state) els.totalInput.value = String(state.total);
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      busy = false;
      setControlsEnabled(true);
      if (state) els.totalInput.value = String(state.total);
    }
  }

  function setControlsEnabled(enabled) {
    if (els.totalInput) els.totalInput.disabled = !enabled;
    els.totalForm.querySelector("button").disabled = !enabled;
    els.resetBtn.disabled = !enabled;
  }

  // ---------------------------------------------------------------- rendering

  function reconcile(container, items, cache, keyOf, build, reset) {
    if (reset) {
      cache.clear();
      container.replaceChildren();
    }
    // Drop ad-hoc nodes such as the "empty" placeholder.
    for (const child of Array.from(container.children)) {
      if (!child.dataset.key) child.remove();
    }

    const ordered = [];
    for (const item of items) {
      const key = String(keyOf(item));
      let entry = cache.get(key);
      if (!entry) {
        const el = document.createElement(container.tagName === "UL" || container.tagName === "OL" ? "li" : "div");
        el.dataset.key = key;
        entry = { el, sig: null };
        cache.set(key, entry);
      }
      const sig = JSON.stringify(item);
      if (entry.sig !== sig) {
        build(entry.el, item);
        entry.sig = sig;
      }
      ordered.push(entry.el);
    }

    const keep = new Set(items.map((item) => String(keyOf(item))));
    for (const [key, entry] of cache) {
      if (!keep.has(key)) {
        entry.el.remove();
        cache.delete(key);
      }
    }

    let cursor = container.firstElementChild;
    for (const el of ordered) {
      if (el === cursor) cursor = cursor.nextElementSibling;
      else container.insertBefore(el, cursor);
    }
  }

  function tileCard(tile, compact = false) {
    const artifact = tile.artifact
      ? `<div class="meta" title="${esc(tile.artifact.name)}">成果 ${esc(tile.artifact.name)}</div>`
      : "";
    const pod = tile.pod_id
      ? `<div class="meta">${esc(tile.pod_id)} · ${esc(tile.pod_state_label)}</div>`
      : "";
    return `
        <div class="idx">#${tile.index}</div>
        <div class="meta">第 ${tile.epoch} 轮 · 尝试 ${tile.attempts}</div>
        <span class="badge ${esc(tile.state)}">${esc(tile.state_label)}</span>
        ${pod}${artifact}`;
  }

  function buildTile(compact) {
    return (el, tile) => {
      el.className = `tile ${compact ? "compact" : ""} state-${tile.state}`;
      el.innerHTML = tileCard(tile, compact);
    };
  }

  function renderStats(s) {
    const items = [
      ["名额占用", `${s.stats.occupied} / ${s.max_slots}`, s.stats.occupied >= s.max_slots ? "warn" : ""],
      ["空余名额", s.stats.free, s.stats.free > 0 ? "ok" : ""],
      ["成果清单", s.stats.accepted, "ok"],
      ["已完成切片", `${s.stats.completed} / ${s.total}`, ""],
      ["待派发", s.stats.pending, ""],
      ["运行中 Pod", s.stats.running_pods, ""],
      ["退出中 Pod", s.stats.terminating_pods, s.stats.terminating_pods ? "warn" : ""],
      ["撤下成果", s.stats.revoked, s.stats.revoked ? "warn" : ""],
    ];
    els.stats.innerHTML = items.map(([k, v, cls]) => `
      <div class="stat"><div class="k">${esc(k)}</div><div class="v ${cls}">${esc(v)}</div></div>
    `).join("");
  }

  function renderSlots(s) {
    els.slotText.textContent = `${s.stats.occupied} / ${s.max_slots}`;
    // Slot occupancy comes from the server-side snapshot for the same
    // revision, not from the (possibly partial) pod list held by this page.
    const terminating = s.stats.terminating_pods || 0;
    const dots = [];
    for (let i = 0; i < s.max_slots; i += 1) {
      let cls = "";
      if (i < s.stats.occupied) cls = i < s.stats.occupied - terminating ? "on" : "term";
      dots.push(`<span class="dot ${cls}"></span>`);
    }
    els.slotDots.innerHTML = dots.join("");
  }

  function renderTiles(s, reset) {
    els.scopeNote.textContent = s.scope
      ? `当前范围 #0 – #${s.scope.to}（${s.total} 片）`
      : "当前范围为空（0 片）";

    reconcile(els.tileGrid, s.tiles, caches.tiles, (t) => `tile-${t.index}`, buildTile(false), reset);
    if (!s.tiles.length) {
      els.tileGrid.innerHTML = `<div class="empty">当前没有切片。把总数调大即可纳入。</div>`;
    }

    if (s.out_of_scope_tiles.length) {
      els.outScope.hidden = false;
      reconcile(els.outScopeGrid, s.out_of_scope_tiles, caches.outTiles, (t) => `out-${t.index}`, buildTile(true), reset);
    } else {
      els.outScope.hidden = true;
      if (reset) {
        caches.outTiles.clear();
        els.outScopeGrid.replaceChildren();
      } else if (caches.outTiles.size) {
        for (const entry of caches.outTiles.values()) entry.el.remove();
        caches.outTiles.clear();
      }
    }
  }

  function podActions(pod) {
    if (pod.state === "exited") {
      return `<span class="badge exited">已退出 · 已释放名额</span>`;
    }
    const deliver = pod.state === "running"
      ? `<button class="btn small primary" data-act="deliver" data-id="${esc(pod.id)}">交件</button>`
      : `<button class="btn small" disabled title="退出中的 Pod 交件不入清单">交件</button>`;
    const exit = pod.state === "running"
      ? `<button class="btn small" data-act="exit" data-id="${esc(pod.id)}">请求退出</button>`
      : `<button class="btn small" data-act="finish-exit" data-id="${esc(pod.id)}">完成退出</button>`;
    return `${deliver}${exit}`;
  }

  function podCard(pod) {
    const flags = [];
    if (pod.holds_slot) flags.push(pod.state === "terminating" ? "占名额（退出中）" : "占名额");
    else flags.push("不占名额");
    if (pod.stale) flags.push("旧轮次 Pod");
    if (!pod.tile_in_scope) flags.push("越界切片");
    const delivery = pod.delivery_name
      ? ` · 已交件 <span class="name">${esc(pod.delivery_name)}</span>`
      : "";
    return `
        <div class="row1">
          <span class="id">${esc(pod.id)}</span>
          <span class="badge ${esc(pod.state)}">${esc(pod.state_label)}</span>
          ${flags.map((f) => `<span class="badge pending">${esc(f)}</span>`).join("")}
        </div>
        <div class="row2">
          切片 #${pod.index} · 第 ${pod.epoch} 轮 · 尝试 ${pod.attempt}${delivery}
          ${pod.exit_requested_at ? ` · 退出请求 ${shortTime(pod.exit_requested_at)}` : ""}
          ${pod.exited_at ? ` · 已退出 ${shortTime(pod.exited_at)}` : ""}
        </div>
        <div class="actions">${podActions(pod)}</div>`;
  }

  function renderPods(reset) {
    const list = orderedPods();
    reconcile(els.podList, list, caches.pods, (pod) => pod.id, (el, pod) => {
      el.className = `pod ${pod.stale ? "stale" : ""}`;
      el.innerHTML = podCard(pod);
    }, reset);
    if (!list.length) {
      els.podList.innerHTML = `<div class="empty">还没有 Pod。调整切片总数会自动派发。</div>`;
    }
  }

  function artifactKey(a) {
    return `${a.index}|${a.epoch}|${a.pod_id}|${a.digest || a.delivered_at}`;
  }

  function revokedKey(r) {
    return `${r.index}|${r.digest || ""}|${r.revoked_at}`;
  }

  function renderArtifacts(s, reset) {
    els.artifactCount.textContent = `共 ${s.artifacts.length} 份`;
    reconcile(els.artifactList, s.artifacts, caches.artifacts, artifactKey, (el, a) => {
      el.innerHTML = `
            <span class="name">${esc(a.name)}</span>
            <span class="meta">切片 #${a.index} · 第 ${a.epoch} 轮 · ${esc(a.pod_id)} · ${shortTime(a.delivered_at)}</span>`;
    }, reset);
    if (!s.artifacts.length) {
      els.artifactList.innerHTML = `<li class="empty">暂无成果。让运行中的 Pod 交件。</li>`;
    }

    reconcile(els.revokedList, s.revoked, caches.revoked, revokedKey, (el, r) => {
      el.innerHTML = `
            <span class="name">${esc(r.name)}</span>
            <span class="meta">切片 #${r.index} · ${esc(r.reason)} · ${shortTime(r.revoked_at)}</span>`;
    }, reset);
    if (!s.revoked.length) {
      els.revokedList.innerHTML = `<li class="empty">暂无撤下记录。</li>`;
    }
  }

  function renderEvents(reset) {
    reconcile(els.eventList, events, caches.events, (e) => `ev-${e.seq}`, (el, e) => {
      el.className = esc(e.level);
      el.innerHTML = `
            <span class="t">${shortTime(e.at)}</span>
            <span class="m">${esc(e.message)}</span>`;
    }, reset);
    if (!events.length) {
      els.eventList.innerHTML = `<li class="empty">暂无事件。</li>`;
    }
  }

  function renderAll(reset) {
    if (!state) return;
    renderSlots(state);
    renderStats(state);
    renderTiles(state, reset);
    renderPods(reset);
    renderArtifacts(state, reset);
    renderEvents(reset);
    if (document.activeElement !== els.totalInput) {
      els.totalInput.value = String(state.total);
    }
    els.totalInput.max = String(state.max_total);
  }

  // -------------------------------------------------------------- interactions

  els.totalForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const raw = els.totalInput.value.trim();
    if (raw === "") { showToast("请填写切片总数。", "error"); return; }
    const max = state ? state.max_total : 100;
    const total = Number(raw);
    if (!Number.isInteger(total) || total < 0 || total > max) {
      showToast(`切片总数必须是 0 到 ${max} 之间的整数。`, "error");
      return;
    }
    run(() => api("/api/total", { method: "POST", body: { total } }), "范围已调整。");
  });

  els.resetBtn.addEventListener("click", () => {
    const raw = els.totalInput.value.trim();
    const parsed = Number(raw);
    const max = state ? state.max_total : 100;
    const total = raw !== "" && Number.isInteger(parsed) && parsed >= 0 && parsed <= max
      ? parsed
      : (state ? state.total : 0);
    run(() => api("/api/reset", { method: "POST", body: { total } }), "演练已重置。");
  });

  document.addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-act]");
    if (!btn) return;
    const id = btn.dataset.id;
    const act = btn.dataset.act;
    const path = `/api/pods/${encodeURIComponent(id)}/${act}`;
    run(() => api(path, { method: "POST", body: {} }), "操作完成。");
  });

  refresh();
})();
