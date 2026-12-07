const form = document.querySelector("#credentials");
const password = document.querySelector("#password");
const notice = document.querySelector("#notice");
const mode = document.querySelector("#mode");
const submit = form.querySelector("button[type=submit]");
let statusMode = false;

const labels = {
  pending: "승인 대기",
  revision_requested: "수정 요청",
  rejected: "반려",
  active: "승인 완료",
};

mode.addEventListener("click", () => {
  statusMode = !statusMode;
  submit.textContent = statusMode ? "신청 상태 확인" : "로그인";
  document.querySelector("#title").textContent = submit.textContent;
  mode.textContent = statusMode ? "로그인으로 돌아가기" : "신청 상태 확인";
  password.value = "";
  notice.textContent = "";
  form.elements.identifier.focus();
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submit.disabled) return;
  submit.disabled = mode.disabled = true;
  notice.textContent = "";
  const endpoint = statusMode ? "applications/status" : "login";
  try {
    const response = await fetch("/api/v1/auth/" + endpoint, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({identifier: form.elements.identifier.value, password: password.value}),
    });
    const data = await response.json();
    if (!response.ok) {
      const retry = response.headers.get("Retry-After") ?? data.error?.retry_after;
      notice.textContent = retry ? retry + "초 후에 다시 시도해 주세요."
        : data.error?.message || "잠시 뒤 다시 시도해 주세요.";
      return;
    }
    if (statusMode) {
      notice.textContent = labels[data.status] || "신청 상태를 확인해 주세요.";
      password.value = "";
    } else if (data.authenticated === true) {
      location.assign("/ui/start");
    } else {
      notice.textContent = "로그인 상태를 확인할 수 없습니다. 다시 시도해 주세요.";
    }
  } catch {
    notice.textContent = "연결 상태를 확인하고 다시 시도해 주세요.";
  } finally {
    submit.disabled = mode.disabled = false;
  }
});
