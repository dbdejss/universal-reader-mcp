// Universal Reader 浏览器桥接 - 后台 Service Worker
//
// 工作方式：
// 1. 与本机桥接服务保持 WebSocket 长连接；
// 2. 收到任务后，在用户自己的浏览器中新开标签页正常打开视频页面；
// 3. 读取页面 <video> 的真实播放地址（以及浏览器正常发出的媒体请求），
//    使用当前登录状态下载视频并上传给桥接服务；
// 4. 若页面出现验证码 / 登录墙，切到前台提醒用户本人处理，扩展不做任何自动破解。

const DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765";
const EXT_VERSION = chrome.runtime.getManifest().version;

let ws = null;
let keepAliveTimer = null;
let reconnectTimer = null;
let busy = false;

// ---------------- 配置与状态 ----------------

async function getConfig() {
  const { bridgeUrl, token } = await chrome.storage.local.get(["bridgeUrl", "token"]);
  return { bridgeUrl: (bridgeUrl || DEFAULT_BRIDGE_URL).replace(/\/+$/, ""), token: token || "" };
}

async function setStatus(patch) {
  const { status = {} } = await chrome.storage.local.get("status");
  await chrome.storage.local.set({ status: { ...status, ...patch, updatedAt: Date.now() } });
}

async function pushHistory(entry) {
  const { history = [] } = await chrome.storage.local.get("history");
  history.unshift({ ...entry, at: Date.now() });
  await chrome.storage.local.set({ history: history.slice(0, 10) });
}

// ---------------- WebSocket 连接 ----------------

let connecting = false;

async function connect() {
  // 防止安装/启动/定时器/顶层同时触发导致建立多条连接
  if (connecting) return;
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
  connecting = true;
  try {
    const { bridgeUrl, token } = await getConfig();
    if (!token) {
      await setStatus({ connected: false, message: "未设置令牌，请在扩展设置页填写 BRIDGE_TOKEN" });
      return;
    }
    const wsUrl = bridgeUrl.replace(/^http/, "ws") + "/ws/extension?token=" + encodeURIComponent(token);
    let socket;
    try {
      socket = new WebSocket(wsUrl);
    } catch (e) {
      await setStatus({ connected: false, message: "连接失败：" + e.message });
      scheduleReconnect();
      return;
    }
    ws = socket;

    // 以下处理函数只操作本条连接 socket，避免与新旧连接互相干扰
    socket.onopen = async () => {
      if (ws !== socket) {
        socket.close();
        return;
      }
      socket.send(JSON.stringify({ type: "hello", version: EXT_VERSION, user_agent: navigator.userAgent }));
      await setStatus({ connected: true, message: "已连接桥接服务" });
      clearInterval(keepAliveTimer);
      // 定期发送心跳，保持 MV3 Service Worker 与连接存活
      keepAliveTimer = setInterval(() => {
        if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "ping" }));
      }, 20000);
    };

    socket.onmessage = async (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }
      if (msg.type === "job") {
        handleJob(msg);
      }
    };

    socket.onclose = async (event) => {
      if (ws !== socket) return; // 已被新连接取代，忽略旧连接的关闭事件
      clearInterval(keepAliveTimer);
      ws = null;
      const reason = event.code === 4401 ? "令牌错误，请检查扩展设置" : "连接已断开，稍后自动重连";
      await setStatus({ connected: false, message: reason });
      if (event.code !== 4401) scheduleReconnect();
    };

    socket.onerror = () => {
      // onclose 会紧随其后触发，这里不重复处理
    };
  } finally {
    connecting = false;
  }
}

function scheduleReconnect() {
  clearTimeout(reconnectTimer);
  reconnectTimer = setTimeout(connect, 5000);
}

function send(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj));
}

function progress(jobId, message) {
  send({ type: "job_progress", job_id: jobId, message });
  setStatus({ message: "任务进行中：" + message });
}

