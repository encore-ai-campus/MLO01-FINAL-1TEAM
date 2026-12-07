"use strict";

const applicationsPath = "/api/v1/auth/applications";
const accountStatus = document.querySelector("#account-status");

async function accountRequest(path, data, expectedStatus = 200) {
  const options = {cache: "no-store", redirect: "error"};
  if (data) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(data);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("서버 연결을 확인한 뒤 다시 시도해 주세요.");
  }
  if (response.status === 401) {
    location.replace("/login");
    throw new Error("다시 로그인해 주세요.");
  }
  const payload = await response.json().catch(() => null);
  if (response.status !== expectedStatus || !payload) {
    throw new Error(payload?.error?.message || "계정 요청을 처리하지 못했습니다.");
  }
  return payload;
}

function submitAccountForm(form, status, action) {
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const button = form.querySelector("button[type=submit]");
    if (button.disabled) return;
    button.disabled = true;
    status.textContent = "";
    try {
      await action(Object.fromEntries(new FormData(form)));
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}

const registrationForm = document.querySelector("#team-registration");
if (registrationForm) {
  const passwordPanel = document.querySelector("#initial-password");
  const loginId = document.querySelector("#initial-login-id");
  const password = document.querySelector("#initial-password-value");
  const copyButton = document.querySelector("#copy-registration");
  const copyStatus = document.querySelector("#copy-registration-status");
  const clearPassword = () => {
    loginId.textContent = "";
    password.textContent = "";
    copyStatus.textContent = "";
    passwordPanel.hidden = true;
  };
  document.querySelector("#hide-password").addEventListener("click", clearPassword);
  window.addEventListener("pagehide", clearPassword);
  copyButton.addEventListener("click", async () => {
    const visiblePassword = password.textContent;
    if (passwordPanel.hidden || !visiblePassword || copyButton.disabled) return;
    copyButton.disabled = true;
    let message;
    try {
      await navigator.clipboard.writeText(`아이디 · ${loginId.textContent}\n초기 비밀번호 · ${visiblePassword}`);
      message = "아이디와 초기 비밀번호를 복사했습니다.";
    } catch {
      message = "복사할 수 없습니다. 화면에서 아이디와 비밀번호를 직접 복사해 주세요.";
    } finally {
      copyButton.disabled = false;
    }
    if (!passwordPanel.hidden && password.textContent === visiblePassword) copyStatus.textContent = message;
  });
  submitAccountForm(registrationForm, accountStatus, async data => {
    const identifier = data.identifier.trim().toLowerCase();
    const account = await accountRequest(applicationsPath, {
      identifier, name: data.name.trim(),
    }, 201);
    if (account.status !== "pending" || !account.initial_password) {
      throw new Error("등록 결과를 확인해 주세요.");
    }
    loginId.textContent = account.login_id || identifier;
    password.textContent = account.initial_password;
    copyStatus.textContent = "";
    passwordPanel.hidden = false;
    registrationForm.reset();
    accountStatus.textContent = "등록했습니다. 관리자 승인 후 로그인할 수 있습니다.";
  });
}

const pendingAccounts = document.querySelector("#pending-accounts");
if (pendingAccounts) {
  const reload = document.querySelector("#reload-accounts");
  const template = document.querySelector("#approval-form");
  const pendingCount = document.querySelector("#pending-account-count");
  const emptyText = "승인 대기 중인 계정이 없습니다.";
  let approvalsInProgress = 0;

  function refreshCount() {
    pendingCount.textContent = `${pendingAccounts.childElementCount}건`;
  }

  function applicationCard(account) {
    const card = template.content.firstElementChild.cloneNode(true);
    card.querySelector("h3").textContent = `${account.name} (${account.login_id})`;
    const form = card.querySelector("form");
    form.elements.dept_code.value = account.requested_dept_code || "";
    if (form.elements.dept_code.selectedIndex < 0) form.elements.dept_code.value = "";
    submitAccountForm(form, card.querySelector("[role=status]"), async data => {
      approvalsInProgress += 1;
      reload.disabled = true;
      try {
        await accountRequest(`${applicationsPath}/${encodeURIComponent(account.user_id)}/approve`, data);
        card.remove();
        refreshCount();
        accountStatus.textContent = pendingAccounts.childElementCount ? "계정을 승인했습니다."
          : "계정을 승인했습니다. " + emptyText;
      } finally {
        approvalsInProgress -= 1;
        reload.disabled = approvalsInProgress > 0;
      }
    });
    return card;
  }

  async function loadApplications() {
    reload.disabled = true;
    pendingAccounts.replaceChildren();
    pendingCount.textContent = "—";
    accountStatus.textContent = "승인 대기 목록을 불러오는 중입니다.";
    try {
      const result = await accountRequest(applicationsPath);
      if (!Array.isArray(result.applications)) throw new Error("승인 대기 목록을 확인할 수 없습니다.");
      pendingAccounts.replaceChildren(...result.applications.map(applicationCard));
      refreshCount();
      accountStatus.textContent = result.applications.length ? "" : emptyText;
    } catch (error) {
      accountStatus.textContent = error.message;
    } finally {
      reload.disabled = false;
    }
  }
  reload.addEventListener("click", loadApplications);
  loadApplications();
}
