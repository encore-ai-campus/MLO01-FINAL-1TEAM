import {AuthError, currentAccount, logout} from "./local-auth.js?v=20261223b";

const home = "/ui/groupware";
const changeKey = "upmutok.session-change";
const channel = "BroadcastChannel" in window ? new BroadcastChannel(changeKey) : null;
const account = document.body.dataset.sessionAccountId;
const loginForm = document.querySelector("#credentials");

const required = document.body.hasAttribute("data-login-required");
const signedOut = required ? "/login" : home;
let leaving = false;

function notifyTabs(kind = "expired") {
  if (channel) channel.postMessage(kind);
  else {
    // Storage fallback carries no account or session information.
    try { localStorage.setItem(changeKey, kind + ":" + Date.now()); } catch {}
  }
}

function leave(destination) {
  if (leaving) return;
  leaving = true;
  document.dispatchEvent(new Event("upmutok:session-change"));
  document.body.hidden = true;
  location.replace(destination);
}

export function signedIn(destination) {
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith("upmutok.gw.handoff.")) sessionStorage.removeItem(key);
    }
    sessionStorage.removeItem("upmutok.login_id");
    sessionStorage.removeItem("upmutok.settings.reauth");
  } catch {}
  notifyTabs("signed-in");
  leave(destination === home ? destination : home);
}

function changed(kind) {
  // Do not broadcast again or poll /me from a background tab.
  if (kind === "signed-in") leave(home);
  else if (!loginForm) leave(signedOut);
}
if (channel) channel.addEventListener("message", event => changed(event.data));
else window.addEventListener("storage", event => {
  if (event.key === changeKey) changed(event.newValue?.split(":")[0]);
});
window.addEventListener("pagehide", () => {
  if (required && account) document.body.hidden = true;
});
window.addEventListener("pageshow", event => {
  if (event.persisted) {
    leaving = false;
    leave(required ? "/" : loginForm ? "/login" : home);
  }
});

const logoutForm = document.querySelector("#ui-logout");
logoutForm?.addEventListener("submit", async event => {
  event.preventDefault();
  const button = logoutForm.querySelector("button");
  if (button.disabled) return;
  button.disabled = true;
  try {
    await logout();
    notifyTabs();
    leave(logoutForm.dataset.returnUrl === home ? signedOut : "/login");
  } catch (error) {
    button.disabled = false;
    let notice = logoutForm.querySelector("[role=alert]");
    if (!notice) {
      notice = document.createElement("span");
      notice.setAttribute("role", "alert");
      logoutForm.append(notice);
    }
    notice.textContent = error instanceof AuthError ? error.message : "로그아웃에 실패했습니다.";
  }
});

// APP refreshes its idle deadline on /me. Never keep a session alive by polling.
if (account) {
  // A passive timer must not call /me (two open windows could renew each other).
  const idleCheckMs = 60 * 60 * 1000 + 1000;
  let deadline = setTimeout(lockView, idleCheckMs);
  let lock;
  function lockView() {
    if (lock) return;
    lock = document.createElement("dialog");
    const resume = document.createElement("button");
    resume.type = "button";
    resume.className = "btn btn-primary";
    resume.textContent = "로그인 상태 확인 후 계속하기";
    resume.addEventListener("click", verify);
    lock.addEventListener("cancel", event => event.preventDefault());
    lock.append(resume);
    document.body.append(lock);
    for (const element of document.body.children) {
      if (element !== lock && !element.hidden) {
        element.hidden = true;
        element.dataset.sessionLocked = "";
      }
    }
    lock.showModal();
  }
  let checking = false;
  async function verify() {
    if (checking || document.hidden) return;
    checking = true;
    try {
      const active = await currentAccount();
      // Clear stale views in other tabs only when /me confirms the session is gone.
      if (active === null) notifyTabs();
      if (active?.user_id !== account) return leave(signedOut);
      clearTimeout(deadline);
      deadline = setTimeout(lockView, idleCheckMs);
      if (lock) {
        lock.close();
        lock.remove();
        lock = null;
        document.querySelectorAll("[data-session-locked]").forEach(element => {
          element.hidden = false;
          delete element.dataset.sessionLocked;
        });
      }
    } catch {
      leave(signedOut);
    } finally {
      checking = false;
    }
  }
  document.addEventListener("visibilitychange", () => {
    if (!lock) verify();
  });
  document.addEventListener("htmx:beforeOnLoad", event => {
    const xhr = event.detail.xhr;
    if (xhr.status === 401 || xhr.getResponseHeader("HX-Redirect") === "/login") {
      event.preventDefault();
      if (xhr.status === 401) notifyTabs();
      leave("/login");
    }
  });
}
