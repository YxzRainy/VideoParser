/* 预览共用原卡片。导出衍生文件时，原作品仍可下载。 */
async function exportItem(item, spec, button, close) {
  if (button.disabled || button.hasAttribute("aria-busy")) return;
  pending(button,true);
  try {
    await api("/api/download", {method:"POST", body:JSON.stringify({
      tokens:[item.token], export:spec
    })});
    if (button.closest(".modal").dataset.token === item.token) close();
    showView(false);
    toast("已加入下载任务");
    await refreshJobs();
  } catch (err) { toast(err.message,"error"); }
  finally { pending(button,false); }
}

function openGallery(token) {
  const item = state.previews.find(it => it.token === token);
  if (!item) return;
  const grid = $("#galleryGrid"), all = $("#galleryAll"), save = $("#gallerySave");
  $("#gallery").dataset.token = token;
  $("#galleryTitle").textContent = item.title;
  grid.innerHTML = item.thumbs.map((url,i) => {
    const src = "/api/thumb?u=" + encodeURIComponent(url);
    return `<div class="gal-cell">
      <button aria-label="选择第 ${i+1} 张" aria-pressed="false" data-photo="${i}">
        <img loading="lazy" src="${src}" alt=""><span class="gal-no">${i+1}</span>
        <span class="gal-check">${icon("check-bold")}</span>
      </button>
      <a href="${src}" target="_blank" rel="noreferrer" aria-label="查看大图 ${i+1}">${icon("arrows-out-simple")}</a>
    </div>`;
  }).join("");
  let touched = false;
  const cells = $$("[data-photo]",grid);
  const selected = () => cells.filter(el => el.ariaPressed === "true");
  const sync = () => {
    const n = selected().length;
    all.textContent = n === cells.length ? "取消全选" : "全选";
    const label = !touched || n === cells.length ? `下载全部 ${cells.length} 张` : n ? `下载 ${n} 张` : "下载所选";
    save.innerHTML = icon("download-simple-bold") + label;
    save.disabled = (!n && touched) || ((!n || n === cells.length) && !eligible(item));
  };
  grid.onclick = event => {
    const cell = event.target.closest("[data-photo]");
    if (cell) { touched = true; cell.ariaPressed = String(cell.ariaPressed !== "true"); sync(); }
  };
  all.onclick = () => {
    touched = true;
    const value = String(selected().length < cells.length);
    cells.forEach(el => el.ariaPressed = value);
    sync();
  };
  save.onclick = () => {
    const indices = selected().map(el => Number(el.dataset.photo));
    if (!indices.length || indices.length === cells.length) {
      closeGallery();
      downloadTokens([item]);
    } else exportItem(item, {action:"gallery", indices}, save, closeGallery);
  };
  sync();
  showModal("#gallery");
}

function closeGallery() {
  hideModal("#gallery", () => $("#galleryGrid").replaceChildren());
}

// Chromium 的原生视频控制条会吞掉键盘事件。全屏时把关闭请求留给浏览器。
let videoCloseWatcher;
function watchVideoClose() {
  videoCloseWatcher?.destroy();
  videoCloseWatcher = null;
  if (!window.CloseWatcher || document.fullscreenElement || $("#viewer").classList.contains("hidden")) return;
  videoCloseWatcher = new CloseWatcher();
  videoCloseWatcher.onclose = closeVideo;
}

function closeVideo() {
  if ($("#viewer").classList.contains("hidden")) return;
  const video = $("#movie");
  video.pause();
  stopSplitAudio();
  hideModal("#viewer", () => {
    video.removeAttribute("src");
    video.load();
  });
  watchVideoClose();
}

