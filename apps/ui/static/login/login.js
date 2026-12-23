import {authenticate, AuthError} from "./local-auth.js?v=20261223b";
import {signedIn} from "./session.js?v=20261223b";

const form = document.querySelector("#credentials");
const password = document.querySelector("#password");
const togglePw = document.querySelector("#toggle-pw");
const notice = document.querySelector("#notice");
const submit = form.querySelector("button[type=submit]");
const statusButton = document.getElementById("application-status-mode");
const statusLabels = {pending: "승인 대기", revision_requested: "수정 요청", rejected: "반려", active: "승인 완료"};
let statusMode = false;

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
  if (!signupPanel || !loginPanel || form.getAttribute("aria-busy") === "true") return;
  password.value = "";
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
  togglePw.setAttribute("aria-pressed", String(show));
});

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (submit.disabled) return;
  form.setAttribute("aria-busy", "true");
  submit.disabled = true;
  if (statusButton) statusButton.disabled = true;
  notice.textContent = statusMode ? "신청 상태 확인 중…" : "로그인 확인 중…";
  try {
    const status = await authenticate(form.elements.identifier.value, password.value, statusMode);
    if (statusMode) {
      notice.textContent = Object.hasOwn(statusLabels, status) ? statusLabels[status] : "신청 상태를 확인해 주세요.";
      return;
    }
    notice.textContent = "로그인되었습니다. 그룹웨어로 이동합니다.";
    signedIn(form.dataset.successUrl);
  } catch (error) {
    notice.textContent = error instanceof AuthError ? error.message : "로그인을 처리하지 못했습니다.";
  } finally {
    password.value = "";
    if (password.type === "text") togglePw.click();
    form.removeAttribute("aria-busy");
    submit.disabled = document.body.hidden;
    if (statusButton) statusButton.disabled = false;
  }
});
window.addEventListener("pagehide", () => { password.value = ""; });
submit.disabled = false;
