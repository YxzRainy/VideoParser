"use strict";
const $ = id => document.getElementById(id);
let config, user, file, action = "login", page = 0, challengeScript;
const widgets = {};
const BLOB_LIMIT = 48 * 1024 * 1024;
const size = n => n < 1048576 ? Math.ceil(n / 1024) + " KB" : +(n / 1048576).toFixed(1) + " MB";

async function api(path, data) {
  const options = {mode:"same-origin", redirect:"error", cache:"no-store"};
  if (data) Object.assign(options,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
  const r = await fetch("/api/"+path,options);
  const json = await r.json().catch(()=>({}));
  if (!r.ok) {
    if (r.status === 401 && user) {
      $("panel").close();
      account(null);
    }
    throw new Error(json.detail || "请求未完成，请稍后重试");
  }
  return json;
}

function note(text, bad=false) {
  $("message").textContent = text;
  $("message").classList.toggle("bad",bad);
}

function removeWidget(id) {
  if (widgets[id] !== undefined) {
    window.turnstile.remove(widgets[id]);
    delete widgets[id];
  }
  $(id).replaceChildren();
}

function widget(id, purpose) {
  removeWidget(id);
  if (config.preview) return;
  if (!challengeScript) challengeScript = new Promise((resolve,reject)=>{
    const s = document.createElement("script");
    s.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    s.onload = ()=>window.turnstile.ready(resolve);
    s.onerror = reject;
    document.head.append(s);
  });
  challengeScript.then(()=>{
    if ((id==="authCheck" && (!$("login").open || action!==purpose)) ||
        (id==="resolveCheck" && !user)) return;
    removeWidget(id);
    widgets[id] = window.turnstile.render("#"+id,{sitekey:config.site, action:purpose,
      size:"flexible",theme:"light",language:"zh-cn"});
  }).catch(()=>$(id).textContent="人机验证加载失败，请刷新页面");
}

function proof(id) {
  if (config.preview) return "";
  const response = widgets[id] !== undefined && window.turnstile.getResponse(widgets[id]);
  if (!response) throw new Error("请先完成人机验证");
  return response;
}

function reset(id) {
  if (widgets[id] !== undefined) window.turnstile.reset(widgets[id]);
}

function clearResult() {
  file = null;
  $("result").hidden = true;
  $("direct").removeAttribute("href");
  note("");
}

function account(value) {
  user = value;
  $("account").textContent = user ? user.name : "登录";
  $("account").disabled = Boolean(user);
  $("logout").hidden = !user;
  $("admin").hidden = !user?.admin;
  $("quota").textContent = user ? "今日剩余 "+Math.max(0,user.limit-user.used)+" 次" : "";
  $("submit").disabled = false;
  if (!user) {
    clearResult();
    removeWidget("resolveCheck");
  } else widget("resolveCheck","resolve");
}

function auth(mode) {
  action = mode;
  const login = mode==="login";
  $("heading").textContent = $("enter").textContent = login ? "登录" : "创建账号";
  $("switch").textContent = login ? "创建新账号" : "已有账号，去登录";
  $("switch").hidden = !config.registration;
  $("password").autocomplete = login ? "current-password" : "new-password";
  $("password").value = $("error").textContent = "";
  if (!$("login").open) $("login").showModal();
  widget("authCheck",mode);
  $("username").focus();
}

$("account").onclick = ()=>auth("login");
$("switch").onclick = ()=>auth(action==="login" ? "register" : "login");
document.querySelectorAll(".close").forEach(b=>b.onclick=()=>b.closest("dialog").close());
$("login").onclose = ()=>{
  $("password").value="";
  removeWidget("authCheck");
};
$("auth").onsubmit = async e=>{
  e.preventDefault();
  $("error").textContent="";
  $("enter").disabled=$("switch").disabled=true;
  try {
    const data = await api("auth/"+action,{name:$("username").value,password:$("password").value,proof:proof("authCheck")});
    $("login").close();
    account(data);
    $("url").focus();
    if ($("url").value) note("已登录，点击解析链接继续。");
  } catch(err) {
    $("error").textContent=err.message;
    reset("authCheck");
  } finally { $("enter").disabled=$("switch").disabled=false; }
};
$("logout").onclick = async ()=>{
  try { await api("logout",{}); location.reload(); } catch(err){note(err.message,true);}
};
$("url").oninput=()=>{
  $("clear").hidden=!$("url").value;
  clearResult();
};
$("clear").onclick=()=>{
  $("url").value="";
  $("url").oninput();
  $("url").focus();
};
$("paste").onclick=async ()=>{
  try {
    $("url").value=(await navigator.clipboard.readText()).slice(0,8192);
    $("url").oninput();
  } catch { note("请在输入框中手动粘贴链接。"); }
  $("url").focus();
};
$("url").onkeydown=e=>{
  if (e.key==="Enter" && (e.ctrlKey || e.metaKey) && !$("submit").disabled) $("composer").requestSubmit();
};

function sourceURL(raw) {
  const link = raw.match(/https?:\/\/[^\s，。；、【】“”"'<>]+/i)?.[0].replace(/[.,;!）]+$/,"");
  if (!link) {
    const bv=raw.trim().match(/^BV[a-zA-Z0-9]{10}$/);
    return bv ? "https://www.bilibili.com/video/"+bv[0]+"/" : "";
  }
  try {
    const u=new URL(link);
    if (u.protocol==="https:") return link;
    if (!u.username && !u.password && !u.port &&
        ["xhslink.com","xhslink.cn","v.douyin.com","b23.tv","youtu.be"].includes(u.hostname)) {
      return link.replace(/^http:/i,"https:");
    }
  } catch {}
  return "";
}

function showFile(data) {
    if (new URL(data.url).protocol!=="https:") throw new Error("来源地址无效");
    file = data;
    $("result").querySelector("h2").textContent=file.title;
    $("result").querySelector("p").textContent=new URL(file.url).hostname+" · "+size(file.size);
    $("result").querySelector(".type").textContent=file.ext.toUpperCase();
    $("direct").href=file.url;
    $("backup").hidden=!file.alternatives?.length;
    $("save").hidden=!window.showSaveFilePicker && file.size>BLOB_LIMIT;
    $("result").hidden=false;
    note($("save").hidden ? "打开原文件后，使用浏览器菜单保存。" : "已找到原文件。保存时浏览器会直连来源站。");
}

$("backup").onclick=()=>{
  if (!file?.alternatives?.length || $("save").disabled) return;
  const {alternatives,...current}=file;
  const [next,...rest]=alternatives;
  showFile({...next, alternatives:[...rest,current]});
  note("已切换至笔记提供的备用地址，请重新保存。");
};

$("readNote").onclick=()=>$("noteFile").click();
$("noteFile").onchange=async e=>{
  const selected=e.target.files[0];
  e.target.value="";
  if (!selected || $("submit").disabled || $("save").disabled) return;
  const raw=$("url").value;
  clearResult();
  try {
    if (!config || !selected.size || selected.size>8*1024*1024) throw new Error("请选择 8 MiB 以内的笔记网页。");
    const data=localNote(sourceURL(raw),await selected.text(),config.max);
    if (raw!==$("url").value || $("submit").disabled) return;
    showFile(data);
    note("已在本机读取笔记。保存时将直连小红书，地址过期或来源站禁止访问时无法下载。");
  } catch(err) {
    if (raw===$("url").value) note(err.message,true);
  }
};

$("composer").onsubmit=async e=>{
  e.preventDefault();
  if (!user) return auth("login");
  clearResult();
  const raw = $("url").value;
  const url = sourceURL(raw);
  if (!url) return note("请粘贴完整 HTTPS 链接、平台短链或 BV 号。",true);
  const current = user.id;
  $("submit").disabled=true;
  note("正在检查来源和文件大小…");
  try {
    const data = await api("resolve",{url,proof:proof("resolveCheck")});
    if (raw!==$("url").value || current!==user?.id) return;
    showFile(data);
  } catch(err) {
    if (raw===$("url").value) {
      note(err.message,true);
      if (/(^|\.)(bilibili\.com|b23\.tv|youtu\.be|youtube\.com|xiaohongshu\.com|xhslink\.(com|cn))$/.test(new URL(url).hostname)) {
        $("localOptions").open=true;
      }
    }
  }
  finally {
    reset("resolveCheck");
    $("submit").disabled=false;
    try {
      const data = await api("me");
      if (data.user && user && data.user.id===user.id) {
        user=data.user;
        $("quota").textContent="今日剩余 "+(user.limit-user.used)+" 次";
      } else if (!data.user) account(null);
    } catch {}
  }
};

$("copy").onclick=async ()=>{
  try {
    await navigator.clipboard.writeText(file.url);
    note("已复制，直链可能很快失效，请勿公开分享。");
  } catch { note("请右键或长按“打开原文件”复制地址。"); }
};
$("save").onclick=async ()=>{
  const data=file;
  const bar=$("result").querySelector("progress");
  const control = new AbortController();
  let out;
  $("save").disabled=true;
  try {
    const base = data.title.replace(/[\\/:*?"<>|\x00-\x1f\u202a-\u202e\u2066-\u2069]/g,"_")
      .replace(/\.[a-z0-9]{2,5}$/i,"").slice(0,90).trim() || "作品";
    const filename=base+"."+data.ext;
    // 小文件由浏览器创建本地下载，大文件通过写入流避免在内存里缓存完整文件。
    const handle=data.size>BLOB_LIMIT ? await showSaveFilePicker({suggestedName:filename}) : null;
    const chunks=[];
    const r=await fetch(data.url,{mode:"cors",credentials:"omit",referrerPolicy:"no-referrer",
                                  redirect:"error",signal:control.signal});
    if (r.status!==200 || !r.body || r.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase()!==data.mime)
      throw new Error();
    if (handle) out=await handle.createWritable();
    const reader=r.body.getReader();
    bar.max=data.size; bar.value=0; bar.hidden=false;
    let received=0;
    for (;;) {
      const {done,value}=await reader.read();
      if (done) break;
      received+=value.length;
      if (received>data.size) throw new Error();
      if (out) await out.write(value);
      else chunks.push(value);
      bar.value=received;
    }
    if (received!==data.size) throw new Error();
    if (out) {
      await out.close(); out=null;
      if (file===data) note("已保存到本机。");
    } else {
      const a=document.createElement("a");
      a.href=URL.createObjectURL(new Blob(chunks,{type:data.mime}));
      a.download=filename;
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(()=>URL.revokeObjectURL(a.href),60000);
      if (file===data) note("已交给浏览器下载，请在下载列表中查看。");
    }
  } catch(err) {
    control.abort();
    if (out) await out.abort().catch(()=>{});
    if (file===data && err.name!=="AbortError") note("未能保存。请点“打开原文件”尝试另存。若来源站拒绝访问，请重新解析或使用原站下载功能。",true);
  } finally {
    bar.hidden=true;
    $("save").disabled=false;
  }
};

async function dashboard(n) {
  try {
    $("adminError").textContent="";
    const data=await api("admin?page="+n);
    page=n;
    const s=data.events;
    $("stats").textContent="今日 UTC · 解析成功 "+(s.resolved||0)+"，不可用 "+(s.unavailable||0)+
      "，验证失败 "+((s.failed_login||0)+(s.challenge_failed||0))+"，限流 "+(s.limited||0)+"，超额 "+(s.quota||0);
    $("users").replaceChildren();
    for (const u of data.users) {
      const row=document.createElement("div");
      row.className="row";
      const label=document.createElement("span");
      label.textContent=u.name+" · 已用 "+u.used+" 次"+(u.banned ? " · 已停用" : "");
      const button=document.createElement("button");
      button.textContent=u.admin ? "管理员" : u.banned ? "解封" : "封禁";
      button.disabled=!!u.admin;
      button.onclick=async()=>{
        if (!confirm("确认"+button.textContent+" "+u.name+"？")) return;
        try {
          await api("admin/ban",{uid:u.id,banned:!u.banned});
          await dashboard(page);
        } catch(e) { $("adminError").textContent=e.message; }
      };
      row.append(label,button); $("users").append(row);
    }
    $("prev").disabled=!page; $("next").disabled=!data.more;
    if (!$("panel").open) $("panel").showModal();
  } catch(err) { note(err.message,true); }
}
$("admin").onclick=()=>dashboard(0);
$("next").onclick=()=>dashboard(page+1);
$("prev").onclick=()=>dashboard(page-1);
api("me").then(data=>{
  config=data;
  $("local").hidden=!data.preview;
  $("size").textContent=size(data.max);
  account(data.user);
}).catch(()=>note("服务尚未就绪，请刷新页面重试。",true));

// Treat user-selected HTML strictly as text. Never attach it to the document.
function localNote(link, html, limit) {
  const u=new URL(link || "https://invalid.invalid/");
  const id=u.pathname.match(/^\/(?:explore|discovery\/item|user\/profile\/[^/]+)\/([a-f0-9]{24})\/?$/)?.[1];
  if (!id || !["www.xiaohongshu.com","xiaohongshu.com"].includes(u.host) || u.username || u.password)
    throw new Error("先粘贴浏览器地址栏里的小红书笔记长链接。");
  const state=html.match(/window\.__INITIAL_STATE__\s*=\s*(\{[\s\S]*?\})\s*;?\s*<\/script>/i)?.[1];
  let note;
  try {
    const data=JSON.parse(state.replace(/"(?:[^"\\]|\\.)*"|\bundefined\b/g, v=>v==="undefined"?"null":v));
    note=data.note.noteDetailMap[id].note;
  } catch {}
  if (!note || note.noteId!==id) throw new Error("所选网页没有对应的笔记数据，请核对链接和文件。");
  if (note.allowDownload===false || note.allowDownload===0 || note.disableDownload) throw new Error("该笔记不允许下载。");
  if (![undefined,null,0,"0"].includes(note.video?.media?.video?.drmType))
    throw new Error("不支持受保护的视频。");
  const streams=note.video?.media?.stream;
  const choices=[];
  for (const codec of ["h264","h265","av1"]) {
    if (!Array.isArray(streams?.[codec])) continue;
    for (const item of streams[codec]) {
      if (!item || item.drm || item.has_drm || !Number.isSafeInteger(item.size) || item.size<=0 || item.size>limit) continue;
      for (const src of [item.masterUrl,...(Array.isArray(item.backupUrls)?item.backupUrls:[])]) {
        if (typeof src!=="string" || src.length>8192) continue;
        let media;
        try { media=new URL(src); } catch { continue; }
        if (!["http:","https:"].includes(media.protocol) || media.port || media.username || media.password ||
            !media.hostname.endsWith(".xhscdn.com")) continue;
        media.protocol="https:";
        if (choices.length<4 && !choices.some(f=>f.url===media.href)) {
          choices.push({url:media.href,size:item.size,mime:"video/mp4",ext:"mp4",
                        title:typeof note.title==="string" && note.title.trim()?note.title.slice(0,150):"小红书视频"});
        }
      }
    }
  }
  if (choices.length) return {...choices[0],alternatives:choices.slice(1)};
  throw new Error("网页中没有大小明确、可直存的单个视频。");
}
