// MYTOON Video & SRT Capture — MV3 Background Service Worker
// Passively observes subtitle (.vtt/.srt/.ass) and video (.m3u8/.mp4) requests on user's own Chrome tabs.

const BRIDGE_URL = "http://127.0.0.1:17891";

const AD_HINTS = [
  "velvetloom.", "aj2756.", "doubleclick.", "googlesyndication.", "smartfloralab.",
  "clickadu.", "exoclick.", "trafficjunky.", "juicyads.", "popads.", "tsyndicate.",
  "imasdk.", "2mdn.net", "vast", "preroll", "adserver", "analytics", "google-analytics"
];

// In-memory cache mirrored to chrome.storage.session
const tabData = new Map();
const pendingReqHeaders = new Map(); // requestId -> headers dict

function isAdUrl(url) {
  const low = (url || "").toLowerCase();
  return AD_HINTS.some((h) => low.includes(h));
}

function getOrCreateTab(tabId) {
  if (!tabData.has(tabId)) {
    tabData.set(tabId, { subtitles: [], videos: [] });
  }
  return tabData.get(tabId);
}

async function persistTab(tabId) {
  const entry = tabData.get(tabId) || { subtitles: [], videos: [] };
  try {
    await chrome.storage.session.set({ [`tab_${tabId}`]: entry });
  } catch (_) {}
  updateBadge(tabId, entry);
}

async function loadTab(tabId) {
  if (tabData.has(tabId)) return tabData.get(tabId);
  try {
    const res = await chrome.storage.session.get(`tab_${tabId}`);
    const data = res[`tab_${tabId}`] || { subtitles: [], videos: [] };
    tabData.set(tabId, data);
    return data;
  } catch (_) {
    return { subtitles: [], videos: [] };
  }
}

function updateBadge(tabId, entry) {
  const sCount = (entry.subtitles || []).length;
  const vCount = (entry.videos || []).length;
  const total = sCount + vCount;
  try {
    if (total === 0) {
      chrome.action.setBadgeText({ tabId, text: "" });
    } else if (sCount > 0) {
      chrome.action.setBadgeText({ tabId, text: `${total}` });
      chrome.action.setBadgeBackgroundColor({ tabId, color: "#10B981" });
    } else {
      chrome.action.setBadgeText({ tabId, text: `${vCount}` });
      chrome.action.setBadgeBackgroundColor({ tabId, color: "#E61919" });
    }
  } catch (_) {}
}

function extractHeadersObj(reqHeaders) {
  const out = {};
  for (const h of reqHeaders || []) {
    const k = (h.name || "").toLowerCase();
    if (["referer", "origin", "cookie", "user-agent", "authorization"].includes(k)) {
      out[h.name] = h.value || "";
    }
  }
  return out;
}

function getHeader(headers, name) {
  const low = name.toLowerCase();
  for (const h of headers || []) {
    if ((h.name || "").toLowerCase() === low) return h.value || "";
  }
  return "";
}

function classifyUrl(url, contentType = "", contentLength = 0) {
  if (!url || !url.startsWith("http") || isAdUrl(url)) return null;
  let pathLow = "";
  try {
    pathLow = new URL(url).pathname.toLowerCase();
  } catch (_) {
    pathLow = url.toLowerCase();
  }
  const uLow = url.toLowerCase();
  const ct = (contentType || "").toLowerCase();

  // Ignore obvious non-media assets
  if (
    ct.startsWith("image/") ||
    ct.startsWith("font/") ||
    ct.includes("javascript") ||
    ct.includes("text/css") ||
    ct.includes("text/html") ||
    pathLow.endsWith(".js") ||
    pathLow.endsWith(".css") ||
    pathLow.endsWith(".png") ||
    pathLow.endsWith(".jpg") ||
    pathLow.endsWith(".jpeg") ||
    pathLow.endsWith(".webp") ||
    pathLow.endsWith(".gif") ||
    pathLow.endsWith(".svg") ||
    pathLow.endsWith(".woff2")
  ) {
    return null;
  }

  // 1. Subtitles (.vtt, .srt, .ass, .ssa, or subtitle Content-Type)
  if (
    pathLow.endsWith(".vtt") ||
    pathLow.endsWith(".srt") ||
    pathLow.endsWith(".ass") ||
    pathLow.endsWith(".ssa") ||
    ct.includes("text/vtt") ||
    ct.includes("subrip") ||
    ct.includes("x-ssa") ||
    ct.includes("x-ass") ||
    ((uLow.includes(".vtt") || uLow.includes(".srt") || uLow.includes(".ass") ||
      uLow.includes("subtitle") || uLow.includes("/subs/") || uLow.includes("/sub/")) &&
      !ct.startsWith("video/") && !ct.startsWith("audio/") &&
      (contentLength === 0 || contentLength < 3_000_000))
  ) {
    // Skip storyboard/thumbnail preview VTTs by filename hint
    if (uLow.includes("thumb") || uLow.includes("sprite") || uLow.includes("storyboard") || uLow.includes("bif")) {
      return null;
    }
    return "subtitle";
  }

  // 2. HLS playlists (.m3u8)
  if (
    pathLow.endsWith(".m3u8") ||
    uLow.includes(".m3u8") ||
    ct.includes("mpegurl") ||
    (uLow.includes("/hls/") && !pathLow.endsWith(".ts") && !pathLow.endsWith(".html"))
  ) {
    return "hls";
  }

  // 3. Direct MP4 / MKV / WEBM videos (>= 2 MB if known)
  if (
    pathLow.endsWith(".mp4") ||
    pathLow.endsWith(".mkv") ||
    pathLow.endsWith(".webm") ||
    ct.startsWith("video/")
  ) {
    if (contentLength > 0 && contentLength < 2_000_000) return null;
    return "mp4";
  }

  return null;
}

