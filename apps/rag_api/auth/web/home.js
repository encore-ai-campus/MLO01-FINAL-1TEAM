const notice = document.querySelector("#notice");
const logout = document.querySelector("#logout");
const panel = document.querySelector("#chat-panel");
const toggle = document.querySelector("#chat-toggle");
const ask = document.querySelector("#ask");
const answer = document.querySelector("#answer");

async function request(path, options) {
  const response = await fetch(path, options);
  if (response.status === 401) {
    location.replace("/login");
    return;
  }
  if (!response.ok) {
    const data = await response.json();
    throw new Error(data.error?.message);
  }
  if (response.status !== 204) return response.json();
}

async function load() {
  try {
    const account = await request("/api/v1/auth/me");
    if (account) {
      document.querySelector("#identity").textContent = account.name;
      document.querySelector("#work-area").hidden = false;
    }
  } catch {
    location.replace("/login");
  }
}

logout.addEventListener("click", async () => {
  logout.disabled = true;
  try {
    await request("/api/v1/auth/logout", {method: "POST"});
    location.replace("/login");
  } catch (error) {
    notice.textContent = error.message || "잠시 뒤 다시 시도해 주세요.";
    logout.disabled = false;
  }
});

toggle.addEventListener("click", () => {
  panel.hidden = !panel.hidden;
  toggle.setAttribute("aria-expanded", String(!panel.hidden));
  toggle.textContent = panel.hidden ? "업무톡 채팅 열기" : "업무톡 채팅 닫기";
});

ask.addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = ask.querySelector("button");
  if (submit.disabled) return;
  submit.disabled = true;
  answer.textContent = "";
  try {
    const result = await request("/api/v1/qa/answers", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({question: ask.elements.question.value}),
    });
    if (result) answer.textContent = result.answer?.map(sentence => sentence.text).join("\n")
      || result.message || "답변을 찾지 못했습니다.";
  } catch (error) {
    answer.textContent = error.message || "연결 상태를 확인하고 다시 시도해 주세요.";
  } finally {
    submit.disabled = false;
  }
});

load();
