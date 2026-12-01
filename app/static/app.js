"use strict";

const state = {
  revision: 0,
  pieces: [],
  firings: [],
  draft: null,
  editingPiece: null,
  editingFiring: null,
  lockedPieces: [],
  lockedFirings: [],
  confirmed: [],
  holdingSummary: {},
  holdingDetails: {},
  openHolding: null,
};

const $ = (sel) => document.querySelector(sel);
const pieceList = $("#piece-list");
const firingList = $("#firing-list");
const planOutput = $("#plan-output");
const planStatus = $("#plan-status");
const confirmBtn = $("#confirm-btn");
const planBtn = $("#plan-btn");

const escapeHtml = (s) =>
  String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function showBanner(message, kind = "info") {
  const el = $("#banner");
  el.textContent = message;
  el.className = "banner " + kind;
  el.hidden = false;
  clearTimeout(showBanner._t);
  showBanner._t = setTimeout(() => { el.hidden = true; }, 6000);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let data = null;
  try { data = await res.json(); } catch { /* no body */ }
  if (!res.ok) {
    const err = new Error((data && data.detail) || `请求失败 (${res.status})`);
    err.status = res.status;
    err.code = data && data.code;
    throw err;
  }
  return data;
}

async function loadState() {
  const data = await api("/api/state");
  Object.assign(state, {
    revision: data.revision,
    pieces: data.pieces,
    firings: data.firings,
    lockedPieces: data.locked_pieces,
    lockedFirings: data.locked_firings,
    draft: data.draft,
    confirmed: data.confirmed,
    limits: data.limits,
    holdingSummary: data.holding || {},
  });
  render();
  if (state.openHolding !== null) {
    await loadHolding(state.openHolding, true).catch((err) => showBanner(err.message, "error"));
  }
}

function render() {
  $("#revision-badge").textContent = `版本 ${state.revision}`;
  $("#piece-count").textContent = `${state.pieces.length} / ${state.limits ? state.limits.pieces : 8}`;
  $("#firing-count").textContent = `${state.firings.length} / ${state.limits ? state.limits.firings : 3}`;
  renderPieces();
  renderFirings();
  renderPlan();
  renderLocked();
}

function renderPieces() {
  if (!state.pieces.length) {
    pieceList.innerHTML = '<div class="empty">还没有待烧作品。</div>';
  } else {
    pieceList.innerHTML = state.pieces.map((p) => `
      <div class="row">
        <div class="row-main">
          <span class="row-title">${escapeHtml(p.name)}</span>
          <span class="row-sub">${p.kiln_slots} 窑位 · ${p.weight_g} g · 曲线 ${escapeHtml(p.curve)} · 釉料 ${escapeHtml(p.glaze_group)} · 交期 ${p.due_date}</span>
        </div>
        <div class="row-actions">
          <button class="small ghost" data-edit-piece="${p.id}">改</button>
          <button class="small ghost danger" data-del-piece="${p.id}">删</button>
        </div>
      </div>`).join("");
  }
  $("#piece-details-label").textContent = state.pieces.length >= (state.limits ? state.limits.pieces : 8)
    ? "+ 添加作品（已达上限）" : "+ 添加作品";
}

function renderFirings() {
  if (!state.firings.length) {
    firingList.innerHTML = '<div class="empty">还没有可用炉次。</div>';
  } else {
    firingList.innerHTML = state.firings.map((f) => `
      <div class="row">
        <div class="row-main">
          <span class="row-title">${f.unload_date} 出炉</span>
          <span class="row-sub">下层 ${f.lower_slots} 窑位 / ${f.lower_load_g} g · 上层 ${f.upper_slots} 窑位 / ${f.upper_load_g} g</span>
        </div>
        <div class="row-actions">
          <button class="small ghost" data-edit-firing="${f.id}">改</button>
          <button class="small ghost danger" data-del-firing="${f.id}">删</button>
        </div>
      </div>`).join("");
  }
  $("#firing-details-label").textContent = state.firings.length >= (state.limits ? state.limits.firings : 3)
    ? "+ 添加炉次（已达上限）" : "+ 添加炉次";
}

