"use strict";

const token = document.querySelector('meta[name="workbench-token"]').content;
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const MAX_DROP_FILES = 100;
const VIDEO_SUFFIXES = [".mp4", ".mov", ".mxf", ".m4v"];
const ROLE_LABELS = {
  generator: "Qwen 语义理解",
  blind_reviewer: "Gemma 独立盲审",
  adjudicator: "Gemma 冲突综合",
};
const STATUS_LABELS = {
  accepted: "已接受",
  active: "进行中",
  ambiguous: "路径有歧义",
  cancelled: "已取消",
  candidate_fact: "候选事实",
  changed: "源文件已变化",
  complete: "已完成",
  configured: "已配置",
  current: "身份一致",
  delivered: "已交付",
  disputed_fact: "争议事实",
  duplicate: "重复素材",
  failed: "失败",
  good: "正常",
  idle: "空闲",
  index_limited: "索引受限",
  index_ready: "索引就绪",
  invalidated: "已失效",
  limited: "受限完成",
  low_confidence_fact: "低置信事实",
  machine_reviewed: "机器审核完成",
  matched: "已匹配",
  missing: "缺失",
  needs_review: "需要复核",
  not_scanned: "尚未预检",
  ok: "通过",
  outside_media_root: "不在素材根目录",
  paused: "已暂停",
  pending: "等待处理",
  preflighted: "预检完成",
  reading: "读取中",
  recognizing: "模型分析",
  recovered: "已恢复",
  retry_wait: "等待重试",
  reviewed: "已复核",
  running: "运行中",
  technical_failure: "技术失败",
  timestamp_error: "时间异常",
  unknown: "未知",
  unusable: "不可用",
  verified: "已验证",
  warning: "建议项",
};

let state = null;
let refreshing = false;
let refreshTimer = null;
let toastTimer = null;
let lastConnectionError = "";
let activeView = sessionStorage.getItem("native-video-active-view") || "project";
let droppedItems = [];
let dropBatchId = 0;
let dragDepth = 0;
const gpuHistory = [];

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));
const clamp = (value, minimum = 0, maximum = 1) =>
  Math.min(maximum, Math.max(minimum, Number(value) || 0));
const escapeHtml = (value) => String(value ?? "")
  .replaceAll("&", "&amp;")
  .replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;")
  .replaceAll('"', "&quot;")
  .replaceAll("'", "&#039;");

function formatBytes(value) {
  const bytes = Number(value || 0);
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const index = Math.min(
    Math.floor(Math.log(bytes) / Math.log(1024)),
    units.length - 1,
  );
  const digits = index >= 3 ? 2 : index >= 2 ? 1 : 0;
  return `${(bytes / (1024 ** index)).toFixed(digits)} ${units[index]}`;
}

function formatDuration(value, empty = "00:00:00") {
  const numeric = Number(value);
  if (!Number.isFinite(numeric) || numeric < 0) return empty;
  const seconds = Math.floor(numeric);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const rest = seconds % 60;
  return [hours, minutes, rest]
    .map((item) => String(item).padStart(2, "0"))
    .join(":");
}

function formatEta(value) {
  if (value === null || value === undefined || value === "") return "计算中";
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds < 0) return "计算中";
  if (seconds < 60) return `${Math.max(1, Math.round(seconds))} 秒`;
  if (seconds < 3600) {
    const minutes = Math.floor(seconds / 60);
    const rest = Math.round(seconds % 60);
    return `${minutes} 分 ${rest} 秒`;
  }
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.round((seconds % 3600) / 60);
  return `${hours} 小时 ${minutes} 分`;
}

function formatFps(value) {
  const fps = Number(value);
  if (!Number.isFinite(fps) || fps <= 0) return "未知";
  return `${fps.toFixed(fps >= 100 ? 1 : 2).replace(/\.?0+$/, "")} fps`;
}

function formatBitrate(value) {
  const bitrate = Number(value);
  if (!Number.isFinite(bitrate) || bitrate <= 0) return "未写入";
  return `${(bitrate / 1_000_000).toFixed(bitrate >= 100_000_000 ? 0 : 1)} Mb/s`;
}

function formatPercent(value, digits = 0) {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return "—";
  return `${(numeric * 100).toFixed(digits)}%`;
}

function formatRealtime(value) {
  const numeric = Number(value);
  if (!Number.isFinite(numeric) || numeric <= 0) return "计算中";
  return `${numeric.toFixed(numeric >= 1 ? 2 : 3)}×`;
}

