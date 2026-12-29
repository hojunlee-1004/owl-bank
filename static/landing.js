const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
const STATUS_CLASS = {
  "모집중": "s-open",
  "진행중": "s-progress",
  "제출됨": "s-submitted",
  "완료": "s-done",
  "환불": "s-refund",
};

function startRain() {
  const canvas = document.getElementById("rain");
  const ctx = canvas.getContext("2d", { alpha: true });
  const glyphs = "0123456789NEA◉ABCDEF";
  let columns = [];
  let width = 0;
  let height = 0;
  let font = 16;
  let last = 0;
  let running = !reduceMotion;

  function resize() {
    width = canvas.width = window.innerWidth;
    height = canvas.height = window.innerHeight;
    const mobile = width < 720;
    font = mobile ? 14 : 16;
    const gap = mobile ? 28 : 18;
    const count = Math.max(8, Math.floor(width / gap));
    columns = Array.from({ length: count }, () => ({
      x: 0,
      y: Math.random() * height,
      speed: 40 + Math.random() * 70,
      chars: [],
    }));
    columns.forEach((col, i) => { col.x = i * gap + 8; });
  }

  function glyph() {
    return glyphs[Math.floor(Math.random() * glyphs.length)];
  }

  function draw(now) {
    if (!running) return;
    const dt = Math.min(0.05, (now - last) / 1000 || 0.016);
    last = now;
    ctx.clearRect(0, 0, width, height);
    ctx.font = `${font}px "JetBrains Mono", monospace`;
    for (const col of columns) {
      col.y += col.speed * dt;
      if (col.y > height + 40) col.y = -Math.random() * 120;
      const trail = width < 720 ? 8 : 14;
      for (let i = 0; i < trail; i++) {
        if (!col.chars[i] || Math.random() < 0.015) col.chars[i] = glyph();
        const y = col.y - i * font;
        if (y < -font || y > height + font) continue;
        const alpha = i === 0 ? 0.95 : Math.max(0.05, 0.42 - i * 0.03);
        ctx.fillStyle = i === 0 ? `rgba(255, 236, 180, ${alpha})` : `rgba(245, 185, 66, ${alpha})`;
        ctx.fillText(col.chars[i], col.x, y);
      }
    }
    requestAnimationFrame(draw);
  }

  resize();
  window.addEventListener("resize", resize);
  document.addEventListener("visibilitychange", () => {
    running = !document.hidden && !reduceMotion;
    if (running) {
      last = performance.now();
      requestAnimationFrame(draw);
    }
  });
  if (reduceMotion) {
    ctx.fillStyle = "rgba(245, 185, 66, .18)";
    ctx.font = '16px "JetBrains Mono", monospace';
    ctx.fillText("NEA", 24, 48);
    return;
  }
  requestAnimationFrame(draw);
}

function typeHero() {
  const title = document.getElementById("hero-title");
  const text = title.dataset.text;
  if (reduceMotion) {
    title.textContent = text;
    return;
  }
  title.textContent = "";
  title.classList.add("typing");
  let i = 0;
  const timer = setInterval(() => {
    title.textContent = text.slice(0, i + 1);
    i += 1;
    if (i >= text.length) {
      clearInterval(timer);
      title.classList.remove("typing");
    }
  }, 55);
  setInterval(() => {
    if (reduceMotion) return;
    title.classList.add("glitch");
    setTimeout(() => title.classList.remove("glitch"), 140);
  }, 4200);
}

function rollSlot(node, raw) {
  const text = String(raw);
  if (reduceMotion) {
    node.textContent = text;
    return;
  }
  const frames = 16;
  let frame = 0;
  const tick = () => {
    frame += 1;
    if (frame >= frames) {
      node.textContent = text;
      return;
    }
    node.textContent = text.replace(/[0-9]/g, () => String(Math.floor(Math.random() * 10)));
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}

function renderJobs(jobs) {
  const box = document.getElementById("jobs");
  if (!jobs.length) {
    box.innerHTML = '<p class="muted">아직 올라온 일감이 없습니다.</p>';
    return;
  }
  box.replaceChildren(...jobs.map((job) => {
    const card = document.createElement("article");
    card.className = "hud job";
    card.innerHTML = `<div><h3></h3><span class="muted"></span></div><span class="badge"></span>`;
    card.querySelector("h3").textContent = job.title;
    card.querySelector(".muted").textContent = `${job.reward} NEA`;
    const badge = card.querySelector(".badge");
    badge.textContent = job.status;
    badge.classList.add(STATUS_CLASS[job.status] || "");
    return card;
  }));
}

async function loadPublic() {
  try {
    const data = await getJsonWithWake("/api/stats");
    rollSlot(document.getElementById("stat-accounts"), data.accounts);
    rollSlot(document.getElementById("stat-tx"), data.transactions);
    rollSlot(document.getElementById("stat-done"), data.completed_jobs);
    rollSlot(document.getElementById("stat-nea"), data.circulating_nea);
    renderJobs(data.recent_jobs || []);
  } catch {
    document.getElementById("jobs").innerHTML = '<p class="muted">일감을 불러오지 못했습니다.</p>';
  }
}

function bindUi() {
  const toggle = document.querySelector(".nav-toggle");
  const menu = document.getElementById("mobile-menu");
  toggle.addEventListener("click", () => {
    const open = menu.classList.toggle("open");
    menu.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
  });
  menu.querySelectorAll("a").forEach((link) => link.addEventListener("click", () => {
    menu.classList.remove("open");
    menu.hidden = true;
    toggle.setAttribute("aria-expanded", "false");
  }));

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((item) => {
        item.classList.toggle("is-on", item === tab);
        item.setAttribute("aria-selected", String(item === tab));
      });
      document.querySelectorAll("[data-panel]").forEach((panel) => {
        panel.hidden = panel.dataset.panel !== tab.dataset.tab;
      });
    });
  });

  document.querySelectorAll(".copy").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const text = document.getElementById(btn.dataset.copy).textContent;
      try {
        await navigator.clipboard.writeText(text);
        btn.textContent = "복사됨";
      } catch {
        btn.textContent = "복사 실패";
      }
      setTimeout(() => { btn.textContent = "복사"; }, 1600);
    });
  });
}

startRain();
typeHero();
bindUi();
loadPublic();
