// 탭 3: 관리자 모니터링 (방문자 IP·조회 쿼리)
// 모듈로 로드한다(index.html의 type="module"). 일반 스크립트로 로드하면 최상위 함수가 전역이 되어
// main.js의 같은 이름 함수(renderTable 등)를 덮어쓴다.
// 조회어와 User-Agent는 방문자가 마음대로 보낼 수 있는 값이다. 관리자 화면에서 스크립트로
// 실행되지 않도록 innerHTML을 쓰지 않고 textContent로만 넣는다.

const adminLogin = document.getElementById("admin-login");
const adminPassword = document.getElementById("admin-password");
const adminStatus = document.getElementById("admin-status");
const adminContent = document.getElementById("admin-content");
const adminControls = document.querySelector(".admin-controls");
const adminHideBots = document.getElementById("admin-hide-bots");

const KIND_LABELS = { page: "페이지 접속", ratios: "지표 조회", compare: "수익률 비교" };

let adminDays = 1;
let adminData = null;
let adminRequest = 0; // 늦게 도착한 이전 응답이 새 화면을 덮지 않게 한다

function setAdminStatus(message, isError) {
  adminStatus.hidden = !message;
  adminStatus.textContent = message;
  adminStatus.className = "status" + (isError ? " error" : "");
}

function showLogin(message) {
  adminRequest++;
  adminData = null;
  adminContent.hidden = true;
  document.getElementById("admin-visitors").replaceChildren();
  document.getElementById("admin-events").replaceChildren();
  document.getElementById("admin-bans").replaceChildren();
  adminLogin.hidden = false;
  setAdminStatus(message || "", Boolean(message));
  adminPassword.focus();
}

async function loadActivity() {
  const id = ++adminRequest;
  if (!adminData) setAdminStatus("불러오는 중...", false);
  try {
    const [res, limitsRes] = await Promise.all([
      fetch(`/api/admin/activity?days=${adminDays}`),
      fetch("/api/admin/limits"),
    ]);
    if (id !== adminRequest) return;
    if (res.status === 401) return showLogin(adminData ? "로그인이 만료되었습니다." : "");
    if (!res.ok || !limitsRes.ok) throw new Error();
    const [data, limits] = await Promise.all([res.json(), limitsRes.json()]);
    if (id !== adminRequest) return;
    adminData = data;
    renderLimits(limits);
    adminLogin.hidden = true;
    adminContent.hidden = false;
    setAdminStatus("", false);
    renderActivity();
  } catch {
    if (id === adminRequest) setAdminStatus("로그를 불러오지 못했습니다. 잠시 뒤 다시 시도하세요.", true);
  }
}

// ---------- 표시 ----------

const kstFormat = new Intl.DateTimeFormat("ko-KR", {
  timeZone: "Asia/Seoul", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});

function fmtKst(iso) {
  const p = Object.fromEntries(kstFormat.formatToParts(new Date(iso)).map((x) => [x.type, x.value]));
  return `${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`;
}

function fmtCountry(code) {
  if (!code || code === "XX") return "-";
  try {
    return new Intl.DisplayNames("ko", { type: "region" }).of(code);
  } catch {
    return code; // T1(Tor)처럼 표준이 아닌 코드
  }
}

function fmtBrowser(ua) {
  if (!ua) return "정보 없음";
  const pick = (pairs) => (pairs.find(([re]) => re.test(ua)) || [])[1];
  const os = pick([
    [/iPhone|iPad/, "iOS"], [/Android/, "Android"], [/Windows/, "Windows"],
    [/Mac OS X/, "macOS"], [/Linux/, "Linux"],
  ]);
  const browser = pick([
    [/KAKAOTALK/i, "카카오톡"], [/NAVER/, "네이버 앱"], [/SamsungBrowser/, "삼성 인터넷"],
    [/Whale/, "Whale"], [/Edg/, "Edge"], [/OPR/, "Opera"], [/Firefox|FxiOS/, "Firefox"],
    [/Chrome|CriOS/, "Chrome"], [/Safari/, "Safari"],
  ]);
  return browser && os ? `${browser} · ${os}` : ua.slice(0, 40);
}

function cell(text, { className, title, header } = {}) {
  const el = document.createElement(header ? "th" : "td");
  el.textContent = text;
  if (className) el.className = className;
  if (title) el.title = title;
  return el;
}

function verdictCell(item) {
  const label = item.human ? (item.me ? "사용자 (나)" : "사용자") : "봇 의심";
  return cell(label, { className: item.human ? "verdict-human" : "verdict-bot" });
}