function formatTimestamp(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function formatRecordedAt(value) {
  if (!value) return "未写入拍摄时间";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

function durationBetween(start, end) {
  if (!start || !end) return null;
  const seconds = (new Date(end).getTime() - new Date(start).getTime()) / 1000;
  return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
}

function statusTone(value) {
  const text = String(value ?? "unknown");
  const good = new Set([
    "accepted", "complete", "current", "delivered", "good", "index_ready",
    "machine_reviewed", "matched", "ok", "preflighted", "verified",
  ]);
  const bad = new Set([
    "cancelled", "changed", "failed", "invalidated", "missing",
    "technical_failure", "unusable",
  ]);
  return good.has(text) ? "good" : bad.has(text) ? "bad" : "warn";
}

function badge(value, label = null) {
  const raw = String(value ?? "unknown");
  const text = label || STATUS_LABELS[raw] || raw;
  return `<span class="tag ${statusTone(raw)}" title="${escapeHtml(raw)}">${escapeHtml(text)}</span>`;
}

function metric(label, value, tone = "", note = "") {
  return `
    <div class="metric ${escapeHtml(tone)}">
      <span>${escapeHtml(label)}</span>
      <strong>${escapeHtml(value)}</strong>
      <small>${escapeHtml(note || "\u00a0")}</small>
    </div>`;
}

function truncate(value, limit = 96) {
  const text = String(value ?? "");
  return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
}

function toast(message, tone = "info") {
  const element = $("#toast");
  window.clearTimeout(toastTimer);
  element.textContent = message;
  element.dataset.tone = tone;
  element.setAttribute("role", tone === "error" ? "alert" : "status");
  element.classList.add("visible");
  toastTimer = window.setTimeout(() => {
    element.classList.remove("visible");
  }, tone === "error" ? 4800 : 2800);
}

async function api(path, payload = null) {
  const options = payload === null ? {} : {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Workbench-Token": token,
    },
    body: JSON.stringify(payload),
  };
  const response = await fetch(path, options);
  let data;
  try {
    data = await response.json();
  } catch {
    data = {error: `HTTP ${response.status}`};
  }
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function latestJobsByPath() {
  const rows = new Map();
  for (const job of state?.jobs || []) {
    if (!rows.has(job.relative_path)) rows.set(job.relative_path, job);
  }
  return Array.from(rows.values());
}

function isOperationRunning(name) {
  return state?.runtime?.[name]?.status === "running";
}

function operationText(name, noun) {
  const operation = state?.runtime?.[name];
  if (!operation) return "";
  if (operation.status === "running") {
    const elapsed = operation.started_at
      ? (Date.now() - new Date(operation.started_at).getTime()) / 1000
      : null;
    return `${noun}进行中${elapsed !== null ? ` · ${formatDuration(elapsed)}` : ""}`;
  }
  if (operation.status === "failed") {
    return `${noun}失败 · ${operation.error || "请检查日志"}`;
  }
  if (operation.status === "complete") {
    return `${noun}完成 · ${formatTimestamp(operation.finished_at)}`;
  }
  return "";
}

function operationElapsed(operation) {
  if (!operation?.started_at) return null;
  const seconds = (Date.now() - new Date(operation.started_at).getTime()) / 1000;
  return Number.isFinite(seconds) && seconds >= 0 ? seconds : null;
}

function workflowSnapshot() {
  const jobs = latestJobsByPath();
  const telemetry = state.processing_telemetry || {};
  const current = telemetry.current;
  const currentRoleStates = current?.log_progress?.role_states || [];
  const roleProgress = (roleName) => {
    const row = currentRoleStates.find((item) => item.role === roleName);
    return row ? clamp(row.progress) : 0;
  };
  const terminalJobs = jobs.filter(
    (job) => ["accepted", "limited"].includes(job.status),
  ).length;
  const failures = jobs.filter(
    (job) => job.status === "technical_failure",
  ).length;
  const semanticVideoCount = Number(
    state.latest_acceptance?.metrics?.video_count || 0,
  );
  const inheritedComplete = jobs.length === 0 && semanticVideoCount > 0;
  const mediaReady = state.media_items.filter(
    (item) => item.decode_status === "ok" && item.identity_status === "current",
  ).length;
  const preflight = state.runtime?.preflight;
  const preflightTotal = Number(
    preflight?.total
    ?? preflight?.result?.scanned_count
    ?? state.media_items.length
    ?? 0,
  );
  const preflightCompleted = Number(
    preflight?.completed
    ?? preflight?.result?.scanned_count
    ?? mediaReady,
  );
  const preflightRunning = preflight?.status === "running";
  const preflightProgress = preflightRunning
    ? Number.isFinite(Number(preflight?.progress))
      ? clamp(preflight.progress)
      : null
    : preflight?.status === "complete"
      || (state.media_items.length > 0 && mediaReady === state.media_items.length)
      ? 1
      : 0;
  const taskTotal = mediaReady;
  const taskProgress = inheritedComplete
    ? 1
    : taskTotal > 0
      ? clamp(jobs.length / taskTotal)
      : 0;
  const analysisTotal = jobs.length || semanticVideoCount;
  const qwenProgress = inheritedComplete
    ? 1
    : analysisTotal > 0
      ? clamp((terminalJobs + roleProgress("generator")) / analysisTotal)
      : 0;
  const gemmaCurrent = (
    roleProgress("blind_reviewer") + roleProgress("adjudicator")
  ) / 2;
  const gemmaProgress = inheritedComplete
    ? 1
    : analysisTotal > 0
      ? clamp((terminalJobs + gemmaCurrent) / analysisTotal)
      : 0;
  return {
    jobs,
    current,
    failures,
    terminalJobs,
    semanticVideoCount,
    inheritedComplete,
    mediaReady,
    preflight,
    preflightTotal,
    preflightCompleted,
    preflightRunning,
    preflightProgress,
    taskTotal,
    taskProgress,
    analysisTotal,
    qwenProgress,
    gemmaProgress,
    analysisProgress: inheritedComplete ? 1 : clamp(telemetry.overall_progress),
  };
}

function renderHeader() {
  const project = state.project;
  $("#project-subtitle").textContent = `${project.name} · ${STATUS_LABELS[project.status] || project.status}`;
  const connection = $("#connection-state");
  connection.dataset.state = "online";
  connection.lastElementChild.textContent = "本地";

  const gpu = state.gpu || {available: false};
  if (gpu.available) {
    const utilization = clamp(Number(gpu.utilization_percent) / 100);
    const memoryRatio = gpu.memory_total_mb
      ? clamp(Number(gpu.memory_used_mb) / Number(gpu.memory_total_mb))
      : 0;
    $("#gpu-state").textContent = gpu.name;
    $("#gpu-detail").textContent = [
      `${Math.round(gpu.utilization_percent)}%`,
      `${(Number(gpu.memory_used_mb) / 1024).toFixed(1)}/${(Number(gpu.memory_total_mb) / 1024).toFixed(1)} GB`,
      `${Math.round(gpu.temperature_c)}°C`,
    ].join(" · ");
    $("#gpu-header-meter").style.transform = `scaleX(${Math.max(utilization, memoryRatio)})`;
    gpuHistory.push({
      utilization: Number(gpu.utilization_percent),
      memory: memoryRatio * 100,
      temperature: Number(gpu.temperature_c),
    });
    if (gpuHistory.length > 60) gpuHistory.splice(0, gpuHistory.length - 60);
  } else {
    $("#gpu-state").textContent = "GPU 状态不可用";
    $("#gpu-detail").textContent = "检查 nvidia-smi";
    $("#gpu-header-meter").style.transform = "scaleX(0)";
  }
}

function renderProject() {
  const project = state.project;
  const flow = workflowSnapshot();
  const jobs = flow.jobs;
  const latest = state.latest_acceptance;
  const semanticVideoCount = flow.semanticVideoCount;
  const analysisTotal = flow.analysisTotal;
  const completed = jobs.length ? flow.terminalJobs : semanticVideoCount;
  const failures = flow.failures;
  const unreviewed = state.anomalies.filter((item) => !item.reviewed).length;
  const mediaReady = flow.mediaReady;
  const qualityLabel = latest
    ? latest.passed ? "已通过" : "有阻断项"
    : "尚未验收";
  $("#project-summary").innerHTML = [
    metric("素材身份", `${mediaReady} / ${state.media_items.length}`, mediaReady === state.media_items.length && mediaReady ? "good" : "warn", "SHA 与解码状态"),
    metric("分析完成", `${completed} / ${analysisTotal}`, failures ? "bad" : completed ? "good" : "", jobs.length ? "本工作台双模型任务" : "正式语义数据库"),
    metric("待人工复核", unreviewed, unreviewed ? "warn" : "good", "候选与争议事实"),
    metric("质量门禁", qualityLabel, latest?.passed ? "good" : latest ? "bad" : "warn", "严格审计前置检查"),
    metric("Mac 交付", state.exports.length, state.exports.length ? "good" : "", "版本化历史"),
  ].join("");

  const queueRunning = state.queue_state === "running";
  const role = state.processing_telemetry?.current?.log_progress?.role;
  const readonlyAccepted = project.semantic_database_mode === "readonly"
    && semanticVideoCount > 0;
  const nodes = [
    {
      title: "素材预检",
      detail: flow.preflightRunning
        ? flow.preflight?.current_relative_path || "正在读取素材"
        : `${mediaReady}/${state.media_items.length || flow.preflightTotal || 0} 身份可用`,
      status: flow.preflight?.status === "failed"
        ? "failed"
        : flow.preflightRunning
          ? "active"
          : flow.preflightProgress === 1 ? "complete" : "pending",
      progress: flow.preflightProgress,
      progressLabel: flow.preflightRunning && flow.preflightProgress === null
        ? `运行 ${formatDuration(operationElapsed(flow.preflight))}`
        : `${flow.preflightCompleted}/${flow.preflightTotal || "—"} · ${formatPercent(flow.preflightProgress || 0)}`,
    },
    {
      title: "建立任务",
      detail: readonlyAccepted
        ? "正式库无需建队列"
        : `${jobs.length}/${flow.taskTotal || 0} 个任务`,
      status: readonlyAccepted || (flow.taskTotal > 0 && flow.taskProgress === 1)
        ? "complete"
        : flow.taskTotal > 0 ? "active" : "pending",
      progress: readonlyAccepted ? 1 : flow.taskProgress,
      progressLabel: readonlyAccepted
        ? "正式库 · 100%"
        : `${jobs.length}/${flow.taskTotal || 0} · ${formatPercent(flow.taskProgress)}`,
    },
    {
      title: "Qwen 理解",
      detail: role === "generator" ? "正在读取画面" : completed ? `${completed} 项已产出` : "等待任务",
      status: role === "generator"
        ? "active"
        : flow.qwenProgress === 1 ? "complete" : failures ? "failed" : queueRunning ? "active" : "pending",
      progress: flow.qwenProgress,
      progressLabel: `${formatPercent(flow.qwenProgress)} · ${completed}/${analysisTotal || 0}`,
    },
    {
      title: "Gemma 审核",
      detail: role && role !== "generator" ? ROLE_LABELS[role] : "独立盲审与综合",
      status: role && role !== "generator"
        ? "active"
        : flow.gemmaProgress === 1 ? "complete" : failures ? "failed" : "pending",
      progress: flow.gemmaProgress,
      progressLabel: `${formatPercent(flow.gemmaProgress)} · ${completed}/${analysisTotal || 0}`,
    },
    {
      title: "质量验收",
      detail: qualityLabel,
      status: latest?.passed ? "complete" : latest ? "failed" : "pending",
      progress: latest ? 1 : 0,
      progressLabel: latest ? `检查完成 · ${latest.passed ? "通过" : "未通过"}` : "尚未运行 · 0%",
    },
    {
      title: "Mac 数据包",
      detail: state.exports.length ? `最新 v${String(state.exports[0].delivery_version).padStart(3, "0")}` : "等待交付",
      status: state.runtime?.delivery?.status === "failed"
        ? "failed"
        : isOperationRunning("delivery") ? "active" : state.exports.length ? "complete" : "pending",
      progress: isOperationRunning("delivery") ? null : state.exports.length ? 1 : 0,
      progressLabel: isOperationRunning("delivery")
        ? `打包中 · ${formatDuration(operationElapsed(state.runtime.delivery))}`
        : state.exports.length ? "校验完成 · 100%" : "尚未生成 · 0%",
    },
  ];
  $("#pipeline-flow").innerHTML = nodes.map((node) => `
    <div class="pipeline-node ${node.status}">
      <i class="node-state" aria-hidden="true"></i>
      <strong>${escapeHtml(node.title)}</strong>
      <span>${escapeHtml(node.detail)}</span>
      <div class="node-progress ${node.progress === null ? "indeterminate" : ""}">
        <span data-scale="${node.progress ?? 0}"></span>
      </div>
      <small>${escapeHtml(node.progressLabel)}</small>
    </div>`).join("");

  const healthProblems = failures
    + state.media_items.filter((item) => ["changed", "missing"].includes(item.identity_status)).length
    + (latest && !latest.passed ? 1 : 0);
  const health = $("#project-health");
  health.className = `large-status ${healthProblems ? "warning" : mediaReady ? "good" : ""}`;
  health.textContent = healthProblems
    ? `${healthProblems} 项需要处理`
    : mediaReady ? "本地链路正常" : "等待素材预检";

  renderSystemOverview();

  const entries = [
    ["项目 ID", project.project_id],
    ["素材根目录", project.media_root],
    ["语义数据库", project.semantic_database],
    ["数据库模式", project.semantic_database_mode],
    ["模型配置哈希", project.pipeline_config_sha256],
    ["验收策略哈希", project.acceptance_policy_sha256],
  ];
  $("#identity-list").innerHTML = entries
    .map(([key, value]) => `<dt>${escapeHtml(key)}</dt><dd title="${escapeHtml(value)}">${escapeHtml(value)}</dd>`)
    .join("");

  const events = state.recent_events || [];
  $("#recent-events").className = events.length ? "event-list" : "event-list empty";
  $("#recent-events").innerHTML = events.length
    ? events.slice(0, 8).map((item) => `
      <div class="event">
        <strong>${escapeHtml(item.relative_path)}</strong>
        <span>${escapeHtml(item.message)}</span>
        <time class="muted">${escapeHtml(formatTimestamp(item.created_at))}</time>
      </div>`).join("")
    : "暂无事件";
}

function meterRow(label, detail, ratio, value, tone = "") {
  const safeRatio = clamp(ratio);
  return `
    <div class="meter-row">
      <div class="meter-copy"><strong>${escapeHtml(label)}</strong><span>${escapeHtml(detail)}</span></div>
      <div class="meter-track" aria-hidden="true">
        <span class="meter-fill ${escapeHtml(tone)}" data-scale="${safeRatio}"></span>
      </div>
      <span class="meter-value">${escapeHtml(value)}</span>
    </div>`;
}

function sparklineSvg(values, label) {
  const safeValues = values.filter(Number.isFinite);
  if (safeValues.length < 2) {
    return `<div class="chart-empty">积累更多本地采样后显示${escapeHtml(label)}曲线</div>`;
  }
  const width = 520;
  const height = 88;
  const padding = 5;
  const minimum = Math.min(...safeValues);
  const maximum = Math.max(...safeValues);
  const range = maximum - minimum || 1;
  const points = safeValues.map((value, index) => {
    const x = padding + (index / (safeValues.length - 1)) * (width - padding * 2);
    const y = height - padding - ((value - minimum) / range) * (height - padding * 2);
    return [x, y];
  });
  const pointString = points.map(([x, y]) => `${x.toFixed(2)},${y.toFixed(2)}`).join(" ");
  const area = `${padding},${height - padding} ${pointString} ${width - padding},${height - padding}`;
  return `
    <svg class="sparkline" viewBox="0 0 ${width} ${height}" role="img" aria-label="${escapeHtml(label)}">
      <line class="grid-line" x1="${padding}" y1="${height / 2}" x2="${width - padding}" y2="${height / 2}"></line>
      <polygon class="area" points="${area}"></polygon>
      <polyline class="line" points="${pointString}"></polyline>
      <circle class="dot" cx="${points.at(-1)[0].toFixed(2)}" cy="${points.at(-1)[1].toFixed(2)}" r="3"></circle>
    </svg>`;
}

function renderSystemOverview() {
  const gpu = state.gpu || {available: false};
  const storage = state.storage || {};
  const rows = [];
  if (gpu.available) {
    const memoryRatio = gpu.memory_total_mb
      ? Number(gpu.memory_used_mb) / Number(gpu.memory_total_mb)
      : 0;
    rows.push(
      meterRow("GPU 负载", gpu.name, Number(gpu.utilization_percent) / 100, `${Math.round(gpu.utilization_percent)}%`),
      meterRow("显存", `${(Number(gpu.memory_total_mb) / 1024).toFixed(1)} GB 总量`, memoryRatio, `${(Number(gpu.memory_used_mb) / 1024).toFixed(1)} GB`, memoryRatio > 0.9 ? "danger" : memoryRatio > 0.78 ? "warning" : ""),
      meterRow("温度", "RTX 当前温度", Number(gpu.temperature_c) / 90, `${Math.round(gpu.temperature_c)}°C`, gpu.temperature_c >= 82 ? "danger" : gpu.temperature_c >= 75 ? "warning" : ""),
    );
  } else {
    rows.push(meterRow("GPU 遥测", "nvidia-smi 不可用", 0, "—", "warning"));
  }
  const disk = storage.cache || storage.delivery || storage.media;
  const estimatedCacheBytes = state.media_items.reduce(
    (sum, item) => sum + Number(item.estimated_cache_bytes || 0),
    0,
  );
  const minimumHeadroom = Math.max(
    50 * 1024 ** 3,
    estimatedCacheBytes * 2,
  );
  const storageWarning = Boolean(
    disk && Number(disk.free_bytes) < minimumHeadroom,
  );
  if (disk) {
    const usedRatio = disk.total_bytes
      ? Number(disk.used_bytes) / Number(disk.total_bytes)
      : 0;
    rows.push(
      meterRow(
        "缓存与交付盘",
        disk.path,
        usedRatio,
        `余 ${formatBytes(disk.free_bytes)}`,
        storageWarning ? (disk.free_ratio < 0.05 ? "danger" : "warning") : "",
      ),
    );
  }
  rows.push(`
    <div class="gpu-history">
      ${sparklineSvg(gpuHistory.map((item) => item.utilization), "GPU 利用率")}
    </div>`);
  $("#system-overview").innerHTML = rows.join("");
  const systemHealth = $("#system-health");
  const gpuWarning = gpu.available && Number(gpu.temperature_c) >= 82;
  systemHealth.className = `tag ${storageWarning || gpuWarning ? "warn" : "good"}`;
  systemHealth.textContent = storageWarning
    ? "存储空间偏低"
    : gpuWarning ? "GPU 温度偏高" : gpu.available ? "运行正常" : "GPU 待读取";
}

function mediaSpecification(item) {
  return item?.specification && typeof item.specification === "object"
    ? item.specification
    : {
      duration: item?.duration,
      fps: item?.fps,
      width: item?.width,
      height: item?.height,
      codec: item?.codec,
    };
}

function renderPreflightProgress() {
  const flow = workflowSnapshot();
  const operation = flow.preflight;
  const progress = flow.preflightProgress;
  const running = flow.preflightRunning;
  const failed = operation?.status === "failed";
  const complete = operation?.status === "complete"
    || (!running && flow.mediaReady > 0 && progress === 1);
  const phaseLabel = operation?.phase === "inventory"
    ? "正在建立素材清单"
    : operation?.phase === "finalizing"
      ? "正在写入最终清单"
      : running ? "正在读取规格、解码并计算 SHA" : "";
  const title = failed
    ? "素材预检失败"
    : running
      ? "素材预检正在运行"
      : complete ? "素材预检已完成" : "素材预检尚未开始";
  const detail = failed
    ? operation?.error || "请检查本地日志"
    : running
      ? operation?.current_relative_path || phaseLabel || "正在扫描素材，请保持 App 打开"
      : complete
        ? `${flow.mediaReady} 条素材身份可用，可以进入“分析”建立任务`
        : "点击右上角“开始预检”；这一步不会加载 Qwen 或 Gemma";
  const countLabel = running && progress === null
    ? "正在读取总数"
    : `${flow.preflightCompleted} / ${flow.preflightTotal || "—"}`;
  const percentLabel = running && progress === null
    ? "运行中"
    : formatPercent(progress || 0);
  const elapsed = operationElapsed(operation);
  $("#preflight-progress").innerHTML = `
    <div class="operation-progress-copy">
      <span class="eyebrow">PREFLIGHT STATUS</span>
      <strong>${escapeHtml(title)}</strong>
      <span title="${escapeHtml(detail)}">${escapeHtml(detail)}</span>
    </div>
    <div class="operation-progress-main">
      <div class="stage-progress-track ${running && progress === null ? "indeterminate" : ""}">
        <span data-scale="${progress ?? 0}"></span>
      </div>
      <div class="operation-progress-caption">
        <span>${escapeHtml(countLabel)} 条</span>
        <span>${escapeHtml(running ? phaseLabel || "处理中" : complete ? "检查完成" : failed ? "已停止" : "等待启动")}</span>
      </div>
    </div>
    <div class="operation-progress-meta">
      <strong>${escapeHtml(percentLabel)}</strong>
      <span>${running && elapsed !== null ? `已运行 ${formatDuration(elapsed)}` : complete ? operation?.finished_at ? `完成于 ${formatTimestamp(operation.finished_at)}` : "已写入项目数据库" : "未占用 GPU 模型"}</span>
    </div>`;
  $("#preflight-button").textContent = running
    ? "预检运行中"
    : complete ? "重新预检" : "开始预检";
}

function renderMedia() {
  const rows = state.media_items || [];
  const readonly = state.project.semantic_database_mode === "readonly";
  const totalBytes = rows.reduce((sum, item) => sum + Number(item.file_size || 0), 0);
  const totalDuration = rows.reduce((sum, item) => sum + Number(item.duration || 0), 0);
  const cameras = new Set(
    rows.map((item) => mediaSpecification(item).camera_label).filter(Boolean),
  );
  const highFrameRate = rows.filter((item) => Number(item.fps) >= 50).length;
  const ready = rows.filter(
    (item) => item.decode_status === "ok" && item.identity_status === "current",
  ).length;
  $("#media-summary").innerHTML = [
    metric("素材数量", rows.length, rows.length ? "good" : "", `${ready} 项可用`),
    metric("总时长", formatDuration(totalDuration), "", "原始素材时间"),
    metric("原始容量", formatBytes(totalBytes), "", "不复制到工作台"),
    metric("拍摄设备", cameras.size || "未写入", cameras.size ? "" : "warn", Array.from(cameras).slice(0, 2).join(" · ") || "未知值不猜测"),
    metric("高帧率素材", highFrameRate, highFrameRate ? "good" : "", "≥ 50 fps"),
  ].join("");

  const selectedPaths = new Set(
    droppedItems.filter((item) => item.status === "matched").map((item) => item.relative_path),
  );
  $("#media-table").innerHTML = rows.length
    ? rows.map((item) => {
      const spec = mediaSpecification(item);
      const color = [spec.color_space, spec.color_transfer]
        .filter(Boolean)
        .filter((value, index, array) => array.indexOf(value) === index)
        .join(" / ");
      const codec = [String(spec.codec || item.codec || "未知").toUpperCase(), spec.profile]
        .filter(Boolean)
        .join(" · ");
      const sha = item.sha256 || "";
      return `
        <tr class="${selectedPaths.has(item.relative_path) ? "selected" : ""}">
          <td>
            <span class="cell-title">${escapeHtml(item.relative_path)}</span>
            <span class="cell-subtitle">${escapeHtml(formatDuration(item.duration))}</span>
          </td>
          <td>
            <span class="cell-title">${escapeHtml(spec.camera_label || "素材未写入设备信息")}</span>
            <span class="cell-subtitle">${escapeHtml(formatRecordedAt(spec.recorded_at))}</span>
          </td>
          <td>
            <span class="cell-title mono">${escapeHtml(`${item.width || spec.width || "—"} × ${item.height || spec.height || "—"}`)}</span>
            <span class="cell-subtitle">${escapeHtml(formatFps(item.fps || spec.fps))} · ${escapeHtml(spec.rotation ? `旋转 ${spec.rotation}°` : "横竖信息原样")}</span>
          </td>
          <td>
            <span class="cell-title">${escapeHtml(codec)}</span>
            <span class="cell-subtitle">${escapeHtml([spec.pixel_format, color || null, formatBitrate(spec.bit_rate)].filter(Boolean).join(" · "))}</span>
          </td>
          <td>
            <span class="cell-title">${escapeHtml(formatBytes(item.file_size))}</span>
            <span class="cell-subtitle mono" title="${escapeHtml(sha)}">SHA ${escapeHtml(sha ? sha.slice(0, 12) : "尚未生成")}</span>
          </td>
          <td>
            ${badge(item.decode_status)}
            ${badge(item.identity_status)}
            ${item.duplicate_of_media_id ? badge("duplicate") : ""}
          </td>
        </tr>`;
    }).join("")
    : `<tr><td colspan="6" class="empty">尚未扫描素材</td></tr>`;
  $("#preflight-operation").textContent = operationText("preflight", "素材预检");
  renderPreflightProgress();
  const modeNote = $("#media-mode-note");
  modeNote.className = `mode-note ${readonly ? "locked" : ""}`;
  modeNote.innerHTML = readonly
    ? "<strong>当前是已验收只读项目。</strong> 素材清单仅供核对，不能在这里重新预检或新增分析任务；正式库不会被改写。"
    : "<strong>预检不是模型分析。</strong> 它只读取规格、验证解码、计算 SHA，并检查缺失、变更和重复素材。";
}

function renderProcessing() {
  const flow = workflowSnapshot();
  const counts = state.job_counts || {};
  const jobs = flow.jobs;
  const telemetry = state.processing_telemetry || {};
  const current = telemetry.current;
  const semanticVideoCount = flow.semanticVideoCount;
  const inheritedComplete = flow.inheritedComplete;
  const pending = Number(counts.pending || 0) + Number(counts.retry_wait || 0);
  const readonly = state.project.semantic_database_mode === "readonly";
  const mediaReady = flow.mediaReady;
  const completedJobs = Number(counts.accepted || 0) + Number(counts.limited || 0);
  const completed = inheritedComplete ? semanticVideoCount : completedJobs;
  const overall = flow.analysisProgress;
  const currentProgress = current?.progress;
  const displayProgress = current
    ? (currentProgress === null || currentProgress === undefined ? null : clamp(currentProgress))
    : overall;
  const role = current?.log_progress?.role;

  const guide = $("#analysis-start-guide");
  const hasJobs = jobs.length > 0;
  const queueActive = state.queue_state === "running" || isOperationRunning("queue");
  guide.className = `start-guide ${readonly ? "locked" : ""}`;
  guide.innerHTML = `
    <div class="start-guide-lead">
      <strong>${readonly ? "只读验收库不能启动分析" : queueActive ? "双模型正在分析" : pending ? "队列已就绪，可以启动" : mediaReady ? "预检完成，下一步建立任务" : "从素材预检开始"}</strong>
      <p>${readonly ? "请打开一个“工作模式”项目；当前项目只用于查看、验收和 Mac 交付。" : "顺序固定：预检素材 → 建立任务 → 启动分析。"}</p>
    </div>
    <div class="start-step ${mediaReady ? "complete" : "active"}">
      <b>01</b><strong>预检素材</strong>
      <span>${mediaReady ? `${mediaReady} 条素材可用` : "到素材页开始预检"}</span>
      <div class="stage-progress-track ${flow.preflightRunning && flow.preflightProgress === null ? "indeterminate" : ""}">
        <span data-scale="${flow.preflightProgress ?? 0}"></span>
      </div>
      <small>${flow.preflightRunning && flow.preflightProgress === null ? "运行中" : formatPercent(flow.preflightProgress || 0)}</small>
    </div>
    <div class="start-step ${readonly ? "blocked" : hasJobs ? "complete" : mediaReady ? "active" : "blocked"}">
      <b>02</b><strong>建立分析任务</strong>
      <span>${readonly ? "只读项目已锁定" : hasJobs ? `${jobs.length} 个任务已建立` : mediaReady ? "点击右上角“建立缺失任务”" : "等待素材预检完成"}</span>
      <div class="stage-progress-track">
        <span data-scale="${readonly && inheritedComplete ? 1 : flow.taskProgress}"></span>
      </div>
      <small>${formatPercent(readonly && inheritedComplete ? 1 : flow.taskProgress)}</small>
    </div>
    <div class="start-step ${readonly ? "blocked" : queueActive ? "active" : completed ? "complete" : pending ? "active" : "blocked"}">
      <b>03</b><strong>启动双模型分析</strong>
      <span>${readonly ? "请切换到工作项目" : queueActive ? "Qwen / Gemma 运行中" : pending ? "点击右上角“启动分析”" : "等待分析任务"}</span>
      <div class="stage-progress-track">
        <span data-scale="${overall}"></span>
      </div>
      <small>${formatPercent(overall)}</small>
    </div>`;

  if (current) {
    $("#analysis-current").innerHTML = `
      <span class="current-kicker">NOW ANALYZING</span>
      <h2 title="${escapeHtml(current.relative_path)}">${escapeHtml(current.relative_path)}</h2>
      <p>${escapeHtml(ROLE_LABELS[role] || STATUS_LABELS[current.stage] || current.stage || "模型准备中")} · 本地 RTX 处理，不生成磁盘抽帧</p>
      <div class="current-progress-track">
        <div class="inline-progress" aria-label="队列总体进度">
          <span data-scale="${overall}"></span>
        </div>
        <div class="progress-caption">
          <span>队列总体 ${formatPercent(overall)}</span>
          <span>队列 ETA ${escapeHtml(formatEta(telemetry.queue_eta_seconds))}</span>
        </div>
      </div>`;
  } else {
    const hasPending = pending > 0;
    $("#analysis-current").innerHTML = `
      <span class="current-kicker">${readonly ? "READ-ONLY ACCEPTED DATABASE" : inheritedComplete ? "ACCEPTED SEMANTIC DATABASE" : hasPending ? "QUEUE READY" : "LOCAL PIPELINE"}</span>
      <h2>${readonly ? "当前是验收查看模式，不能启动分析" : inheritedComplete ? `语义数据库已完成 ${semanticVideoCount} 条素材` : hasPending ? "任务已建立，等待启动分析" : completed ? "当前队列已处理完成" : "等待建立分析任务"}</h2>
      <p>${readonly ? "正式 semantic-index.sqlite 已锁定，避免误操作覆盖；请切换到工作项目后再建立任务。" : inheritedComplete ? "当前正式数据库已通过验收；project.sqlite 中没有需要继续运行的队列任务。" : hasPending ? "点击右上角“启动分析”后按素材顺序执行。" : "先在素材页完成预检，再建立缺失任务。"}</p>
      <div class="current-progress-track">
        <div class="inline-progress"><span data-scale="${overall}"></span></div>
        <div class="progress-caption"><span>队列总体 ${formatPercent(overall)}</span><span>${completed} 项完成</span></div>
      </div>`;
  }

  $("#analysis-progress").innerHTML = `
    <div class="progress-ring ${current && displayProgress === null ? "is-indeterminate" : ""}"
         data-progress="${displayProgress ?? 0}"
         aria-label="${displayProgress === null ? "当前进度读取中" : `当前进度 ${formatPercent(displayProgress)}`}">
      <strong>${displayProgress === null ? "—" : formatPercent(displayProgress)}</strong>
      <span>${current ? "当前素材 · 阶段估算" : "队列完成度"}</span>
    </div>`;

  const log = current?.log_progress || {};
  $("#analysis-telemetry").innerHTML = [
    {
      label: "已运行",
      value: current ? formatDuration(current.elapsed_seconds) : "00:00:00",
      note: "墙钟时间",
    },
    {
      label: "处理倍速",
      value: formatRealtime(current?.realtime_factor || telemetry.historical_realtime_factor),
      note: "源视频秒 / 墙钟秒",
    },
    {
      label: "当前 ETA",
      value: inheritedComplete ? "无需处理" : current ? formatEta(current.eta_seconds) : formatEta(telemetry.queue_eta_seconds),
      note: inheritedComplete ? "正式数据库已完成" : current ? "基于模型阶段估算" : "剩余队列估算",
    },
    {
      label: "模型请求",
      value: log.average_request_ms ? `${(log.average_request_ms / 1000).toFixed(1)} s` : "等待采样",
      note: log.average_request_ms ? `最近 ${log.role_complete || "—"} / ${log.role_total || "—"}` : "真实 CUDA 日志",
    },
  ].map((item) => `
    <div class="telemetry-item">
      <span>${escapeHtml(item.label)}</span>
      <strong>${escapeHtml(item.value)}</strong>
      <small>${escapeHtml(item.note)}</small>
    </div>`).join("");

  const roleStates = current?.log_progress?.role_states
    || Object.keys(ROLE_LABELS).map((roleName) => ({
      role: roleName,
      status: inheritedComplete ? "complete" : roleName === role ? "active" : "pending",
      progress: inheritedComplete ? 1 : 0,
    }));
  $("#role-progress").innerHTML = roleStates.map((item, index) => `
    <div class="role-step ${escapeHtml(item.status)}">
      <b>0${index + 1}</b>
      <strong>${escapeHtml(ROLE_LABELS[item.role] || item.role)}</strong>
      <span>${item.status === "complete" ? "已完成" : item.status === "active" ? `${formatPercent(item.progress)} · 处理中` : "等待上一阶段"}</span>
      <div class="inline-progress"><span data-scale="${clamp(item.progress)}"></span></div>
    </div>`).join("");

  const throughputRows = jobs
    .map((job) => {
      const wall = durationBetween(job.started_at, job.completed_at);
      const duration = Number(job.media_duration || 0);
      return wall && duration > 0 ? {
        value: duration / wall,
        label: job.relative_path,
      } : null;
    })
    .filter(Boolean)
    .reverse()
    .slice(-12);
  if (current?.realtime_factor) {
    throughputRows.push({value: Number(current.realtime_factor), label: current.relative_path});
  }
  $("#throughput-chart").innerHTML = throughputRows.length >= 2
    ? `
      ${sparklineSvg(throughputRows.map((item) => item.value), "任务处理倍速")}
      <div class="progress-caption">
        <span>${throughputRows.length} 个真实任务样本</span>
        <span>当前 ${formatRealtime(throughputRows.at(-1).value)}</span>
      </div>`
    : `<div class="chart-empty">${inheritedComplete ? "此项目导入了已验收数据库，没有本工作台历史速度样本" : "完成至少两个任务后显示真实速度曲线"}</div>`;

  $("#processing-summary").innerHTML = [
    metric("待处理", pending, pending ? "warn" : "", "含等待重试"),
    metric("处理中", counts.running || 0, counts.running ? "good" : "", current ? truncate(current.relative_path, 24) : "当前无活动任务"),
    metric("完成", completed, completed ? "good" : "", "accepted + limited"),
    metric("技术失败", counts.technical_failure || 0, counts.technical_failure ? "bad" : "good", "可手动重试"),
    metric("队列 ETA", inheritedComplete ? "无需处理" : formatEta(telemetry.queue_eta_seconds), "", inheritedComplete ? "正式数据库已完成" : "估算值，非硬承诺"),
  ].join("");

  $("#queue-state").className = `tag ${state.queue_state === "running" ? "good" : "warn"}`;
  $("#queue-state").textContent = `队列 · ${STATUS_LABELS[state.queue_state] || state.queue_state}`;
  $("#jobs-table").innerHTML = state.jobs.length
    ? state.jobs.map((job) => {
      const isCurrent = current?.job_id === job.job_id;
      const progress = isCurrent && current.progress !== null && current.progress !== undefined
        ? clamp(current.progress)
        : ["accepted", "limited"].includes(job.status) ? 1 : 0;
      const retryable = ["technical_failure", "cancelled", "invalidated"].includes(job.status);
      return `<tr>
        <td>
          <span class="cell-title">${escapeHtml(job.relative_path)}</span>
          <span class="cell-subtitle">${escapeHtml(formatDuration(job.media_duration, "时长未知"))}</span>
        </td>
        <td>${badge(job.status)}</td>
        <td>
          <span class="cell-title">${escapeHtml(isCurrent && role ? ROLE_LABELS[role] : STATUS_LABELS[job.stage] || job.stage)}</span>
          <div class="inline-progress"><span data-scale="${progress}"></span></div>
          <span class="cell-subtitle">${isCurrent && current.progress === null ? "读取阶段进度" : formatPercent(progress)}</span>
        </td>
        <td class="mono">${escapeHtml(job.attempt_count)} / ${escapeHtml(job.max_attempts)}</td>
        <td>${escapeHtml(job.resume_mode === "missing_only" ? "仅补缺失" : "新 attempt")}</td>
        <td>${retryable ? `<button class="retry-job" type="button" data-job="${escapeHtml(job.job_id)}">重试</button>` : ""}</td>
      </tr>`;
    }).join("")
    : `<tr><td colspan="6" class="empty">暂无分析任务</td></tr>`;
}

function renderReviews() {
  const selectedKind = $("#anomaly-filter").value;
  const hideReviewed = $("#hide-reviewed").checked;
  const indexed = state.anomalies.map((item, index) => ({item, index}));
  const anomalies = indexed.filter(({item}) =>
    (selectedKind === "all" || item.kind === selectedKind)
    && (!hideReviewed || !item.reviewed)
  );
  $("#anomaly-count").textContent = `${anomalies.length} / ${state.anomalies.length}`;
  $("#anomaly-table").innerHTML = anomalies.length
    ? anomalies.map(({item, index}) => {
      const value = typeof item.value === "object"
        ? JSON.stringify(item.value)
        : item.value;
      return `
        <tr>
          <td>
            <span class="cell-title">${escapeHtml(item.relative_path)}</span>
            <span class="cell-subtitle mono">${escapeHtml(formatDuration(item.start_seconds))} — ${escapeHtml(formatDuration(item.end_seconds))}</span>
          </td>
          <td>${badge(item.kind)} ${item.reviewed ? badge("reviewed") : ""}</td>
          <td>
            <span class="cell-title">${escapeHtml(item.field)}</span>
            <span class="cell-subtitle" title="${escapeHtml(value)}">${escapeHtml(truncate(value, 88))}</span>
          </td>
          <td>
            <span class="cell-title">${escapeHtml(item.confidence || "未知")}</span>
            <span class="cell-subtitle">${escapeHtml(truncate((item.contradictions || []).join(", ") || "无附加冲突", 72))}</span>
          </td>
          <td><button class="select-anomaly" type="button" data-anomaly-index="${index}">复核</button></td>
        </tr>`;
    }).join("")
    : `<tr><td colspan="5" class="empty">当前筛选下没有待复核异常</td></tr>`;

  const reviews = state.human_reviews || [];
  $("#review-list").className = reviews.length ? "review-list" : "review-list empty";
  $("#review-list").innerHTML = reviews.length
    ? reviews.map((item) => `
      <div class="review-row">
        <strong>${escapeHtml(item.target_type)} · ${escapeHtml(item.target_id)}</strong>
        <span>${badge(item.decision, STATUS_LABELS[item.decision] || item.decision)} ${escapeHtml(item.reason)}</span>
        <span class="muted">${escapeHtml(item.reviewer)}<br>${escapeHtml(formatTimestamp(item.reviewed_at))}</span>
      </div>`).join("")
    : "暂无人工复核";
}

function renderAcceptance() {
  const latest = state.latest_acceptance;
  if (!latest) {
    $("#quality-visual").innerHTML = `
      <div class="quality-score">
        <div class="quality-ring" data-score="0"><strong>—</strong></div>
        <div class="quality-score-copy">
          <span class="eyebrow">NOT EVALUATED</span>
          <h2>尚未运行质量验收</h2>
          <p>完成分析后运行门禁，检查覆盖、证据、身份与自动化边界。</p>
        </div>
      </div>`;
    $("#quality-summary").innerHTML = metric("验收状态", "尚未运行", "warn", "正式交付会自动再验");
    $("#checks-table").innerHTML = `<tr><td colspan="5" class="empty">暂无验收检查</td></tr>`;
    $("#capability-list").innerHTML = `<div class="empty">验收后显示允许与阻断能力</div>`;
    return;
  }

  const metrics = latest.metrics || {};
  const checks = latest.checks || [];
  const hardChecks = checks.filter((item) => item.severity !== "warning");
  const passedHard = hardChecks.filter((item) => item.passed).length;
  const score = hardChecks.length ? passedHard / hardChecks.length : latest.passed ? 1 : 0;
  const stable = Number(metrics.stable_fact_count || 0);
  const candidate = Number(metrics.candidate_fact_count || 0);
  const disputed = Number(metrics.disputed_fact_count || 0);
  const factTotal = stable + candidate + disputed || 1;
  const advisoryWarnings = checks.filter(
    (item) => item.severity === "warning" && !item.passed,
  ).length;
  $("#quality-visual").innerHTML = `
    <div class="quality-score">
      <div class="quality-ring" data-score="${clamp(score)}">
        <strong>${formatPercent(score)}</strong>
      </div>
      <div class="quality-score-copy">
        <span class="eyebrow">${latest.passed ? "GATE PASSED" : "GATE BLOCKED"}</span>
        <h2>${latest.passed ? "硬性门禁已通过" : "存在交付阻断项"}</h2>
        <p>${advisoryWarnings ? `${advisoryWarnings} 个建议项未达阈值，但不会伪装成硬错误。` : "当前没有未达阈值的建议项。"}</p>
      </div>
    </div>
    <div class="fact-visual">
      <div class="panel-heading">
        <h2>事实分布</h2>
        <span class="muted">${factTotal} 条</span>
      </div>
      <div class="fact-bar" aria-label="稳定、候选与争议事实分布">
        <span class="stable" data-flex="${Math.max(stable, 0.001)}"></span>
        <span class="candidate" data-flex="${Math.max(candidate, 0.001)}"></span>
        <span class="disputed" data-flex="${Math.max(disputed, 0.001)}"></span>
      </div>
      <div class="fact-legend">
        <div class="legend-item stable"><span>稳定事实</span><strong>${stable}</strong></div>
        <div class="legend-item candidate"><span>候选事实</span><strong>${candidate}</strong></div>
        <div class="legend-item disputed"><span>争议事实</span><strong>${disputed}</strong></div>
      </div>
    </div>`;

  $("#quality-summary").innerHTML = [
    metric("时间覆盖", `${(Number(metrics.time_coverage_ratio || 0) * 100).toFixed(1)}%`, Number(metrics.time_coverage_ratio) >= 0.999 ? "good" : "bad", "语义片段覆盖"),
    metric("稳定事实", stable, "good", `${metrics.auto_edit_stable_fact_count || metrics.usable_stable_fact_count || "—"} 条可自动剪辑`),
    metric("候选事实", candidate, candidate ? "warn" : "", "只用于扩大召回"),
    metric("争议事实", disputed, disputed ? "warn" : "good", "只进入人工复核"),
    metric("可比较闭合声明一致率", `${(Number(metrics.comparable_claim_agreement_ratio || 0) * 100).toFixed(1)}%`, advisoryWarnings ? "warn" : "", "建议指标，不单独阻断"),
    metric("技术失败", metrics.technical_failure_count || 0, metrics.technical_failure_count ? "bad" : "good", "必须为 0"),
  ].join("");

  $("#checks-table").innerHTML = checks.map((item) => {
    const warningOnly = item.severity === "warning";
    const result = item.passed
      ? badge("ok")
      : warningOnly ? badge("warning") : badge("failed");
    const actual = typeof item.actual === "number"
      ? Number(item.actual).toFixed(4).replace(/\.?0+$/, "")
      : item.actual;
    return `
      <tr>
        <td>${escapeHtml(item.check_id)}</td>
        <td class="mono">${escapeHtml(actual)}</td>
        <td class="mono">${escapeHtml(item.threshold)}</td>
        <td>${escapeHtml(warningOnly ? "建议" : item.severity)}</td>
        <td>${result}</td>
      </tr>`;
  }).join("");

  const capabilities = latest.capabilities || [];
  const allowed = new Set();
  const blocked = new Set();
  for (const item of capabilities) {
    for (const value of item.allowed_capabilities || []) allowed.add(value);
    for (const value of item.blocked_capabilities || []) blocked.add(value);
  }
  $("#capability-list").innerHTML = `
    <div class="capability-group">
      <h3>允许自动使用</h3>
      <div class="capability-tags">
        ${allowed.size ? Array.from(allowed).map((value) => badge("ok", value)).join("") : '<span class="muted">未声明</span>'}
      </div>
    </div>
    <div class="capability-group">
      <h3>必须阻断或人工处理</h3>
      <div class="capability-tags">
        ${blocked.size ? Array.from(blocked).map((value) => badge("warning", value)).join("") : '<span class="muted">无附加阻断</span>'}
      </div>
    </div>`;
}

function renderDelivery() {
  const latest = state.latest_acceptance;
  const mediaReady = state.media_items.length > 0 && state.media_items.every(
    (item) => item.decode_status === "ok"
      && item.identity_status === "current"
      && typeof item.sha256 === "string"
      && item.sha256.length === 64,
  );
  const databaseLocked = state.project.semantic_database_mode === "readonly";
  const acceptanceReady = Boolean(latest?.passed);
  const readiness = acceptanceReady && mediaReady;
  $("#delivery-readiness").innerHTML = `
    <div class="readiness-lead">
      <span class="eyebrow">DELIVERY READINESS</span>
      <h2>${readiness ? "正式数据包可以生成" : "交付前仍有检查项"}</h2>
      <p>${readiness ? "生成时还会重新执行完整媒体重放、immutable SQLite 与 SHA 校验。" : "质量验收或素材身份尚未满足；生成命令会再次严格验证并在失败时停止。"}</p>
    </div>
    <div class="readiness-item">
      <span>素材 SHA</span>
      <strong>${mediaReady ? "全部一致" : "需要预检"}</strong>
    </div>
    <div class="readiness-item">
      <span>质量门禁</span>
      <strong>${acceptanceReady ? "已通过" : "尚未通过"}</strong>
    </div>
    <div class="readiness-item">
      <span>数据库模式</span>
      <strong>${databaseLocked ? "只读锁定" : "工作模式"}</strong>
    </div>`;
  $("#delivery-operation").textContent = operationText("delivery", "Mac 数据交付");

  const rows = state.exports || [];
  $("#delivery-list").className = rows.length ? "delivery-list" : "delivery-list empty";
  $("#delivery-list").innerHTML = rows.length
    ? rows.map((item) => `
      <div class="delivery-row">
        <strong>v${String(item.delivery_version).padStart(3, "0")}</strong>
        <span>
          ${escapeHtml(item.archive_path)}
          <br><span class="muted mono" title="${escapeHtml(item.package_sha256)}">SHA ${escapeHtml(item.package_sha256.slice(0, 20))}…</span>
        </span>
        ${badge(item.status)}
      </div>`).join("")
    : "暂无正式交付";
}

function renderNavigation() {
  const jobs = latestJobsByPath();
  const pending = jobs.filter((job) => ["pending", "retry_wait", "running"].includes(job.status)).length;
  const unreviewed = state.anomalies.filter((item) => !item.reviewed).length;
  $("#media-nav-count").textContent = state.media_items.length;
  $("#processing-nav-count").textContent = pending;
  $("#review-nav-count").textContent = unreviewed;
}

function renderControls() {
  const preflightRunning = isOperationRunning("preflight");
  const queueRunning = state.queue_state === "running" || isOperationRunning("queue");
  const deliveryRunning = isOperationRunning("delivery");
  const readonly = state.project.semantic_database_mode === "readonly";
  const counts = state.job_counts || {};
  const pending = Number(counts.pending || 0) + Number(counts.retry_wait || 0);

  const setControl = (selector, disabled, reason, availableTitle = "") => {
    const element = $(selector);
    element.disabled = disabled;
    element.title = disabled && reason ? reason : availableTitle;
  };
  const readonlyReason = "当前是已验收只读项目，请切换到工作项目后操作";

  setControl(
    "#preflight-button",
    readonly || preflightRunning,
    readonly ? readonlyReason : "素材预检正在运行",
    "检查规格、解码、SHA、缺失、变更与重复；不会启动模型",
  );
  setControl(
    "#full-decode",
    readonly || preflightRunning,
    readonly ? readonlyReason : "素材预检正在运行",
  );
  setControl(
    "#scan-dropped-button",
    readonly || preflightRunning
    || !droppedItems.some((item) => item.status === "matched"),
    readonly ? readonlyReason : preflightRunning ? "素材预检正在运行" : "请先拖入当前素材根目录中的文件",
    "只预检已匹配的素材",
  );
  const readyPaths = new Set(
    state.media_items
      .filter((item) => item.decode_status === "ok" && item.identity_status === "current")
      .map((item) => item.relative_path),
  );
  const selectedReadyCount = droppedItems.filter(
    (item) => item.status === "matched" && readyPaths.has(item.relative_path),
  ).length;
  setControl(
    "#enqueue-dropped-button",
    readonly || preflightRunning || selectedReadyCount === 0,
    readonly ? readonlyReason : preflightRunning ? "请等待素材预检完成" : "请先选择已通过预检的素材",
    "为所选素材建立双模型分析任务",
  );
  setControl(
    "#enqueue-button",
    readonly || preflightRunning || state.media_items.length === 0,
    readonly ? readonlyReason : preflightRunning ? "请等待素材预检完成" : "请先完成素材预检",
    "为尚未分析的素材建立任务",
  );
  setControl(
    "#run-button",
    readonly || queueRunning || pending === 0,
    readonly
      ? readonlyReason
      : queueRunning
        ? "双模型分析正在运行"
        : state.media_items.length === 0
          ? "请先完成素材预检"
          : "请先点击“建立缺失任务”",
    "启动 Qwen 理解与 Gemma 审核",
  );
  $("#pause-button").disabled = !queueRunning;
  $("#cancel-button").disabled = !queueRunning;
  $("#acceptance-button").disabled = queueRunning || deliveryRunning;
  $("#delivery-button").disabled = deliveryRunning || queueRunning;
}

function applyDynamicStyles() {
  $$("[data-scale]").forEach((element) => {
    element.style.transform = `scaleX(${clamp(element.dataset.scale)})`;
  });
  $$("[data-progress]").forEach((element) => {
    element.style.setProperty("--progress", clamp(element.dataset.progress));
  });
  $$("[data-score]").forEach((element) => {
    element.style.setProperty("--score", clamp(element.dataset.score));
  });
  $$("[data-flex]").forEach((element) => {
    const value = Math.max(0.001, Number(element.dataset.flex) || 0.001);
    element.style.flex = `${value} 1 0%`;
  });
}

function render() {
  renderHeader();
  renderNavigation();
  renderProject();
  renderMedia();
  renderProcessing();
  renderReviews();
  renderAcceptance();
  renderDelivery();
  renderControls();
  renderDroppedItems();
  applyDynamicStyles();
}

function setConnectionState(connectionState, text) {
  const element = $("#connection-state");
  element.dataset.state = connectionState;
  element.lastElementChild.textContent = text;
}

function refreshInterval() {
  if (!state) return 3000;
  const activeOperation = ["preflight", "queue", "delivery"].some(isOperationRunning);
  return state.queue_state === "running" || activeOperation ? 1500 : 5000;
}

function scheduleRefresh() {
  window.clearTimeout(refreshTimer);
  if (document.hidden) return;
  refreshTimer = window.setTimeout(refresh, refreshInterval());
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  if (!state) setConnectionState("loading", "连接中");
  try {
    state = await api("/api/state");
    if (state.state_stale) {
      setConnectionState("loading", "数据库繁忙");
      const message = "项目数据库正在写入，界面继续显示最近一次有效状态";
      if (lastConnectionError !== message) {
        toast(message, "warning");
        lastConnectionError = message;
      }
    } else {
      setConnectionState("online", "本地");
      lastConnectionError = "";
    }
    render();
  } catch (error) {
    setConnectionState("offline", "已断开");
    if (lastConnectionError !== error.message) {
      toast(`本地工作台连接失败：${error.message}`, "error");
      lastConnectionError = error.message;
    }
  } finally {
    refreshing = false;
    scheduleRefresh();
  }
}

function activateView(view, {focus = false} = {}) {
  const targetTab = $(`.tab[data-view="${view}"]`);
  const targetView = $(`#view-${view}`);
  if (!targetTab || !targetView) return;
  activeView = view;
  sessionStorage.setItem("native-video-active-view", view);
  $$(".tab").forEach((tab) => {
    const active = tab === targetTab;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
  });
  $$(".view").forEach((panel) => {
    const active = panel === targetView;
    panel.classList.toggle("active", active);
    panel.hidden = !active;
  });
  if (focus) targetTab.focus();
}

function statusMessage(status) {
  const messages = {
    ambiguous: "存在同名同大小文件，请在素材根目录中保持唯一路径。",
    invalid_name: "文件名无效，已拒绝匹配。",
    outside_media_root: "文件不在当前项目素材根目录；请先放入该目录或重新创建项目映射。",
    reading: "正在本地读取规格与匹配路径。",
  };
  return messages[status] || "";
}

function mergedDropSpecification(item) {
  return item.specification || item.client_spec || {};
}

function renderDroppedItems() {
  const inspector = $("#drop-inspector");
  if (!droppedItems.length) {
    inspector.hidden = true;
    $("#drop-spec-list").innerHTML = "";
    $("#scan-dropped-button").disabled = true;
    $("#enqueue-dropped-button").disabled = true;
    return;
  }
  inspector.hidden = false;
  const matchedCount = droppedItems.filter((item) => item.status === "matched").length;
  const readyPaths = new Set(
    (state?.media_items || [])
      .filter((item) => item.decode_status === "ok" && item.identity_status === "current")
      .map((item) => item.relative_path),
  );
  const readyCount = droppedItems.filter(
    (item) => item.status === "matched" && readyPaths.has(item.relative_path),
  ).length;
  $("#scan-dropped-button").textContent = matchedCount
    ? `预检已匹配素材 (${matchedCount})`
    : "预检已匹配素材";
  $("#enqueue-dropped-button").textContent = readyCount
    ? `建立所选任务 (${readyCount})`
    : "建立所选任务";
  $("#scan-dropped-button").disabled = matchedCount === 0 || isOperationRunning("preflight");
  $("#enqueue-dropped-button").disabled = !state
    || state.project.semantic_database_mode === "readonly"
    || readyCount === 0
    || isOperationRunning("preflight");
  $("#drop-spec-list").innerHTML = droppedItems.map((item) => {
    const spec = mergedDropSpecification(item);
    const status = item.status || "reading";
    const resolution = spec.width && spec.height
      ? `${spec.width} × ${spec.height}`
      : "读取中";
    const codec = spec.codec
      ? [String(spec.codec).toUpperCase(), spec.profile].filter(Boolean).join(" · ")
      : "读取中";
    const device = spec.camera_label || (
      status === "reading" ? "读取中" : "素材未写入"
    );
    const color = [spec.pixel_format, spec.color_space]
      .filter(Boolean)
      .join(" · ") || "未写入";
    return `
      <article class="drop-spec-card" data-status="${escapeHtml(status)}">
        <div class="drop-spec-head">
          <div>
            <strong title="${escapeHtml(item.relative_path || item.name)}">${escapeHtml(item.relative_path || item.name)}</strong>
            <span>${escapeHtml(formatBytes(item.size || item.file_size))} · ${escapeHtml(statusMessage(status) || item.specification_error || "本地规格已读取")}</span>
          </div>
          ${badge(status)}
        </div>
        <div class="spec-grid">
          <div class="spec-item"><span>拍摄设备</span><strong title="${escapeHtml(device)}">${escapeHtml(device)}</strong></div>
          <div class="spec-item"><span>分辨率</span><strong>${escapeHtml(resolution)}</strong></div>
          <div class="spec-item"><span>源帧率</span><strong>${escapeHtml(formatFps(spec.fps))}</strong></div>
          <div class="spec-item"><span>编码</span><strong title="${escapeHtml(codec)}">${escapeHtml(codec)}</strong></div>
          <div class="spec-item"><span>像素 / 色彩</span><strong title="${escapeHtml(color)}">${escapeHtml(color)}</strong></div>
          <div class="spec-item"><span>时长 / 码率</span><strong>${escapeHtml(`${formatDuration(spec.duration, "未知")} · ${formatBitrate(spec.bit_rate)}`)}</strong></div>
        </div>
      </article>`;
  }).join("");
}

function isSupportedVideo(file) {
  const name = String(file.name || "").toLowerCase();
  return VIDEO_SUFFIXES.some((suffix) => name.endsWith(suffix));
}

function browserVideoSpecification(file) {
  return new Promise((resolve) => {
    if (!file || !String(file.type || "").startsWith("video/")) {
      resolve(null);
      return;
    }
    const video = document.createElement("video");
    const url = URL.createObjectURL(file);
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timeout);
      video.removeAttribute("src");
      video.load();
      URL.revokeObjectURL(url);
      resolve(value);
    };
    const timeout = window.setTimeout(() => finish(null), 6000);
    video.preload = "metadata";
    video.muted = true;
    video.onloadedmetadata = () => finish({
      duration: Number.isFinite(video.duration) ? video.duration : null,
      width: video.videoWidth || null,
      height: video.videoHeight || null,
    });
    video.onerror = () => finish(null);
    video.src = url;
  });
}

