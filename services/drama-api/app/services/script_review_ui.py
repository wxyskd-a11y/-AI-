"""Self-contained interactive HTML page for human review & rewrite of Gemini episode scripts."""
# ruff: noqa: E501

from __future__ import annotations

SCRIPT_REVIEW_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>剧本人工审查与改写台（含动作标注）</title>
  <style>
    :root {
      --bg: #0f131a; --card: #171d27; --border: #2a3342;
      --text: #e6edf3; --muted: #93a1b5; --accent: #38bdf8;
      --ok: #22c55e; --warn: #f59e0b; --danger: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; font-family: "Microsoft YaHei", "PingFang SC", system-ui, sans-serif;
      background: var(--bg); color: var(--text); padding: 20px; line-height: 1.5;
    }
    .wrap { max-width: 1120px; margin: 0 auto; }
    .header {
      display: flex; flex-wrap: wrap; gap: 12px; align-items: center;
      justify-content: space-between; background: var(--card);
      border: 1px solid var(--border); border-radius: 12px; padding: 16px 20px;
      margin-bottom: 16px; position: sticky; top: 8px; z-index: 10;
    }
    .title h1 { margin: 0; font-size: 20px; }
    .meta { font-size: 13px; color: var(--muted); margin-top: 4px; }
    .badge {
      display: inline-block; padding: 2px 10px; border-radius: 999px;
      font-size: 12px; font-weight: 600; margin-left: 8px;
    }
    .badge.pending { background: rgba(245,158,11,.18); color: #fbbf24; }
    .badge.approved { background: rgba(34,197,94,.18); color: #4ade80; }
    .actions { display: flex; gap: 8px; flex-wrap: wrap; }
    button {
      border: 1px solid var(--border); background: #222b3a; color: var(--text);
      padding: 8px 14px; border-radius: 8px; cursor: pointer; font-size: 13px;
    }
    button:hover { border-color: var(--accent); }
    button.primary { background: var(--ok); color: #052e16; border-color: var(--ok); font-weight: 700; }
    button.secondary { background: #1d4ed8; color: #eff6ff; border-color: #2563eb; }
    button.danger { color: #fca5a5; }
    .scene {
      background: var(--card); border: 1px solid var(--border); border-radius: 12px;
      padding: 16px; margin-bottom: 16px;
    }
    .scene-head {
      display: grid; grid-template-columns: 70px 1fr 90px 2fr auto; gap: 8px;
      align-items: center; margin-bottom: 12px;
    }
    input, select, textarea {
      background: #0d1117; color: var(--text); border: 1px solid var(--border);
      border-radius: 6px; padding: 6px 8px; font-size: 13px; width: 100%;
    }
    .beat {
      display: grid; grid-template-columns: 92px 110px 96px 150px 1fr auto;
      gap: 6px; align-items: center; padding: 6px 0;
      border-top: 1px dashed rgba(255,255,255,.07);
    }
    .beat.is-action { background: rgba(56,189,248,.05); padding: 6px; border-radius: 6px; }
    .quick-tags { display: flex; gap: 6px; flex-wrap: wrap; margin: 10px 0 14px; font-size: 12px; color: var(--muted); }
    .quick-tags code {
      background: #1f2937; color: #7dd3fc; padding: 2px 7px; border-radius: 5px;
    }
    .notes-box {
      background: var(--card); border: 1px solid var(--border); border-radius: 12px;
      padding: 14px; margin-bottom: 16px;
    }
    #toast {
      position: fixed; right: 20px; bottom: 20px; padding: 10px 16px;
      border-radius: 8px; background: #1e293b; border: 1px solid var(--accent);
      display: none; font-size: 13px; z-index: 99;
    }
  </style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div class="title">
      <h1 id="pageTitle">剧本人工审查与改写台</h1>
      <div class="meta" id="pageMeta">正在加载剧本...</div>
    </div>
    <div class="actions">
      <button onclick="saveScript(false)">仅保存改写草稿</button>
      <button class="primary" onclick="saveScript(true)">保存改写并审核通过</button>
    </div>
  </div>

  <div class="quick-tags">
    <span>推荐动作标注词（拆镜将自动转为立绘动态演出）：</span>
    <code>立绘旋转</code><code>左右摇摆</code><code>快速乱跑</code><code>连夜逃跑</code>
    <code>跪下横放</code><code>滑跪</code><code>原地蹦跳</code><code>点头</code><code>疯狂摇头</code>
  </div>

  <div class="notes-box">
    <label style="font-size:13px;color:var(--muted);display:block;margin-bottom:6px;">
      审稿备注（可选，记录改写要点或给下一步拆镜/特效的提示）
    </label>
    <input id="reviewNotes" placeholder="例如：第2场莫菲丝改跪下横放；第3场能天使快速乱跑" />
  </div>

  <div id="scenesContainer"></div>
</div>
<div id="toast"></div>

<datalist id="actionPresets">
  <option value="立绘旋转"></option>
  <option value="左右摇摆"></option>
  <option value="快速乱跑"></option>
  <option value="连夜逃跑"></option>
  <option value="跪下横放"></option>
  <option value="滑跪"></option>
  <option value="原地蹦跳"></option>
  <option value="点头"></option>
  <option value="疯狂摇头"></option>
</datalist>

<script>
const params = new URLSearchParams(location.search);
const episodeId = params.get("episode_id");
let state = { scenes: [], characters: [] };

function toast(msg, isErr = false) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.borderColor = isErr ? "#ef4444" : "#22c55e";
  el.style.display = "block";
  setTimeout(() => { el.style.display = "none"; }, 3500);
}

async function load() {
  if (!episodeId) {
    document.getElementById("pageMeta").textContent = "请在 URL 中提供 ?episode_id=<UUID>";
    return;
  }
  const r = await fetch(`/episodes/${episodeId}/script`);
  if (!r.ok) {
    document.getElementById("pageMeta").textContent = "加载失败：" + (await r.text());
    return;
  }
  const data = await r.json();
  state.scenes = data.scenes || [];
  state.characters = data.characters || [];
  const badgeClass = data.script_review_status === "approved" ? "approved" : "pending";
  const badgeText = data.script_review_status === "approved" ? "已人工通过" : "待人工审查";
  document.getElementById("pageTitle").innerHTML =
    `《${data.drama_title}》第 ${data.episode_no} 集：${data.episode_title} ` +
    `<span class="badge ${badgeClass}">${badgeText}</span>`;
  document.getElementById("pageMeta").textContent =
    `episode_id=${data.episode_id} ｜ 角色：${state.characters.join("、")}`;
  document.getElementById("reviewNotes").value = data.script_review_notes || "";
  render();
}

function render() {
  const root = document.getElementById("scenesContainer");
  root.innerHTML = "";
  state.scenes.forEach((sc, si) => {
    const div = document.createElement("div");
    div.className = "scene";
    div.innerHTML = `
      <div class="scene-head">
        <strong>场景 ${si + 1}</strong>
        <input value="${esc(sc.location)}" placeholder="地点" onchange="state.scenes[${si}].location=this.value" />
        <select onchange="state.scenes[${si}].time_of_day=this.value">
          ${["日","夜","黄昏","清晨"].map(t => `<option value="${t}" ${sc.time_of_day===t?"selected":""}>${t}</option>`).join("")}
        </select>
        <input value="${esc(sc.summary)}" placeholder="本场概要" onchange="state.scenes[${si}].summary=this.value" />
        <button class="secondary" onclick="addBeat(${si})">+ 加一句/动作</button>
      </div>
    `;
    (sc.beats || []).forEach((b, bi) => {
      const row = document.createElement("div");
      row.className = "beat" + (b.type === "action" ? " is-action" : "");
      const isAction = b.type === "action";
      row.innerHTML = `
        <select onchange="changeType(${si},${bi},this.value)">
          <option value="dialogue" ${!isAction?"selected":""}>台词</option>
          <option value="action" ${isAction?"selected":""}>动作描写</option>
        </select>
        <input value="${esc(b.speaker || "")}" placeholder="${isAction?"（动作无说话人）":"角色名"}" ${isAction?"disabled":""}
          onchange="state.scenes[${si}].beats[${bi}].speaker=this.value||null" />
        <input value="${esc(b.emotion || "")}" placeholder="${isAction?"-":"情绪"}" ${isAction?"disabled":""}
          onchange="state.scenes[${si}].beats[${bi}].emotion=this.value||null" />
        <input list="actionPresets" value="${esc(b.action || "")}" placeholder="立绘动作标注"
          onchange="state.scenes[${si}].beats[${bi}].action=this.value.trim()||null" />
        <input value="${esc(b.text || "")}" placeholder="${isAction?"动作与画面描写":"台词内容"}"
          onchange="state.scenes[${si}].beats[${bi}].text=this.value" />
        <button class="danger" onclick="delBeat(${si},${bi})">删</button>
      `;
      div.appendChild(row);
    });
    root.appendChild(div);
  });
}

function esc(s) {
  return String(s ?? "").replace(/&/g,"&amp;").replace(/"/g,"&quot;").replace(/</g,"&lt;");
}

function changeType(si, bi, val) {
  const b = state.scenes[si].beats[bi];
  b.type = val;
  if (val === "action") { b.speaker = null; b.emotion = null; }
  else if (!b.speaker) { b.speaker = state.characters[0] || ""; }
  render();
}

function addBeat(si) {
  state.scenes[si].beats.push({
    type: "dialogue", speaker: state.characters[0] || "", text: "", emotion: "平静", action: null
  });
  render();
}

function delBeat(si, bi) {
  if (state.scenes[si].beats.length <= 1) { toast("每个场景至少保留 1 条内容", true); return; }
  state.scenes[si].beats.splice(bi, 1);
  render();
}

async function saveScript(approve) {
  const payload = {
    scenes: state.scenes.map((sc, idx) => ({ ...sc, scene_no: idx + 1 })),
    review_notes: document.getElementById("reviewNotes").value.trim() || null,
    approve,
  };
  const r = await fetch(`/episodes/${episodeId}/script`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!r.ok) {
    const err = await r.text();
    toast("保存失败：" + err.slice(0, 180), true);
    return;
  }
  toast(approve ? "已保存改写并审核通过！可继续拆分镜与渲染。" : "改写草稿已保存。");
  load();
}

load();
</script>
</body>
</html>
"""