function renderPlan() {
  const draft = state.draft;
  if (!draft) {
    planStatus.innerHTML = '<p class="muted">尚无草案。录入作品与炉次后点「生成排单」。</p>';
    planOutput.innerHTML = "";
    confirmBtn.hidden = true;
    return;
  }
  const s = draft.summary;
  const current = draft.current !== false && draft.status === "draft";
  planStatus.innerHTML = `
    <div class="stats">
      <span class="stat">已排 <b>${s.pieces_scheduled}</b> / ${s.pieces_total} 件</span>
      <span class="stat">用炉 <b>${s.firings_used}</b> / ${s.firings_available} 炉</span>
      <span class="stat ${current ? "" : "muted"}">${current ? "当前草案" : "已作废"}</span>
    </div>`;
  confirmBtn.hidden = false;
  confirmBtn.disabled = !current;

  if (!draft.firings.length) {
    planOutput.innerHTML = '<div class="empty">这一版草案没有排入任何作品。</div>';
  } else {
    planOutput.innerHTML = draft.firings.map((f) => `
      <div class="firing-block">
        <div class="firing-head">
          <span class="tag">${f.unload_date} 出炉</span>
          <span>曲线 ${escapeHtml(f.curve)} · 釉料 ${escapeHtml(f.glaze_group)}</span>
        </div>
        <div class="layers">
          ${layerHtml("下层", f.lower)}
          ${layerHtml("上层", f.upper)}
        </div>
      </div>`).join("");
  }
  if (draft.unscheduled.length) {
    planOutput.innerHTML += `
      <div class="unscheduled">
        <h3 style="font-size:13.5px;margin:6px 0 0">未排作品</h3>
        <ul>${draft.unscheduled.map((p) => `
          <li>${escapeHtml(p.piece_name)}（交期 ${p.due_date}）— ${escapeHtml(p.reason || "未排入")}</li>`).join("")}
        </ul>
      </div>`;
  }
}

function layerHtml(label, layer) {
  const slotsOver = layer.slots_used > layer.slots_cap;
  const loadOver = layer.load_used > layer.load_cap;
  const chips = layer.pieces.length
    ? layer.pieces.map((p) => `<span class="chip">${escapeHtml(p.piece_name)} · ${p.kiln_slots}位/${p.weight_g}g</span>`).join("")
    : '<span class="muted" style="font-size:12.5px">空</span>';
  return `
    <div class="layer">
      <h3>${label}</h3>
      <div class="cap ${slotsOver || loadOver ? "over" : ""}">
        窑位 ${layer.slots_used}/${layer.slots_cap} · 载重 ${layer.load_used}/${layer.load_cap} g
      </div>
      <div class="chips">${chips}</div>
    </div>`;
}

function renderLocked() {
  const lockedPieces = state.lockedPieces || [];
  const lockedFirings = state.lockedFirings || [];
  const confirmed = state.confirmed || [];
  const card = $("#locked-card");
  if (!lockedPieces.length && !lockedFirings.length && !confirmed.length) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  const plans = (confirmed || []).map((plan) => {
    const pieceNames = (plan.scheduled || []).map((s) => escapeHtml(s.piece_name)).join("、");
    return `<div class="locked-plan">
      <b>排单 #${plan.id}</b> 确认于 ${plan.confirmed_at || "?"}<br>
      <span class="muted">锁定作品：</span>${pieceNames || "无"}
    </div>`;
  }).join("");

  const firingBlocks = lockedFirings.map((f) => holdingBlockHtml(f)).join("");
  $("#locked-list").innerHTML = `
    ${plans ? `<div class="locked-plans">${plans}</div>` : ""}
    ${firingBlocks}
  `;
}