function readDirectoryEntries(reader) {
  return new Promise((resolve, reject) => {
    const entries = [];
    const readBatch = () => {
      reader.readEntries((batch) => {
        if (!batch.length) {
          resolve(entries);
          return;
        }
        entries.push(...batch);
        readBatch();
      }, reject);
    };
    readBatch();
  });
}

async function entryFiles(entry, prefix = "") {
  if (!entry) return [];
  if (entry.isFile) {
    const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
    file._nativeVideoRelativePath = `${prefix}${file.name}`;
    return [file];
  }
  if (!entry.isDirectory) return [];
  const children = await readDirectoryEntries(entry.createReader());
  const childPrefix = `${prefix}${entry.name}/`;
  const nested = [];
  for (const child of children) {
    if (nested.length >= MAX_DROP_FILES) break;
    nested.push(...await entryFiles(child, childPrefix));
  }
  return nested.slice(0, MAX_DROP_FILES);
}

async function filesFromTransfer(dataTransfer) {
  const items = Array.from(dataTransfer.items || []);
  const entries = items
    .map((item) => item.webkitGetAsEntry?.())
    .filter(Boolean);
  if (entries.length) {
    const files = [];
    for (const entry of entries) {
      if (files.length >= MAX_DROP_FILES) break;
      files.push(...await entryFiles(entry));
    }
    return files.slice(0, MAX_DROP_FILES);
  }
  return Array.from(dataTransfer.files || []).slice(0, MAX_DROP_FILES);
}

