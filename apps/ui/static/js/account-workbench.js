(() => {
  const search = document.querySelector("#pending-search");
  if (search) {
    const rows = Array.from(document.querySelectorAll(".people-row"));
    const status = document.querySelector("#pending-count");
    search.hidden = false;
    search.addEventListener("input", () => {
      const text = search.value.trim().toLowerCase();
      let count = 0;
      for (const row of rows) {
        row.hidden = !row.querySelector(".people-person").textContent.toLowerCase().includes(text);
        if (!row.hidden) count++;
      }
      status.hidden = !text;
      status.textContent = count ? `검색 결과 ${count}건` : "검색 결과가 없습니다. 이름, 아이디 또는 요청 부서를 확인하세요.";
    });
  }

  const dialog = document.querySelector("#account-confirm");
  const action = document.querySelector("#confirm-action");
  const note = document.querySelector("#confirm-description");
  const back = document.querySelector("#confirm-back");
  let current = null;
  let sending = false;
  let confirmed = false;
  const forms = document.querySelectorAll("form[data-account-action]");
  for (const form of forms) {
    const name = form.elements.namedItem("name");
    name?.addEventListener("input", () => name.setCustomValidity(""));
    form.addEventListener("reset", () => name?.setCustomValidity(""));
    form.addEventListener("submit", event => {
      if (sending || !confirmed || current !== form) event.preventDefault();
      if (sending) return;
      if (confirmed && current === form) {
        sending = true;
        form.setAttribute("aria-busy", "true");
        form.querySelector('button[type="submit"]').disabled = true;
        dialog.close();
        return;
      }
      if (name && !name.value.trim()) {
        name.setCustomValidity("팀원의 이름을 입력하세요.");
        name.reportValidity();
        return;
      }
      const field = key => form.elements.namedItem(key);
      const selected = key => field(key).selectedOptions[0].textContent.trim();
      note.textContent = name
        ? `${name.value.trim()} · ${field("identifier").value}\n이 정보로 계정을 신청할까요?`
        : `${form.querySelector(".people-person b").textContent} · ${form.querySelector(".people-person span").textContent}\n${selected("dept_code")} · ${selected("role")} 권한으로 승인할까요?`;
      current = form;
      dialog.showModal();
    });
  }
  back.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (!dialog.open) { current = null; note.textContent = ""; }
  });
  action.addEventListener("click", () => {
    if (!current || !dialog.open || sending) return;
    confirmed = true;
    try { current.requestSubmit(); } finally { confirmed = false; }
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted && sending) location.reload();
  });
})();
