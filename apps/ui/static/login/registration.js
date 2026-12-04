"use strict";

const notice = document.querySelector("#registration-notice");
const registrationForm = document.querySelector("#team-registration");
const review = document.querySelector("#admin-review");
const pendingList = document.querySelector("#pending-accounts");
const applicationsPath = "/api/v1/auth/applications";

async function request(path, data) {
  const options = {cache: "no-store"};
  if (data) Object.assign(options, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(data),
  });
  const response = await fetch(path, options);
  if (response.status === 401) {
    location.replace("/login");
    throw new Error("로그인이 필요합니다.");
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error?.message || "요청을 처리하지 못했습니다.");
  return payload;
}

function submit(form, handler) {
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const button = form.querySelector("button[type=submit]");
    if (button.disabled) return;
    button.disabled = true;
    notice.textContent = "";
    try {
      await handler(Object.fromEntries(new FormData(form)));
    } catch (error) {
      notice.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}

function showApplication(account) {
  const item = document.createElement("li");
  const title = document.createElement("p");
  title.textContent = account.name + " (" + account.login_id + ")";
  const form = document.createElement("form");
  form.className = "form";
  form.method = "post";
  form.innerHTML = `
    <label>확정 부서 코드 <input name="dept_code" maxlength="32" required></label>
    <label>역할 <select name="role"><option value="employee">직원</option><option value="new_hire">신입</option></select></label>
    <button type="submit" class="btn btn-primary">승인하고 활성화</button>`;
  form.elements.dept_code.value = account.requested_dept_code ?? "";
  submit(form, async data => {
    await request(applicationsPath + "/" + encodeURIComponent(account.user_id) + "/approve", data);
    item.remove();
    notice.textContent = "계정을 승인했습니다. 비밀번호가 설정된 계정은 로그인할 수 있습니다.";
    if (!pendingList.children.length) pendingList.textContent = "대기 중인 계정이 없습니다.";
  });
  item.append(title, form);
  return item;
}

submit(registrationForm, async data => {
  await request(applicationsPath, data);
  registrationForm.reset();
  notice.textContent = "계정을 등록했습니다. 로그인하려면 관리자 승인과 비밀번호 설정이 필요합니다.";
});

async function openRegistration() {
  try {
    const account = await request("/api/v1/auth/me");
    if (account.role === "dept_manager") {
      registrationForm.hidden = false;
    } else if (account.role === "admin") {
      const result = await request(applicationsPath);
      pendingList.replaceChildren(...result.applications.map(showApplication));
      if (!pendingList.children.length) pendingList.textContent = "대기 중인 계정이 없습니다.";
      review.hidden = false;
    }
  } catch (error) {
    notice.textContent = error.message;
  }
}

openRegistration();