async function inspectDroppedFiles(files) {
  const videos = Array.from(files).filter(isSupportedVideo).slice(0, MAX_DROP_FILES);
  if (!videos.length) {
    toast("没有找到支持的视频文件（MP4 / MOV / MXF / M4V）", "warning");
    return;
  }
  if (files.length > MAX_DROP_FILES) {
    toast(`一次最多读取 ${MAX_DROP_FILES} 个素材，其余未处理`, "warning");
  }
  const batchId = ++dropBatchId;
  droppedItems = videos.map((file, index) => ({
    client_id: `${Date.now()}-${index}`,
    file,
    name: file.name,
    size: file.size,
    relative_path_hint: file.webkitRelativePath || file._nativeVideoRelativePath || "",
    status: "reading",
    client_spec: null,
  }));
  renderDroppedItems();

  for (const item of droppedItems) {
    browserVideoSpecification(item.file).then((specification) => {
      if (batchId !== dropBatchId) return;
      const target = droppedItems.find((value) => value.client_id === item.client_id);
      if (target && specification) {
        target.client_spec = specification;
        renderDroppedItems();
      }
    });
  }

  try {
    const result = await api("/api/media/resolve", {
      files: droppedItems.map((item) => ({
        client_id: item.client_id,
        name: item.name,
        size: item.size,
        relative_path: item.relative_path_hint,
        last_modified: item.file.lastModified,
      })),
    });
    if (batchId !== dropBatchId) return;
    const byId = new Map(result.results.map((item) => [item.client_id, item]));
    droppedItems = droppedItems.map((item) => ({
      ...item,
      ...(byId.get(item.client_id) || {status: "outside_media_root"}),
    }));
    const matched = droppedItems.filter((item) => item.status === "matched").length;
    const outside = droppedItems.filter((item) => item.status === "outside_media_root").length;
    renderDroppedItems();
    renderMedia();
    renderControls();
    if (matched) {
      toast(`已匹配 ${matched} 个本地素材并读取规格`, "success");
    }
    if (outside) {
      toast(`${outside} 个文件不在项目素材根目录，未复制也未上传`, "warning");
    }
  } catch (error) {
    if (batchId !== dropBatchId) return;
    droppedItems = droppedItems.map((item) => ({
      ...item,
      status: "outside_media_root",
      specification_error: error.message,
    }));
    renderDroppedItems();
    toast(error.message, "error");
  }
}

