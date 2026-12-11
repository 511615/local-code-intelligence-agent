"use strict";

const byId = (id) => document.getElementById(id);
const session = document.querySelector('meta[name="local-session"]').content;
let ready = false;
let testApproval = null;
let writebackApproval = null;
let testing = false;
let running = null;
let historyEnabled = false;
let historyCursor = null;
let historyPageRequest = 0;
let view = 0;
let evidenceRequest = 0;
let selectedEntry = null;
let selectedEntryId = null;
let deleting = false;
let followupEntryId = null;
const sessionHeaders = {"X-Local-Session": session};

function setFollowup(entry) {
  followupEntryId = entry?.id ?? null;
  byId("followup").hidden = !entry;
  byId("followup-question").textContent = entry ? "追问来源 · " + entry.question : "";
}

function controls(busy) {
  busy ||= testing;
  byId("test-preview").disabled = busy;
  byId("test-approve").disabled = busy || !testApproval;
  byId("test-writeback").disabled = busy || !writebackApproval;
  byId("test-writeback").hidden = !writebackApproval;
  for (const id of ["test-path", "test-old", "test-new"]) byId(id).disabled = busy;
  byId("index").disabled = busy;
  byId("submit").disabled = busy || !ready;
  byId("history").inert = Boolean(running);
  byId("history-delete").disabled = Boolean(running) || deleting;
  byId("followup-clear").disabled = Boolean(running);
  byId("history-followup").disabled = Boolean(running) || deleting;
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
  byId("test-edit").hidden = !data.tests_enabled;
  if (data.history_enabled && !historyEnabled) {
    historyEnabled = true;
    byId("history").hidden = false;
    await loadHistory();
  }
  byId("repository").textContent = data.repository;
  byId("snapshot").textContent = ready
    ? '快照 ' + data.snapshot.version.slice(0, 12) + ' · ' + data.snapshot.files + ' 个文件'
    : "尚未导入";
  byId("index").textContent = ready ? "重建索引" : "导入仓库";
  controls(data.busy || Boolean(running));
  if (data.busy && !running && !testing) setTimeout(() => refresh().catch(() => controls(false)), 500);
}

async function showEvidence(path) {
  const requestedView = view;
  const requestId = ++evidenceRequest;
  try {
    const data = await (await request(path, {headers: sessionHeaders})).json();
    if (requestedView !== view || requestId !== evidenceRequest) return;
    byId("location").textContent = data.path + ':' + data.start_line + '–' + data.end_line +
      (data.historical ? "（历史快照）" : "");
    byId("source").textContent = data.source.split("\n")
      .map((line, index) => (data.start_line + index) + '  ' + line).join("\n");
    byId("evidence").hidden = false;
    byId("evidence").focus();
  } catch (error) {
    if (requestedView === view && requestId === evidenceRequest) {
      byId("evidence").hidden = true;
      byId("status").textContent = error.message;
    }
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
  showAnswer(event, event.history_id);
  return true;
}

function showAnswer(result, entryId) {
  byId("answer").textContent = result.answer || "现有源码证据不足以回答。";
  byId("usage").textContent = '输入 ' + result.input_tokens + ' Token · 输出 ' +
    result.output_tokens + ' Token · ' + Math.round(result.elapsed_ms) + ' ms';
  const historyStatus = {
    used: "已使用历史摘要",
    trimmed: "已使用缩减后的历史摘要",
    topic_changed: "当前问题已点名其他符号，按独立问题回答",
    omitted: "未加入历史摘要，已使用本次检索的源码证据",
  }[result.history_context];
  if (historyStatus) byId("usage").textContent += " · " + historyStatus;
  for (const ref of result.references) {
    const button = document.createElement("button");
    button.textContent = '[' + ref.label + '] ' + ref.path + ':' + ref.start_line + '–' + ref.end_line;
    const path = entryId == null
      ? "/api/evidence/" + encodeURIComponent(ref.link)
      : "/api/history/" + entryId + "/evidence/" + encodeURIComponent(ref.id);
    button.addEventListener("click", () => showEvidence(path));
    byId("citations").append(button);
  }
}

async function loadHistory(before = null) {
  const requestId = ++historyPageRequest;
  byId("history-more").disabled = true;
  try {
    const query = before === null ? "" : "?before=" + before;
    const page = await (await request("/api/history" + query, {headers: sessionHeaders})).json();
    if (requestId !== historyPageRequest) return;
    const list = byId("history-list");
    if (before === null) list.replaceChildren();
    for (const entry of page.items) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = entry.preview + " · " + new Date(entry.created_at).toLocaleString();
      button.addEventListener("click", () => openHistory(entry.id));
      item.append(button);
      list.append(item);
    }
    byId("history-status").textContent = list.children.length ? "" : "暂无历史问答。";
    historyCursor = page.next_before;
    byId("history-more").hidden = historyCursor === null;
  } catch (error) {
    if (requestId === historyPageRequest) byId("history-status").textContent = error.message;
  } finally {
    if (requestId === historyPageRequest) byId("history-more").disabled = false;
  }
}