// ---------------------------------------------------------------- holding
function statusBadge(signoff) {
  if (!signoff) return '<span class="status none">未签字</span>';
  const cls = signoff.status === "signed" ? "ok"
    : signoff.status === "resign_required" ? "warn" : "muted";
  return `<span class="status ${cls}">${escapeHtml(signoff.status_text)}</span>`;
}

function holdingBlockHtml(firing) {
  const summary = state.holdingSummary[firing.id] || {};
  const latest = summary.latest_signoff || null;
  const spec = summary.spec;
  const open = state.openHolding === firing.id;
  const detail = state.holdingDetails[firing.id];
  return `
  <div class="holding-block" data-firing="${firing.id}">
    <div class="holding-head">
      <div class="row-main">
        <span class="row-title">炉次 #${firing.id} · ${firing.unload_date} 出炉</span>
        <span class="row-sub">
          测温 ${summary.reading_count || 0} 条 · 停电 ${summary.outage_count || 0} 段
          ${spec ? ` · 保温要求 ${spec.temp_min}–${spec.temp_max}℃ / ≥${spec.min_hold_seconds} 秒` : " · 尚未录入保温工艺要求"}
        </span>
      </div>
      <div class="holding-head-right">
        ${statusBadge(latest)}
        ${latest ? `<span class="row-sub">最近签字：[${latest.start_sec}, ${latest.end_sec}) · ${latest.created_at || ""}</span>` : ""}
        <button class="small ghost" data-toggle-holding="${firing.id}">${open ? "收起" : "保温签单"}</button>
      </div>
    </div>
    ${open ? holdingDetailHtml(firing.id, detail) : ""}
  </div>`;
}

function holdingDetailHtml(firingId, detail) {
  if (!detail) return '<div class="holding-body empty">加载中…</div>';
  const spec = detail.spec || { temp_min: 1200, temp_max: 1220, min_hold_seconds: 60 };
  const readingsText = detail.readings.map((r) => `${r.t_sec},${r.temp_c}`).join("\n");
  const outagesText = detail.outages.map((o) => `${o.start_sec},${o.end_sec}`).join("\n");
  const maxReadings = detail.limits ? detail.limits.readings : 200;

  const segments = detail.segments.length
    ? detail.segments.map((s) => `
        <li class="seg-row">
          <code>[${s.start_sec}, ${s.end_sec})</code>
          <span class="muted">长 ${s.duration_sec} 秒</span>
          <button class="small primary" data-sign-seg="${firingId}"
                  data-start="${s.start_sec}" data-end="${s.end_sec}">签字</button>
        </li>`).join("")
    : '<li class="empty">当前没有满足温度、停电与时长要求的连续段。</li>';

  const history = detail.signoffs.length
    ? detail.signoffs.map((s) => `
        <li>
          ${statusBadge(s)}
          <code>[${s.start_sec}, ${s.end_sec})</code>
          <span class="muted">${s.duration_sec} 秒 · ${s.created_at || ""}${s.note ? " · " + escapeHtml(s.note) : ""}</span>
        </li>`).join("")
    : '<li class="empty">还没有签单。</li>';

  return `
  <div class="holding-body">
    <form class="holding-form" data-holding-form="spec" data-firing="${firingId}">
      <label>温度下限（整数℃）<input name="temp_min" type="number" required value="${spec.temp_min}"></label>
      <label>温度上限（整数℃）<input name="temp_max" type="number" required value="${spec.temp_max}"></label>
      <label>最短保温秒数<input name="min_hold_seconds" type="number" min="1" required value="${spec.min_hold_seconds}"></label>
      <div class="form-actions"><button class="small primary" type="submit">保存工艺要求</button></div>
    </form>

    <form class="holding-form" data-holding-form="readings" data-firing="${firingId}">
      <label class="wide">
        测温记录（每行 <code>秒,温度</code>，至多 ${maxReadings} 条；相邻间隔 &gt; 60 秒算缺测）
        <textarea name="rows" rows="5" placeholder="0,1200&#10;10,1201">${escapeHtml(readingsText)}</textarea>
      </label>
      <div class="form-actions"><button class="small primary" type="submit">整表替换测温记录</button></div>
    </form>

    <form class="holding-form" data-holding-form="outages" data-firing="${firingId}">
      <label class="wide">
        停电区间（每行 <code>起点秒,终点秒</code>，含起点不含终点，区间不可重叠）
        <textarea name="rows" rows="3" placeholder="300,420">${escapeHtml(outagesText)}</textarea>
      </label>
      <div class="form-actions"><button class="small primary" type="submit">整表替换停电区间（可补记）</button></div>
    </form>

    <div class="holding-segments">
      <h3>当前达标连续段（按精确时刻，闭区间温度 · 无停电 · 够长）</h3>
      <ul class="seg-list">${segments}</ul>
    </div>

    <div class="holding-history">
      <h3>签单记录（更正按写入顺序核对；退回时原记录照旧）</h3>
      <ul class="sign-list">${history}</ul>
    </div>
  </div>`;
}

