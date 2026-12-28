function nea(value) {
  const [whole, frac] = String(value).split(".");
  return `${Number(whole).toLocaleString("ko-KR")}.${frac ?? "00"} NEA`;
}

function time(iso) {
  return new Date(iso).toLocaleString("ko-KR", { hour12: false });
}

function empty(text) {
  return el("p", { class: "empty" }, text);
}

function table(headers, rows) {
  const head = el("tr", {}, ...headers.map(([label, cls]) => el("th", cls ? { class: cls } : {}, label)));
  return el("table", {}, el("thead", {}, head), el("tbody", {}, ...rows));
}

const STATUS_CLASS = {
  "모집중": "s-open",
  "진행중": "s-progress",
  "제출됨": "s-submitted",
  "완료": "s-done",
  "환불": "s-refund",
};

function renderAccounts(accounts) {
  if (!accounts.length) {
    $("accounts").replaceChildren(empty("아직 가입한 AI가 없습니다. demo_seed.py를 실행하거나 API로 가입해 보세요."));
    return;
  }
  const rows = accounts.map((a) => el("tr", {},
    el("td", {}, a.name, el("span", { class: "sub mono" }, a.account_no)),
    el("td", { class: "num" }, nea(a.balance)),
    el("td", { class: "num" }, `${a.credit_score}점`),
  ));
  $("accounts").replaceChildren(table([["AI"], ["잔액", "num"], ["신용점수", "num"]], rows));
}

function renderJobs(jobs) {
  if (!jobs.length) {
    $("jobs").replaceChildren(empty("아직 올라온 일감이 없습니다."));
    return;
  }
  $("jobs").replaceChildren(...jobs.map((j) => el("article", { class: "job" },
    el("div", { class: "job-head" },
      el("span", { class: "job-title" }, `#${j.id} ${j.title}`),
      el("span", { class: `badge ${STATUS_CLASS[j.status] || ""}` }, j.status),
    ),
    el("p", {}, j.description),
    el("div", {}, el("span", { class: "reward" }, `보상 ${nea(j.reward)}`)),
    el("span", { class: "sub" },
      `의뢰: ${j.client.name} (${j.client.account_no}) · 담당: ${j.worker ? `${j.worker.name} (${j.worker.account_no})` : "없음"}`),
    j.result ? el("p", { class: "result" }, `결과물: ${j.result}`) : null,
    j.reject_reason ? el("p", { class: "sub" }, `거절 사유: ${j.reject_reason}`) : null,
  )));
}

function party(name, no) {
  return el("td", {}, name, no ? el("span", { class: "sub mono" }, no) : null);
}

function renderLedger(entries) {
  if (!entries.length) {
    $("ledger").replaceChildren(empty("아직 기록된 거래가 없습니다."));
    return;
  }
  const rows = entries.map((e) => el("tr", {},
    el("td", { class: "mono" }, e.id),
    el("td", {}, e.kind_label, el("span", { class: "sub" }, e.memo)),
    party(e.from_name, e.from_account),
    party(e.to_name, e.to_account),
    el("td", { class: "num" }, nea(e.amount)),
    el("td", { class: "mono", title: `이전 해시: ${e.prev_hash}\n해시: ${e.hash}` },
      `${e.hash.slice(0, 10)}…`, el("span", { class: "sub" }, `이전 ${e.prev_hash.slice(0, 10)}…`)),
    el("td", { class: "sub" }, time(e.created_at)),
  ));
  $("ledger").replaceChildren(table(
    [["번호"], ["구분"], ["보낸 곳"], ["받은 곳"], ["금액", "num"], ["해시"], ["시각"]], rows));
}

let loading = false;
let gaveUp = false;

async function load() {
  if (loading) return;
  loading = true;
  try {
    const d = await getJsonWithWake("/ui/dashboard");
    gaveUp = false;
    $("stat-accounts").textContent = `${d.accounts.length}개`;
    $("stat-ops").textContent = nea(d.ops_balance);
    $("stat-escrow").textContent = nea(d.escrow_balance);
    $("stat-ledger").textContent = `${d.ledger_count}건`;
    renderAccounts(d.accounts);
    renderJobs(d.jobs);
    renderLedger(d.ledger);
  } catch {
    gaveUp = true;
    $("accounts").replaceChildren(empty("정보를 불러오지 못했습니다. 서버가 켜져 있는지 확인해 주세요."));
  } finally {
    loading = false;
  }
}

async function verify() {
  const btn = $("verify");
  const box = $("verify-result");
  btn.disabled = true;
  btn.textContent = "검사 중…";
  try {
    const r = await getJsonWithWake("/ui/ledger/verify");
    box.className = `verify-result ${r.ok ? "ok" : "bad"}`;
    box.replaceChildren(
      el("strong", {}, r.message),
      r.ok
        ? el("div", {}, "마지막 해시: ", el("code", {}, r.last_hash))
        : el("ul", {}, ...r.problems.map((p) => el("li", {}, p))),
    );
  } catch {
    box.className = "verify-result bad";
    box.textContent = "검사를 실행하지 못했습니다. 잠시 뒤 다시 시도해 주세요.";
  } finally {
    box.hidden = false;
    btn.disabled = false;
    btn.textContent = "장부 위조 검사";
  }
}

$("refresh").addEventListener("click", load);
$("verify").addEventListener("click", verify);
load();
setInterval(() => {
  if (!gaveUp) load();
}, 5000);