function clearResult() {
  selectedEntry = null;
  selectedEntryId = null;
  for (const id of ["answer", "usage", "citations", "history-question"]) byId(id).textContent = "";
  for (const id of ["evidence", "history-question", "history-delete", "history-followup"]) byId(id).hidden = true;
}

async function openHistory(id) {
  if (running) return;
  const requestedView = ++view;
  clearResult();
  selectedEntryId = id;
  byId("result").hidden = true;
  byId("status").textContent = "正在读取历史问答…";
  try {
    const entry = await (await request("/api/history/" + id, {headers: sessionHeaders})).json();
    if (requestedView !== view) return;
    selectedEntry = entry;
    byId("history-question").textContent = entry.question;
    byId("history-question").hidden = false;
    byId("history-delete").hidden = false;
    byId("history-followup").hidden = false;
    showAnswer(entry, id);
    byId("result").hidden = false;
    byId("status").textContent = "";
  } catch (error) {
    if (requestedView === view) byId("status").textContent = error.message;
  }
}

byId("history-more").addEventListener("click", () => loadHistory(historyCursor));
byId("history-delete").addEventListener("click", async () => {
  const entry = selectedEntry;
  if (!entry || running || deleting || !confirm("删除这条历史问答？\n" + entry.question.slice(0, 120))) return;
  deleting = true;
  byId("history-delete").disabled = true;
  try {
    await request("/api/history/" + entry.id, {method: "DELETE", headers: sessionHeaders});
    if (followupEntryId === entry.id) setFollowup(null);
    if (selectedEntryId === entry.id) {
      ++view;
      clearResult();
      byId("result").hidden = true;
      byId("status").textContent = "已删除历史问答。";
    }
    await loadHistory();
  } catch (error) {
    if (selectedEntryId === entry.id) byId("status").textContent = error.message;
  } finally {
    deleting = false;
    byId("history-delete").disabled = Boolean(running);
  }
});

byId("history-followup").addEventListener("click", () => {
  if (!selectedEntry || running || deleting) return;
  setFollowup(selectedEntry);
  byId("question").focus();
});

byId("followup-clear").addEventListener("click", () => setFollowup(null));

