import {accounts, AccountError, request, failure} from "./people-request.js";

const password = document.getElementById("password-change");
const center = document.getElementById("people-center");

if (password) {
  const form = password.querySelector("form");
  const outcome = form.querySelector("#password-outcome");
  const submit = form.querySelector("[type=submit]");
  const cancel = form.querySelector("[data-close-password]");
  const current = form.querySelector("#current-secret");
  const next = form.querySelector("#next-secret");
  const repeat = form.querySelector("#repeat-secret");
  document.getElementById("open-password-change").onclick = () => {
    password.showModal();
    current.focus();
  };
  cancel.onclick = () => password.close();
  password.oncancel = event => { if (submit.disabled) event.preventDefault(); };
  password.onclose = () => {
    form.reset();
    outcome.replaceChildren();
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    if (next.value !== repeat.value || next.value === current.value) {
      outcome.textContent = next.value !== repeat.value
        ? "새 비밀번호가 일치하지 않습니다." : "현재와 다른 비밀번호를 입력하세요.";
      repeat.value = "";
      repeat.focus();
      return;
    }
    submit.disabled = cancel.disabled = true;
    outcome.textContent = "변경하고 있습니다.";
    try {
      const pending = request(accounts + "/me/password", {
        password: current.value, new_password: next.value, confirmation: repeat.value
      });
      form.reset();
      const result = await pending;
      if (result.status !== "changed") throw new AccountError(502);
      document.dispatchEvent(new Event("upmutok:session-change"));
      location.replace("/login");
    } catch (error) {
      failure(outcome, error);
      submit.disabled = cancel.disabled = false;
      current.focus();
    }
  };
  const clear = () => {
    form.reset();
    password.close();
  };
  window.addEventListener("pagehide", clear);
  document.addEventListener("upmutok:session-change", clear);
}

if (center && !center.querySelector("#onboarding")) {
  import("./people-center.js").then(module => module.start(center)).catch(() => {
    center.querySelector("#application-state").textContent = "계정 관리 화면을 열지 못했습니다. 페이지를 다시 불러오세요.";
  });
}