function renderTable(id, headers, rows, emptyText) {
  const thead = document.createElement("thead");
  const headRow = thead.insertRow();
  headers.forEach((h) => headRow.append(cell(h, { header: true })));

  const tbody = document.createElement("tbody");
  rows.forEach((cells) => tbody.insertRow().append(...cells));
  if (!rows.length) {
    const empty = cell(emptyText);
    empty.colSpan = headers.length;
    tbody.insertRow().append(empty);
  }
  document.getElementById(id).replaceChildren(thead, tbody);
}

function renderActivity() {
  const { visitors, events, humans, bots, searches, truncated } = adminData;
  const visible = (item) => item.human || !adminHideBots.checked;

  document.getElementById("admin-summary").textContent =
    `사용자 ${humans}명 · 봇 의심 ${bots}곳 · 사용자 조회 ${searches}건` +
    (truncated ? " · 로그가 많아 최근 일부만 집계했습니다" : "");

  renderTable(
    "admin-visitors",
    ["판정", "IP", "국가", "브라우저", "처음", "마지막", "접속", "조회", "조회한 내용"],
    visitors.filter(visible).map((v) => [
      verdictCell(v),
      cell(v.ips.join(", "), { className: "wrap" }),
      cell(fmtCountry(v.country)),
      cell(fmtBrowser(v.user_agent), { title: v.user_agent }),
      cell(fmtKst(v.first_seen)),
      cell(fmtKst(v.last_seen)),
      cell(v.pages, { className: "num" }),
      cell(v.searches, { className: "num" }),
      cell(v.queries.join(", ") || "-", { className: "wrap" }),
    ]),
    "이 기간에 기록된 방문자가 없습니다."
  );

  renderTable(
    "admin-events",
    ["시각", "판정", "IP", "행동", "조회한 내용", "결과"],
    events.filter(visible).map((e) => [
      cell(fmtKst(e.ts)),
      verdictCell(e),
      cell(e.ip),
      cell(KIND_LABELS[e.kind] || e.kind),
      cell(e.query || "-", { className: "wrap" }),
      cell(e.status < 400 ? "성공" : e.status === 429 ? "조회 제한" : `실패 (${e.status})`, { className: e.status < 400 ? "" : "neg" }),
    ]),
    "이 기간에 기록된 로그가 없습니다."
  );
}

function renderLimits({ dart_calls, dart_cap, yahoo_pause_left, bans }) {
  const yahoo = yahoo_pause_left
    ? `요청 제한으로 멈춤 (${Math.ceil(yahoo_pause_left / 60)}분 남음)`
    : "정상";
  document.getElementById("admin-upstream").textContent =
    `OpenDART 오늘 ${dart_calls.toLocaleString()} / ${dart_cap.toLocaleString()}회 · Yahoo Finance ${yahoo}`;

  renderTable(
    "admin-bans",
    ["상태", "IP", "사유", "정지 시각", "풀리는 시각", ""],
    bans.map((b) => {
      const action = cell("");
      if (b.active) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "unban-btn";
        btn.textContent = "해제";
        btn.setAttribute("aria-label", `${b.key} 정지 해제`);
        btn.addEventListener("click", () => unban(b.key, btn));
        action.append(btn);
      }
      return [
        cell(b.active ? "정지 중" : "종료", { className: b.active ? "neg" : "verdict-bot" }),
        cell(b.key),
        cell(b.reason),
        cell(fmtKst(b.created_at)),
        cell(fmtKst(b.until)),
        action,
      ];
    }),
    "정지된 IP가 없습니다."
  );
}

async function unban(key, btn) {
  btn.disabled = true;
  try {
    const res = await fetch("/api/admin/unban", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key }),
    });
    if (!res.ok && res.status !== 401) throw new Error();
    loadActivity();
  } catch {
    btn.disabled = false;
    setAdminStatus("정지를 해제하지 못했습니다. 다시 시도하세요.", true);
  }
}

// ---------- 이벤트 ----------

document.getElementById("tab-btn-admin").addEventListener("click", loadActivity);
document.getElementById("admin-refresh").addEventListener("click", loadActivity);
adminHideBots.addEventListener("change", renderActivity);

adminControls.addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-days]");
  if (!btn) return;
  adminDays = Number(btn.dataset.days);
  adminControls.querySelectorAll("button[data-days]").forEach((b) => {
    b.setAttribute("aria-pressed", String(b === btn));
  });
  loadActivity();
});

adminLogin.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await fetch("/api/admin/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: adminPassword.value }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      return setAdminStatus(data.error || "로그인하지 못했습니다.", true);
    }
    adminPassword.value = "";
    loadActivity();
  } catch {
    setAdminStatus("서버에 연결하지 못했습니다.", true);
  }
});

document.getElementById("admin-logout").addEventListener("click", async () => {
  try {
    const res = await fetch("/api/admin/logout", { method: "POST" });
    if (!res.ok) throw new Error();
    showLogin();
  } catch {
    setAdminStatus("로그아웃하지 못했습니다. 다시 시도하세요.", true);
  }
});
