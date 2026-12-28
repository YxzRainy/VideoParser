const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const state = {
  cfg: null,
  status: null,
  jobs: [],
  previews: [],
  pvErrors: [],
  sending: new Set(),
  history: [],
  library: false,
  filter: "all",

  parsing: false,
  pvAbort: null,
  autoJob: null,
  hash: "",
  expanded: new Set(),
  toastTimer: null,
  loginSeen: false,
  failures: 0,
};

// 连续操作从当前画面接续。取消旧动画也取消它的收尾操作，避免关掉刚重开的弹窗。
const allowMotion = matchMedia("(prefers-reduced-motion: no-preference)");
const ease = getComputedStyle(document.documentElement).getPropertyValue("--ease").trim();
const motions = new WeakMap();
function tween(node, from, to, duration, done, easing = ease) {
  const last = motions.get(node);
  if (last) {
    const computed = getComputedStyle(node);
    for (const key of Object.keys(from)) from[key] = computed[key];
    last.onfinish = null;
    last.cancel();
    motions.delete(node);
  }
  if (!allowMotion.matches || document.hidden || !node.animate) {
    done?.();
    return;
  }
  const animation = node.animate([from,to], {duration,easing,id:"vp-motion"});
  motions.set(node,animation);
  animation.onfinish = () => {
    motions.delete(node);
    done?.();
  };
}
allowMotion.addEventListener("change", () => {
  if (!allowMotion.matches) {
    // 已经开始的 CSS 过渡可能在媒体查询切换后继续运行。
    for (const a of document.getAnimations()) {
      if (a.id === "vp-motion" || a.transitionProperty) a.finish();
    }
  }
});

/* ------------------------------------------------------------ 基础工具 */
// 启动器把本次服务的访问密钥放在片段里，移除后只在当前标签页保留。
const accessKey = (() => {
  const key = new URLSearchParams(location.hash.slice(1)).get("access");
  if (key) history.replaceState(null, "", location.pathname);
  try {
    if (key) sessionStorage.setItem("vp-access", key);
    return key || sessionStorage.getItem("vp-access") || "";
  } catch (_) { return key || ""; }
})();

function locked() {
  const bar = $("#connBar");
  bar.textContent = "访问凭证已失效或缺失，请双击「启动下载器.command」重新打开，或使用终端显示的完整链接。";
  bar.classList.remove("hidden");
  $(".app").inert = true;
}

async function localFetch(path, options = {}) {
  const res = await fetch(path, {
    ...options, mode: "same-origin", redirect: "error",
    headers: {...options.headers, "X-VideoParser-Key": accessKey},
  });
  if (res.status === 401) locked();
  return res;
}

async function api(path, options = {}) {
  const res = await localFetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    let message = res.statusText || "请求失败";
    try {
      const data = await res.json();
      if (data && data.detail) message = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    } catch (_) { /* ignore */ }
    throw new Error(message);
  }
  if (res.status === 204) return {};
  return res.json();
}

function pending(button, on) {
  button.disabled = on;
  if (on) button.setAttribute("aria-busy","true");
  else button.removeAttribute("aria-busy");
}

function toast(message, kind = "info") {
  const el = $("#toast");
  el.replaceChildren();
  if (kind === "error") el.innerHTML = icon("warning-circle");
  el.append(document.createTextNode(message));
  el.classList.add("show");
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => el.classList.remove("show"), kind === "error" ? 5200 : 2600);
}

