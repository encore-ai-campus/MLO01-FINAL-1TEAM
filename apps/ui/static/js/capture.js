/* Capture attachments belong only to the signed-in question desk. */
document.addEventListener("DOMContentLoaded", () => {
  const qaForm = document.getElementById("desk-qa-form");
  const captureTools = document.getElementById("capture-tools");
  const askPanel = document.getElementById("desk-ask-panel");
  if (!qaForm || !captureTools || !window.htmx) return;

  const picker = document.getElementById("capture-file");
  const preview = document.getElementById("capture-preview");
  const zoom = document.getElementById("capture-zoom");
  const dialog = document.getElementById("capture-dialog");
  const enlarged = dialog.querySelector("img");
  const choose = document.getElementById("capture-choose");
  const cancel = document.getElementById("capture-cancel");
  const status = document.getElementById("capture-status");
  let image = null;
  let pending = null;
  captureTools.hidden = false;

  function reset(message = "") {
    image = null;
    picker.value = "";
    if (preview.hasAttribute("src")) URL.revokeObjectURL(preview.src);
    preview.removeAttribute("src");
    if (dialog.open) dialog.close();
    enlarged.removeAttribute("src");
    zoom.hidden = cancel.hidden = true;
    choose.disabled = false;
    choose.querySelector("span").textContent = "캡처 선택";
    cancel.textContent = "첨부 취소";
    status.textContent = message;
    captureTools.removeAttribute("data-attached");
    qaForm.removeAttribute("hx-encoding");
  }

  function clearCapture() {
    if (pending) {
      pending.abort();
      document.querySelector("#ui-result .gw-msg-loading")?.remove();
    }
    reset();
  }
  cancel.addEventListener("click", () => { clearCapture(); choose.focus(); });
  zoom.addEventListener("click", () => {
    enlarged.src = preview.src;
    dialog.showModal();
  });
  dialog.querySelector("button").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => enlarged.removeAttribute("src"));
  choose.addEventListener("click", () => picker.click());
  picker.addEventListener("cancel", clearCapture);
  picker.addEventListener("change", () => {
    const file = picker.files[0];
    reset();
    if (!file) return;
    if (!["image/png", "image/jpeg"].includes(file.type) || !file.size || file.size > 960 * 1024) {
      reset("960KB 이하의 PNG 또는 JPG 이미지를 다시 선택해 주세요.");
      return;
    }
    image = file;
    preview.src = URL.createObjectURL(file);
    zoom.hidden = cancel.hidden = false;
    choose.querySelector("span").textContent = "다시 선택";
    captureTools.dataset.attached = "";
    qaForm.setAttribute("hx-encoding", "multipart/form-data");
  });
  preview.addEventListener("error", () => {
    if (image) reset("이미지를 열 수 없습니다. 다른 캡처를 선택해 주세요.");
  });
  // The picker has no name. Only this request can carry the image, never ordinary QA or PIPE.
  qaForm.addEventListener("htmx:configRequest", event => {
    if (!image) return;
    if (pending || !preview.complete || !preview.naturalWidth) {
      event.preventDefault();
      return;
    }
    event.detail.path = captureTools.dataset.url;
    event.detail.formData.set("image", image, "capture");
  });
  qaForm.addEventListener("htmx:beforeRequest", event => {
    if (!image) return;
    pending = event.detail.xhr;
    choose.disabled = true;
    cancel.textContent = "요청 취소";
    status.textContent = "캡처를 확인하고 있습니다.";
  });
  qaForm.addEventListener("htmx:afterRequest", event => {
    if (pending !== event.detail.xhr) return;
    pending = null;
    reset();
  });
  document.addEventListener("click", event => {
    if (event.target.closest("[data-desk-reset]")) clearCapture();
  });
  window.addEventListener("pagehide", clearCapture);
  new MutationObserver(() => {
    if (askPanel.hidden) clearCapture();
  }).observe(askPanel, { attributes: true, attributeFilter: ["hidden"] });
});
