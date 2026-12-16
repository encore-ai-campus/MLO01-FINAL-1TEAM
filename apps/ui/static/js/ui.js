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
  if (!target || event.detail.elt?.closest("#work-chat") ||
      event.detail.xhr?.getResponseHeader("X-Upmutok-Fragment") === "true") return;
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
    if (response.ok || response.status === 401) location.assign("/login");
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

const compactMenu = document.querySelector(".erp-nav-menu");
if (compactMenu) {
  document.addEventListener("click", event => {
    if (!compactMenu.contains(event.target) || event.target.closest(".erp-nav-popover a")) {
      compactMenu.open = false;
    }
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && compactMenu.open) {
      compactMenu.open = false;
      compactMenu.querySelector("summary").focus();
    }
  });
}