async function runButtonAction(button, action) {
  if (button?.disabled) return;
  if (button) button.disabled = true;
  try {
    await action();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    if (state) renderControls();
  }
}

$$(".tab").forEach((tab) => {
  tab.addEventListener("click", () => activateView(tab.dataset.view));
  tab.addEventListener("keydown", (event) => {
    const tabs = $$(".tab");
    const index = tabs.indexOf(tab);
    let target = null;
    if (["ArrowDown", "ArrowRight"].includes(event.key)) {
      target = tabs[(index + 1) % tabs.length];
    } else if (["ArrowUp", "ArrowLeft"].includes(event.key)) {
      target = tabs[(index - 1 + tabs.length) % tabs.length];
    } else if (event.key === "Home") {
      target = tabs[0];
    } else if (event.key === "End") {
      target = tabs.at(-1);
    }
    if (target) {
      event.preventDefault();
      activateView(target.dataset.view, {focus: true});
    }
  });
});

$("#preflight-button").addEventListener("click", () => {
  runButtonAction($("#preflight-button"), async () => {
    const result = await api("/api/preflight", {
      full_decode: $("#full-decode").checked,
    });
    toast(result.started ? "素材预检已在本地后台启动" : "已有预检正在运行", result.started ? "success" : "warning");
    await refresh();
  });
});

