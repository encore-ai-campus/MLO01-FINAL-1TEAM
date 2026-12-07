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
