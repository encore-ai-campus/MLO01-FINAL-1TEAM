"use strict";

const form = document.querySelector("#credentials");
const password = document.querySelector("#password");
const togglePw = document.querySelector("#toggle-pw");
const notice = document.querySelector("#notice");
const submit = form.querySelector("button[type=submit]");
const statusButton = document.getElementById("application-status-mode");
const statusLabels = {pending: "승인 대기", revision_requested: "수정 요청", rejected: "반려", active: "승인 완료"};
let statusMode = false;
if (new URLSearchParams(window.location.search).get("setup") === "complete") {
  notice.textContent = "비밀번호 설정 절차를 마쳤다면 새 비밀번호로 로그인하세요.";
  history.replaceState(null, "", window.location.pathname);
}

statusButton?.addEventListener("click", () => {
  statusMode = !statusMode;
  statusButton.textContent = statusMode ? "로그인으로 돌아가기" : "신청 상태 확인";
  submit.textContent = statusMode ? "신청 상태 조회" : "로그인 ↗";
  notice.textContent = "";
  password.value = "";
  form.elements.identifier.focus();
});
const loginPanel = document.getElementById("auth-login-panel");
const signupPanel = document.getElementById("auth-signup-panel");
const resetModal = document.getElementById("pw-reset-modal");

function setAuthTab(tab) {
  const isSignup = tab === "signup";
  if (loginPanel) loginPanel.hidden = isSignup;
  if (signupPanel) signupPanel.hidden = !isSignup;
  document.querySelectorAll('.seg-tab[data-auth-tab]').forEach(btn => {
    const active = btn.dataset.authTab === (isSignup ? "signup" : "login");
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
  });
}

document.querySelectorAll("[data-auth-tab]").forEach(btn => {
  btn.addEventListener("click", () => setAuthTab(btn.dataset.authTab));
});

if (new URLSearchParams(location.search).get("tab") === "signup") {
  setAuthTab("signup");
}

const resetOpener = document.getElementById("open-pw-reset-modal");
resetOpener?.addEventListener("click", () => resetModal?.showModal());
resetModal?.addEventListener("close", () => resetOpener?.focus());

document.addEventListener("click", event => {
  const closeBtn = event.target.closest("[data-close-modal]");
  if (closeBtn) {
    const m = document.getElementById(closeBtn.dataset.closeModal);
    if (m === resetModal) resetModal.close();
    else if (m) m.hidden = true;
    return;
  }
  if (event.target.classList.contains("modal-backdrop")) {
    if (event.target === resetModal) resetModal.close();
    else event.target.hidden = true;
  }
});

document.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    document.querySelectorAll(".modal-backdrop:not(dialog):not([hidden])").forEach(m => { m.hidden = true; });
  }
});

togglePw?.addEventListener("click", () => {
  const show = password.type === "password";
  password.type = show ? "text" : "password";
  togglePw.textContent = show ? "숨김" : "표시";
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submit.disabled) return;
  submit.disabled = statusButton.disabled = true;
  notice.textContent = "";
  try {
    const endpoint = statusMode ? "applications/status" : "login";
    const response = await fetch("/api/v1/auth/" + endpoint, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({identifier: form.elements.identifier.value, password: password.value}),
    });
    const data = await response.json();
    if (!response.ok) {
      const retry = response.headers.get("Retry-After") ?? data.error?.retry_after;
      notice.textContent = retry
        ? retry + "초 후에 다시 시도해 주세요."
        : data.error?.message || "아이디 또는 비밀번호를 확인해 주세요.";
      return;
    }
    if (statusMode) {
      notice.textContent = statusLabels[data.status] || "신청 상태를 확인해 주세요.";
      password.value = "";
      return;
    }
    if (data.authenticated !== true) {
      notice.textContent = "로그인 상태를 확인할 수 없습니다.";
      return;
    }
    try {
      for (const key of Object.keys(sessionStorage)) {
        if (key.startsWith("upmutok.gw.handoff.")) sessionStorage.removeItem(key);
      }
      sessionStorage.removeItem("upmutok.login_id");
      sessionStorage.removeItem("upmutok.settings.reauth");
    } catch {}
    if ("BroadcastChannel" in window) {
      const channel = new BroadcastChannel("upmutok.session-change");
      channel.postMessage("changed");
      channel.close();
    }
    location.assign("/");
  } catch {
    notice.textContent = "연결 상태를 확인하고 다시 시도해 주세요.";
  } finally {
    submit.disabled = statusButton.disabled = false;
  }
});
