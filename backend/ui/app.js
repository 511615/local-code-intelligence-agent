"use strict";

const byId = (id) => document.getElementById(id);
const session = document.querySelector('meta[name="local-session"]').content;
let ready = false;
let testApproval = null;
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

let runtime;
let candidates = [];
let labels = [];
const strategyNames = {vector: '向量检索', bm25: '全文检索', hybrid: '融合检索', function: '函数检索'};
const milliseconds = value => `${Math.round(value)} ms`;

function switchTab(test) {
  byId("analysis").hidden = test;
  byId("sandbox").hidden = !test;
  byId('test-edit').hidden = !test;
  byId('chat').hidden = test;
  byId('chat-tab').setAttribute('aria-pressed', String(!test));
  byId('test-tab').setAttribute('aria-pressed', String(test));
  byId('index').disabled = test || Boolean(running) || testing;
  document.querySelector("article").scrollTop = 0;
}
byId('test-tab').onclick = () => switchTab(true);
byId('chat-tab').onclick = () => switchTab(false);
byId('question').onkeydown = event => {
  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && !byId('submit').disabled) {
    byId('ask').requestSubmit();
  }
};

function progress(step, state) {
  byId('state').textContent = state;
  [...byId('steps').children].forEach((el, i) => {
    el.className = i < step ? 'done' : i === step && state === '运行中' ? 'active' : '';
  });
}

function resetTrace() {
  candidates = [];
  labels = [];
  byId('matches').hidden = true;
  byId('hits').replaceChildren();
  byId('s1').textContent = `${byId('strategy').textContent} · Top ${runtime.top_k}`;
  byId('s2').textContent = `最多 ${runtime.max_input_tokens} Token`;
  byId('s3').textContent = byId('engine').textContent;
  byId('s4').textContent = '等待回答';
  progress(ready ? 1 : 0, '待命');
}

function renderHits(refs = []) {
  byId('matches').hidden = !candidates.length;
  byId('hit-count').textContent = `${candidates.length} 个片段`;
  const items = candidates.map((row, i) => {
    const item = document.createElement('li');
    const name = document.createElement('strong');
    const label = document.createElement('b');
    const cited = refs.some(ref => ref.label === labels[i]);
    name.textContent = row.name || row.path;
    label.textContent = labels.length ? labels[i] || '跳过' : `#${i + 1}`;
    item.classList.toggle('cited', cited);
    item.append(label, name, `${row.path}:${row.start_line}–${row.end_line}${cited ? ' · 已引用' : ''}`);
    return item;
  });
  byId('hits').replaceChildren(...items);
}

function stage(event) {
  if (event.stage === 'retrieved') {
    candidates = event.candidates;
    byId('s1').textContent = `${candidates.length} 个候选 · ${milliseconds(event.elapsed_ms)}`;
    byId('status').textContent = '正在按输入预算筛选代码片段…';
    progress(2, '运行中');
  } else if (event.stage === 'context') {
    labels = event.labels;
    byId('s2').textContent = `${labels.filter(Boolean).length} 个片段 · ${event.input_tokens} Token · ${milliseconds(event.elapsed_ms)}`;
    byId('status').textContent = '上下文已就绪，等待模型输出…';
    progress(3, '运行中');
  }
  renderHits();
}

function showDiff(diff) {
  byId('test-diff').replaceChildren(...diff.split('\n').map(line => {
    const row = document.createElement('span');
    row.className = line.startsWith('+') ? 'added' : line.startsWith('-') ? 'removed' : '';
    row.textContent = line + '\n';
    return row;
  }));
}

function setFollowup(entry) {
  followupEntryId = entry?.id ?? null;
  byId("followup").hidden = !entry;
  byId("followup-question").textContent = entry ? "追问来源 · " + entry.question : "";
}

function controls(busy) {
  busy ||= testing;
  byId("test-preview").disabled = busy;
  byId("test-approve").disabled = busy || !testApproval;
  for (const id of ["test-path", "test-old", "test-new"]) byId(id).disabled = busy;
  byId("index").disabled = busy || !byId("test-edit").hidden;
  byId("test-tab").disabled = busy;
  byId("chat-tab").disabled = busy;
  byId("submit").disabled = busy || !ready;
  byId("history").inert = busy;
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
  byId("test-tab").hidden = !data.tests_enabled;
  runtime = data.runtime;
  byId("strategy").textContent = strategyNames[runtime.strategy] || runtime.strategy;
  byId("engine").textContent = runtime.engine === "vllm" ? "vLLM" : runtime.engine;
  byId("budget").textContent = runtime.max_input_tokens + " Token";
  byId("files").textContent = data.snapshot?.files ?? "—";
  byId("chunks").textContent = data.snapshot?.chunks ?? "—";
  byId("guide").textContent = ready ? "输入故障现象，查看相关函数和对应的源码行。" : "先导入本地 Python 仓库，建立代码索引。";
  if (byId("result").hidden) clearResult();
  if (data.history_enabled && !historyEnabled) {
    historyEnabled = true;
    byId("history").hidden = false;
    await loadHistory();
  }
  byId("repository").textContent = data.repository;
  byId("snapshot").textContent = ready
    ? '快照 ' + data.snapshot.version.slice(0, 12)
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
    const lines = data.source.split("\n");
    if (!lines.at(-1)) lines.pop();
    byId("source").replaceChildren(...lines.map((line, i) => {
      const row = document.createElement("span");
      const number = document.createElement("b");
      number.textContent = data.start_line + i;
      row.append(number, line, "\n");
      return row;
    }));
    byId("use-source").hidden = byId("test-tab").hidden || data.historical || !data.path.endsWith(".py");
    byId("use-source").onclick = () => {
      if (byId("test-path").value && !confirm("用当前引用替换测试草稿？")) return;
      clearTestPreview();
      byId("test-path").value = data.path;
      byId("test-old").value = data.source;
      byId("test-new").value = data.source;
      switchTab(true);
      byId("test-new").focus();
    };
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
  ++view;
  clearResult();
  byId("result").hidden = true;
  setFollowup(null);
  controls(true);
  progress(0, "运行中");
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
  if (event.type === "stage") {
    stage(event);
    return false;
  }
  if (event.type === "error") throw new Error(event.message);
  if (event.type === "delta") {
    byId("status").textContent = "正在生成回答…";
    byId("answer").textContent += event.text;
    return false;
  }
  if (event.type !== "result") throw new Error("无法识别的响应");
  showAnswer(event, event.history_id);
  return true;
}