function guessLabel(url, fallback = "Item") {
  const low = url.toLowerCase();
  const langs = [
    ["english", "English"], ["eng", "English"], ["/en/", "English"], ["_en", "English"], ["-en", "English"], [".en.", "English"],
    ["japanese", "Japanese"], ["jpn", "Japanese"], [".ja.", "Japanese"],
    ["mongolian", "Mongolian"], [".mn.", "Mongolian"],
    ["russian", "Russian"], [".ru.", "Russian"],
    ["spanish", "Spanish"], [".es.", "Spanish"],
  ];
  for (const [pat, lbl] of langs) {
    if (low.includes(pat)) return lbl;
  }
  try {
    const parts = new URL(url).pathname.split("/").filter(Boolean);
    const last = parts[parts.length - 1] || fallback;
    return decodeURIComponent(last).slice(0, 42);
  } catch (_) {
    return fallback;
  }
}

// 1. Capture outgoing request headers (Referer, Cookie, Origin, User-Agent)
chrome.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    if (details.tabId < 0) return;
    const kind = classifyUrl(details.url);
    const headers = extractHeadersObj(details.requestHeaders);
    if (kind || details.url.includes("sub") || details.url.includes("m3u8") || details.url.includes("mp4")) {
      pendingReqHeaders.set(details.requestId, headers);
      if (pendingReqHeaders.size > 400) {
        const firstKey = pendingReqHeaders.keys().next().value;
        pendingReqHeaders.delete(firstKey);
      }
    }
  },
  { urls: ["<all_urls>"] },
  ["requestHeaders", "extraHeaders"]
);

// 2. Capture completed response metadata (status, Content-Type, Content-Length)
chrome.webRequest.onHeadersReceived.addListener(
  async (details) => {
    if (details.tabId < 0) return;
    if (details.statusCode !== 200 && details.statusCode !== 206) {
      pendingReqHeaders.delete(details.requestId);
      return;
    }

    const ct = getHeader(details.responseHeaders, "content-type");
    const clen = parseInt(getHeader(details.responseHeaders, "content-length") || "0", 10) || 0;
    const cr = getHeader(details.responseHeaders, "content-range");
    let totalSize = clen;
    const mTot = cr.match(/\/(\d+)$/);
    if (mTot) totalSize = parseInt(mTot[1], 10) || totalSize;

    const kind = classifyUrl(details.url, ct, totalSize);
    const reqHeaders = pendingReqHeaders.get(details.requestId) || {};
    pendingReqHeaders.delete(details.requestId);
    if (!kind) return;

    const entry = await loadTab(details.tabId);
    if (kind === "subtitle") {
      if (!entry.subtitles.some((s) => s.url === details.url)) {
        entry.subtitles.push({
          url: details.url,
          label: guessLabel(details.url, "Subtitle"),
          contentType: ct,
          headers: reqHeaders,
          ts: Date.now(),
        });
        await persistTab(details.tabId);
      }
    } else if (kind === "hls" || kind === "mp4") {
      if (!entry.videos.some((v) => v.url === details.url)) {
        entry.videos.push({
          url: details.url,
          kind: kind === "hls" ? "direct-hls" : "direct-media",
          label: kind === "hls"
            ? `HLS: ${guessLabel(details.url, "playlist.m3u8")}`
            : `MP4${totalSize > 0 ? ` (${(totalSize / (1024 * 1024)).toFixed(1)} MB)` : ""}`,
          sizeBytes: totalSize,
          headers: reqHeaders,
          ts: Date.now(),
        });
        await persistTab(details.tabId);
      }
    }
  },
  { urls: ["<all_urls>"] },
  ["responseHeaders"]
);

// Reset captures on top-level navigation to a new page
chrome.tabs.onUpdated.addListener(async (tabId, changeInfo) => {
  if (changeInfo.url) {
    tabData.set(tabId, { subtitles: [], videos: [] });
    await persistTab(tabId);
  }
});

chrome.tabs.onRemoved.addListener(async (tabId) => {
  tabData.delete(tabId);
  try {
    await chrome.storage.session.remove(`tab_${tabId}`);
  } catch (_) {}
});

