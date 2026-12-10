"use strict";

const uploadForm = document.querySelector("#ingestion-upload");
const uploadButton = uploadForm.querySelector("button[type=submit]");
const jobRefresh = document.querySelector("#refresh-upload");
const jobBadge = document.querySelector("#ingestion-badge");
const uploadDetail = document.querySelector("#ingestion-detail");
const loginAgain = document.querySelector("#ingestion-login");
const uploadPath = "/admin/v1/ingestion/uploads";
const jobIdPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const accountId = uploadForm.dataset.accountId;
const storageKey = jobIdPattern.test(accountId) ? `upmutok.ingestion:${accountId.toLowerCase()}` : null;
const jobLabels = new Map([
  ["accepted", "접수 완료"], ["processing", "적재 중"],
  ["published", "게시 완료"], ["pending_review", "검토 대기"],
  ["rejected", "반려"], ["skipped", "중복으로 건너뜀"], ["failed", "적재 실패"],
]);
const terminalStatuses = new Set(["published", "pending_review", "rejected", "skipped", "failed"]);
let currentJob;

function saveJobId(id) {
  if (!storageKey) return;
  try {
    if (id) sessionStorage.setItem(storageKey, id);
    else sessionStorage.removeItem(storageKey);
  } catch {
    // Tracking still works on this page if storage is unavailable.
  }
}

function resumeJob() {
  if (!storageKey) return;
  let id;
  try {
    id = sessionStorage.getItem(storageKey);
  } catch {
    return;
  }
  if (!jobIdPattern.test(id)) return;
  currentJob = {id, path: `${uploadPath}/${id}`};
  uploadButton.disabled = true;
  startPolling(currentJob);
}

function showJobStatus(job, data) {
  if (data?.job_id !== job.id || !jobLabels.has(data.status)) return false;
  jobBadge.hidden = false;
  jobBadge.textContent = jobLabels.get(data.status);
  const finished = terminalStatuses.has(data.status);
  const info = [data.doc_id || job.docId];
  if (Number.isInteger(data.queue_position) && data.queue_position > 0) info.push(`대기 순번 ${data.queue_position}`);
  const warnings = data.warnings?.length || job.warnings;
  if (warnings) info.push(`경고 ${warnings}건`);
  if (Array.isArray(data.errors) && data.errors.length) info.push(data.errors.join(", "));
  if (job.polling) {
    info.push(finished ? "상태 조회로 확인했습니다." : "실시간 연결이 끊겨 상태를 주기적으로 확인합니다.");
  }
  uploadDetail.textContent = info.filter(Boolean).join(" · ");
  if (finished) endJob(job);
  return true;
}

function stopTracking(job) {
  job.events?.close();
  job.events = null;
  clearTimeout(job.poll);
  job.controller?.abort();
  job.controller = null;
}

function endJob(job, {sessionExpired = false} = {}) {
  stopTracking(job);
  if (!sessionExpired) saveJobId(null);
  currentJob = null;
  jobRefresh.hidden = true;
  uploadButton.disabled = sessionExpired;
}

function pauseTracking(job, message) {
  stopTracking(job);
  uploadDetail.textContent = message;
  jobRefresh.hidden = false;
}

function startPolling(job) {
  if (currentJob !== job) return;
  stopTracking(job);
  job.polling = true;
  uploadDetail.textContent = "실시간 연결이 끊겨 상태를 주기적으로 확인합니다.";
  let remaining = 45;

  async function poll() {
    const controller = new AbortController();
    job.controller = controller;
    try {
      const response = await fetch(job.path, {
        cache: "no-store", redirect: "error",
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]),
      });
      if (currentJob !== job || controller.signal.aborted) return;
      if ([401, 403, 404].includes(response.status)) {
        const sessionExpired = response.status === 401;
        endJob(job, {sessionExpired});
        jobBadge.hidden = true;
        jobBadge.textContent = "";
        loginAgain.hidden = !sessionExpired;
        uploadDetail.textContent = sessionExpired ? "다시 로그인한 뒤 같은 작업을 확인할 수 있습니다."
          : "이 작업을 조회할 수 없습니다.";
        return;
      }
      if (response.ok) {
        const data = await response.json();
        if (currentJob !== job || controller.signal.aborted) return;
        showJobStatus(job, data);
      }
    } catch {
      // A transient error can be retried without submitting the document again.
    }
    if (currentJob !== job || controller.signal.aborted) return;
    remaining -= 1;
    if (remaining > 0) job.poll = setTimeout(poll, 1000);
    else pauseTracking(job, "적재 상태를 계속 확인하려면 상태 다시 확인을 눌러 주세요.");
  }
  poll();
}