function openVideo(token) {
  const item = state.previews.find(it => it.token === token);
  if (!item) return;
  stopPlay();
  const video = $("#movie"), note = $("#screenNote"), save = $("#videoSave");
  $("#viewer").dataset.token = token;
  $("#videoTitle").textContent = item.title;
  // 元数据到达前按解析尺寸或封面的比例占位，避免工具栏从指针下方移走。
  const poster = $(`[data-card="${token}"] .pv-thumb img`);
  const ratio = item.width / item.height || poster?.naturalWidth / poster?.naturalHeight;
  video.style.aspectRatio = `auto ${Number.isFinite(ratio) && ratio > 0 ? ratio : 16/9}`;
  bindTrim(item, video, save);
  bindSubtitles(item);
  const saved = item.task?.path || item.path;
  save.disabled = !saved && !eligible(item);
  save.innerHTML = saved ? icon("folder-open")+"已下载" : icon("download-simple-bold")+"下载视频";
  save.onclick = () => {
    if (!$("#trimmer").inert) {
      return exportItem(item, {action:"clip",start:+$("#cutIn").value,end:+$("#cutOut").value}, save, closeVideo);
    }
    closeVideo();
    if (saved) openFolder(saved);
    else downloadTokens([item]);
  };
  $("#extractAudio").onclick = e => exportItem(item, {action:"audio"}, e.currentTarget, closeVideo);
  $("#captureFrame").disabled = true;
  $("#captureFrame").onclick = () => {
    const canvas = document.createElement("canvas");
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext("2d").drawImage(video,0,0);
    const a = document.createElement("a");
    a.download = (item.title || "画面").slice(0,36)+"_"+video.currentTime.toFixed(2)+".png";
    canvas.toBlob(blob => {
      if (!blob) return toast("未能保存画面","error");
      a.href = URL.createObjectURL(blob);
      a.click();
      setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    });
  };
  video.controls = true;
  note.innerHTML = icon("circle-notch","spin") + "正在加载…";
  video.onloadeddata = () => { note.textContent = ""; $("#captureFrame").disabled = false; };
  video.onerror = () => {
    stopSplitAudio();
    if (video.hasAttribute("src")) {
      video.controls = false;
      note.textContent = "暂时无法预览，可下载后播放";
    }
  };
  showModal("#viewer");
  watchVideoClose();
  const split = item.split && !saved;
  video.src = "/api/video/" + token + (split ? "?remote=true" : "");
  if (split) startSplitAudio(video,token);
  video.play().catch(()=>{ if (video.readyState) note.textContent = ""; });
}

function bindMedia() {
  window.addEventListener("focus", readClipboardLink);
  document.addEventListener("fullscreenchange", watchVideoClose);
  $$("[data-video-close]").forEach(el => el.onclick = closeVideo);
}

function bindTrim(item, video, save) {
  const panel = $("#trimmer"), button = $("#trim"), left = $("#cutIn"), right = $("#cutOut");
  const time = n => Math.floor(n/60)+":"+(n%60).toFixed(1).padStart(4,"0");
  panel.inert = true;
  button.disabled = true;
  button.setAttribute("aria-pressed","false");
  let duration = 0;
  function update() {
    const start = +left.value, end = +right.value;
    panel.style.setProperty("--from", 100*start/duration+"%");
    panel.style.setProperty("--to", 100*end/duration+"%");
    $("#timeIn").value = left.ariaValueText = time(start);
    $("#timeOut").value = right.ariaValueText = time(end);
    $("#timeLength").textContent = (end-start).toFixed(1)+" 秒";
  }
  function init(length) {
    if (!Number.isFinite(length) || length < .2 || !panel.inert) return;
    duration = Math.floor(length*10)/10;
    left.max = right.max = duration;
    left.value = 0;
    right.value = duration;
    button.disabled = false;
    update();
  }
  init(item.duration);
  video.onloadedmetadata = () => init(video.duration);
  button.onclick = () => {
    panel.inert = !panel.inert;
    button.setAttribute("aria-pressed",String(!panel.inert));
    const saved = item.task?.path || item.path;
    save.disabled = panel.inert && !saved && !eligible(item);
    save.innerHTML = panel.inert && saved ? icon("folder-open")+"已下载" :
      icon("download-simple-bold") + (panel.inert ? "下载视频" : "下载片段");
    if (!panel.inert) {
      video.pause();
      if (video.currentTime > 1 && video.currentTime < +right.value-.2 && +left.value === 0) left.value = video.currentTime;
      update();
    }
  };
  for (const input of [left,right]) {
    input.oninput = () => {
      video.pause();
      if (input === left) left.value = Math.min(+left.value,+right.value-.1);
      else right.value = Math.max(+right.value,+left.value+.1);
      update();
      if (video.readyState) video.currentTime = +input.value;
    };
  }
  video.onplay = () => {
    if (!panel.inert && (video.currentTime < +left.value || video.currentTime >= +right.value-.01))
      video.currentTime = +left.value;
  };
  video.ontimeupdate = () => {
    if (!panel.inert && !video.paused && video.currentTime >= +right.value) video.pause();
  };
}