function showAnswer(result, entryId) {
  if (selectedEntry) {
    byId("s0").textContent = "快照 " + result.version.slice(0, 12);
    byId("s1").textContent = "历史记录未保存候选";
    byId("s2").textContent = result.input_tokens + " Token";
  } else if (!candidates.length) {
    byId("s2").textContent = "无可用片段";
  }
  byId("s3").textContent = result.first_token_ms == null ? "无首字记录" :
    `首字 ${milliseconds(result.first_token_ms)} · 输出 ${result.output_tokens} Token`;
  byId("s4").textContent = `${result.references.length} 处引用 · 总计 ${milliseconds(result.elapsed_ms)}`;
  progress(5, selectedEntry ? "历史" : result.references.length ? "已完成" : "证据不足");
  renderHits(result.references);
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
      const date = document.createElement("time");
      date.textContent = new Date(entry.created_at).toLocaleString();
      button.append(entry.preview, date);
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
  resetTrace();
  byId("s0").textContent = ready ? `${byId("files").textContent} 个文件 · ${byId("chunks").textContent} 个片段` : "等待导入";
  selectedEntry = null;
  selectedEntryId = null;
  for (const id of ["answer", "usage", "citations", "history-question"]) byId(id).textContent = "";
  for (const id of ["evidence", "history-question", "history-delete", "history-followup"]) byId(id).hidden = true;
}

async function openHistory(id) {
  if (running) return;
  switchTab(false);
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
  byId("history-question").textContent = question;
  byId("question").value = "";
  document.querySelector("article").scrollTop = 0;
  byId("history-question").hidden = false;
  progress(1, "运行中");
  byId("status").textContent = "正在检索相关代码…";
  try {
    const response = await request("/api/ask?stages=true", {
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
    if (!byId("question").value) byId("question").value = question;
    progress(ready ? 1 : 0, "已中止");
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
  byId("limits").replaceChildren();
  byId("phase").textContent = "编辑中";
  byId("test-status").classList.remove("success");
  testApproval = null;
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
    byId("test-plan").textContent = `${plan.path} · ${plan.base_revision}\n${plan.command.join(" ")}`;
    byId("phase").textContent = "等待批准";
    for (const [key, value] of Object.entries({
      时间: `${limits.timeout_seconds} 秒`, 输出: `${limits.output_bytes / 1024} KiB`,
      内存: limits.memory, CPU: `${limits.cpus} 核`, 进程: limits.pids, 临时磁盘: limits.tmpfs,
      共享内存: limits.shm_size, 文件数: limits.max_files,
      快照: `${limits.max_snapshot_bytes / 1048576} MiB`, 单文件: `${limits.max_file_bytes / 1048576} MiB`,
    })) {
      const term = document.createElement("dt");
      const definition = document.createElement("dd");
      term.textContent = key;
      definition.textContent = value;
      byId("limits").append(term, definition);
    }
    showDiff(plan.diff);
    testApproval = plan.approval;
    byId("test-review").hidden = false;
    byId("test-status").textContent = "请核对差异并批准。预览有效期为 5 分钟。";
    byId("test-status").scrollIntoView({block: "nearest"});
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
  byId("phase").textContent = "运行中";
  try {
    const result = await sendTestRequest("/api/test-run", {approval});
    const labels = {passed: "测试通过", failed: "测试失败", timeout: "测试超时",
      cancelled: "测试已取消", output_limit: "输出超过上限", execution_error: "执行错误"};
    const details = [labels[result.status] ?? result.status];
    if (result.exit_code != null) details.push(`退出码 ${result.exit_code}`);
    if (result.elapsed_seconds != null) details.push(`${result.elapsed_seconds} 秒`);
    if (result.message) details.push(result.message);
    byId("test-status").classList.toggle("success", result.status === "passed");
    byId("phase").textContent = details[0];
    byId("test-status").textContent = details.join(" · ");
    const output = [result.stdout && `STDOUT\n${result.stdout}`,
      result.stderr && `STDERR\n${result.stderr}`].filter(Boolean).join("\n\n");
    byId("test-output").textContent = output;
    byId("test-output").hidden = !output;
    if (output) byId("test-output").scrollIntoView({block: "nearest"});
  } catch (error) {
    byId("phase").textContent = "执行中止";
    byId("test-status").textContent = error.message;
  } finally {
    testing = false;
    await refresh().catch(() => controls(false));
  }
});

refresh().catch((error) => { byId("status").textContent = error.message; });
