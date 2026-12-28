(() => {
  const form = document.getElementById("pack-switch-form");
  if (!form) return;
  const status = document.getElementById("pack-result");
  let warning = "";
  const message = text => { status.textContent = text + warning; };
  const errors = {
    400: "전환 사유를 확인하세요. 민감정보는 입력할 수 없습니다.",
    401: "세션이 만료되었습니다. 다시 로그인해 주세요.",
    403: "관리자 권한 또는 재인증을 확인해 주세요. 새로고침 후 다시 시도하세요.",
    409: "전환 조건을 확인하세요. 변경하지 않았습니다.",
    422: "변경할 업무 팩과 전환 사유를 확인하세요.",
    429: "인증 시도 횟수 제한으로 잠겼습니다. 변경하지 않았습니다. 잠시 후 다시 시도하세요.",
    503: "인증 또는 설정 서비스를 사용할 수 없습니다. 다시 요청하지 말고 현재 상태를 확인하세요."
  };

  function synced(data, target) {
    return data?.status === "synced" && data.active_pack === target &&
      data.sync_details?.app === "synced" && data.sync_details?.pipe === "synced";
  }

  async function checkStatus(target) {
    for (let count = 1; count <= 3; count++) {
      message(`동기화 상태 확인 중 (${count}/3). 변경을 다시 요청하지 마세요.`);
      await new Promise(resolve => setTimeout(resolve, 3000));
      try {
        const response = await fetch(form.action, {
          method: "GET", headers: {Accept: "application/json"}, cache: "no-store", redirect: "error", credentials: "same-origin",
          signal: AbortSignal.timeout(3500)
        });
        if ([401, 403].includes(response.status)) return false;
        if (!response.ok) continue;
        const current = await response.json();
        if (synced(current, target)) return true;
        if (current.active_pack !== target) return false;
      } catch {
        // A failed read never retries the change. Only the remaining reads are allowed.
      }
    }
    return false;
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (form.dataset.sent) return;
    form.dataset.sent = "true";
    // Only a fresh settings request can confirm the current pack.
    const snapshot = document.getElementById("pack-snapshot");
    if (snapshot) {
      const note = document.createElement("p");
      note.className = "callout";
      note.textContent = "변경 요청 전의 상태는 숨겼습니다. 아래에서 처리 결과를 확인하세요.";
      snapshot.replaceChildren(note);
    }
    const fields = new URLSearchParams(new FormData(form));
    const target = fields.get("active_pack");
    form.elements.password.value = "";
    form.querySelector("fieldset").disabled = true;
    message("관리자 확인 및 변경 결과를 기다리고 있습니다.");
    try {
      const pending = fetch(form.action, {
        method: "POST", headers: {Accept: "application/json"}, body: fields, credentials: "same-origin", redirect: "error", cache: "no-store"
      });
      fields.delete("password");
      const response = await pending;
      if (!response.ok) {
        let reason = errors[response.status];
        if (response.status === 409) {
          const body = await response.json().catch(() => null);
          if (typeof body?.message === "string" && body.message) reason = body.message;
        }
        message(reason || "변경 결과를 확인할 수 없습니다. 새로고침하여 현재 상태를 확인하세요.");
        return;
      }
      const data = await response.json();
      if (Array.isArray(data.warnings) && data.warnings.includes("WARN:PII_IN_REASON")) {
        warning = " 전환 사유의 개인정보는 가려서 기록했습니다.";
      }
      const partial = data.status === "partial_sync" && data.active_pack === target;
      if (synced(data, target) || (partial && await checkStatus(target))) {
        message("업무 팩이 변경되었습니다. 새로고침하여 최신 설정을 확인하세요.");
      } else {
        message("동기화 상태 점검이 필요합니다. 변경을 다시 요청하지 마세요.");
      }
    } catch {
      message("변경 결과를 확인할 수 없습니다. 다시 요청하지 말고 현재 설정을 확인하세요.");
    }
  });
})();
