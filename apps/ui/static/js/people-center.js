import {accounts, applications, AccountError, failure, request} from "./people-request.js";

const roles = {admin: "시스템 관리자", company_admin: "전사 관리자", dept_manager: "부서장", employee: "일반 직원", new_hire: "신입 사원"};
const enrollmentRoles = new Set(["admin", "dept_manager", "employee", "new_hire"]);
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const states = {pending: "대기", active: "사용 중", locked: "잠김", inactive: "비활성",
  approved: "승인", rejected: "반려", cancelled: "취소"};
const actions = {
  apply: ["계정 신청", "pending"], head: ["부서장 등록", "approved"],
  approve: ["승인", "approved"], reject: ["반려", "rejected"], cancel: ["신청 취소", "cancelled"],
  lock: ["계정 잠금", "locked"], unlock: ["잠금 해제", "active"], deactivate: ["비활성화", "inactive"]
};

function node(tag, value) {
  const element = document.createElement(tag);
  element.textContent = value;
  return element;
}

function button(label, handler) {
  const element = node("button", label);
  element.type = "button";
  element.className = "btn btn-secondary btn-sm";
  element.onclick = handler;
  return element;
}

function roleLabel(code) {
  return Object.hasOwn(roles, code) ? roles[code] : code;
}

function valid(row, key) {
  if (!row || typeof row[key] !== "string" || !uuid.test(row[key]) ||
      typeof row.name !== "string" || !row.name.trim() ||
      typeof row.dept_code !== "string" || !row.dept_code.trim()) return false;
  // Directory roles are display data. They never grant access or expand enrollment.
  if (key === "user_id") {
    return typeof row.role === "string" && /^[a-z][a-z0-9_]{1,31}$/.test(row.role) &&
      row.role !== "system" && ["pending", "active", "locked", "inactive"].includes(row.status);
  }
  return enrollmentRoles.has(row.role) && (key === "recipient" ||
    ["pending", "approved", "rejected", "cancelled"].includes(row.status));
}

