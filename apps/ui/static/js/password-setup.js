(() => {
  const byId = (id) => document.getElementById(id);
  const copy = byId("copy-setup-link");
  if (copy) {
    window.addEventListener("pagehide", () => byId("setup-link").remove());
    copy.addEventListener("click", async () => {
      const input = byId("setup-link");
      const result = byId("copy-setup-result");
      try {
        await navigator.clipboard.writeText(input.value);
        result.textContent = "설정 링크를 복사했습니다.";
      } catch {
        input.focus();
        input.select();
        result.textContent = "자동 복사에 실패했습니다. 선택된 링크를 복사해 주세요.";
      }
    });
  }
  for (const date of document.querySelectorAll("[data-setup-date]")) {
    const value = new Date(date.dateTime);
    if (!Number.isNaN(value.valueOf())) date.textContent = value.toLocaleString("ko-KR");
  }

  const form = byId("setup-form");
  if (!form) return;
  let token = window.location.hash.slice(1);
  // Keep the bearer token in memory and out of requests, history and Referer.
  history.replaceState(null, "", window.location.pathname);
  const status = byId("setup-status");
  const retry = byId("setup-retry");
  const password = byId("setup-password");
  const confirmation = byId("setup-confirmation");
  const messages = {
    invalid: "유효하지 않은 링크입니다. 부서장에게 문의해 주세요.",
    expired: "링크가 만료되었습니다. 부서장에게 재발급을 요청해 주세요.",
    used: "이미 사용된 링크입니다. 설정한 비밀번호로 로그인해 주세요.",
    revoked: "재발급으로 무효화된 링크입니다. 새 링크를 사용해 주세요.",
  };
  const send = async (action, data) => {
    const response = await fetch("/password-setup/" + action, {
      method: "POST",
      cache: "no-store",
      credentials: "omit",
      redirect: "error",
      signal: AbortSignal.timeout(15000),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, ...data }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error?.message || "요청을 처리하지 못했습니다.");
    return result;
  };
  const end = (state) => {
    token = "";
    form.reset();
    form.hidden = true;
    retry.hidden = true;
    status.textContent = messages[state] || messages.invalid;
  };
  const verify = async () => {
    retry.hidden = true;
    if (!/^[A-Za-z0-9_-]{43}$/.test(token)) return end("invalid");
    try {
      const result = await send("verify");
      if (result.status !== "valid") return end(result.status);
      byId("setup-identifier").textContent = result.login_id;
      byId("setup-policy").textContent = `최소 ${result.min_length}자, UTF-8 기준 최대 72바이트입니다.`;
      status.textContent = "";
      form.hidden = false;
    } catch (error) {
      status.textContent = error instanceof TypeError || error.name === "TimeoutError"
        ? "연결이 끊겼습니다. 연결을 확인한 뒤 다시 시도해 주세요." : error.message;
      retry.hidden = false;
    }
  };
  retry.addEventListener("click", verify);
  byId("setup-show").addEventListener("change", (event) => {
    password.type = confirmation.type = event.target.checked ? "text" : "password";
  });
  const submit = form.querySelector("button[type=submit]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    if (password.value !== confirmation.value) {
      status.textContent = "두 비밀번호가 일치하지 않습니다.";
      return;
    }
    submit.disabled = true;
    try {
      const result = await send("complete", { password: password.value, confirmation: confirmation.value });
      if (result.status !== "completed") return end(result.status);
      token = "";
      form.reset();
      form.hidden = true;
      const url = new URL("/login", window.location.origin);
      url.searchParams.set("setup", "complete");
      window.location.replace(url);
    } catch (error) {
      status.textContent = error instanceof TypeError || error.name === "TimeoutError"
        ? "설정 결과를 받지 못했습니다. 다시 시도하거나 설정한 비밀번호로 로그인해 주세요." : error.message;
    } finally {
      submit.disabled = false;
    }
  });
  window.addEventListener("pagehide", () => end("invalid"));
  verify();
})();
