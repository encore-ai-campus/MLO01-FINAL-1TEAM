"use strict";

const chat = document.querySelector("#work-chat");
const launcher = chat.querySelector(".work-chat-launcher");
const panel = chat.querySelector(".work-chat-panel");
const hint = chat.querySelector(".work-chat-hint");
const log = chat.querySelector(".work-chat-log");
const form = chat.querySelector(".work-chat-compose");
const input = form.elements.question;

function setChatOpen(open) {
  panel.hidden = !open;
  launcher.setAttribute("aria-expanded", String(open));
  launcher.setAttribute("aria-label", open ? "업무톡 채팅 닫기" : "업무톡 채팅 열기");
  launcher.querySelector("img").hidden = open;
  launcher.querySelector("span").hidden = !open;
  if (open) {
    hint.hidden = true;
    input.focus({preventScroll: true});
  } else {
    launcher.focus();
  }
}

function appendChatMessage(text, variant) {
  const message = document.createElement("div");
  message.className = "work-chat-message" + (variant === "user" ? " is-user" : "");
  message.textContent = text;
  log.append(message);
  log.scrollTop = log.scrollHeight;
}

launcher.addEventListener("click", () => setChatOpen(panel.hidden));
chat.addEventListener("keydown", event => {
  if (event.key === "Escape" && !panel.hidden) setChatOpen(false);
});
form.addEventListener("submit", event => {
  input.value = input.value.trim();
  if (!input.value) event.preventDefault();
});
form.addEventListener("htmx:beforeRequest", event => {
  const question = input.value.trim();
  if (!question) {
    event.preventDefault();
    return;
  }
  appendChatMessage(question, "user");
  input.value = "";
});
log.addEventListener("htmx:afterSwap", () => { log.scrollTop = log.scrollHeight; });
for (const eventName of ["htmx:responseError", "htmx:sendError", "htmx:timeout"]) {
  form.addEventListener(eventName, event => {
    if (event.detail.xhr?.getResponseHeader("X-Upmutok-Fragment") !== "true") {
      appendChatMessage("요청을 처리하지 못했어요. 잠시 뒤 다시 시도해 주세요.");
    }
  });
}