function parseRows(text, label) {
  const rows = [];
  const lines = text.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  for (const line of lines) {
    const parts = line.split(/[,\s，\t]+/).filter(Boolean);
    if (parts.length !== 2 || !/^-?\d+$/.test(parts[0]) || !/^-?\d+$/.test(parts[1])) {
      throw new Error(`${label}行格式错误：「${line}」应为「秒,温度」两个整数`);
    }
    rows.push(parts.map(Number));
  }
  return rows;
}

async function loadHolding(firingId, silent = false) {
  const detail = await api(`/api/firings/${firingId}/holding`);
  state.holdingDetails[firingId] = detail;
  state.openHolding = firingId;
  render();
  if (!silent) showBanner("保温资料已刷新。", "info");
}

async function saveHoldingForm(form) {
  const firingId = Number(form.dataset.firing);
  const kind = form.dataset.holdingForm;
  let url;
  let body;
  if (kind === "spec") {
    url = `/api/firings/${firingId}/holding/spec`;
    body = {
      temp_min: Number(form.temp_min.value),
      temp_max: Number(form.temp_max.value),
      min_hold_seconds: Number(form.min_hold_seconds.value),
      expected_revision: state.revision,
    };
  } else if (kind === "readings") {
    const rows = parseRows(form.rows.value, "测温记录");
    if (rows.length > 200) throw new Error("测温记录至多 200 条");
    const times = rows.map((r) => r[0]);
    if (new Set(times).size !== times.length) throw new Error("测温记录的时刻不能重复");
    url = `/api/firings/${firingId}/holding/readings`;
    body = {
      readings: rows.map(([t_sec, temp_c]) => ({ t_sec, temp_c })),
      expected_revision: state.revision,
    };
  } else {
    const rows = parseRows(form.rows.value, "停电区间");
    const ordered = rows.map(([start_sec, end_sec]) => ({ start_sec, end_sec }))
      .sort((a, b) => a.start_sec - b.start_sec);
    for (const o of ordered) {
      if (o.end_sec <= o.start_sec) throw new Error("停电终点须严格晚于起点（含起点不含终点）");
    }
    for (let i = 1; i < ordered.length; i += 1) {
      if (ordered[i].start_sec < ordered[i - 1].end_sec) {
        throw new Error("停电区间不能相互重叠");
      }
    }
    url = `/api/firings/${firingId}/holding/outages`;
    body = { outages: ordered, expected_revision: state.revision };
  }
  const data = await api(url, { method: "PUT", body: JSON.stringify(body) });
  state.holdingDetails[firingId] = data.holding;
  state.revision = data.revision;
  await loadState();
  showBanner("已保存；若原签时段不再达标，签单已转为待复签。", "info");
}