$("#scan-dropped-button").addEventListener("click", () => {
  runButtonAction($("#scan-dropped-button"), async () => {
    const selected = Array.from(new Set(
      droppedItems
        .filter((item) => item.status === "matched")
        .map((item) => item.relative_path),
    ));
    const result = await api("/api/preflight", {
      full_decode: $("#full-decode").checked,
      selected_relative_paths: selected,
    });
    toast(result.started ? `已开始预检 ${selected.length} 个匹配素材` : "已有预检正在运行", result.started ? "success" : "warning");
    await refresh();
  });
});

$("#enqueue-dropped-button").addEventListener("click", () => {
  runButtonAction($("#enqueue-dropped-button"), async () => {
    const readyPaths = new Set(
      state.media_items
        .filter((item) => item.decode_status === "ok" && item.identity_status === "current")
        .map((item) => item.relative_path),
    );
    const selected = Array.from(new Set(
      droppedItems
        .filter((item) => item.status === "matched" && readyPaths.has(item.relative_path))
        .map((item) => item.relative_path),
    ));
    const result = await api("/api/jobs/enqueue", {
      relative_paths: selected,
      resume_mode: "missing_only",
    });
    toast(
      `已为本次素材新增 ${result.job_ids.length} 个任务`,
      result.job_ids.length ? "success" : "info",
    );
    await refresh();
    activateView("processing");
  });
});