byId("ask").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (running || testing) return;
  const question = byId("question").value.trim();
  if (!question) return;
  ++view;
  running = new AbortController();
  controls(true);
  byId("cancel").hidden = false;
  byId("result").hidden = false;
  clearResult();
  byId("status").textContent = "正在检索并生成回答…";
  try {
    const response = await request("/api/ask", {
      method: "POST", signal: running.signal,
      headers: {"X-Local-Session": session, "Content-Type": "application/json"},
      body: JSON.stringify({question, ...(followupEntryId == null ? {} : {history_id: followupEntryId})}),
    });
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    let result;
    while (!result) {
      const {value, done} = await reader.read();
      if (done) throw new Error("生成连接已中断");
      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop();
      for (const line of lines) {
        if (!line) continue;
        const message = JSON.parse(line);
        if (showEvent(message)) result = message;
      }
    }
    byId("status").textContent = result.history_id === null ? "回答已生成，历史记录保存失败。" : "";
    setFollowup(null);
    if (result.history_id != null) await loadHistory();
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
function clearTestPreview() {
  testApproval = null;
  writebackApproval = null;
  byId("test-writeback").hidden = true;
  byId("test-review").hidden = true;
  byId("test-approve").disabled = true;
  byId("test-output").hidden = true;
  byId("test-status").textContent = "";
}

async function sendTestRequest(endpoint, body) {
  const response = await request(endpoint, {
    method: "POST", headers: {...sessionHeaders, "Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  return response.json();
}

byId("test-edit").addEventListener("input", clearTestPreview);
byId("test-edit").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (testing || running) return;
  const edit = {
    path: byId("test-path").value,
    old_text: byId("test-old").value,
    new_text: byId("test-new").value,
  };
  clearTestPreview();
  testing = true;
  controls(true);
  byId("test-status").textContent = "正在生成差异…";
  try {
    const plan = await sendTestRequest("/api/test-preview", edit);
    const limits = plan.limits;
    byId("test-plan").textContent = [
      `提交 ${plan.base_revision} · ${plan.path}`,
      plan.command.join(" "),
      `时间 ${limits.timeout_seconds} 秒 · 输出 ${limits.output_bytes / 1024} KiB`,
      `内存 ${limits.memory} · CPU ${limits.cpus} 核 · 进程 ${limits.pids}`,
      `临时磁盘 ${limits.tmpfs} · 共享内存 ${limits.shm_size}`,
      `快照 ${limits.max_files} 文件、${limits.max_snapshot_bytes / 1048576} MiB · 单文件 ${limits.max_file_bytes / 1048576} MiB`,
    ].join("\n");
    byId("test-diff").textContent = plan.diff;
    testApproval = plan.approval;
    byId("test-review").hidden = false;
    byId("test-status").textContent = "请核对差异并批准。预览有效期为 5 分钟。";
  } catch (error) {
    byId("test-status").textContent = error.message;
  } finally {
    testing = false;
    await refresh().catch(() => controls(false));
  }
});

byId("test-approve").addEventListener("click", async () => {
  if (!testApproval || testing || running) return;
  const approval = testApproval;
  testApproval = null;
  testing = true;
  controls(true);
  byId("test-status").textContent = "隔离测试正在运行…";
  try {
    const result = await sendTestRequest("/api/test-run", {approval});
    const labels = {passed: "测试通过", failed: "测试失败", timeout: "测试超时",
      cancelled: "测试已取消", output_limit: "输出超过上限", execution_error: "执行错误"};
    const details = [labels[result.status] ?? result.status];
    if (result.exit_code != null) details.push(`退出码 ${result.exit_code}`);
    if (result.elapsed_seconds != null) details.push(`${result.elapsed_seconds} 秒`);
    if (result.message) details.push(result.message);
    if (result.can_writeback) {
      writebackApproval = approval;
      details.push("可在 5 分钟内确认写回");
    }
    byId("test-status").textContent = details.join(" · ");
    const output = [result.stdout && `标准输出\n${result.stdout}`,
      result.stderr && `标准错误\n${result.stderr}`].filter(Boolean).join("\n\n");
    byId("test-output").textContent = output;
    byId("test-output").hidden = !output;
  } catch (error) {
    byId("test-status").textContent = error.message;
  } finally {
    testing = false;
    await refresh().catch(() => controls(false));
  }
});

byId("test-writeback").addEventListener("click", async () => {
  if (!writebackApproval || testing || running) return;
  if (!window.confirm("将已测试的修改写入实际工作区文件？")) return;
  const approval = writebackApproval;
  writebackApproval = null;
  testing = true;
  controls(true);
  byId("test-status").textContent = "正在检查并写回工作区…";
  try {
    const result = await sendTestRequest("/api/test-writeback", {approval});
    byId("test-status").textContent = `已写入 ${result.path}，请检查 Git 差异后自行提交。`;
  } catch (error) {
    byId("test-status").textContent = error.message;
  } finally {
    testing = false;
    await refresh().catch(() => controls(false));
  }
});

refresh().catch((error) => { byId("status").textContent = error.message; });
