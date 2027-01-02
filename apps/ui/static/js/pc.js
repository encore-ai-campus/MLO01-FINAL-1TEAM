(() => {
  const find = selector => document.querySelector(selector);
  const today = find("[data-today]");
  if (today) {
    const now = new Date();
    today.dateTime = now.toISOString();
    today.textContent = new Intl.DateTimeFormat("ko-KR", {dateStyle:"full", timeZone:"Asia/Seoul"}).format(now);
  }
  find("#pc-change-password")?.addEventListener("click", event => location.assign(event.currentTarget.dataset.home + "#change-password"));
  document.addEventListener("DOMContentLoaded", () => {
    if (location.hash === "#change-password" && find("#open-password-change")) {
      history.replaceState(null, "", location.pathname);
      find("#open-password-change").click();
    }
  }, {once: true});
  const grow = find("#pc-grow");
  grow?.addEventListener("click", () => {
    const wide = grow.getAttribute("aria-pressed") === "true";
    grow.setAttribute("aria-pressed", String(!wide));
    grow.setAttribute("aria-label", wide ? "패널 넓히기" : "패널 너비 복원");
  });
  find("#gw-widget-close")?.addEventListener("click", () => find("#gw-fab-btn")?.focus());
  const recent = find("#pc-viewed");
  const toggleHistory = find("[data-history-toggle]");
  toggleHistory?.addEventListener("click", () => {
    const list = find("#sidebar-recent-list");
    list.hidden = !list.hidden;
    toggleHistory.setAttribute("aria-expanded", String(!list.hidden));
  });
  const profile = find(".pc-profile");
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && profile?.open) {
      profile.open = false;
      profile.querySelector("summary").focus();
      event.stopImmediatePropagation();
    }
  }, true);
  document.addEventListener("click", async event => {
    if (profile?.open && !profile.contains(event.target)) profile.open = false;
    const button = event.target.closest("[data-copy-answer]");
    if (!button) return;
    const lines = button.closest(".source-card, .result-section").querySelectorAll("[data-answer-text]");
    const text = Array.from(lines, p => p.innerText).join("\n");
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      button.nextElementSibling.textContent = "답변을 복사했습니다.";
    } catch {
      button.nextElementSibling.textContent = "답변을 선택하고 Ctrl+C로 복사해 주세요.";
    }
  });
  const opened = new Map();
  function updateDocuments() {
    const viewer = find("#ui-result [data-doc-viewer-id]");
    if (!recent || !viewer) return;
    const id = viewer.dataset.docViewerId;
    if (!/^[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}$/.test(id)) return;
    opened.delete(id);
    opened.set(id, viewer.dataset.docViewerTitle);
    if (opened.size > 4) opened.delete(opened.keys().next().value);
    recent.replaceChildren();
    for (const [key, title] of [...opened].reverse()) {
      const link = document.createElement("a");
      link.href = recent.dataset.documentBase.replace("__doc_id__", encodeURIComponent(key));
      link.textContent = title;
      recent.append(link);
    }
  }
  updateDocuments();
  document.addEventListener("htmx:afterSwap", updateDocuments);
  document.addEventListener("upmutok:session-change", () => {
    opened.clear();
    recent?.replaceChildren();
    for (const el of document.querySelectorAll("#gw-widget-history,#gw-widget-result,#ui-result,#desk-thread-history,#desk-thread-title")) el.replaceChildren();
    for (const el of document.querySelectorAll("#gw-search-input,#gw-ask-input,#desk-question,#desk-keyword")) el.value = "";
  });
})();