// Scan DOM <track> / <video> elements across ALL frames (including cross-origin iframes)
async function scanDomTracks(tabId) {
  const entry = await loadTab(tabId);
  try {
    const results = await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: () => {
        const tracks = [];
        for (const t of document.querySelectorAll("track[src]")) {
          if (t.src && t.src.startsWith("http")) {
            tracks.push({
              url: t.src,
              label: t.label || t.srclang || "Subtitle",
              referer: location.href,
            });
          }
        }
        const videos = [];
        for (const v of document.querySelectorAll("video")) {
          const srcs = [v.currentSrc, v.src, ...Array.from(v.querySelectorAll("source")).map((s) => s.src)];
          for (const s of srcs) {
            if (s && s.startsWith("http") && !s.startsWith("blob:")) {
              videos.push({ url: s, referer: location.href });
            }
          }
        }
        return { tracks, videos };
      },
    });
    let changed = false;
    for (const frameRes of results || []) {
      const r = frameRes.result;
      if (!r) continue;
      for (const tr of r.tracks || []) {
        if (!entry.subtitles.some((s) => s.url === tr.url) && !isAdUrl(tr.url)) {
          entry.subtitles.push({
            url: tr.url,
            label: tr.label || guessLabel(tr.url, "Subtitle"),
            contentType: "dom-track",
            headers: { Referer: tr.referer },
            ts: Date.now(),
          });
          changed = true;
        }
      }
      for (const vd of r.videos || []) {
        if (!entry.videos.some((v) => v.url === vd.url) && !isAdUrl(vd.url)) {
          const isHls = vd.url.toLowerCase().includes(".m3u8");
          entry.videos.push({
            url: vd.url,
            kind: isHls ? "direct-hls" : "direct-media",
            label: isHls ? `HLS: ${guessLabel(vd.url)}` : `Video: ${guessLabel(vd.url)}`,
            sizeBytes: 0,
            headers: { Referer: vd.referer },
            ts: Date.now(),
          });
          changed = true;
        }
      }
    }
    if (changed) await persistTab(tabId);
  } catch (_) {}
  return entry;
}

// Fetch subtitle text inside Chrome (with Chrome's exact cookies/session) and send to MYTOON Video Studio
async function sendToDesktopApp(tabId, subItems, videoItems, sendMode) {
  const tab = await chrome.tabs.get(tabId);
  const pageTitle = (tab && tab.title) || "Captured_Video";
  const pageUrl = (tab && tab.url) || "";

  const fetchedSubs = [];
  for (const s of subItems || []) {
    let rawText = "";
    try {
      const r = await fetch(s.url, { credentials: "include" });
      if (r.ok) {
        const txt = await r.text();
        // Skip thumbnail storyboard VTTs
        if (!txt.slice(0, 2000).includes("#xywh=")) {
          rawText = txt;
        }
      }
    } catch (_) {}
    fetchedSubs.push({
      url: s.url,
      label: s.label || "Subtitle",
      headers: s.headers || { Referer: pageUrl },
      raw_text: rawText,
    });
  }

  const fetchedVideos = [];
  for (const v of videoItems || []) {
    let m3u8Text = "";
    if (v.kind === "direct-hls") {
      try {
        const r = await fetch(v.url, { credentials: "include" });
        if (r.ok) {
          const txt = await r.text();
          if (txt.includes("#EXTM3U")) m3u8Text = txt;
        }
      } catch (_) {}
    }
    fetchedVideos.push({
      url: v.url,
      kind: v.kind,
      label: v.label,
      size_bytes: v.sizeBytes || 0,
      headers: v.headers || { Referer: pageUrl },
      m3u8_text: m3u8Text,
    });
  }

  const payload = {
    title: pageTitle,
    page_url: pageUrl,
    mode: sendMode || "auto",
    subtitles: fetchedSubs,
    videos: fetchedVideos,
  };

  const resp = await fetch(`${BRIDGE_URL}/capture`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!resp.ok) {
    throw new Error(`MYTOON програм хариу өгсөнгүй (HTTP ${resp.status})`);
  }
  return await resp.json();
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    try {
      if (msg.type === "GET_TAB_DATA") {
        const data = await scanDomTracks(msg.tabId);
        // Check if desktop app bridge is alive
        let appOnline = false;
        try {
          const ping = await fetch(`${BRIDGE_URL}/ping`);
          appOnline = ping.ok;
        } catch (_) {}
        sendResponse({ ok: true, data, appOnline });
      } else if (msg.type === "CLEAR_TAB_DATA") {
        tabData.set(msg.tabId, { subtitles: [], videos: [] });
        await persistTab(msg.tabId);
        sendResponse({ ok: true });
      } else if (msg.type === "SEND_TO_APP") {
        const res = await sendToDesktopApp(msg.tabId, msg.subtitles, msg.videos, msg.mode);
        sendResponse({ ok: true, result: res });
      }
    } catch (err) {
      sendResponse({ ok: false, error: String(err && err.message ? err.message : err) });
    }
  })();
  return true;
});