export function start(center) {
  const find = selector => center.querySelector(selector);
  const admin = center.dataset.role === "admin";
  const recipient = find("#candidate-recipient");
  const apply = find("#apply-account");
  const filter = find("#application-filter");
  const directory = find("#directory-query");
  const dept = find("#directory-dept");
  const role = find("#directory-role");
  const dialog = find("#account-detail");
  const form = find("#detail-operation");
  const choices = find(".people-choices");
  const fieldset = find("fieldset");
  const secret = find("#operation-password");
  const submit = find("#operation-submit");
  const close = find("[data-close-detail]");
  const feedback = find("#detail-status");
  const result = find("#people-result");
  const controllers = new Map();
  let selected, operation, debounce, pendingChange;
  let candidates = [], queue = [], users = [];

  // Do not let a slow search overwrite a newer list or a closed detail.
  async function read(path, status, consume) {
    controllers.get(status)?.abort();
    const controller = new AbortController();
    controllers.set(status, controller);
    status.textContent = "확인하고 있습니다.";
    try {
      const response = await request(path, undefined, controller.signal);
      if (controller.signal.aborted) return;
      status.replaceChildren();
      consume(response);
    } catch (error) {
      if (!controller.signal.aborted) failure(status, error);
    }
  }

  function refreshCandidates() {
    candidates = [];
    recipient.replaceChildren(new Option("대상을 선택하세요", ""));
    recipient.disabled = apply.disabled = true;
    const status = find("#candidate-state");
    return read(accounts + "/candidates", status, data => {
      if (!Array.isArray(data.candidates) || !data.candidates.every(row =>
        valid(row, "recipient") && (admin ? row.role === "dept_manager" : ["employee", "new_hire"].includes(row.role))
      )) throw new AccountError(502);
      candidates = data.candidates;
      for (const row of candidates) {
        recipient.add(new Option([row.name, row.dept_code, roles[row.role]].join(" · "), row.recipient));
      }
      recipient.disabled = !candidates.length;
      status.textContent = !candidates.length ? "등록 가능한 인사 정보가 없습니다." :
        admin ? "독립 심사 근거가 있는 부서장만 등록할 수 있습니다." : "소속과 역할은 인사 정보를 따릅니다.";
    });
  }

  function render(isUser) {
    const table = find(isUser ? "#account-directory table" : "#applications table");
    const rows = isUser ? users.filter(row => (!dept.value || row.dept_code === dept.value) &&
      (!role.value || row.role === role.value)) : queue.filter(row => !filter.value || row.status === filter.value);
    table.hidden = !rows.length;
    table.tBodies[0].replaceChildren();
    for (const row of rows) {
      const tr = table.tBodies[0].insertRow();
      tr.dataset[isUser ? "user" : "application"] = isUser ? row.user_id : row.id;
      const title = tr.insertCell();
      title.textContent = row.name;
      if (isUser) title.append(node("small", row.login_id));
      tr.insertCell().textContent = row.dept_code;
      tr.insertCell().textContent = roleLabel(row.role);
      const tag = node("span", states[row.status]);
      tag.dataset.state = row.status;
      tr.insertCell().append(tag);
      const view = button("상세 보기", () => detail(row, isUser));
      view.dataset.view = "";
      view.setAttribute("aria-label", row.name + " 상세 보기");
      tr.insertCell().append(view);
    }
    find(isUser ? "#directory-state" : "#application-state").textContent =
      (rows.length ? rows.length + "건" : "조건에 맞는 결과가 없습니다.") +
      ((isUser ? users : queue).length >= 100 ? " · 조회된 100건 기준" : "");
  }

  function load(isUser) {
    const change = pendingChange?.isUser === isUser ? pendingChange : null;
    if (change) {
      controllers.get(change.notice)?.abort();
      change.notice.replaceChildren();
      change.direct = false;
    }
    const status = find(isUser ? "#directory-state" : "#application-state");
    const query = isUser ? directory.value.trim() : "";
    const path = isUser ? accounts + (query ? "?query=" + encodeURIComponent(query) : "") : applications;
    if (isUser) users = [];
    else queue = [];
    render(isUser);
    const filters = isUser ? [dept, role] : [filter];
    for (const field of filters) field.disabled = true;
    return read(path, status, data => {
      const records = isUser ? data.accounts : data.applications;
      if (!Array.isArray(records) || !records.every(row => valid(row, isUser ? "user_id" : "id"))) {
        throw new AccountError(502);
      }
      if (isUser) {
        users = records;
        const known = new Set(Array.from(dept.options, option => option.value));
        for (const code of new Set(users.map(row => row.dept_code))) {
          if (!known.has(code)) dept.add(new Option(code, code));
        }
        const roleCodes = new Set(Array.from(role.options, option => option.value));
        for (const code of new Set(users.map(row => row.role))) {
          if (!roleCodes.has(code)) role.add(new Option(roleLabel(code), code));
        }
      } else queue = records;
      for (const field of filters) field.disabled = false;
      render(isUser);
      if (change && change === pendingChange) {
        const matches = records.filter(row => row[change.key] === change.id);
        if (matches.length === 1) confirmChange(change, matches[0]);
        // A filtered or capped page cannot establish that a target is absent.
        if (!matches.length && (query || records.length >= 100)) change.direct = true;
      }
    });
  }

  function clearResult() {
    if (pendingChange) {
      controllers.get(pendingChange.notice)?.abort();
      controllers.delete(pendingChange.notice);
    }
    pendingChange = null;
    result.replaceChildren();
    delete result.dataset.pending;
  }

  function confirmChange(change, row) {
    if (pendingChange !== change || !valid(row, change.key) || row[change.key] !== change.id ||
        row.status !== change.expected || (change.action === "apply" && row.recipient !== change.target)) return;
    clearResult();
    result.textContent = row.name + " · " + actions[change.action][0] + " 처리 결과 · " + states[row.status];
    if (change.action === "head") result.textContent += " · 본인이 최초 비밀번호를 설정해야 합니다.";
    if (change.action === "apply") result.textContent += " · 인사 심사와 시스템 관리자 승인이 필요합니다.";
  }

  function awaitChange(change) {
    pendingChange = change;
    change.notice = node("span", "");
    result.dataset.pending = "true";
    const retry = button("상태 다시 확인", () => {
      if (pendingChange !== change) return;
      if (!change.direct) return load(change.isUser);
      const base = change.isUser ? accounts : applications;
      read(base + "/" + change.id, change.notice, row => confirmChange(change, row));
    });
    result.replaceChildren(change.name + " · " + actions[change.action][0] +
      " 요청 처리됨 · 상태 확인 필요 ", retry, change.notice);
  }

  function refresh() {
    clearTimeout(debounce);
    refreshCandidates();
    load(false);
    if (admin) load(true);
  }

  function facts(row) {
    const list = find(".people-facts");
    const items = [["이름", row.name], ["소속 부서", row.dept_code], ["역할", roleLabel(row.role)]];
    if (row.login_id) items.push(["아이디", row.login_id]);
    if (row.status) items.push(["현재 상태", states[row.status]]);
    for (const [label, value] of items) list.append(node("dt", label), node("dd", value));
  }

  function prepare(action, path, row, target) {
    operation = {action, path, row, target};
    choices.replaceChildren();
    fieldset.hidden = fieldset.disabled = submit.hidden = false;
    const label = actions[action][0];
    submit.textContent = label;
    find("legend").textContent = label + " 작업을 확인합니다.";
    feedback.textContent = ["deactivate", "lock"].includes(action) ? "진행 중인 세션이 종료됩니다." : "";
    secret.focus();
  }

  function detail(row, isUser) {
    if (!pendingChange) clearResult();
    const key = isUser ? "user_id" : "id";
    const path = (isUser ? accounts : applications) + "/" + row[key];
    find("#detail-title").textContent = isUser ? "사용자 계정 상세" : "신청 상세";
    dialog.showModal();
    read(path, feedback, current => {
      if (!valid(current, key) || current[key] !== row[key]) throw new AccountError(502);
      facts(current);
      const available = [];
      if (isUser && admin && current.user_id !== document.body.dataset.sessionAccountId) {
        if (current.status === "active") available.push("lock", "deactivate");
        if (current.status === "locked") available.push("unlock", "deactivate");
      } else if (!isUser && current.status === "pending") {
        if (admin && current.can_approve === true) available.push("approve", "reject");
        if (current.can_cancel === true) available.push("cancel");
      }
      for (const action of available) {
        const item = button(actions[action][0], () => prepare(action, path + "/" + action, current));
        item.dataset.operation = action;
        choices.append(item);
      }
    });
  }

  recipient.onchange = () => {
    selected = candidates.find(row => row.recipient === recipient.value);
    apply.disabled = !selected;
  };
  apply.onclick = () => {
    if (!selected || !candidates.includes(selected)) return;
    if (!pendingChange) clearResult();
    find("#detail-title").textContent = admin ? "부서장 등록" : "팀원 계정 신청";
    facts(selected);
    dialog.showModal();
    prepare(admin ? "head" : "apply", admin ? accounts + "/department-head" : applications, selected, selected.recipient);
  };
  function reset() {
    controllers.get(feedback)?.abort();
    operation = null;
    form.reset();
    fieldset.hidden = fieldset.disabled = submit.hidden = true;
    choices.replaceChildren();
    feedback.replaceChildren();
    find(".people-facts").replaceChildren();
  }
  reset();
  close.onclick = () => dialog.close();
  dialog.oncancel = event => { if (submit.disabled) event.preventDefault(); };
  dialog.onclose = reset;
  form.onsubmit = async event => {
    event.preventDefault();
    if (!operation || submit.disabled) return;
    submit.disabled = close.disabled = true;
    feedback.textContent = "처리하고 있습니다.";
    clearResult();
    const {action, path, target, row} = operation;
    try {
      const pending = request(path, {recipient: target, password: secret.value});
      secret.value = "";
      const data = await pending;
      if (data.status !== actions[action][1] ||
          (action === "apply" && (typeof data.id !== "string" || !uuid.test(data.id)))) throw new AccountError(502);
      if (!dialog.open) return;
      dialog.close();
      // A head is provisioned as a pending account until its first password is set.
      const isUser = ["head", "lock", "unlock", "deactivate"].includes(action);
      const id = action === "head" ? target : action === "apply" ? data.id : isUser ? row.user_id : row.id;
      awaitChange({action, id, target, name: row.name, isUser, key: isUser ? "user_id" : "id",
        expected: action === "head" ? "pending" : data.status});
      if (action === "apply") filter.value = "pending";
      refresh();
    } catch (error) {
      failure(feedback, error);
      if (action === "approve" && error.status === 409) {
        feedback.textContent = "승인되지 않았습니다. 해당 신청의 인사 심사 근거와 현재 상태를 확인하세요.";
      }
      secret.focus();
    } finally {
      submit.disabled = close.disabled = false;
    }
  };
  filter.onchange = () => render(false);
  find("#people-refresh").onclick = () => {
    if (!pendingChange) clearResult();
    refresh();
  };
  if (admin) {
    directory.oninput = () => {
      clearTimeout(debounce);
      debounce = setTimeout(() => load(true), 300);
    };
    dept.onchange = role.onchange = () => render(true);
    find("#directory-refresh").onclick = () => load(true);
  }
  function clear() {
    clearTimeout(debounce);
    clearResult();
    for (const controller of controllers.values()) controller.abort();
    dialog.close();
    reset();
    selected = null;
    users = queue = candidates = [];
    center.replaceChildren();
  }
  window.addEventListener("pagehide", clear);
  document.addEventListener("upmutok:session-change", clear);
  refresh();
}