$("#enqueue-button").addEventListener("click", () => {
  runButtonAction($("#enqueue-button"), async () => {
    const result = await api("/api/jobs/enqueue", {resume_mode: "missing_only"});
    toast(`新增 ${result.job_ids.length} 个缺失任务`, result.job_ids.length ? "success" : "info");
    await refresh();
  });
});

$("#run-button").addEventListener("click", () => {
  runButtonAction($("#run-button"), async () => {
    const result = await api("/api/queue/start", {});
    toast(result.started ? "本地分析队列已启动" : "队列已经在运行", result.started ? "success" : "warning");
    await refresh();
  });
});

$("#pause-button").addEventListener("click", () => {
  runButtonAction($("#pause-button"), async () => {
    await api("/api/control", {state: "paused"});
    toast("将在当前单视频任务完成后暂停", "info");
    await refresh();
  });
});

$("#cancel-button").addEventListener("click", () => {
  if (!window.confirm("取消会终止当前活动子进程，并取消尚未开始的任务。是否继续？")) return;
  runButtonAction($("#cancel-button"), async () => {
    await api("/api/control", {state: "cancelled"});
    toast("已请求取消当前队列", "warning");
    await refresh();
  });
});

$("#acceptance-button").addEventListener("click", () => {
  runButtonAction($("#acceptance-button"), async () => {
    await api("/api/acceptance", {});
    toast("质量验收已完成", "success");
    await refresh();
  });
});

