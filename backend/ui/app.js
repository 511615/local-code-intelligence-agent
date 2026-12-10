"use strict";

const byId = (id) => document.getElementById(id);
const session = document.querySelector('meta[name="local-session"]').content;
let ready = false;
let running = null;

function controls(busy) {
  byId("index").disabled = busy;
  byId("submit").disabled = busy || !ready;
}

async function request(path, options = {}) {
  const response = await fetch(path, options);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : '请求失败 (' + response.status + ')');
  }
  return response;
}

async function refresh() {
  const data = await (await request("/api/status")).json();
  ready = Boolean(data.snapshot);
  byId("repository").textContent = data.repository;
  byId("snapshot").textContent = ready
    ? '快照 ' + data.snapshot.version.slice(0, 12) + ' · ' + data.snapshot.files + ' 个文件'
    : "尚未导入";
  byId("index").textContent = ready ? "重建索引" : "导入仓库";
  controls(data.busy || Boolean(running));
  if (data.busy && !running) setTimeout(() => refresh().catch(() => controls(false)), 500);
}

async function showEvidence(key) {
  try {
    const data = await (await request("/api/evidence/" + encodeURIComponent(key))).json();
    byId("location").textContent = data.path + ':' + data.start_line + '–' + data.end_line +
      (data.historical ? "（历史快照）" : "");
    byId("source").textContent = data.source.split("\n")
      .map((line, index) => (data.start_line + index) + '  ' + line).join("\n");
    byId("evidence").hidden = false;
    byId("evidence").focus();
  } catch (error) {
    byId("status").textContent = error.message;
  }
}

byId("index").addEventListener("click", async () => {
  controls(true);
  byId("status").textContent = "正在构建仓库快照…";
  try {
    await request("/api/index", {method: "POST", headers: {"X-Local-Session": session}});
    byId("status").textContent = "索引已发布";
  } catch (error) {
    byId("status").textContent = error.message;
  } finally {
    await refresh().catch(() => controls(false));
  }
});

function showEvent(event) {
  if (event.type === "error") throw new Error(event.message);
  if (event.type === "delta") {
    byId("answer").textContent += event.text;
    return false;
  }
  if (event.type !== "result") throw new Error("无法识别的响应");
  byId("answer").textContent = event.answer || "现有源码证据不足以回答。";
  byId("usage").textContent = '输入 ' + event.input_tokens + ' Token · 输出 ' +
    event.output_tokens + ' Token · ' + Math.round(event.elapsed_ms) + ' ms';
  for (const ref of event.references) {
    const button = document.createElement("button");
    button.textContent = '[' + ref.label + '] ' + ref.path + ':' + ref.start_line + '–' + ref.end_line;
    button.addEventListener("click", () => showEvidence(ref.link));
    byId("citations").append(button);
  }
  return true;
}

byId("ask").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (running) return;
  const question = byId("question").value.trim();
  if (!question) return;
  running = new AbortController();
  controls(true);
  byId("cancel").hidden = false;
  byId("result").hidden = false;
  byId("evidence").hidden = true;
  for (const id of ["answer", "usage", "citations"]) byId(id).textContent = "";
  byId("status").textContent = "正在检索并生成回答…";
  try {
    const response = await request("/api/ask", {
      method: "POST", signal: running.signal,
      headers: {"X-Local-Session": session, "Content-Type": "application/json"},
      body: JSON.stringify({question}),
    });
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    let complete = false;
    while (!complete) {
      const {value, done} = await reader.read();
      if (done) throw new Error("生成连接已中断");
      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop();
      for (const line of lines) if (line) complete = showEvent(JSON.parse(line)) || complete;
    }
    byId("status").textContent = "";
  } catch (error) {
    running.abort();
    byId("answer").textContent = "";
    byId("status").textContent = error.name === "AbortError" ? "生成已停止" : error.message;
  } finally {
    running = null;
    byId("cancel").hidden = true;
    await refresh().catch(() => controls(false));
  }
});

byId("cancel").addEventListener("click", () => running?.abort());
refresh().catch((error) => { byId("status").textContent = error.message; });