async function signSegment(firingId, startSec, endSec) {
  if (!confirm(`确认对保温时段 [${startSec}, ${endSec})（含起点不含终点，长 ${endSec - startSec} 秒）签字？`)) return;
  try {
    const data = await api(`/api/firings/${firingId}/holding/sign`, {
      method: "POST",
      body: JSON.stringify({
        start_sec: startSec,
        end_sec: endSec,
        expected_revision: state.revision,
      }),
    });
    state.holdingDetails[firingId] = data.holding;
    state.revision = data.revision;
    await loadState();
    showBanner("签字成功。", "info");
  } catch (err) {
    handleError(err);
    await loadState().catch(() => {});
    await loadHolding(firingId, true).catch(() => {});
  }
}

$("#locked-list").addEventListener("click", async (e) => {
  const toggleId = e.target.dataset.toggleHolding;
  if (toggleId) {
    const id = Number(toggleId);
    if (state.openHolding === id) {
      state.openHolding = null;
      render();
    } else {
      try { await loadHolding(id); } catch (err) { handleError(err); }
    }
    return;
  }
  const signBtn = e.target.closest("[data-sign-seg]");
  if (signBtn) {
    await signSegment(
      Number(signBtn.dataset.signSeg),
      Number(signBtn.dataset.start),
      Number(signBtn.dataset.end),
    );
  }
});

$("#locked-list").addEventListener("submit", async (e) => {
  const form = e.target.closest("[data-holding-form]");
  if (!form) return;
  e.preventDefault();
  try {
    await saveHoldingForm(form);
  } catch (err) {
    handleError(err);
  }
});

// ---------------------------------------------------------------- forms
const pieceForm = $("#piece-form");
const firingForm = $("#firing-form");

pieceForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = new FormData(pieceForm);
  const body = {
    name: form.get("name"),
    kiln_slots: Number(form.get("kiln_slots")),
    weight_g: Number(form.get("weight_g")),
    curve: form.get("curve"),
    glaze_group: form.get("glaze_group"),
    due_date: form.get("due_date"),
    expected_revision: state.revision,
  };
  const id = form.get("id");
  try {
    await api(id ? `/api/pieces/${id}` : "/api/pieces", {
      method: id ? "PUT" : "POST",
      body: JSON.stringify(body),
    });
    pieceForm.reset();
    pieceForm.querySelector('[name="id"]').value = "";
    $("#piece-cancel").hidden = true;
    showBanner(id ? "作品已更新，旧草案已作废。" : "作品已添加，旧草案已作废。", "info");
    await loadState();
  } catch (err) {
    handleError(err);
  }
});

firingForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = new FormData(firingForm);
  const body = {
    unload_date: form.get("unload_date"),
    lower_slots: Number(form.get("lower_slots")),
    lower_load_g: Number(form.get("lower_load_g")),
    upper_slots: Number(form.get("upper_slots")),
    upper_load_g: Number(form.get("upper_load_g")),
    expected_revision: state.revision,
  };
  const id = form.get("id");
  try {
    await api(id ? `/api/firings/${id}` : "/api/firings", {
      method: id ? "PUT" : "POST",
      body: JSON.stringify(body),
    });
    firingForm.reset();
    firingForm.querySelector('[name="id"]').value = "";
    $("#firing-cancel").hidden = true;
    showBanner(id ? "炉次已更新，旧草案已作废。" : "炉次已添加，旧草案已作废。", "info");
    await loadState();
  } catch (err) {
    handleError(err);
  }
});

function fillPieceForm(piece) {
  state.editingPiece = piece.id;
  $("#piece-details").open = true;
  const form = pieceForm;
  form.querySelector('[name="id"]').value = piece.id;
  form.querySelector('[name="name"]').value = piece.name;
  form.querySelector('[name="kiln_slots"]').value = piece.kiln_slots;
  form.querySelector('[name="weight_g"]').value = piece.weight_g;
  form.querySelector('[name="curve"]').value = piece.curve;
  form.querySelector('[name="glaze_group"]').value = piece.glaze_group;
  form.querySelector('[name="due_date"]').value = piece.due_date;
  $("#piece-cancel").hidden = false;
}