$("#delivery-button").addEventListener("click", () => {
  runButtonAction($("#delivery-button"), async () => {
    const result = await api("/api/delivery", {});
    toast(result.started ? "正式 Mac 数据交付正在本地生成" : "已有交付任务正在运行", result.started ? "success" : "warning");
    await refresh();
  });
});

$("#review-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter || event.target.querySelector('button[type="submit"]');
  await runButtonAction(button, async () => {
    const values = Object.fromEntries(new FormData(event.target).entries());
    await api("/api/reviews", {
      ...values,
      previous: null,
      new_value: {decision: values.decision},
    });
    event.target.reset();
    toast("人工复核已追加写入工作库", "success");
    await refresh();
  });
});

$("#jobs-table").addEventListener("click", (event) => {
  const button = event.target.closest(".retry-job");
  if (!button) return;
  runButtonAction(button, async () => {
    await api("/api/jobs/retry", {
      job_id: button.dataset.job,
      resume_mode: "missing_only",
    });
    toast("任务已放回队列", "success");
    await refresh();
  });
});

$("#anomaly-table").addEventListener("click", (event) => {
  const button = event.target.closest(".select-anomaly");
  if (!button || !state) return;
  const anomaly = state.anomalies[Number(button.dataset.anomalyIndex)];
  if (!anomaly) return;
  const form = $("#review-form");
  form.elements.target_type.value = anomaly.kind.includes("fact") ? "fact" : "segment";
  form.elements.target_id.value = anomaly.target_id;
  form.elements.reason.value = `${STATUS_LABELS[anomaly.kind] || anomaly.kind}：${anomaly.field}`;
  form.elements.decision.focus({preventScroll: true});
});

$("#anomaly-filter").addEventListener("change", () => state && renderReviews());
$("#hide-reviewed").addEventListener("change", () => state && renderReviews());

const dropZone = $("#media-dropzone");
dropZone.addEventListener("click", (event) => {
  if (event.target.closest("button")) return;
  $("#media-file-picker").click();
});
dropZone.addEventListener("keydown", (event) => {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    $("#media-file-picker").click();
  }
});
dropZone.addEventListener("dragenter", (event) => {
  event.preventDefault();
  dragDepth += 1;
  dropZone.classList.add("dragging");
});
dropZone.addEventListener("dragover", (event) => {
  event.preventDefault();
  if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
});
dropZone.addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) dropZone.classList.remove("dragging");
});
dropZone.addEventListener("drop", async (event) => {
  event.preventDefault();
  dragDepth = 0;
  dropZone.classList.remove("dragging");
  try {
    const files = await filesFromTransfer(event.dataTransfer);
    await inspectDroppedFiles(files);
  } catch (error) {
    toast(`读取拖入素材失败：${error.message}`, "error");
  }
});

document.addEventListener("dragover", (event) => {
  if (Array.from(event.dataTransfer?.types || []).includes("Files")) {
    event.preventDefault();
  }
});
document.addEventListener("drop", (event) => {
  if (!event.target.closest("#media-dropzone")) event.preventDefault();
});

$("#choose-files-button").addEventListener("click", (event) => {
  event.stopPropagation();
  $("#media-file-picker").click();
});
$("#choose-folder-button").addEventListener("click", (event) => {
  event.stopPropagation();
  $("#media-folder-picker").click();
});
$("#media-file-picker").addEventListener("change", (event) => {
  inspectDroppedFiles(event.target.files);
  event.target.value = "";
});
$("#media-folder-picker").addEventListener("change", (event) => {
  inspectDroppedFiles(event.target.files);
  event.target.value = "";
});
$("#clear-dropped-button").addEventListener("click", () => {
  dropBatchId += 1;
  droppedItems = [];
  renderDroppedItems();
  if (state) renderMedia();
});

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    window.clearTimeout(refreshTimer);
  } else {
    refresh();
  }
});
window.addEventListener("focus", () => {
  if (!document.hidden) refresh();
});

activateView(activeView);
refresh();
