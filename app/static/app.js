"use strict";

const state = {
  revision: 0,
  pieces: [],
  firings: [],
  draft: null,
  editingPiece: null,
  editingFiring: null,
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
  });
  render();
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
  const card = $("#locked-card");
  const confirmed = state.confirmed || [];
  if (!lockedPieces.length && !lockedFirings.length && !confirmed.length) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  const plans = (confirmed || []).map((plan) => {
    const pieceNames = (plan.scheduled || []).map((s) => escapeHtml(s.piece_name)).join("、");
    return `<div class="locked-plan">
      <b>草案 #${plan.id}</b> 确认于 ${plan.confirmed_at || "?"}<br>
      <span class="muted">锁定作品：</span>${pieceNames || "无"}<br>
      <span class="muted">锁定炉次：</span>${(plan.firings || []).length ? plan.firings.map((f) => f.unload_date + " 出炉").join("、") : "无"}
    </div>`;
  }).join("");
  $("#locked-list").innerHTML = plans || '<div class="empty">没有已确认的排单。</div>';
}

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