function escapeHtml(text) {
  return String(text == null ? "" : text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function shorten(text, max) {
  const s = String(text == null ? "" : text).replace(/\s+/g, " ").trim();
  return s.length > max ? s.slice(0, max - 1) + "…" : s;
}

function fmtBytes(num) {
  const n = Number(num || 0);
  if (!n) return "";
  const units = ["B", "KB", "MB", "GB"];
  let value = n;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value.toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

function safeMode() {
  return !!(state.cfg && state.cfg.safe_mode);
}

/* ------------------------------------------------------------ 主题 */
const THEME_KEY = "vd-theme";

function currentTheme() {
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

function applyTheme(theme, persist) {
  const dark = theme === "dark";
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  const btn = $("#themeBtn");
  if (btn) {
    const label = dark ? "切换到浅色模式" : "切换到深色模式";
    btn.title = label;
    btn.setAttribute("aria-label", label);
    btn.setAttribute("aria-pressed", dark ? "true" : "false");
  }
  if (!persist) return;
  try {
    localStorage.setItem(THEME_KEY, dark ? "dark" : "light");
  } catch (_) { /* 隐私模式写不进去就算了 */ }
}

function toggleTheme() {
  applyTheme(currentTheme() === "dark" ? "light" : "dark", true);
}

function savedTheme() {
  try {
    return localStorage.getItem(THEME_KEY);
  } catch (_) {
    return null;
  }
}

/* ------------------------------------------------------------ 状态渲染 */
function renderStatus() {
  const status = state.status;
  if (!status) return;
  // 登录只跟「批量抓取」有关，所以在那个弹窗里说，主界面一个字都不提。
  const row = $("#collectLoginRow");
  const text = $("#collectLoginText");
  if (row && text) {
    const logged = !!status.logged_in;
    text.textContent = logged ? "已登录抖音" : "登录抖音后可批量下载";
    row.classList.toggle("ok", logged);
    $$("[data-login]").forEach((btn) => btn.classList.toggle("hidden", logged));
  }

  const pill = $("#modePill");
  const on = safeMode();
  $("span",pill).textContent = on ? "保守模式" : "极速模式";
  const cap = on ? 100 : 300;
  $("#collectLimit").max = cap;
  $$("[data-cap]").forEach(el=>{ el.textContent = "最多 " + cap + " 条"; });
  const path = status.download_dir || "";
  const name = path.split(/[\\/]/).filter(Boolean).pop();
  $("#dirLabel").textContent = name === "Downloads" || !name ? "下载目录" : name;
  $("#openFolder").title = path || "打开下载目录";
  $("#bytesLabel").textContent = fmtBytes(status.counts?.bytes);
  const clips = status.counts?.clips;
  $("#countLabel").hidden = !clips;
  $("#countLabel").textContent = clips || "";
}

function hasRunningJob() {
  return state.jobs.some((job) => job.state === "running" || job.state === "queued");
}

const STATE_TEXT = {
  interrupted: "等待继续",
  queued: "排队中",
  running: "进行中",
  done: "完成",
  partial: "部分失败",
  error: "出错",
  canceled: "已取消",
};

const ITEM_TEXT = {
  pending: "等待",
  parsing: "解析中",
  downloading: "下载中",
  fallback: "改用 yt-dlp",
  done: "完成",
  skipped: "已存在",
  failed: "失败",
  canceled: "已取消",
};

function itemRight(item) {
  if (item.state === "downloading") return `${item.progress || 0}%`;
  if (item.state === "done") return fmtBytes(item.size) || "完成";
  if (item.state === "skipped") {
    // 「已存在」得说清在哪、多大，不然用户会以为根本没下下来
    const size = fmtBytes(item.size);
    return size ? `已存在 · ${size}` : "已存在";
  }
  if (item.state === "failed" && item.error) return "";
  return ITEM_TEXT[item.state] || "";
}


function icon(name, cls = "") {
  return `<svg class="ico ${cls}" aria-hidden="true"><use href="/static/icons.svg#${name}"></use></svg>`;
}

function iconButton(symbol, label, attrs = "", cls = "icon-btn") {
  return `<button class="${cls}" title="${escapeHtml(label)}" aria-label="${escapeHtml(label)}" ${attrs}>${icon(symbol)}</button>`;
}

const sourceIcons = {
  douyin:"brand-tiktok", xhs:"brand-xiaohongshu", qishui:"music-notes-fill",
  weibo:"brand-sinaweibo", netease:"brand-neteasecloudmusic",
  video:"file-video", image:"file-image", audio:"file-audio", cover:"image"
};
const sourceCodes = new Map([["视频","video"],["图片","image"],["音频","audio"],["封面","cover"]]);
function platformMark(name) {
  const code = sourceCodes.get(name) || "";
  const symbol = code ? sourceIcons[code] || "brand-" + code : "link-simple";
  return `<span class="platform ${code}" role="img" aria-label="${escapeHtml(name)}" title="${escapeHtml(name)}">${icon(symbol)}</span>`;
}

function progressBar(pct, indeterminate = false) {
  const n = Math.max(0, Math.min(100, Math.round(pct || 0)));
  return `<div class="bar${indeterminate ? " indeterminate" : ""}" role="progressbar" aria-label="下载进度"
    ${indeterminate ? "" : `aria-valuenow="${n}"`}><i style="--pct:${n/100}"></i></div>`;
}

function folderButton(path, name = "在文件夹中显示") {
  return iconButton("folder-open", name, `data-folder="${escapeHtml(path)}"`);
}

function isActive(job) { return ["queued", "running"].includes(job.state); }
function canRetry(item) { return item.retryable && ["failed", "canceled"].includes(item.state); }

function renderItems(job) {
  const rows = job.items.map((it) => {
    const title = escapeHtml(it.title || it.aweme_id || "未命名");
    const name = it.path
      ? `<button class="tool" data-folder="${escapeHtml(it.path)}" title="${escapeHtml(it.path)}"><span class="clip">${title}</span></button>`
      : title;
    const desc = it.error || [it.platform, it.author].filter(Boolean).join(" · ");
    const status = itemRight(it);
    const retry = !isActive(job) && canRetry(it)
      ? iconButton("arrow-clockwise", "重试 " + (it.title || ""), `data-retry="${job.id}" data-index="${it.index}"`, "retry") : "";
    const glyph = {done:"check-circle", failed:"warning-circle", canceled:"x-circle", skipped:"check"}[it.state] || "clock";
    return `<div class="item">
      <span class="${it.state === "done" ? "done-text" : it.state}">${icon(glyph)}</span>
      <div class="t">${name}<small class="${it.error ? "err" : ""}">${escapeHtml(desc)}</small></div>
      ${status ? `<span class="s ${it.state}">${status}</span>` : ""}${retry}
    </div>`;
  }).join("");
  return `<div class="items" data-job="${job.id}">${rows}${job.dropped ? `<small>已省略 ${job.dropped} 条早期记录</small>` : ""}</div>`;
}

function jobCard(job) {
  const running = isActive(job);
  const single = job.items.length === 1 ? job.items[0] : null;
  const expanded = state.expanded.has(job.id);
  const status = job.state === "done" && job.failed ? (job.ok || job.skipped ? "partial" : "error") : job.state;
  const glyph = {done:"check-circle", error:"warning-circle", interrupted:"pause-circle", partial:"warning-circle", canceled:"x-circle", queued:"clock"}[status] || "download-simple";
  const work = job.items.reduce((sum, it) => sum + (it.state === "downloading" ? (it.progress || 0)/100 : 0), 0);
  const pct = job.total ? Math.min(100, Math.floor(100*(job.done + work)/job.total)) : 0;
  const tools = [];
  if (!running && job.items.some(canRetry)) {
    const label = job.failed ? "重试失败项" : "继续下载";
    tools.push(`<button class="retry" data-retry="${job.id}" title="${label}" aria-label="${label}">${icon("arrow-clockwise")}<span>${label}</span></button>`);
  }
  const firstSaved = job.items.find(it => it.path);
  if (firstSaved) tools.push(folderButton(firstSaved.path));
  if (!running && (job.state === "interrupted" || job.failed))
    tools.push(iconButton("x", "移除任务", `data-dismiss="${job.id}"`));
  if (running && !job.canceling && job.kind !== "login" && job.items.length && !job.exporting)
    tools.push(iconButton(job.paused ? "play" : "pause", job.paused ? "继续下载" : "暂停下载", `data-pause="${job.id}"`));
  if (running && !job.canceling) tools.push(iconButton("stop-circle", "取消任务", `data-cancel="${job.id}"`));
  if (job.items.length > 1) {
    tools.push(iconButton("caret-down", expanded ? "收起明细" : "展开明细",
      `data-expand="${job.id}" aria-expanded="${expanded}"`));
  }

  const stats = [];
  if (running) {
    if (job.canceling) stats.push("正在取消…");
    else if (job.paused) stats.push("已暂停 · "+pct+"%");
    else if (!job.items.length || job.kind === "login") stats.push(escapeHtml(job.message));
    else if (single?.state === "parsing") stats.push("重新解析中");
    else stats.push(single ? (pct ? pct+"%" : "下载中") : `${job.done} / ${job.total} · ${pct}%`);
  } else if (job.error) {
    stats.push(`<span class="err">${escapeHtml(job.error)}</span>`);
  } else if (single) {
    if (job.state === "interrupted") stats.push("等待继续");
    else if (single.error) stats.push(`<span class="err">${escapeHtml(single.error)}</span>`);
    else stats.push([ITEM_TEXT[single.state], single.platform, fmtBytes(single.size)].filter(Boolean).map(escapeHtml).join(" · "));
  } else if (job.items.length) {
    if (job.ok) stats.push(`${job.ok} 成功`);
    if (job.skipped) stats.push(`${job.skipped} 已存在`);
    if (job.failed) stats.push(`<span class="err">${job.failed} 失败</span>`);
    if (job.state === "interrupted") stats.push("等待继续");
    if (job.state === "canceled") stats.push("已取消");
  } else stats.push(escapeHtml(job.message));
  if (!running && job.note) stats.push(escapeHtml(job.note));
  const title = escapeHtml(single?.title || job.title);
  return `<article class="job" data-id="${job.id}">
    <div class="job-head">
      <div class="job-symbol ${status}" title="${STATE_TEXT[status]}">${icon(glyph)}</div>
      <div class="job-main">
        <b class="job-title" title="${title}">${title}</b>
        <div class="job-sub">${stats.map(stat=>`<span>${stat}</span>`).join("")}</div>
        ${running ? progressBar(pct, !pct && !job.paused && !job.canceling) : ""}
      </div>
      <div class="job-tools">${tools.join("")}</div>
    </div>${job.items.length > 1 ? `<div class="fold job-details" ${expanded ? "" : "inert"}><div>${expanded ? renderItems(job) : ""}</div></div>` : ""}
  </article>`;
}

function keepFocus(el, paint) {
  const active = document.activeElement;
  const key = el.contains(active) && Object.entries(active.dataset)[0];
  paint();
  if (key && active !== document.activeElement) {
    const next = $$("button,input", el).find(node => node.dataset[key[0]] === key[1] && node.dataset.index === active.dataset.index);
    next?.focus({preventScroll:true});
  }
}

// 轮询和流式解析时保留仍在屏幕上的行，避免封面、焦点和进度动画每次从头开始。
function updateRows(root, html, key, patch) {
  const rows = new Map(Array.from(root.children, el => [el.dataset[key], el]));
  const template = document.createElement("template");
  template.innerHTML = html;
  keepFocus(root, () => {
    Array.from(template.content.children).forEach((next,i) => {
      const id = next.dataset[key];
      const row = id && rows.get(id);
      if (row) {
        patch(row,next);
        rows.delete(id);
      }
      if (row !== root.children[i] || !row) root.insertBefore(row || next,root.children[i] || null);
    });
    for (const stale of rows.values()) stale.remove();
  });
}

function patchPart(row, next, selector) {
  const old = $(selector,row), part = $(selector,next);
  if (!part) { old?.remove(); return; }
  if (old?.isEqualNode(part)) return;
  if (old) old.replaceWith(part);
  else row.append(part);
  return part;
}

function patchProgress(row,next) {
  const bar = $(".bar",row), target = $(".bar",next);
  if (bar?.hasAttribute("aria-valuenow") && target?.hasAttribute("aria-valuenow")) {
    bar.setAttribute("aria-valuenow",target.getAttribute("aria-valuenow"));
    $("i",bar).style.setProperty("--pct",$("i",target).style.getPropertyValue("--pct"));
  } else patchPart(row,next,".bar");
}

function showOutcome(symbol) {
  if (!symbol) return;
  tween(symbol, {transform:"scale(.8)",opacity:.45}, {transform:"none",opacity:1}, 200);
}

function patchJob(row,next) {
  const symbol = patchPart(row,next,".job-symbol");
  if (symbol?.matches(".done,.partial,.error")) showOutcome(symbol);
  patchProgress($(".job-main",row),$(".job-main",next));
  for (const part of [".job-title",".job-sub",".job-tools"]) patchPart(row,next,part);
  const details = $(".job-details",row);
  if (details && $(".job-details",next)) {
    if (!details.inert) patchPart(details.firstElementChild,next,".items");
  } else patchPart(row,next,".job-details");
}

function renderJobs() {
  const jobs = state.jobs;
  const signature = JSON.stringify(jobs);
  $("#empty").classList.toggle("hidden", !!(jobs.length || state.previews.length || state.pvErrors.length || state.parsing));
  const busy = jobs.filter(isActive).length;
  $("#jobCount").textContent = busy || jobs.length;
  $("#jobCount").hidden = !jobs.length;
  if (signature === state.hash) return;
  state.hash = signature;
  const scrolls = new Map($$("#jobs .items").map(el => [el.dataset.job, el.scrollTop]));
  updateRows($("#jobs"), jobs.map(jobCard).join(""), "id", patchJob);
  $$("#jobs .items").forEach(el => { el.scrollTop = scrolls.get(el.dataset.job) || 0; });
  syncCardStates();
}

async function retryJob(id, index) {
  const key = "retry:" + id;
  if (state.sending.has(key)) return;
  state.sending.add(key);
  try {
    await api(`/api/jobs/${id}/retry`, {method:"POST", body:JSON.stringify(index == null ? {} : {index:Number(index)})});
    await refreshJobs();
  } catch (err) { toast(err.message,"error"); }
  finally { state.sending.delete(key); }
}

function patchCard(card,next) {
  const local = $(".pv-thumb img[data-local]",next);
  if (local && !$(".pv-thumb img[data-local]",card)) {
    $(".pv-thumb img",card)?.remove();
    $(".pv-thumb > .ico",card).after(local);
  }
  const footer = patchPart(card,next,".pv-foot");
  if (footer) showOutcome($(".pv-dl:is(.done,.retry) .ico",footer));
  patchPart(card,next,".pv-count");
  patchProgress(card,next);
}

function syncCardStates() {
  if (!state.previews.length) return;
  const updates = new Map();
  for (const job of state.jobs) {
    for (const it of job.items) {
      if (it.token && !updates.has(it.token)) updates.set(it.token, { ...it, jobId:job.id, active:isActive(job), paused:job.paused });
    }
  }
  for (const item of state.previews) {
    const next = updates.get(item.token);
    if (!next || JSON.stringify(next) === JSON.stringify(item.task)) continue;
    item.task = next;
    const card = $(`[data-card="${item.token}"]`);
    if (card) {
      keepFocus(card, () => {
        const replacement = document.createElement("template");
        replacement.innerHTML = previewCard(item);
        patchCard(card,replacement.content.firstElementChild);
      });
    }
  }
  syncPvButtons();
  syncPlayButtons();
}


/* 自动下载的那一单跑完了，给一条提示 */
function checkAutoJob() {
  if (!state.autoJob) return;
  const job = (state.jobs || []).find((item) => item.id === state.autoJob);
  if (!job) return;
  if (job.state === "done") {
    const parts = [];
    if (job.ok) parts.push(`成功 ${job.ok} 条`);
    if (job.skipped) parts.push(`${job.skipped} 条已存在`);
    if (job.failed) parts.push(`${job.failed} 条失败`);
    toast(parts.length ? `自动下载完成，${parts.join("，")}` : "没有可下载的作品", job.failed ? "error" : "info");
    state.autoJob = null;
  } else if (job.state === "error") {
    toast(`自动下载失败：${shorten(job.error || job.message || "未知原因", 40)}`, "error");
    state.autoJob = null;
  } else if (job.state === "canceled") {
    state.autoJob = null;
  }
}

/* ------------------------------------------------------------ 断线提示 */
function noteFailure() {
  state.failures += 1;
  if (state.failures >= 3) $("#connBar").classList.remove("hidden");
}

function noteSuccess() {
  if (state.failures >= 3) $("#connBar").classList.add("hidden");
  state.failures = 0;
}

/* ------------------------------------------------------------ 数据拉取 */
async function refreshStatus(retries = 2) {
  try {
    state.status = await api("/api/status");
    state.cfg = state.status.config;
    renderStatus();
    noteSuccess();
    // 某一项没读到（比如统计被锁住）时接口仍会返回，这里只留个痕，不打扰用户
    if (Array.isArray(state.status.warnings) && state.status.warnings.length) {
      console.warn("[status] 有状态没读到：", state.status.warnings);
    }
  } catch (err) {
    // 偶发的 5xx 先自己重试两次，别一上来就把页脚丢成「— / 0 个作品」
    if (retries > 0) {
      await new Promise((resolve) => setTimeout(resolve, 700));
      return refreshStatus(retries - 1);
    }
    noteFailure();
  }
}

let jobRequest = 0;
async function refreshJobs() {
  const seq = ++jobRequest;
  try {
    const data = await api("/api/jobs");
    if (seq !== jobRequest) return;
    const changed = (data.jobs || []).some(j=>!isActive(j) && state.jobs.find(old=>old.id===j.id && isActive(old)));
    state.jobs = data.jobs || [];
    if (changed) {
      refreshStatus();
      if (state.library) loadLibrary();
    }
    renderJobs();
    renderStatus();
    watchLogin();
    checkAutoJob();
    noteSuccess();
  } catch (err) {
    noteFailure();
  }
}

function watchLogin() {
  const loginJob = state.jobs.find((job) => job.kind === "login");
  if (loginJob && loginJob.state === "done" && !state.loginSeen) {
    state.loginSeen = true;
    toast("登录成功");
    refreshStatus();
  }
  if (loginJob && loginJob.state === "error") {
    state.loginSeen = false;
  }
}

/* ------------------------------------------------------------ 交互 */
function openCollect() {
  showModal("#collect");
  if (state.status) renderStatus();
}

function closeCollect() {
  hideModal("#collect");
}

function eligible(item) {
  return !item.task && !state.sending.has(item.token) && !item.downloaded;
}
function visiblePreviews() {
  const from = $("#dateFrom").value, to = $("#dateTo").value, length = $("#lengthFilter").value;
  return state.previews.filter(item => {
    if (from && (!item.date || item.date < from)) return false;
    if (to && (!item.date || item.date > to)) return false;
    const s = item.duration;
    if (!length) return true;
    if (!s) return false;
    return length === "short" ? s <= 60 : length === "medium" ? s > 60 && s <= 300 : s > 300;
  });
}
function resetBatch() {
  for (const el of $$("#batchFilters input,#batchFilters select")) el.value = "";
  $("#dateFrom").max = $("#dateTo").min = "";
  $("#batchFilters").inert = true;
  $("#pvFilter").setAttribute("aria-expanded","false");
}
function bindBatch() {
  $("#pvFilter").onclick = () => {
    const panel = $("#batchFilters");
    panel.inert = !panel.inert;
    $("#pvFilter").setAttribute("aria-expanded",String(!panel.inert));
  };
  $("#batchFilters").onchange = () => {
    $("#dateFrom").max = $("#dateTo").value;
    $("#dateTo").min = $("#dateFrom").value;
    const grid = $("#previews");
    const before = new Map(Array.from(grid.children,card=>[card,card.getBoundingClientRect()]));
    renderPreviews();
    if (!allowMotion.matches) return;
    // 只衔接相邻位置。跨越多行的结果就地出现，避免穿过整屏。
    for (const card of grid.children) {
      const now = card.getBoundingClientRect(), old = before.get(card);
      if (now.top >= innerHeight || now.bottom < 0) continue;
      if (!old) { arrive(card); continue; }
      const dx = old.left - now.left, dy = old.top - now.top;
      if (!dx && !dy) continue;
      if (Math.abs(dx) > now.width*1.25 || Math.abs(dy) > now.height*1.25) arrive(card);
      else tween(card,{transform:`translate(${dx}px,${dy}px)`},{transform:"none"},215);
    }
  };
  $("#batchReset").onclick = () => {
    resetBatch();
    $("#batchFilters").onchange();
    $("#pvFilter").focus();
  };
}
function selectable() {
  return visiblePreviews().filter(eligible);
}
function syncPvButtons() {
  const pending = selectable();
  const n = pending.filter(it => it.selected).length;
  const count = visiblePreviews().length;
  const filter = $("#pvFilter");
  filter.hidden = state.parsing || state.previews.length < 2;
  filter.classList.toggle("on", !!($("#dateFrom").value || $("#dateTo").value || $("#lengthFilter").value));
  $("#pvCount").textContent = count === state.previews.length ? count : count+"/"+state.previews.length;
  $("#pvCount").hidden = state.previews.length < 2;
  const select = $("#pvSelect");
  select.hidden = pending.length < 2;
  $("span",select).textContent = select.title = n === pending.length ? "取消全选" : "全选";
  select.setAttribute("aria-label", select.title);
  const dl = $("#pvDownload");
  dl.hidden = pending.length < 2;
  dl.disabled = !n || state.parsing;
  const all = n > 0 && n === state.previews.length;
  $("span",dl).textContent = all ? "全部下载" : n ? `下载 ${n} 项` : "下载所选";
  dl.setAttribute("aria-label", all ? "全部下载" : `下载所选 ${n} 项`);
  $("#pvClear").hidden = state.parsing;
  for (const node of $$("[data-select]")) {
    const item = state.previews.find(it=>it.token === node.dataset.select);
    if (!item) continue;
    node.parentElement.hidden = !eligible(item) || pending.length < 2;
    node.checked = item.selected && eligible(item);
  }
}

function cardFooter(item) {
  const {token, task} = item;
  const title = escapeHtml(item.title);
  let action;
  if (task?.path || (item.downloaded && item.path)) {
    const path = task?.path || item.path;
    action = `<button class="pv-dl done" data-folder="${escapeHtml(path)}" title="已下载，在文件夹中显示" aria-label="已下载，定位 ${title}">${icon("folder-open")}<span>已下载</span></button>`;
  } else if (task && ["failed","canceled"].includes(task.state)) {
    const error = escapeHtml(task.error || (task.state === "canceled" ? "已取消" : "下载失败"));
    action = `<small class="clip err" title="${error}">${error}</small>
      <button class="pv-dl retry" data-retry="${task.jobId}" data-index="${task.index}" title="重试" aria-label="重试 ${title}" ${task.active ? "disabled" : ""}>${icon("arrow-clockwise")}<span>重试</span></button>`;
  } else if (task || state.sending.has(token)) {
    const label = task?.paused ? "已暂停" : task?.progress ? task.progress + "%" : (ITEM_TEXT[task?.state] || "排队中");
    const waiting = !task?.paused && !task?.progress && task?.state !== "downloading";
    action = `<span class="pv-status">${waiting ? icon("circle-notch","spin") : ""}${label}</span>`;
  } else {
    action = `<button class="pv-dl" data-dl="${token}" title="下载" aria-label="下载 ${title}">${icon("download-simple-bold")}<span>下载</span></button>`;
  }
  return `<div class="pv-foot">${action}</div>`;
}

function coverInfo(item) {
  const duration = item.kind === "images" ? item.count + " 张" : fmtDuration(item.duration);
  const size = (item.task?.path || item.downloaded) && fmtBytes(item.task?.size || item.size);
  const resolution = item.width && item.height ? `${item.width} × ${item.height}` : "";
  const detail = size || resolution;
  return `<span class="pv-count">${detail ? `<span class="spec">${escapeHtml(detail)}${duration ? " · " : ""}</span>` : ""}${duration ? `<span>${escapeHtml(duration)}</span>` : ""}</span>`;
}

function localThumbnail(key) {
  return `<img loading="lazy" data-local alt="" src="/api/history/thumb?id=${encodeURIComponent(key)}">`;
}

function previewCover(item) {
  // 保留解析时的封面，只有封面缺失或加载失败时才从下载文件取帧。
  if (item.cover && !item.coverFailed) {
    return `<img loading="lazy" data-cover="${item.token}" src="/api/thumb?u=${encodeURIComponent(item.cover)}" alt="">`;
  }
  const saved = item.task?.history_key || item.history_key;
  return saved && !item.audio ? localThumbnail(saved) : "";
}

function coverAction(item) {
  if (!item.cover || item.coverFailed || !["audio","video"].includes(item.kind)) return "";
  const label = item.coverPath ? "定位封面" : "保存封面";
  return `<button class="pv-cover" data-save-cover="${item.token}" title="${label}" aria-label="${label} ${escapeHtml(item.title)}" ${item.savingCover ? "disabled" : ""}>
    ${item.savingCover ? icon("circle-notch","spin") : icon(item.coverPath ? "folder-open" : "file-image")}<span>${item.savingCover ? "保存中" : item.coverPath ? "已保存" : "存封面"}</span></button>`;
}

async function saveCover(token) {
  const item = state.previews.find(it=>it.token===token);
  if (!item || item.savingCover) return;
  if (item.coverPath) return openFolder(item.coverPath);
  const paint = () => {
    const btn = $(`[data-save-cover="${token}"]`);
    if (btn) {
      const focused = document.activeElement === btn;
      btn.outerHTML = coverAction(item);
      if (focused) $(`[data-save-cover="${token}"]`)?.focus({preventScroll:true});
    }
  };
  item.savingCover = true;
  paint();
  try {
    const result = await api("/api/cover",{method:"POST",body:JSON.stringify({
      url:item.cover,title:item.title,author:item.author
    })});
    item.coverPath = result.path;
    toast("封面已保存到「图片」");
    refreshStatus();
    if (state.library) loadLibrary();
  } catch (error) { toast(error.message,"error"); }
  finally { item.savingCover = false; paint(); }
}

function previewCard(item) {
  const title = escapeHtml(item.title);
  const gallery = item.thumbs?.length;
  const thumb = gallery ? "button" : "div";
  const attrs = gallery ? `data-gallery="${item.token}" aria-label="预览 ${title}"` : "";
  const kind = ({audio:"music-notes",image:"image",images:"images",video:"film-strip"})[item.kind] || "film-strip";
  const detail = [item.platform, item.author].filter(Boolean).map(escapeHtml).join(" · ");
  const downloading = item.task?.state === "downloading";
  return `<article class="pv" data-card="${item.token}">
    <${thumb} class="pv-thumb media-${item.kind}" ${attrs}>
      ${icon(kind)}${previewCover(item)}
      ${item.kind === "video" ? `<button class="open-video" data-video="${item.token}" aria-label="播放 ${title}"><span>${icon("play-fill")}</span></button>` : ""}
      ${item.audio ? `<button class="pv-play" data-play="${item.token}" aria-pressed="false" aria-label="试听 ${title}"><span>${icon("play-fill")}试听</span></button>` : ""}
      ${coverAction(item)}${coverInfo(item)}
    </${thumb}>
    <label class="pv-select" hidden><input type="checkbox" aria-label="选择 ${title}" data-select="${item.token}"><span>${icon("check-bold")}</span></label>
    <div class="pv-body">
      <b class="pv-title" title="${title}">${title}</b>
      <div class="pv-meta"><span class="clip" title="${detail}">${detail}</span>${item.date ? `<time>${escapeHtml(item.date)}</time>` : ""}</div>
    </div>
    ${cardFooter(item)}
    ${downloading ? progressBar(item.task.progress, !item.task.progress && !item.task.paused) : ""}
  </article>`;
}

function renderPreviews() {
  state.previews.sort((a,b) => (a.index || 0) - (b.index || 0));
  const visible = state.previews.length || state.pvErrors.length;
  const section = $("#previewSection");
  if (section.inert) {
    motions.get(section)?.cancel();
    motions.delete(section);
    section.inert = false;
  }
  $("#previews").classList.toggle("single", state.previews.length === 1);
  section.classList.toggle("hidden", !visible);
  const shown = visiblePreviews();
  const html = shown.map(previewCard).join("") ||
    (state.previews.length ? '<button class="tool reset-empty" id="emptyFilter">没有匹配的作品，重置筛选</button>' : "");
  updateRows($("#previews"),html,"card",patchCard);
  if ($("#emptyFilter")) $("#emptyFilter").onclick = () => $("#batchReset").click();
  renderErrorBlock();
  syncPvButtons();
  syncPlayButtons();
  renderJobs();
}

async function downloadTokens(items, opts = {}) {
  const list = items.filter(eligible);
  if (!list.length) return;
  list.forEach(it => state.sending.add(it.token));
  showView(false);
  renderPreviews();
  try {
    const job = await api("/api/download", {
      method:"POST",
      body:JSON.stringify({
        tokens:list.map(it => it.token),
        sources:Object.fromEntries(list.map(it => [it.token,it.url])),
      }),
    });
    list.forEach(it => { it.task = {state:"pending",jobId:job.id}; });
    if (opts.auto) state.autoJob = job.id;
    await refreshJobs();
    return job;
  } catch(err) {
    toast(err.message,"error");
  } finally {
    list.forEach(it => state.sending.delete(it.token));
    renderPreviews();
  }
}

function renderErrorBlock() {
  const errors = state.pvErrors;
  const urls = errors.filter(e => e.url);
  const tools = urls.length > 1 ?
    `<div class="cause"><span>${urls.length} 条未解析</span>${iconButton("copy","复制失败链接",'data-copy-failed')}<button class="retry" data-reparse="all">${icon("arrow-clockwise")}重试全部</button></div>` : "";
  $("#pvErrors").innerHTML = tools + errors.map((e, index) =>
    `<div class="cause">${icon("warning-circle")}<span>${escapeHtml(e.message)}
    ${e.url ? `<small class="clip" title="${escapeHtml(e.url)}">${escapeHtml(e.url)}</small>` : ""}</span>
    ${e.url ? iconButton("copy","复制链接",`data-copy-failed="${index}"`) +
    iconButton("arrow-clockwise","重新解析",`data-reparse="${index}"`,"retry") : ""}</div>`
  ).join("");
}

function arrive(node) {
  tween(node, {opacity:.35,transform:"translateY(5px)"}, {opacity:1,transform:"none"}, 185);
}

function showError(msg) {
  $("#inputError").textContent = msg;
  $("#inputError").classList.toggle("hidden", !msg);
  if (msg) arrive($("#inputError"));
}

const mediaKinds = {video:["视频","film-strip"], image:["图片","image"], audio:["音频","music-notes"]};
const sourceAliases = {bilibili:"哔哩哔哩",youtube:"油管",x:"推特 Twitter",instagram:"IG Ins",
  tiktok:"国际版抖音 vt.tiktok.com",facebook:"脸书",xhs:"红薯",netease:"网易云"};
const directFiles = [
  {label:"视频", kinds:["video"], example:"MP4 · MOV · WebM"},
  {label:"图片", kinds:["image"], example:"JPG · PNG · GIF · WebP · AVIF"},
  {label:"音频", kinds:["audio"], example:"MP3 · M4A · FLAC · WAV · OGG"},
];
const sampleLinks = [
  ["视频","https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4"],
  ["动图","https://upload.wikimedia.org/wikipedia/commons/2/2c/Rotating_earth_%28large%29.gif"],
  ["音频","https://interactive-examples.mdn.mozilla.net/media/cc0-audio/t-rex-roar.mp3"],
];
let guide, sourceFilter = "all";

async function loadSources() {
  try {
    const data = await api("/api/sources");
    guide = {...data, regex:new RegExp(data.pattern, "gi")};
    for (const site of guide.sites) sourceCodes.set(site.label,site.code);
    renderLinkCount($("#linkInput").value);
  } catch {
    guide = null;
  }
}

// 输入时只在本地计算数量和平台。短链跳转、媒体请求都等用户点击解析。
function renderLinkCount(text) {
  const box = $("#linkCount");
  box.classList.toggle("hidden", !text.trim());
  if (!text.trim()) return;
  const urls = new Set(), marks = new Set();
  for (let raw of text.match(guide?.regex || /https?:\/\/\S+/gi) || []) {
    while (raw && guide?.trailing.includes(raw.at(-1))) raw = raw.slice(0,-1);
    if (!raw.includes("/")) {
      raw = "https://www.bilibili.com/video/" + (/^bv/i.test(raw) ? "BV" : "av") + raw.slice(2);
    } else if (!/^https?:\/\//i.test(raw)) raw = "https://" + raw;
    raw = raw.replace(/^https?:/i,s=>s.toLowerCase());
    if (urls.has(raw)) continue;
    let url;
    try { url = new URL(raw); } catch { continue; }
    urls.add(raw);
    if (!guide || marks.size >= 4) continue;
    const source = guide.sites.find(s=>s.domains.some(d=>url.hostname===d || url.hostname.endsWith("."+d)));
    const ext = url.pathname.split(".").at(-1).toUpperCase();
    const file = directFiles.find(f=>f.example.toUpperCase().split(" · ").includes(ext));
    marks.add(source?.label || file?.label || "通用");
  }
  const limit = guide?.limit || 120;
  box.classList.toggle("warn", urls.size > limit);
  const count = state.parsing ? "" : `<span>${urls.size} / ${limit}</span>`;
  box.innerHTML = [...marks].map(platformMark).join("") + count;
}

function renderSources() {
  const query = $("#sourceQuery").value.trim().toLowerCase();
  const matches = s => {
    if (sourceFilter === "short" ? !s.short : sourceFilter !== "all" && !s.kinds.includes(sourceFilter)) return false;
    return [s.label,s.example,s.short,...(s.domains || []),s.code,sourceAliases[s.code],...s.kinds.map(k=>mediaKinds[k][0])]
      .join(" ").toLowerCase().includes(query);
  };
  const row = s => {
    const types = sourceFilter !== "all" || !s.code ? "" : s.kinds.map(k=>`<span role="img" title="${mediaKinds[k][0]}" aria-label="${mediaKinds[k][0]}">${icon(mediaKinds[k][1])}</span>`).join("");
    const detail = sourceFilter === "short" || (query && s.short?.includes(query))
      ? s.short : s.example;
    return `<li title="${escapeHtml([s.example,s.short].filter(Boolean).join(" · "))}">${platformMark(s.label)}<div><b>${escapeHtml(s.label)}</b>
      <small>${escapeHtml(detail)}</small></div>${s.note ? `<em>${escapeHtml(s.note)}</em>` : types}</li>`;
  };
  const sites = (guide?.sites || []).filter(matches);
  const groups = [
    ["作品链接", sites.filter(s=>!s.note)],
    ["文件直链", directFiles.filter(matches)],
    ["受平台限制", sites.filter(s=>s.note)],
  ];
  const list = $("#sourceList");
  list.innerHTML = groups.filter(([,items])=>items.length).map(([title,items])=>
    `<h4>${title}</h4><ul>${items.map(row).join("")}</ul>`).join("") ||
    '<p class="history-empty">未找到匹配的链接</p>';
  if (!guide) list.insertAdjacentHTML("afterbegin",'<p class="hint">平台列表暂时无法加载，请稍后重新打开</p>');
  list.parentElement.scrollTop = 0;
}

function bindSources() {
  const filters = $("#sourceFilters");
  const choices = {all:["全部"],...mediaKinds,short:["短链"]};
  filters.innerHTML = Object.entries(choices).map(([key,[text]])=>
    `<button data-source-filter="${key}" aria-pressed="${key==="all"}">${text}</button>`).join("");
  filters.onclick = e => {
    const button = e.target.closest("[data-source-filter]");
    if (!button) return;
    const previous = $("[aria-pressed=true]",filters);
    sourceFilter = button.dataset.sourceFilter;
    for (const b of filters.children) b.setAttribute("aria-pressed",String(b===button));
    renderSources();
    if (button !== previous && !$("#sourceGuide").classList.contains("hidden")) {
      enterList($("#sourceList"),button.offsetLeft > previous.offsetLeft ? 1 : -1);
    }
  };
  const examples = $("#sourceExamples");
  examples.innerHTML = "<span>填入示例</span>" + sampleLinks.map(([label],i)=>
    `<button class="ghost" data-sample="${i}" aria-label="填入${label}示例">${label}</button>`).join("");
  examples.onclick = e => {
    const button = e.target.closest("[data-sample]");
    if (!button || state.parsing) return;
    hideModal("#sourceGuide");
    appendText(sampleLinks[Number(button.dataset.sample)][1]);
  };
  $("#sourceQuery").oninput = renderSources;
  $("#openSources").onclick = async () => {
    $("#sourceQuery").value = "";
    for (const b of examples.querySelectorAll("button")) b.disabled = state.parsing;
    filters.firstElementChild.click();
    showModal("#sourceGuide");
    if (!guide) { await loadSources(); renderSources(); }
  };
  $$("[data-source-close]").forEach(el=>el.onclick=()=>hideModal("#sourceGuide"));
}

function updateInput() {
  const input = $("#linkInput");
  const filled = !!input.value.trim();
  $("#clearInput").classList.toggle("hidden", !filled || state.parsing);
  $("#pasteLink").classList.toggle("hidden", filled || state.parsing);
  $("#sources").classList.toggle("hidden", filled);
  renderLinkCount(input.value);
  input.style.height = "auto";
  const height = Math.min(224,Math.max(64,input.scrollHeight));
  input.parentElement.style.setProperty("--entry-height", height+"px");
  input.style.height = "";
  showError("");
}

async function startParse(retry = null) {
  if (state.parsing) {
    if (!retry) state.pvAbort?.abort();
    return;
  }
  const input = $("#linkInput");
  const text = retry ? retry.map(e=>e.url).join("\n") : input.value.trim();
  if (!text) { input.focus(); showError("粘贴链接后再解析"); return; }
  const controller = new AbortController();
  state.parsing = true;
  state.pvAbort = controller;
  resetBatch();
  input.readOnly = true;
  updateInput();
  const btn = $("#linkStart");
  const label = $("#parseLabel");
  btn.classList.add("busy");
  btn.title = "停止解析";
  btn.setAttribute("aria-label","停止解析");
  label.textContent = "解析中";
  $("#parseIcon").innerHTML = icon("stop-circle");
  const bar = $("#parseBar");
  bar.classList.remove("hidden");
  bar.classList.toggle("indeterminate", !!retry);
  $("i",bar).style.setProperty("--pct", 0);
  stopPlay();
  if (retry) state.pvErrors = state.pvErrors.filter(e=>!retry.includes(e));
  else {
    state.previews = [];
    state.pvErrors = [];
  }
  showView(false);
  collapseResults(false);
  renderPreviews();
  const placeholder = setTimeout(() => {
    if (retry || state.previews.length || state.pvErrors.length) return;
    $("#previewSection").classList.remove("hidden");
    $("#previews").innerHTML = '<div class="skeleton" role="status" aria-label="正在解析"></div>';
  }, 240);
  let truncated = false, complete = false, expanded = false, expected = 0, inputError = "";
  const fresh = [];
  const handle = line => {
    const event = JSON.parse(line);
    if (event.type !== "start") {
      clearTimeout(placeholder);
      $("#previews .skeleton")?.remove();
      bar.classList.remove("indeterminate");
    }
    if (event.type === "start") {
      truncated = event.truncated;
      expanded = event.expanded;
      expected = event.total;
      $("#previews").classList.toggle("single", expected + state.previews.length === 1);
    } else if (event.type === "item") {
      const item = event.item;
      if (retry) item.index = retry[item.index]?.index ?? state.previews.length;
      item.selected = true;
      fresh.push(item);
      state.previews.push(item);
      $("#previewSection").classList.remove("hidden");
      $("#previews").insertAdjacentHTML("beforeend",previewCard(item));
      if (fresh.length === 1) arrive($("#previews").lastElementChild);
      syncPvButtons();
    } else if (event.type === "error" && !event.error.url && !retry) {
      inputError = event.error.message;
    } else if (event.type === "error") {
      $("#previewSection").classList.remove("hidden");
      state.pvErrors.push({...event.error,index:retry?.[event.index]?.index ?? event.index});
      renderErrorBlock();
    }
    if (event.total) {
      if (event.total > 1) label.textContent = `${event.done || 0}/${event.total}`;
      $("i",bar).style.setProperty("--pct",(event.done || 0)/event.total);
      complete = event.done === expected;
    }
  };
  try {
    const res = await localFetch("/api/parse/stream",{
      method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({text}),signal:controller.signal,
    });
    if (res.status === 429) throw new Error("解析过于频繁，请稍后再试");
    if (!res.ok || !res.body) throw new Error("解析服务暂时不可用");
    const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const {value,done} = await reader.read();
      if (done) break;
      const lines = (buffer + value).split("\n");
      buffer = lines.pop();
      for (const line of lines) if (line.trim()) handle(line);
    }
    if (buffer.trim()) handle(buffer);
    if (expected && !complete) throw new Error("连接中断，保留了原链接");
  } catch(err) {
    complete = false;
    if (err.name !== "AbortError") inputError = err.message;
  } finally {
    clearTimeout(placeholder);
    state.parsing = false;
    state.pvAbort = null;
    input.readOnly = false;
    btn.classList.remove("busy");
    btn.removeAttribute("aria-label");
    btn.title = "解析 (⌘ / Ctrl + Enter)";
    label.textContent = "解析";
    $("#parseIcon").innerHTML = icon("arrow-right-bold");
    bar.classList.add("hidden");
    if (retry && !complete) {
      for (const e of retry) {
        if (![...fresh,...state.pvErrors].some(x=>x.url === e.url)) state.pvErrors.push(e);
      }
    }
    if (!retry && complete && fresh.length && !truncated) input.value = "";
    updateInput();
    if (truncated) showError("仅解析前 120 条，已保留原文，剩余链接请分批处理");
    else if (inputError) showError(inputError);
    renderPreviews();
    if (expanded && autoDownloadOn()) toast("已展开列表，请选择要下载的作品");
    if (complete && !expanded && !controller.signal.aborted && autoDownloadOn()) {
      const chosen = fresh.filter(it=>it.selected && eligible(it));
      if (chosen.length) await downloadTokens(chosen,{auto:true});
      else if (fresh.length && fresh.every(it=>it.downloaded)) toast("已下载过，可以直接定位文件");
    }
  }
}


/* ------------------------------------------------ 自动下载开关（记住选择） */
const AUTO_KEY = "vd-auto";

function autoDownloadOn() {
  const box = $("#autoDownload");
  return !!(box && box.checked);
}

function restoreAutoDownload() {
  let saved = null;
  try { saved = localStorage.getItem(AUTO_KEY); } catch (err) { /* 无痕模式读不到就算了 */ }
  const box = $("#autoDownload");
  if (box) box.checked = saved === "1";
}

function rememberAutoDownload(on) {
  try { localStorage.setItem(AUTO_KEY, on ? "1" : "0"); } catch (err) { /* 忽略 */ }
}

/* ---------------------------------------------------------- 解析历史 */
let clearTimeoutId;
function resetHistoryClear() {
  clearTimeout(clearTimeoutId);
  const btn = $("#historyClear");
  btn.innerHTML = icon("trash");
  btn.dataset.confirm = "";
  btn.setAttribute("aria-label", "清空解析历史");
}

let historyRequest = 0, historyResize;
async function openHistory() {
  const request = ++historyRequest;
  historyResize?.cancel();
  $("#historySearch").value = "";
  $("#historyClear").hidden = $(".history-search").hidden = true;
  state.history = [];
  resetHistoryClear();
  const list = $("#historyList");
  list.style.height = "";
  list.innerHTML = '<p class="history-empty">读取中…</p>';
  showModal("#history");
  try {
    const data = await api("/api/history/parse?limit=300");
    if (request !== historyRequest) return;
    replaceHistory(data.items || []);
    if (document.activeElement.matches("button[data-history-close]") && matchMedia("(hover:hover)").matches) {
      $("#historySearch").focus({preventScroll:true});
    }
  } catch (err) {
    if (request === historyRequest) list.innerHTML = `<p class="history-empty">${escapeHtml(err.message)}</p>`;
  }
}


function positionTabLine(switching = false) {
  const tabs = $(".tabs");
  const selected = $("button[aria-pressed=true]",tabs);
  if (!tabs.offsetWidth) return;
  const line = `translateX(${selected.offsetLeft}px) scaleX(${selected.offsetWidth/tabs.offsetWidth})`;
  if (line === tabs.style.getPropertyValue("--tab-line")) return;
  tabs.classList.toggle("switching",switching);
  tabs.style.setProperty("--tab-line",line);
}

function enterList(node, direction) {
  tween(node, {opacity:.55,transform:`translateX(${direction * 8}px)`}, {opacity:1,transform:"none"}, 190);
}

function showView(library, fromTab = false) {
  const switching = state.library !== library;
  const tabs = $(".tabs");
  const before = switching && fromTab ? tabs.getBoundingClientRect().top : null;
  state.library = library;
  $("#previewSection").hidden = library;
  $("#jobsTab").setAttribute("aria-pressed", String(!library));
  $("#libraryTab").setAttribute("aria-pressed", String(library));
  $("#queueView").classList.toggle("hidden",library);
  $("#libraryView").classList.toggle("hidden",!library);
  if (switching) {
    // 长列表消失时，保留用户刚点过的导航位置。
    if (before !== null) {
      window.scrollBy(0,tabs.getBoundingClientRect().top - Math.max(before,0));
      const delta = before - tabs.getBoundingClientRect().top;
      if (Math.abs(delta)>1) {
        tween($("#workspace"), {transform:`translateY(${Math.max(-80,Math.min(80,delta))}px)`}, {transform:"none"}, 210);
      }
    }
    positionTabLine(true);
    enterList($(library ? "#libraryView" : "#queueView"),library ? 1 : -1);
  }
  if (library) loadLibrary();
}

let libRequest = 0;
async function loadLibrary(append = false, direction = 0) {
  const seq = ++libRequest;
  const target = $("#libraryList");
  const offset = append ? target.children.length : 0;
  const params = new URLSearchParams({
    limit:50, offset, kind:state.filter, q:$("#librarySearch").value.trim(),
  });
  const more = $("#moreHistory");
  more.disabled = true;
  const delay = setTimeout(() => {
    if (seq !== libRequest || !state.library) return;
    if (append) pending(more,true);
    else if (!target.childElementCount || $(".history-empty",target)) {
      target.innerHTML = `<p class="history-empty" role="status">${icon("circle-notch","spin")} 读取中…</p>`;
    } else target.setAttribute("aria-busy","true");
  },240);
  try {
    const data = await api("/api/history?"+params);
    if (seq !== libRequest) return;
    if (!append) {
      $(".lib-head").hidden = !data.items.length && state.filter === "all" && !params.get("q") && !$("#librarySearch").value;
    }
    const rows = data.items.map(it => {
      const path = escapeHtml(it.path);
      const sym = {video:"file-video",image:"file-image",audio:"file-audio"}[it.media_type] || "files";
      const thumb = it.media_type === "audio" ? "" : localThumbnail(it.aweme_id);
      return `<article class="history-file">
        <span class="job-symbol ${it.media_type}">${icon(sym)}${thumb}</span>
        <div class="job-main">
          <b class="job-title" title="${path}">${escapeHtml(it.title || it.filename)}</b>
          <div class="job-sub">
            ${it.author && it.platform ? platformMark(it.platform) : ""}<span class="clip">${escapeHtml(it.author || it.platform)}</span>
            <span>${fmtBytes(it.size)}</span><span>${timeAgo(it.created_at)}</span>
          </div>
        </div>${folderButton(it.path, "定位 " + it.filename)}
      </article>`;
    }).join("");
    const waiting = $("[role=status]",target);
    if (append) target.insertAdjacentHTML("beforeend",rows);
    else target.innerHTML = rows || `<p class="history-empty">${params.get("q") || state.filter !== "all" ? "没有匹配的作品" : "暂无下载记录"}</p>`;
    if (direction && state.library) enterList(target,direction);
    else if (waiting && state.library) arrive(target);
    more.classList.toggle("hidden",!data.has_more);
  } catch (err) {
    if (seq !== libRequest) return;
    if ($(".history-file",target)) toast(err.message,"error");
    else target.innerHTML = `<p class="history-empty" role="alert">${escapeHtml(err.message)}</p>`;
  } finally {
    clearTimeout(delay);
    if (seq === libRequest) {
      target.removeAttribute("aria-busy");
      pending(more,false);
    }
  }
}

function debounce(fn) {
  let timer;
  return () => { clearTimeout(timer); timer = setTimeout(fn,180); };
}

// 高度和弹窗进出独立过渡，搜索时保留展开的高度。
function replaceHistory(items) {
  const panel = $(".history-panel");
  const from = panel.getBoundingClientRect().height;
  historyResize?.cancel();
  renderHistory(items);
  if (!allowMotion.matches || !from || document.hidden || !panel.animate) return;
  const to = panel.getBoundingClientRect().height;
  if (Math.abs(to - from) < 1 || getComputedStyle(panel).opacity === "0") return;
  historyResize = panel.animate([{height:from+"px"}, {height:to+"px"}],
    {duration:to > from ? 245 : 190, easing:"ease-in-out", id:"vp-motion"});
}

function renderHistory(items) {
  state.history = items;
  $("#historyClear").hidden = $(".history-search").hidden = !items.length;
  const query = $("#historySearch").value.trim().toLowerCase();
  const matches = items.filter(it=>[it.title,it.url,it.platform,it.author].join(" ").toLowerCase().includes(query));
  // 过滤时保持搜索框的位置，清空条件后恢复列表的自然高度。
  const list = $("#historyList");
  list.style.height = query ? list.style.height || `${list.scrollHeight}px` : "";
  list.innerHTML = matches.map(it=>`
    <button class="hist-row" data-url="${escapeHtml(it.url)}" title="重新解析 ${escapeHtml(it.title || it.url)}">
      ${platformMark(it.platform)}<b>${escapeHtml(it.title || it.url)}</b>
      <small>${timeAgo(it.parsed_at)}</small>
    </button>`).join("") || `<p class="history-empty">${query ? "没有匹配的记录" : "暂无解析记录"}</p>`;
}

let previousFocus;
function showModal(id) {
  previousFocus = document.activeElement;
  const node = $(id);
  node.classList.remove("hidden","leaving");
  node.inert = false;
  $(".app").inert = true;
  tween($(".modal-mask",node), {opacity:0}, {opacity:1}, 175);
  tween($(".modal-panel",node), {opacity:0,transform:"translateY(9px)"}, {opacity:1,transform:"none"}, 215);
  const body = $(".modal-body", node);
  if (body) body.scrollTop = 0;
  const search = $('input[type="search"]', node);
  const target = search?.getClientRects().length && matchMedia("(hover:hover)").matches ? search : $("button:not([hidden])", node);
  target?.focus({preventScroll:true});
}
function hideModal(id, cleanup) {
  const node = $(id);
  if (node.classList.contains("hidden")) return;
  node.classList.add("hidden","leaving");
  node.inert = true;
  $(".app").inert = false;
  previousFocus?.focus({preventScroll:true});
  tween($(".modal-mask",node), {opacity:1}, {opacity:0}, 135, null, "ease-in");
  tween($(".modal-panel",node), {opacity:1,transform:"none"}, {opacity:0,transform:"translateY(6px)"}, 135, () => {
    node.classList.remove("leaving");
    cleanup?.();
  }, "ease-in");
}

function appendText(text) {
  if (!text.trim() || state.parsing) return;
  const input = $("#linkInput");
  input.value = [input.value.trim(),text.trim()].filter(Boolean).join("\n");
  updateInput();
  input.focus();
  input.setSelectionRange(input.value.length,input.value.length);
  input.scrollTop = input.scrollHeight;
}

async function pasteLink() {
  if (state.parsing) return;
  try {
    const text = await navigator.clipboard.readText();
    if (text.trim()) appendText(text);
    else showError("剪贴板里没有文字");
  } catch {
    $("#linkInput").focus();
    showError("请在输入框中粘贴链接");
  }
}

function showExample() {
  const fields = {date:new Date().toLocaleDateString("sv-SE"), short:"海边的日落",title:"海边的日落与晚风",author:"小林",id:"12345"};
  const template = $("#cfgTemplate").value.trim() || "{date}_{short}";
  $("#nameExample").textContent = template.replace(/\{(\w+)\}/g,(match,key)=>Object.hasOwn(fields,key) ? fields[key] : match)+".mp4";
}

// 长列表只折叠屏幕内的一段。吸顶时先补偿页面缩短造成的滚动，保留正在看的内容。
function prepareResultFold(body) {
  const tools = $("#previewTools"), pinned = tools.getBoundingClientRect();
  const rect = body.getBoundingClientRect();
  const skipped = pinned.bottom - rect.top;
  if (skipped <= 1 && rect.bottom <= innerHeight) return;

  const room = document.documentElement.scrollHeight - innerHeight - rect.height - pinned.height;
  const top = Math.min(scrollY - skipped, Math.max(0,room));
  const content = body.firstElementChild;
  content.style.maxHeight = Math.max(0, Math.min(innerHeight,rect.bottom) - pinned.bottom)+"px";
  content.style.overflow = "hidden";
  if (skipped <= 1) return;
  content.scrollTop = skipped;
  window.scrollTo(0,top);
  return pinned.top - tools.getBoundingClientRect().top;
}

async function collapseResults(on) {
  const body = $("#resultBody"), content = body.firstElementChild;
  const dy = on && prepareResultFold(body);
  if (!on && content.style.maxHeight) {
    content.scrollTop = 0;
    content.style.maxHeight = Math.max(0,innerHeight - $("#previewTools").getBoundingClientRect().bottom)+"px";
  }
  $("#previewSection").classList.toggle("collapsed", on);
  body.inert = on;
  $("#batchFilters").inert = on || $("#pvFilter").getAttribute("aria-expanded") !== "true";
  $("#pvCollapse").setAttribute("aria-expanded", String(!on));
  $("#pvCollapse").title = on ? "展开结果" : "收起结果";
  if (!content.style.maxHeight) return;
  const folding = body.getAnimations();
  if (dy) tween($(".app"), {transform:`translateY(${dy}px)`}, {transform:"none"}, 230, null, "ease-in-out");
  if (!on) {
    await Promise.allSettled(folding.map(a=>a.finished));
    if (!body.inert) content.style.maxHeight = content.style.overflow = "";
  }
}

function bindAdvanced() {
  const details = $(".advanced");
  const fields = $(".fold",details);
  $("summary",details).onclick = async e => {
    e.preventDefault();
    if (!details.open) {
      fields.inert = true;
      details.open = true;
      fields.getBoundingClientRect(); // 先建立收起时的网格，再展开。
    }
    fields.inert = !fields.inert;
    await Promise.allSettled(fields.getAnimations().map(a=>a.finished));
    if (fields.inert) details.open = false;
    else if (details.open && !$("#settings").inert) {
      details.scrollIntoView({block:"nearest",behavior:allowMotion.matches ? "smooth" : "auto"});
    }
  };
}

function bindWorkspace() {
  bindAdvanced();
  $("#pvCollapse").onclick = () => collapseResults(!$("#previewSection").classList.contains("collapsed"));
  $("#linkInput").addEventListener("input",updateInput);
  $("#clearInput").onclick = () => { $("#linkInput").value = ""; updateInput(); $("#linkInput").focus(); };
  $("#pasteLink").onclick = $("#empty").onclick = pasteLink;
  $("#modePill").onclick = openSettings;
  $("#cfgTemplate").oninput = showExample;
  $("#removeCookie").onclick = () => {
    $("#cfgCookie").value = "";
    state.clearCookie = !state.clearCookie;
    $("#cookieState").textContent = state.clearCookie ? "保存后移除" : "已设置";
    $("#removeCookie").innerHTML = state.clearCookie ? icon("arrow-counter-clockwise")+"撤销" : icon("trash")+"移除已保存的 Cookie";
  };
  $("#pasteLink").title = /Mac|iPhone|iPad/.test(navigator.platform) ? "粘贴 (⌘ V)" : "粘贴 (Ctrl + V)";
  $("#historySearch").oninput = () => renderHistory(state.history);
  positionTabLine();
  const tabSize = new ResizeObserver(()=>positionTabLine());
  for (const el of $$(".tabs, .tabs button")) tabSize.observe(el);
  $("#jobsTab").onclick = () => showView(false,true);
  $("#libraryTab").onclick = () => showView(true,true);
  $("#librarySearch").oninput = debounce(()=>loadLibrary());
  $("#moreHistory").onclick = () => loadLibrary(true);
  $("#filters").onclick = e => {
    const chosen = e.target.closest("[data-kind]");
    if (!chosen || chosen.dataset.kind === state.filter) return;
    const previous = $("#filters [aria-pressed=true]");
    state.filter = chosen.dataset.kind;
    $$("[data-kind]").forEach(btn=>btn.setAttribute("aria-pressed",String(btn === chosen)));
    loadLibrary(false,chosen.offsetLeft > previous.offsetLeft ? 1 : -1);
  };
  $("#pvSelect").onclick = () => {
    const list = selectable();
    const select = list.some(it=>!it.selected);
    list.forEach(it=>{it.selected=select;});
    syncPvButtons();
  };
  $("#previews").onchange = e => {
    const item = state.previews.find(it=>it.token === e.target.dataset.select);
    if (item) item.selected=e.target.checked;
    syncPvButtons();
  };
  $("#pvErrors").onclick = async e => {
    const btn = e.target.closest("button");
    if (!btn || state.parsing) return;
    const {reparse,copyFailed} = btn.dataset;
    const part = reparse ?? copyFailed;
    const list = part === "all" || !part ? state.pvErrors.filter(it=>it.url) : [state.pvErrors[Number(part)]];
    if (reparse != null) return startParse(list);
    try {
      await navigator.clipboard.writeText(list.map(it=>it.url).join("\n"));
      toast("链接已复制");
    } catch { toast("无法访问剪贴板","error"); }
  };
  document.addEventListener("click",e=>{
    const retry = e.target.closest("[data-retry]");
    if (retry) return retryJob(retry.dataset.retry,retry.dataset.index);
    const file = e.target.closest("[data-folder]");
    if (file) openFolder(file.dataset.folder);
  });
  document.addEventListener("paste", e=>{
    if ($(".app").inert || e.target.closest('input, textarea, [contenteditable]') || state.parsing) return;
    const text = e.clipboardData.getData("text/plain");
    if (text.trim()) { e.preventDefault(); appendText(text); }
  });
  const mask = $("#dropMask");
  document.addEventListener("dragover",e=>{
    if ($(".app").inert || state.parsing) return;
    e.preventDefault();
    mask.classList.remove("hidden");
  });
  document.addEventListener("dragleave",e=>{ if (!e.relatedTarget) mask.classList.add("hidden"); });
  document.addEventListener("drop", async e=>{
    e.preventDefault();
    mask.classList.add("hidden");
    if ($(".app").inert || state.parsing) return;
    const file = e.dataTransfer.files[0];
    if (file) {
      if (file.size > 1024*1024 || !/\.txt$/i.test(file.name)) return showError("支持链接或 1 MB 内的 TXT 文件");
      try { appendText(await file.text()); } catch { showError("无法读取文本文件"); }
    } else appendText(e.dataTransfer.getData("text/plain") || e.dataTransfer.getData("text/uri-list"));
  });
  document.addEventListener("error",e=>{
    const image = e.target;
    if (!image.matches?.(".pv-thumb img, .history-file img")) return;
    const item = image.dataset.cover && state.previews.find(it => it.token === image.dataset.cover);
    if (item) {
      item.coverFailed = true;
      image.parentElement.querySelector(".pv-cover")?.remove();
      image.outerHTML = previewCover(item);
    } else image.hidden = true;
  },true);
  document.addEventListener("keydown", e=>{
    const modal = $(".modal:not(.hidden)");
    if (modal && e.key === "Tab") {
      const nodes = $$("input,button,textarea,summary,a,select,video",modal).filter(n=>!n.disabled && n.getClientRects().length);
      const first=nodes[0], last=nodes.at(-1);
      if (e.shiftKey && document.activeElement===first) { e.preventDefault(); last?.focus(); }
      else if (!e.shiftKey && document.activeElement===last) { e.preventDefault(); first?.focus(); }
    }
  });
  updateInput();
}


function timeAgo(ts) {
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - (ts || 0)));
  if (sec < 60) return "刚刚";
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  if (sec < 86400 * 7) return `${Math.floor(sec / 86400)} 天前`;
  const d = new Date((ts || 0) * 1000);
  return `${d.getMonth() + 1}-${String(d.getDate()).padStart(2, "0")}`;
}

function closeHistory() {
  historyRequest++;
  hideModal("#history");
}

function fmtDuration(sec) {
  const total = Math.max(0, Math.round(sec || 0));
  if (!total) return "";
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}



/* 试听只留一个 <audio>，换一首就换源；播完自动复位按钮 */
let player = null;

function ensurePlayer() {
  if (player) return player;
  player = new Audio();
  player.preload = "none";
  // 挂进 DOM 但不显示：播放不受影响，出问题时也方便在控制台里看
  player.hidden = true;
  document.body.appendChild(player);
  player.addEventListener("ended", syncPlayButtons);
  player.addEventListener("pause", syncPlayButtons);
  player.addEventListener("play", syncPlayButtons);
  player.addEventListener("error", () => {
    if (player.hasAttribute("src")) toast("暂时无法试听，可下载后播放", "error");
    syncPlayButtons();
  });
  return player;
}

function togglePlay(token) {
  const item = (state.previews || []).find((it) => it.token === token);
  if (!item || !item.audio) return;
  const audio = ensurePlayer();
  const same = audio.dataset.token === token;
  if (same && !audio.paused) {
    audio.pause();
    return;
  }
  if (!same) {
    // 走本地代理：抖音 CDN 见到本页 Referer 就 403，而 <audio> 改不了它
    audio.src = `/api/audio?u=${encodeURIComponent(item.audio)}`;
    audio.dataset.token = token;
  }
  const res = audio.play();
  res?.catch(err => {
    if (err.name !== "AbortError" && !audio.error) toast("暂时无法试听，可下载后播放", "error");
  });
}

function syncPlayButtons() {
  const current = player && !player.paused && !player.error ? player.dataset.token : "";
  document.querySelectorAll("[data-play]").forEach((btn) => {
    const on = btn.dataset.play === current;
    if (btn.getAttribute("aria-pressed") === String(on)) return;
    $("span",btn).innerHTML = icon(on ? "pause-fill" : "play-fill") + (on ? "暂停" : "试听");
    btn.setAttribute("aria-pressed", String(on));
  });
}

function stopPlay() {
  if (!player) return;
  player.pause();
  player.removeAttribute("src");
  delete player.dataset.token;
  syncPlayButtons();
}



function clearPreviews() {
  // 正在解析时点清空，连那条流一起断掉，免得卡片又自己长回来
  if (state.pvAbort) {
    state.pvAbort.abort();
    state.pvAbort = null;
  }
  stopPlay();
  state.previews = [];
  state.pvErrors = [];
  showError("");
  const section = $("#previewSection");
  section.inert = true;
  tween(section, {opacity:1,transform:"none"}, {opacity:0,transform:"translateY(-6px)"}, 125, () => {
    renderPreviews();
    tween($("#workspace"), {transform:"translateY(32px)"}, {transform:"none"}, 215);
  }, "ease-in");
}

async function startCollect(kind) {
  if (!(state.status && state.status.logged_in)) {
    return login();
  }
  const input = $("#collectLimit");
  const cap = safeMode() ? 100 : 300;
  const asked = Math.max(1, parseInt(input.value, 10) || 50);
  const limit = Math.min(cap, asked);
  input.value = limit;
  if (limit !== asked) toast(`当前单次最多 ${cap} 条，已调整为 ${limit}`);
  const btn = document.querySelector(`[data-start="${kind}"]`);
  const original = btn.innerHTML;
  btn.disabled = true;
  btn.textContent = "抓取中…";
  try {
    await api("/api/jobs/collect", { method: "POST", body: JSON.stringify({ kind, limit }) });
    closeCollect();
    showView(false);
    toast("已开始抓取，浏览器将自动滚动");
    await refreshJobs();
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.innerHTML = original;
  }
}

async function login() {
  const button = $("[data-login]");
  if (button.disabled) return;
  pending(button,true);
  try {
    await api("/api/login", { method: "POST", body: "{}" });
    state.loginSeen = false;
    toast("请在弹出的 Chrome 窗口里扫码登录");
    await refreshJobs();
  } catch (err) {
    toast(err.message, "error");
  } finally { pending(button,false); }
}

async function cancelJob(id) {
  try {
    await api(`/api/jobs/${id}/cancel`, { method: "POST", body: "{}" });
    await refreshJobs();
  } catch (err) {
    toast(err.message, "error");
  }
}

async function openFolder(path) {
  try {
    await api("/api/open", { method: "POST", body: JSON.stringify({ path: path || "" }) });
  } catch (err) {
    toast(err.message, "error");
  }
}

function openDownloadDir() {
  return openFolder(state.status?.download_dir || "");
}

/* ------------------------------------------------------------ 设置 */
function openSettings() {
  const cfg = state.cfg || (state.status && state.status.config);
  if (!cfg) return;
  $("#cfgDir").value = cfg.download_dir || "";
  $("#cfgConcurrency").value = cfg.concurrency || 3;
  $("#cfgCooldown").value = cfg.cooldown_seconds != null ? cfg.cooldown_seconds : 30;
  $("#cfgTemplate").value = cfg.filename_template || "{date}_{short}";
  $("#cfgSafe").checked = !!cfg.safe_mode;
  $("#cfgCookies").checked = cfg.use_browser_cookies === true;
  $("#cfgHeadless").checked = !cfg.headless;
  $("#cfgImages").checked = !!cfg.download_images;
  $("#cfgMeta").checked = !!cfg.save_metadata;
  $("#cfgClipboard").checked = watchClipboard();
  $("#cfgSkip").checked = !!cfg.skip_downloaded;
  $("#cfgCookie").value = "";
  state.clearCookie = false;
  $("#removeCookie").hidden = !cfg.cookie_set;
  $("#removeCookie").innerHTML = icon("trash")+"移除已保存的 Cookie";
  $("#cookieState").textContent = cfg.cookie_set ? "已设置" : "未设置";
  $("#settings details").open = false;
  showExample();
  const hint = $("#cookieHint");
  const note = state.status && state.status.cookies_note;
  const usable = !state.status || state.status.cookies_usable !== false;
  hint.textContent = usable ? "" : note || "浏览器 Cookie 当前不可用";
  hint.classList.toggle("hidden", usable);
  showModal("#settings");
}

function closeSettings() {
  $("#cfgCookie").value = "";
  hideModal("#settings");
}

async function pickDir() {
  const btn = $("#cfgPick");
  if (btn.disabled) return;
  const original = btn.innerHTML;
  btn.disabled = true;
  btn.textContent = "选择中…";
  try {
    const res = await api("/api/pick-folder", { method: "POST" });
    if (!res || !res.path) return;  // 用户取消，保持原样
    $("#cfgDir").value = res.path;
    // 选完立刻落盘：不用再点保存，避免「选完忘了存」
    state.cfg = await api("/api/config", {
      method: "POST",
      body: JSON.stringify({ download_dir: res.path }),
    });
    $("#cfgDir").value = state.cfg.download_dir;
    toast("下载目录已保存");
    await refreshStatus();
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.innerHTML = original;
  }
}

async function saveSettings() {
  const button = $("#cfgSave");
  if (button.disabled) return;
  for (const field of $$("#settings input[type=number]")) if (!field.reportValidity()) return;
  const payload = {
    download_dir: $("#cfgDir").value.trim(),
    concurrency: parseInt($("#cfgConcurrency").value, 10) || 3,
    cooldown_seconds: parseInt($("#cfgCooldown").value, 10) || 0,
    filename_template: $("#cfgTemplate").value.trim() || "{date}_{short}",
    safe_mode: $("#cfgSafe").checked,
    use_browser_cookies: $("#cfgCookies").checked,
    headless: !$("#cfgHeadless").checked,
    download_images: $("#cfgImages").checked,
    save_metadata: $("#cfgMeta").checked,
    skip_downloaded: $("#cfgSkip").checked,
    ...($("#cfgCookie").value.trim() || state.clearCookie ? {cookie:$("#cfgCookie").value.trim()} : {}),
  };
  pending(button,true);
  try {
    state.cfg = await api("/api/config", { method: "POST", body: JSON.stringify(payload) });
    try { localStorage.setItem("vd-clipboard", $("#cfgClipboard").checked ? "1" : "0"); } catch {}
    closeSettings();
    toast("设置已保存");
    await refreshStatus();
  } catch (err) {
    toast(err.message, "error");
  } finally { pending(button,false); }
}

/* ------------------------------------------------------------ 事件绑定 */
function bind() {
  bindBatch();
  bindMedia();
  bindSources();
  bindWorkspace();
  $("#linkStart").addEventListener("click", () => startParse());
  $("#pvDownload").addEventListener("click", () => downloadTokens(selectable().filter(it=>it.selected)));
  $("#pvClear").addEventListener("click", clearPreviews);
  $("#previews").addEventListener("click", (event) => {
    const cover = event.target.closest("[data-save-cover]");
    if (cover) return saveCover(cover.dataset.saveCover);
    const video = event.target.closest("[data-video]");
    if (video) return openVideo(video.dataset.video);
    const play = event.target.closest("[data-play]");
    if (play) {
      togglePlay(play.dataset.play);
      return;
    }
    const gallery = event.target.closest("[data-gallery]");
    if (gallery) {
      openGallery(gallery.dataset.gallery);
      return;
    }
    const btn = event.target.closest("[data-dl]");
    if (!btn) return;
    const item = (state.previews || []).find((it) => it.token === btn.dataset.dl);
    if (item) downloadTokens([item]);
  });
  $$("[data-gallery-close]").forEach((el) => el.addEventListener("click", closeGallery));
  $("#autoDownload").addEventListener("change", (event) => rememberAutoDownload(event.target.checked));
  $("#historyOpen").addEventListener("click", openHistory);
  $$("[data-history-close]").forEach((el) => el.addEventListener("click", closeHistory));
  $("#historyClear").addEventListener("click", async () => {
    const btn = $("#historyClear");
    if (!btn.dataset.confirm) {
      btn.dataset.confirm = "1";
      btn.textContent = "确认清空";
      btn.setAttribute("aria-label", "确认清空解析历史");
      clearTimeoutId = setTimeout(resetHistoryClear, 3500);
      return;
    }
    resetHistoryClear();
    const request = historyRequest;
    try {
      const res = await api("/api/history/parse/clear", { method: "POST", body: "{}" });
      if (request !== historyRequest) return;
      $("#historySearch").value = "";
      replaceHistory([]);
      $("button[data-history-close]").focus({preventScroll:true});
      if (res.cleared) toast(`已清空 ${res.cleared} 条解析记录`);
    } catch (err) {
      toast(err.message, "error");
    }
  });
  // 点历史里的一条：把链接填回输入框，关掉弹窗，直接重新解析
  $("#historyList").addEventListener("click", (event) => {
    const row = event.target.closest("[data-url]");
    if (!row) return;
    if (state.parsing) return toast("请先停止当前解析");
    $("#linkInput").value = row.dataset.url;
    closeHistory();
    $("#linkInput").scrollIntoView({ behavior: allowMotion.matches ? "smooth" : "auto", block: "nearest" });
    startParse();
  });
  $("#collectOpen").addEventListener("click", openCollect);
  $$("[data-collect-close]").forEach((el) => el.addEventListener("click", closeCollect));
  $$("[data-start]").forEach((btn) => btn.addEventListener("click", () => startCollect(btn.dataset.start)));
  $$("[data-login]").forEach((btn) => btn.addEventListener("click", login));
  $("#settingsBtn").addEventListener("click", openSettings);
  $("#themeBtn").addEventListener("click", toggleTheme);
  $("#cfgPick").addEventListener("click", pickDir);
  $("#cfgSave").addEventListener("click", saveSettings);
  $("#openFolder").addEventListener("click", openDownloadDir);
  $$("[data-close]").forEach((el) => el.addEventListener("click", closeSettings));
  $$("[data-open-dir]").forEach((btn) => btn.addEventListener("click", () => openDownloadDir()));

  $("#linkInput").addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      startParse();
    }
  });

  $("#jobs").addEventListener("click", (event) => {
    const control = event.target.closest("[data-pause],[data-dismiss]");
    if (control) {
      const {pause, dismiss} = control.dataset;
      const job = state.jobs.find(j => j.id === (pause || dismiss));
      if (!job) return;
      control.disabled = true;
      api("/api/jobs/"+job.id+(pause ? "/pause?paused="+!job.paused : ""), {method:pause ? "POST" : "DELETE"})
        .then(()=>{ if (dismiss) {
          state.previews.forEach(it=>{ if (it.task?.jobId === dismiss && !it.task.path) delete it.task; });
          renderPreviews();
        } return refreshJobs(); })
        .catch(err=>toast(err.message,"error")).finally(()=>control.disabled=false);
      return;
    }
    const expand = event.target.closest("[data-expand]");
    if (expand) {
      const id = expand.dataset.expand;
      const details = $(".job-details", expand.closest(".job"));
      const open = details.inert;
      if (open) {
        state.expanded.add(id);
        details.firstElementChild.innerHTML = renderItems(state.jobs.find(j=>j.id===id));
      } else state.expanded.delete(id);
      details.inert = !open;
      expand.title = open ? "收起明细" : "展开明细";
      expand.setAttribute("aria-label",expand.title);
      expand.setAttribute("aria-expanded",String(open));
      return;
    }
    const cancel = event.target.closest("[data-cancel]");
    if (cancel) {
      cancelJob(cancel.dataset.cancel);
      return;
    }
  });

  const dismiss = {viewer:closeVideo, gallery:closeGallery, settings:closeSettings,
    collect:closeCollect, history:closeHistory, sourceGuide:()=>hideModal("#sourceGuide")};
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.isComposing || document.fullscreenElement || $("#movie").webkitDisplayingFullscreen) return;
    const dialog = $(".modal:not(.hidden)");
    if (dialog) dismiss[dialog.id]?.();
  }, true);

  // 没手动选过主题时，跟随系统在深浅之间切换
  if (window.matchMedia) {
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const follow = (event) => {
      if (!savedTheme()) applyTheme(event.matches ? "dark" : "light", false);
    };
    if (media.addEventListener) media.addEventListener("change", follow);
    else if (media.addListener) media.addListener(follow);
  }
}

/* ------------------------------------------------------------ 启动 */
async function pollJobs() {
  await refreshJobs();
  // 有任务在跑就 1.2 秒一刷，空闲时降到 4 秒，避免一直空转
  setTimeout(pollJobs, hasRunningJob() ? 1200 : 4000);
}

async function boot() {
  if (!accessKey) return locked();
  try {
    await api("/api/session", {method:"POST"});
  } catch (err) {
    $("#connBar").classList.remove("hidden");
    if (!$(".app").inert) setTimeout(boot, 3000);
    return;
  }
  applyTheme(currentTheme(), false);  // 同步按钮文案与无障碍状态
  bind();
  restoreAutoDownload();
  await Promise.all([loadSources(),refreshStatus()]);
  await refreshJobs();
  setTimeout(pollJobs, 1200);
  setInterval(refreshStatus, 6000);
}

boot();
