(() => {
  const form = document.getElementById("pack-switch-form");
  if (!form) return;
  const status = document.getElementById("pack-result");
  const message = text => { status.textContent = text; };

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (form.dataset.sent) return;
    form.dataset.sent = "true";
    const fields = new URLSearchParams(new FormData(form));
    form.elements.password.value = "";
    form.querySelector("fieldset").disabled = true;
    message("관리자 확인 및 변경 결과를 기다리고 있습니다.");
    try {
      const pending = fetch(form.action, {
        method: "POST", body: fields, credentials: "same-origin", redirect: "error", cache: "no-store"
      });
      fields.delete("password");
      const response = await pending;
      if (!response.ok) {
        message(response.status === 403 ? "권한 또는 재인증을 확인해 주세요. 다시 시도하려면 새로고침하세요."
          : "변경 결과를 확인할 수 없습니다. 새로고침하여 현재 상태를 확인하세요.");
        return;
      }
      const data = await response.json();
      if (data.status === "synced" && data.active_pack === fields.get("active_pack")) {
        message("업무 팩이 변경되었습니다. 새로고침하여 최신 설정을 확인하세요.");
      } else {
        message("동기화 상태 점검이 필요합니다. 변경을 다시 요청하지 마세요.");
      }
    } catch {
      message("변경 결과를 확인할 수 없습니다. 다시 요청하지 말고 현재 설정을 확인하세요.");
    }
  });
})();