function fillFiringForm(firing) {
  state.editingFiring = firing.id;
  $("#firing-details").open = true;
  const form = firingForm;
  form.querySelector('[name="id"]').value = firing.id;
  form.querySelector('[name="unload_date"]').value = firing.unload_date;
  form.querySelector('[name="lower_slots"]').value = firing.lower_slots;
  form.querySelector('[name="lower_load_g"]').value = firing.lower_load_g;
  form.querySelector('[name="upper_slots"]').value = firing.upper_slots;
  form.querySelector('[name="upper_load_g"]').value = firing.upper_load_g;
  $("#firing-cancel").hidden = false;
}

$("#piece-cancel").addEventListener("click", () => {
  pieceForm.reset();
  pieceForm.querySelector('[name="id"]').value = "";
  $("#piece-cancel").hidden = true;
  state.editingPiece = null;
});
$("#firing-cancel").addEventListener("click", () => {
  firingForm.reset();
  firingForm.querySelector('[name="id"]').value = "";
  $("#firing-cancel").hidden = true;
  state.editingFiring = null;
});

pieceList.addEventListener("click", async (e) => {
  const editId = e.target.dataset.editPiece;
  const delId = e.target.dataset.delPiece;
  if (editId) {
    const piece = state.pieces.find((p) => p.id === Number(editId));
    if (piece) fillPieceForm(piece);
    return;
  }
  if (delId) {
    if (!confirm("删除这件作品？旧草案会随之作废。")) return;
    try {
      await api(`/api/pieces/${delId}?expected_revision=${state.revision}`, { method: "DELETE" });
      showBanner("作品已删除，旧草案已作废。", "info");
      await loadState();
    } catch (err) { handleError(err); }
  }
});

firingList.addEventListener("click", async (e) => {
  const editId = e.target.dataset.editFiring;
  const delId = e.target.dataset.delFiring;
  if (editId) {
    const firing = state.firings.find((f) => f.id === Number(editId));
    if (firing) fillFiringForm(firing);
    return;
  }
  if (delId) {
    if (!confirm("删除这个炉次？旧草案会随之作废。")) return;
    try {
      await api(`/api/firings/${delId}?expected_revision=${state.revision}`, { method: "DELETE" });
      showBanner("炉次已删除，旧草案已作废。", "info");
      await loadState();
    } catch (err) { handleError(err); }
  }
});

// ---------------------------------------------------------------- planning
planBtn.addEventListener("click", async () => {
  try {
    const params = state.draft && state.draft.current
      ? `?from_draft_id=${state.draft.id}` : "";
    await api(`/api/plans${params}`, {
      method: "POST",
      body: JSON.stringify({ expected_revision: state.revision }),
    });
    showBanner("已生成新草案。", "info");
    await loadState();
  } catch (err) { handleError(err); }
});

confirmBtn.addEventListener("click", async () => {
  if (!state.draft) return;
  if (!confirm("确认这一版草案？排上的作品与用到的炉次会被锁定。")) return;
  try {
    await api(`/api/plans/${state.draft.id}/confirm`, {
      method: "POST",
      body: JSON.stringify({ expected_revision: state.revision }),
    });
    showBanner("已确认，作品与炉次已锁定。", "info");
    await loadState();
  } catch (err) {
    handleError(err);
    await loadState().catch(() => {});
  }
});

$("#refresh-btn").addEventListener("click", async () => {
  try {
    await loadState();
    showBanner("资料已刷新。", "info");
  } catch (err) { handleError(err); }
});

function handleError(err) {
  if (err.status === 409 && (err.code === "revision_conflict" || err.code === "stale_draft")) {
    showBanner(err.message, "warn");
  } else {
    showBanner(err.message, "error");
  }
}

loadState().catch((err) => showBanner(err.message, "error"));