function bindSubtitles(item) {
  const langs = item.subtitles || [], select = $("#subtitleLang");
  $("#subtitlePicker").hidden = !langs.length;
  select.replaceChildren(new Option("下载字幕",""));
  select.options[0].disabled = true;
  const names = new Intl.DisplayNames(["zh"],{type:"language"});
  for (const lang of langs) {
    let text = lang;
    try { text = names.of(lang) || lang; } catch {}
    select.add(new Option(text,lang));
  }
  select.onchange = async () => {
    const lang = select.value;
    select.value = "";
    try {
      const res = await localFetch("/api/subtitles/"+item.token+"/"+encodeURIComponent(lang));
      if (!res.ok) throw new Error("字幕下载失败，请重新解析");
      const a = document.createElement("a");
      a.href = URL.createObjectURL(await res.blob());
      a.download = (item.title || "字幕").slice(0,40)+"."+lang+".srt";
      a.click();
      setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    } catch (err) { toast(err.message,"error"); }
  };
}

function watchClipboard() {
  try { return localStorage.getItem("vd-clipboard") === "1"; }
  catch { return false; }
}

let lastClipboard = "";
async function readClipboardLink() {
  const free = () => watchClipboard() && !state.parsing && !$("#linkInput").value &&
    document.hasFocus() && !$(".modal:not(.hidden)");
  if (!free() || !guide) return;
  try {
    const text = await navigator.clipboard.readText();
    if (!free() || text.length > 65536) return;
    const links = [...new Set(text.match(guide.regex) || [])].join("\n");
    if (!links || links === lastClipboard) return;
    lastClipboard = links;
    $("#linkInput").value = links;
    updateInput();
  } catch { toast("无法读取剪贴板，可直接粘贴","error"); }
}

// 音画分离的直链按需缓冲，拖动、暂停和关闭时同步两条流。
let stopSplitAudio = () => {};
function startSplitAudio(video, token) {
  const audio = new Audio("/api/video/"+token+"?sound=true");
  const controller = new AbortController();
  const bind = (event,fn) => video.addEventListener(event,fn,{signal:controller.signal});
  const sync = () => {
    if (Math.abs(video.currentTime-audio.currentTime) > .25) audio.currentTime = video.currentTime;
  };
  const volume = () => { audio.muted = video.muted; audio.volume = video.volume; };
  const pause = () => audio.pause();
  const play = () => {
    if (video.paused || video.seeking) return;
    sync();
    audio.play().catch(err => {
      if (err.name !== "AbortError" && !controller.signal.aborted) toast("预览音轨暂不可用","error");
    });
  };
  bind("playing",play);
  bind("waiting",pause);
  bind("pause",pause);
  bind("seeking",pause);
  bind("seeked",play);
  bind("timeupdate",sync);
  bind("volumechange",volume);
  bind("ratechange",()=>{audio.playbackRate=video.playbackRate;});
  volume();
  stopSplitAudio = () => {
    controller.abort();
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    stopSplitAudio = () => {};
  };
}
