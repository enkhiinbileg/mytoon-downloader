let currentTabId = null;
let currentData = { subtitles: [], videos: [] };
let appOnline = false;

const appBadge = document.getElementById("appBadge");
const subList = document.getElementById("subList");
const vidList = document.getElementById("vidList");
const subCount = document.getElementById("subCount");
const vidCount = document.getElementById("vidCount");
const sendSrtBtn = document.getElementById("sendSrtBtn");
const sendAllBtn = document.getElementById("sendAllBtn");
const refreshBtn = document.getElementById("refreshBtn");
const clearBtn = document.getElementById("clearBtn");
const statusEl = document.getElementById("status");

function setStatus(msg, cls = "") {
  statusEl.textContent = msg;
  statusEl.className = cls;
}

function renderList(container, items, kind) {
  container.innerHTML = "";
  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent =
      kind === "sub"
        ? "Хадмал хараахан илрээгүй байна. Видеоны Play болон CC (Хадмал) товчийг дараад 'Дахин шалгах' дарна уу."
        : "Видео урсгал хараахан илрээгүй байна. Видеогоо Play дарна уу.";
    container.appendChild(empty);
    return;
  }

  items.forEach((item, idx) => {
    const row = document.createElement("label");
    row.className = "item";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = true;
    cb.dataset.kind = kind;
    cb.dataset.idx = String(idx);

    const info = document.createElement("div");
    info.className = "item-info";

    const lbl = document.createElement("div");
    lbl.className = "item-label";
    lbl.textContent = item.label || (kind === "sub" ? "Subtitle" : "Video");

    const u = document.createElement("div");
    u.className = "item-url";
    u.textContent = item.url;

    info.appendChild(lbl);
    info.appendChild(u);
    row.appendChild(cb);
    row.appendChild(info);
    container.appendChild(row);
  });
}

async function refresh() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab) return;
  currentTabId = tab.id;

  const resp = await chrome.runtime.sendMessage({ type: "GET_TAB_DATA", tabId: currentTabId });
  if (!resp || !resp.ok) {
    setStatus("Мэдээлэл уншихад алдаа гарлаа.", "err");
    return;
  }
  currentData = resp.data || { subtitles: [], videos: [] };
  appOnline = !!resp.appOnline;

  appBadge.textContent = appOnline ? "● MYTOON НЭЭЛТТЭЙ" : "● MYTOON ХААЛТТАЙ";
  appBadge.className = appOnline ? "badge ok" : "badge off";

  subCount.textContent = String(currentData.subtitles.length);
  vidCount.textContent = String(currentData.videos.length);

  renderList(subList, currentData.subtitles, "sub");
  renderList(vidList, currentData.videos, "vid");

  sendSrtBtn.disabled = currentData.subtitles.length === 0;
  sendAllBtn.disabled = currentData.subtitles.length === 0 && currentData.videos.length === 0;

  if (!appOnline) {
    setStatus("Эхлээд MYTOON Video Studio (RUN_VIDEO_DOWNLOADER.bat) програмаа нээнэ үү.", "err");
  } else if (currentData.subtitles.length > 0) {
    setStatus(`✅ ${currentData.subtitles.length} хадмал бэлэн боллоо! Доорх товчоор MYTOON руу илгээнэ үү.`, "ok");
  }
}

async function sendSelected(mode) {
  if (!appOnline) {
    setStatus("MYTOON Video Studio нээлттэй биш байна! RUN_VIDEO_DOWNLOADER.bat ажиллуулна уу.", "err");
    return;
  }
  const chosenSubs = [];
  subList.querySelectorAll('input[type="checkbox"]:checked').forEach((cb) => {
    const it = currentData.subtitles[Number(cb.dataset.idx)];
    if (it) chosenSubs.push(it);
  });
  const chosenVids = [];
  if (mode !== "srt") {
    vidList.querySelectorAll('input[type="checkbox"]:checked').forEach((cb) => {
      const it = currentData.videos[Number(cb.dataset.idx)];
      if (it) chosenVids.push(it);
    });
  }

  sendSrtBtn.disabled = true;
  sendAllBtn.disabled = true;
  setStatus("MYTOON Video Studio руу илгээж байна...");

  const resp = await chrome.runtime.sendMessage({
    type: "SEND_TO_APP",
    tabId: currentTabId,
    subtitles: chosenSubs,
    videos: chosenVids,
    mode,
  });

  if (resp && resp.ok) {
    const r = resp.result || {};
    setStatus(
      `✅ Амжилттай илгээлээ! (${r.sub_count || 0} хадмал, ${r.vid_count || 0} видео) — MYTOON цонх руугаа орно уу.`,
      "ok"
    );
  } else {
    setStatus(`❌ Алдаа: ${(resp && resp.error) || "Илгээж чадсангүй"}`, "err");
  }
  sendSrtBtn.disabled = currentData.subtitles.length === 0;
  sendAllBtn.disabled = currentData.subtitles.length === 0 && currentData.videos.length === 0;
}

sendSrtBtn.addEventListener("click", () => sendSelected("srt"));
sendAllBtn.addEventListener("click", () => sendSelected("both"));
refreshBtn.addEventListener("click", refresh);
clearBtn.addEventListener("click", async () => {
  if (currentTabId == null) return;
  await chrome.runtime.sendMessage({ type: "CLEAR_TAB_DATA", tabId: currentTabId });
  await refresh();
  setStatus("Жагсаалтыг цэвэрлэлээ.");
});

refresh();
