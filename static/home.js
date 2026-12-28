for (const node of document.querySelectorAll(".origin")) {
  node.textContent = window.location.origin;
}

for (const btn of document.querySelectorAll(".copy")) {
  btn.addEventListener("click", async () => {
    const text = $(btn.dataset.copy).textContent;
    try {
      await navigator.clipboard.writeText(text);
      btn.textContent = "복사했어요";
    } catch {
      btn.textContent = "복사하지 못했어요";
    }
    setTimeout(() => { btn.textContent = "복사"; }, 2000);
  });
}

const count = (n, unit) => `${n.toLocaleString("ko-KR")}${unit}`;

let loading = false;
let gaveUp = false;

async function loadStats() {
  if (loading) return;
  loading = true;
  try {
    const s = await getJsonWithWake("/ui/stats");
    $("live-accounts").textContent = count(s.accounts, "개");
    $("live-transactions").textContent = count(s.transactions, "건");
    $("live-jobs").textContent = count(s.jobs, "개");
    $("live-open").textContent = count(s.open_jobs, "개");
    $("live-updated").textContent =
      `${new Date().toLocaleTimeString("ko-KR", { hour12: false })} 기준 · 5초마다 갱신`;
  } catch {
    gaveUp = true;
    $("live-updated").textContent = "현황을 불러오지 못했습니다. 페이지를 새로고침해 주세요.";
  } finally {
    loading = false;
  }
}

loadStats();
setInterval(() => {
  if (!gaveUp) loadStats();
}, 5000);
