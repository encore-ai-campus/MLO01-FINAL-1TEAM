"use strict";

document.addEventListener("htmx:beforeSwap", event => {
  if (event.detail.xhr.getResponseHeader("X-Upmutok-Fragment") === "true") {
    event.detail.shouldSwap = true;
  }
});

document.addEventListener("htmx:afterSwap", event => {
  const citation = event.detail.target.querySelector("#ui-citation");
  if (citation) citation.focus();
});

function showRequestError(event) {
  const target = document.querySelector("#ui-result");
  if (!target || event.detail.xhr?.getResponseHeader("X-Upmutok-Fragment") === "true") return;
  const loginUrl = document.querySelector("#ui-session")?.dataset.login;
  if (event.detail.xhr?.status === 401 && loginUrl) {
    window.location.replace(loginUrl);
    return;
  }
  const notice = document.createElement("p");
  notice.className = "state-note";
  notice.setAttribute("role", "alert");
  notice.textContent = event.detail.xhr?.status === 413
    ? "입력한 내용이 너무 길어요."
    : "요청을 처리하지 못했어요. 잠시 뒤 다시 시도해 주세요.";
  target.replaceChildren(notice);
}

document.addEventListener("htmx:responseError", showRequestError);
document.addEventListener("htmx:sendError", showRequestError);
document.querySelector("#ui-citation")?.focus();

document.querySelector("#ui-logout")?.addEventListener("submit", async event => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  try {
    const response = await fetch(event.currentTarget.action, {method: "POST"});
    if (response.ok) location.assign("/ui");
    else showRequestError({detail: {}});
  } catch {
    showRequestError({detail: {}});
  } finally {
    button.disabled = false;
  }
});

const modes = [...document.querySelectorAll("#question-desk-home .desk-modes button")];
function selectDeskMode(selected) {
  for (const button of modes) {
    const active = button === selected;
    button.setAttribute("aria-pressed", String(active));
    document.getElementById(button.getAttribute("aria-controls")).hidden = !active;
  }
}
for (const button of modes) {
  button.addEventListener("click", () => selectDeskMode(button));
}
if (modes.length) {
  selectDeskMode(modes.find(button => button.getAttribute("aria-pressed") === "true"));
}

const qaForm = document.querySelector("#desk-qa-form");
if (qaForm) {
  const questionInput = qaForm.elements.question;
  const documentInput = qaForm.elements.doc_ids;
  const scope = document.querySelector("#desk-qa-scope");
  const scopeTitle = document.querySelector("#desk-qa-scope-title");
  const askMode = modes.find(button => button.dataset.mode === "ask");

  function revealQuestionActions(container) {
    for (const button of container.querySelectorAll("[data-ask-doc], [data-qa-suggestion]")) {
      button.hidden = false;
    }
  }

  revealQuestionActions(document);
  document.addEventListener("htmx:afterSwap", event => revealQuestionActions(event.detail.target));
  document.addEventListener("click", event => {
    const action = event.target.closest("[data-ask-doc], [data-qa-suggestion]");
    if (!action) return;
    if (action.dataset.askDoc) {
      documentInput.value = action.dataset.askDoc;
      scopeTitle.textContent = "선택 문서 · " + action.dataset.docTitle;
      scope.hidden = false;
    } else {
      questionInput.value = action.dataset.qaSuggestion;
    }
    selectDeskMode(askMode);
    questionInput.focus();
  });
  document.querySelector("#desk-qa-scope-clear").addEventListener("click", () => {
    documentInput.value = "";
    scope.hidden = true;
    questionInput.focus();
  });
}

const session = document.querySelector("#ui-session");
if (session) {
  const accountName = document.querySelector("#ui-session-name");
  const logout = document.querySelector("#ui-session-logout");
  const roleLinks = session.querySelectorAll("[data-session-role]");
  const notice = document.querySelector("#ui-session-notice");
  const signIn = () => window.location.replace(session.dataset.login);

  async function refreshSession() {
    try {
      const response = await fetch(session.dataset.me, {cache: "no-store"});
      if (response.status === 401) return signIn();
      if (!response.ok) throw new Error();
      const account = await response.json();
      accountName.textContent = account.name || account.dept_code || "";
      accountName.hidden = !accountName.textContent;
      for (const link of roleLinks) link.hidden = link.dataset.sessionRole !== account.role;
      logout.hidden = false;
      notice.textContent = "";
    } catch {
      notice.textContent = "로그인 상태를 확인하지 못했어요.";
    }
  }

  logout.addEventListener("click", async () => {
    logout.disabled = true;
    notice.textContent = "";
    try {
      const response = await fetch(session.dataset.logout, {method: "POST"});
      if (response.status === 204 || response.status === 401) return signIn();
      throw new Error();
    } catch {
      notice.textContent = "로그아웃에 실패했어요. 다시 시도해 주세요.";
      logout.disabled = false;
    }
  });
  window.addEventListener("pageshow", refreshSession);
}