function trackEvents(job) {
  if (!window.EventSource) {
    startPolling(job);
    return;
  }
  const events = new EventSource(`${job.path}/events`);
  job.events = events;
  events.addEventListener("status", event => {
    if (currentJob !== job || job.events !== events) return;
    let data;
    try {
      data = JSON.parse(event.data);
    } catch {
      startPolling(job);
      return;
    }
    if (!showJobStatus(job, data)) startPolling(job);
  });
  events.addEventListener("error", () => {
    if (job.events === events) startPolling(job);
  });
}

function setDocumentField() {
  const version = uploadForm.elements.mode.value === "new_version";
  const docId = uploadForm.elements.doc_id;
  document.querySelector("#ingestion-doc-id").hidden = !version;
  docId.disabled = !version;
  docId.required = version;
}

uploadForm.elements.mode.addEventListener("change", setDocumentField);
jobRefresh.addEventListener("click", () => {
  if (!currentJob) return;
  jobRefresh.hidden = true;
  startPolling(currentJob);
});
window.addEventListener("pagehide", () => {
  if (currentJob) stopTracking(currentJob);
  jobBadge.hidden = true;
  jobBadge.textContent = "";
  uploadDetail.textContent = "";
});
window.addEventListener("pageshow", event => {
  if (event.persisted) location.reload();
});

uploadForm.addEventListener("submit", async event => {
  event.preventDefault();
  if (uploadButton.disabled) return;
  jobBadge.hidden = true;
  const file = uploadForm.elements.file.files[0];
  if (!file || !/\.md$/i.test(file.name) || file.size >= 2 * 1024 * 1024) {
    uploadDetail.textContent = "2MB 미만의 Markdown(.md) 파일을 선택해 주세요.";
    return;
  }
  uploadButton.disabled = true;
  uploadDetail.textContent = "문서를 접수하고 있습니다.";
  try {
    const response = await fetch(uploadPath, {
      method: "POST", body: new FormData(uploadForm), redirect: "error",
      signal: AbortSignal.timeout(95000),
    });
    const data = await response.json().catch(() => ({}));
    if (response.status !== 202) {
      uploadDetail.textContent = data.error?.message || (response.status === 413
        ? "파일과 업로드 정보의 합계가 2MB를 초과했습니다."
        : "문서 접수를 완료하지 못했습니다.");
      return;
    }
    if (typeof data.job_id !== "string" || !jobIdPattern.test(data.job_id)) {
      uploadDetail.textContent = "접수 응답에서 작업 번호를 확인할 수 없습니다.";
      return;
    }
    const job = {
      id: data.job_id, path: `${uploadPath}/${data.job_id}`,
      docId: data.doc_id, warnings: data.warnings?.length || 0,
    };
    currentJob = job;
    saveJobId(job.id);
    uploadForm.reset();
    setDocumentField();
    if (!showJobStatus(job, data)) {
      jobBadge.hidden = false;
      jobBadge.textContent = "접수 완료";
    }
    if (currentJob === job) trackEvents(job);
  } catch {
    uploadDetail.textContent = "서버 연결이 끊겨 접수 결과를 확인할 수 없습니다.";
  } finally {
    if (!currentJob) uploadButton.disabled = false;
  }
});

resumeJob();