// ---------------- 任务处理 ----------------

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function isUsableMediaUrl(u) {
  if (!u || !/^https?:\/\//.test(u)) return false;
  const lower = u.toLowerCase();
  // 过滤占位视频与纯音频轨
  if (lower.includes("uuu_265.mp4") || lower.includes("media-audio") || lower.includes("/audio/")) return false;
  return true;
}

// 注入到页面中执行：只读取页面上已有的信息，不做任何点击或交互
function inspectPage() {
  const srcs = [];
  document.querySelectorAll("video, video source").forEach((el) => {
    const s = el.currentSrc || el.src;
    if (s) srcs.push(s);
  });
  const video = document.querySelector("video");
  const text = (document.body && document.body.innerText) || "";
  const captchaHints = [
    document.querySelector("#captcha_container, .captcha_verify_container, [id*='captcha'], iframe[src*='captcha'], iframe[src*='verify']"),
    /请完成下列验证|拖动下方滑块|安全验证|请完成安全验证|向右滑动|captcha/i.test(text.slice(0, 3000)),
  ];
  const ogTitle = document.querySelector("meta[property='og:title']");
  const desc = document.querySelector("meta[name='description']");
  const authorEl = document.querySelector("[data-e2e='feed-video-nickname'], [data-e2e='video-author-name'], .author .name, .username");
  return {
    srcs,
    title: (ogTitle && ogTitle.content) || document.title || "",
    description: (desc && desc.content) || "",
    author: authorEl ? authorEl.textContent.trim() : "",
    duration: video && isFinite(video.duration) ? video.duration : null,
    pageUrl: location.href,
    captcha: captchaHints.some(Boolean),
  };
}

// 注入到页面主环境（world: MAIN）中执行：只读取页面上已有的标题、作者等信息
function extractMeta() {
  const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
  const result = { title: "", author: "", description: "", duration: null };

  // 当前页面对应的作品 ID（优先匹配它，避免误取页面里的推荐视频）
  const pageId =
    new URLSearchParams(location.search).get("modal_id") ||
    (location.pathname.match(/(\d{8,})/) || [])[1] ||
    (location.pathname.match(/\/(?:explore|discovery\/item)\/([0-9a-f]{16,})/) || [])[1] ||
    "";

  // 在页面自带的数据对象里深度查找作品信息（抖音 / 小红书等页面会把作品数据内嵌在页面中）
  const findWork = (obj, wantId, depth = 0, seen = new Set()) => {
    if (!obj || typeof obj !== "object" || depth > 9 || seen.has(obj)) return null;
    seen.add(obj);
    const id = obj.aweme_id ?? obj.awemeId ?? obj.noteId ?? obj.note_id;
    const text = obj.desc ?? obj.title ?? obj.description;
    if (id !== undefined && typeof text === "string" && text && (!wantId || String(id) === wantId)) return obj;
    for (const k of Object.keys(obj)) {
      let v;
      try {
        v = obj[k];
      } catch {
        continue;
      }
      const hit = findWork(v, wantId, depth + 1, seen);
      if (hit) return hit;
    }
    return null;
  };

  const sources = [];
  const renderData = document.getElementById("RENDER_DATA");
  if (renderData && renderData.textContent) {
    try {
      sources.push(JSON.parse(decodeURIComponent(renderData.textContent)));
    } catch {
      /* ignore */
    }
  }
  for (const key of ["_ROUTER_DATA", "__INITIAL_STATE__", "SSR_RENDER_DATA", "__NEXT_DATA__"]) {
    try {
      if (window[key]) sources.push(window[key]);
    } catch {
      /* ignore */
    }
  }

  for (const src of sources) {
    const work = (pageId && findWork(src, pageId)) || findWork(src, "");
    if (!work) continue;
    const author = work.authorInfo || work.author || work.user || {};
    result.title = clean(work.desc || work.title || "");
    result.description = clean(work.desc || work.description || "");
    result.author = clean(author.nickname || author.nickName || author.name || "");
    const v = work.video || {};
    const durMs = v.duration || work.duration;
    if (durMs) result.duration = durMs > 1000 ? durMs / 1000 : durMs;
    if (result.title) break;
  }

  // DOM 兜底
  if (!result.title) {
    const h1 = document.querySelector("[data-e2e='detail-video-info'] h1, [data-e2e='video-desc'], h1");
    const og = document.querySelector("meta[property='og:title']");
    result.title = clean((h1 && h1.textContent) || (og && og.content) || document.title).replace(/\s*-\s*抖音$/, "");
  }
  if (!result.author) {
    const firstText = (sel) => {
      for (const el of document.querySelectorAll(sel)) {
        const t = clean(el.textContent);
        if (t && t.length <= 40) return t;
      }
      return "";
    };
    result.author =
      firstText("[data-e2e='user-info'] [data-e2e='user-name']") ||
      firstText("[data-e2e='user-info'] a[href*='/user/']") ||
      firstText("[data-e2e='video-author-name'], [data-e2e='feed-video-nickname']") ||
      firstText(".author-wrapper .name, .author .name, .username");
  }
  if (!result.description) {
    const d = document.querySelector("meta[name='description']");
    result.description = clean(d && d.content);
  }
  if (!result.author) {
    // 抖音页面描述 / 标题中常带作者名：「…… - 作者于20261115发布在抖音」「…… - 作者 - 抖音」
    const m1 = result.description.match(/ - (.+?)于\d{8}发布在抖音/);
    const m2 = (document.title || "").match(/ - ([^-]{1,40}) - 抖音$/);
    result.author = clean((m1 && m1[1]) || (m2 && m2[1]) || "");
  }
  const video = document.querySelector("video");
  if (!result.duration && video && isFinite(video.duration)) result.duration = video.duration;
  return result;
}

async function collectMeta(tabId, fallbackInfo) {
  // 拿到播放地址时页面可能还没渲染完，最多再等约 8 秒，直到标题、作者、时长都拿到
  let meta = null;
  for (let i = 0; i < 10; i++) {
    try {
      const [res] = await chrome.scripting.executeScript({ target: { tabId }, world: "MAIN", func: extractMeta });
      meta = res && res.result;
    } catch {
      meta = null;
    }
    if (meta && meta.title && meta.author && meta.duration) break;
    await sleep(800);
  }
  meta = meta || {};
  return {
    title: meta.title || (fallbackInfo && fallbackInfo.title) || "",
    uploader: meta.author || (fallbackInfo && fallbackInfo.author) || "",
    description: meta.description || (fallbackInfo && fallbackInfo.description) || "",
    duration: meta.duration || (fallbackInfo && fallbackInfo.duration) || null,
  };
}

async function handleJob(job) {
  const { job_id: jobId, url, timeout_s: timeoutS = 150, max_size_mb: maxSizeMb = 100 } = job;
  if (busy) {
    send({ type: "job_error", job_id: jobId, error: "扩展正忙于上一条任务，请稍后再试" });
    return;
  }
  busy = true;
  const mediaUrls = new Set();
  let tabId = null;
  let listener = null;
  const deadline = Date.now() + (timeoutS - 10) * 1000;

  try {
    progress(jobId, "在浏览器中打开页面");
    const tab = await chrome.tabs.create({ url, active: false });
    tabId = tab.id;

    // 记录该标签页中浏览器正常发出的视频媒体请求（仅观察，不修改）
    listener = (details) => {
      if (details.tabId !== tabId) return;
      const ct = (details.responseHeaders || []).find((h) => h.name.toLowerCase() === "content-type");
      const ctVal = ct ? (ct.value || "").toLowerCase() : "";
      if (
        (details.type === "media" || ctVal.startsWith("video/") || /\.mp4(\?|$)/i.test(details.url)) &&
        isUsableMediaUrl(details.url)
      ) {
        mediaUrls.add(details.url);
      }
    };
    chrome.webRequest.onHeadersReceived.addListener(listener, { urls: ["<all_urls>"], tabId }, ["responseHeaders"]);

    let info = null;
    let candidate = null;
    let userPrompted = false;
    const promptAfter = Date.now() + 20000;

    while (Date.now() < deadline) {
      await sleep(1000);
      try {
        const [res] = await chrome.scripting.executeScript({ target: { tabId }, func: inspectPage });
        info = res && res.result;
      } catch {
        info = null; // 页面仍在跳转/加载
      }
      const fromDom = info ? info.srcs.filter(isUsableMediaUrl) : [];
      candidate = fromDom[0] || [...mediaUrls][0] || null;
      if (candidate) break;

      const needUser = (info && info.captcha) || Date.now() > promptAfter;
      if (needUser && !userPrompted) {
        userPrompted = true;
        await chrome.tabs.update(tabId, { active: true });
        const t = await chrome.tabs.get(tabId);
        await chrome.windows.update(t.windowId, { focused: true });
        chrome.notifications.create({
          type: "basic",
          iconUrl: "icon.png",
          title: "Universal Reader 需要你处理一下",
          message: "页面可能需要登录或验证，请在刚打开的标签页中完成，完成后会自动继续。",
        });
        progress(jobId, "页面需要登录或验证，已切到前台等待用户本人处理");
      }
    }

    if (!candidate) {
      const onlyBlob = info && info.srcs.some((s) => s.startsWith("blob:"));
      throw new Error(
        onlyBlob
          ? "该页面使用分片流（blob/MSE）播放，暂不支持直接获取完整视频"
          : "超时仍未在页面中发现视频播放地址（可能未登录、未完成验证或链接已失效）"
      );
    }

    progress(jobId, "已获取播放地址，读取标题与作者");
    const pageMeta = await collectMeta(tabId, info);

    progress(jobId, "开始下载视频");
    const blob = await downloadMedia(candidate, maxSizeMb);

    const meta = {
      id: extractId(info && info.pageUrl ? info.pageUrl : url),
      title: pageMeta.title,
      uploader: pageMeta.uploader,
      description: pageMeta.description,
      duration: pageMeta.duration,
      page_url: info ? info.pageUrl : url,
      source: "browser-bridge",
    };

    progress(jobId, `下载完成（${(blob.size / 1048576).toFixed(1)} MB），上传给桥接服务`);
    await uploadToBridge(jobId, blob, meta);
    await pushHistory({ url, ok: true, title: meta.title });
    await setStatus({ message: "最近一次任务成功：" + (meta.title || url) });
  } catch (e) {
    send({ type: "job_error", job_id: jobId, error: e.message || String(e) });
    await pushHistory({ url, ok: false, error: e.message || String(e) });
    await setStatus({ message: "最近一次任务失败：" + (e.message || e) });
  } finally {
    if (listener) chrome.webRequest.onHeadersReceived.removeListener(listener);
    if (tabId !== null) {
      try {
        await chrome.tabs.remove(tabId);
      } catch {
        /* 用户可能已手动关闭 */
      }
    }
    busy = false;
  }
}

function extractId(pageUrl) {
  try {
    const u = new URL(pageUrl);
    const parts = u.pathname.split("/").filter(Boolean);
    return parts[parts.length - 1] || "video";
  } catch {
    return "video";
  }
}

async function downloadMedia(mediaUrl, maxSizeMb) {
  const resp = await fetch(mediaUrl, { credentials: "include" });
  if (!resp.ok) throw new Error(`视频下载失败：HTTP ${resp.status}`);
  const len = Number(resp.headers.get("content-length") || 0);
  if (len && len > maxSizeMb * 1048576) {
    throw new Error(`视频体积 ${(len / 1048576).toFixed(1)} MB 超过上限 ${maxSizeMb} MB`);
  }
  const blob = await resp.blob();
  if (blob.size < 10240) throw new Error("下载到的文件过小，可能不是有效视频");
  if (blob.size > maxSizeMb * 1048576) throw new Error(`视频体积超过上限 ${maxSizeMb} MB`);
  return blob;
}

function b64Utf8(str) {
  const bytes = new TextEncoder().encode(str);
  let bin = "";
  bytes.forEach((b) => (bin += String.fromCharCode(b)));
  return btoa(bin);
}

async function uploadToBridge(jobId, blob, meta) {
  const { bridgeUrl, token } = await getConfig();
  const resp = await fetch(`${bridgeUrl}/api/extension/upload/${jobId}`, {
    method: "POST",
    headers: {
      Authorization: "Bearer " + token,
      "Content-Type": "video/mp4",
      "X-Meta": b64Utf8(JSON.stringify(meta)),
    },
    body: blob,
  });
  if (!resp.ok) {
    let detail = "";
    try {
      detail = (await resp.json()).error || "";
    } catch {
      /* ignore */
    }
    throw new Error(`上传到桥接服务失败：HTTP ${resp.status} ${detail}`);
  }
}

// ---------------- 生命周期 ----------------

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create("ensure-connection", { periodInMinutes: 1 });
  connect();
});

chrome.runtime.onStartup.addListener(() => {
  chrome.alarms.create("ensure-connection", { periodInMinutes: 1 });
  connect();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "ensure-connection") connect();
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === "reconnect") {
    if (ws) {
      try {
        ws.close();
      } catch {
        /* ignore */
      }
      ws = null;
    }
    connect().then(() => sendResponse({ ok: true }));
    return true;
  }
  return false;
});

connect();
