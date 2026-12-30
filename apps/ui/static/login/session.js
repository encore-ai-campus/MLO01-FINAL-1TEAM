import {AuthError, currentAccount, logout} from "./local-auth.js?v=20261228c";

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

function clearPackPassword() {
  const password = document.querySelector('#pack-switch-form input[type="password"][name="password"]');
  if (password) password.value = "";
}

function leave(destination) {
  if (leaving) return;
  leaving = true;
  clearHandoff();
  clearPackPassword();
  document.dispatchEvent(new Event("upmutok:session-change"));
  document.body.hidden = true;
  location.replace(destination);
}

function clearHandoff() {
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith("upmutok.gw.handoff.")) sessionStorage.removeItem(key);
    }
    sessionStorage.removeItem("upmutok.login_id");
    sessionStorage.removeItem("upmutok.settings.reauth");
  } catch {}
}

export function signedIn(destination) {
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

// Only a trusted user action can refresh the server deadline. Background
// checks never keep a session alive, even when several tabs share the cookie.
if (account) {
  const idleMs = Number(document.body.dataset.sessionIdle) * 1000;
  const hasDeadline = Number.isSafeInteger(idleMs) && idleMs > 0;
  let lastRenewal = Date.now();
  let timer, deadline, lock, checking = false;
  function schedule(ms) {
    clearTimeout(timer);
    if (!Number.isSafeInteger(ms) || ms <= 0) return;
    deadline = Date.now() + ms;
    timer = setTimeout(() => verify(true), Math.min(ms, 2147483647));
  }
  function lockView(message) {
    clearPackPassword();
    if (!lock) {
      lock = document.createElement("dialog");
      const notice = document.createElement("p");
      notice.setAttribute("role", "alert");
      const resume = document.createElement("button");
      resume.type = "button";
      resume.className = "btn btn-primary";
      resume.textContent = "로그인 상태 다시 확인";
      resume.addEventListener("click", () => verify(false));
      lock.addEventListener("cancel", event => event.preventDefault());
      lock.append(notice, resume);
      document.body.append(lock);
      for (const element of document.body.children) {
        if (element !== lock && !element.hidden) {
          element.hidden = true;
          element.dataset.sessionLocked = "";
        }
      }
      lock.showModal();
    }
    lock.firstChild.textContent = message;
  }
  function unlock() {
    if (!lock) return;
    // Discard any autofill while the form was hidden, without resetting the draft.
    clearPackPassword();
    lock.close();
    lock.remove();
    lock = null;
    document.querySelectorAll("[data-session-locked]").forEach(element => {
      element.hidden = false;
      delete element.dataset.sessionLocked;
    });
  }
  async function verify(observe, initial = false) {
    if (leaving || (document.hidden && !initial)) return;
    if (hasDeadline && Date.now() >= deadline && !lock) {
      lockView("로그인 상태를 확인하고 있습니다.");
    }
    if (checking) return;
    checking = true;
    try {
      const active = await currentAccount(observe);
      if (leaving) return;
      if (active === null) {
        notifyTabs();
        return leave(signedOut);
      }
      if (active.user_id !== account || active.role !== document.body.dataset.sessionRole ||
          (active.dept_code || "") !== document.body.dataset.sessionDept) return leave(signedOut);
      if (!observe) lastRenewal = Date.now();
      if (hasDeadline) {
        const remaining = observe ? active.session_remaining_ms : idleMs;
        if (!Number.isSafeInteger(remaining) || remaining <= 0) throw new AuthError("세션 만료 시간을 확인하지 못했습니다.");
        schedule(remaining);
      }
      unlock();
    } catch (error) {
      if (!leaving) lockView(error instanceof AuthError ? error.message : "세션을 다시 확인해 주세요.");
    } finally {
      checking = false;
    }
  }
  if (hasDeadline) {
    schedule(idleMs);
    const activity = event => {
      if (event.isTrusted && !lock && !document.hidden &&
          Date.now() - lastRenewal >= Math.min(idleMs / 3, 60000)) verify(false);
    };
    for (const name of ["keydown", "pointerdown", "input", "wheel"]) {
      document.addEventListener(name, activity, {passive: true, capture: true});
    }
  }
  // A sign-in can finish between the HTML response and channel subscription.
  // Reconcile once after subscribing, without refreshing an idle session.
  verify(true, true);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) verify(true);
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
