const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "class") node.className = value;
    else node.setAttribute(key, value);
  }
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const RETRY_MS = 3000;
const MAX_WAIT_MS = 60000;
const REQUEST_TIMEOUT_MS = 10000;
const SLOW_NOTICE_MS = 2000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function getJson(url, headers = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const res = await fetch(url, { cache: "no-store", signal: controller.signal, headers });
    if (!res.ok) {
      const err = new Error(`HTTP ${res.status}`);
      err.status = res.status;
      try { err.detail = (await res.json()).error; } catch { err.detail = ""; }
      throw err;
    }
    return await res.json();
  } finally {
    clearTimeout(timer);
  }
}

function isWaking(err) {
  return !err.status || err.status >= 500 || err.status === 408;
}

function showWake(detail, failed = false) {
  const box = $("wake");
  box.hidden = false;
  box.classList.toggle("failed", failed);
  $("wake-title").textContent = failed ? "부엉이가 아직 일어나지 않았어요." : "부엉이가 깨는 중...";
  $("wake-detail").textContent = detail;
}

function hideWake() {
  $("wake").hidden = true;
}

async function getJsonWithWake(url, headers = {}) {
  const started = Date.now();
  const slow = setTimeout(() => showWake("서버 응답을 기다리고 있습니다."), SLOW_NOTICE_MS);
  try {
    while (true) {
      try {
        const data = await getJson(url, headers);
        hideWake();
        return data;
      } catch (err) {
        if (!isWaking(err)) {
          hideWake();
          throw err;
        }
        clearTimeout(slow);
        const elapsed = Date.now() - started;
        if (elapsed + RETRY_MS > MAX_WAIT_MS) {
          showWake("60초 동안 연결하지 못했습니다. 새로고침을 눌러 다시 시도해 주세요.", true);
          throw err;
        }
        const seconds = Math.round(elapsed / 1000);
        showWake(`3초마다 다시 연결합니다. (${seconds}초 / 최대 60초)`);
        await sleep(RETRY_MS);
      }
    }
  } finally {
    clearTimeout(slow);
  }
}
