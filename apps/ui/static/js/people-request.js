// Only use relative, same-origin account routes. Do not persist identities or credentials.
export const accounts = "/ui/account-api/accounts";
export const applications = "/ui/account-api/applications";

export class AccountError extends Error {
  constructor(status) {
    const notices = {
      400: "입력한 내용을 확인하세요.",
      401: "로그인 상태를 확인할 수 없습니다. 다시 로그인하세요.",
      403: "이 작업을 처리할 권한이 없습니다. 계정 관리자에게 문의하세요.",
      404: "대상 또는 관리 기능을 찾을 수 없습니다. 목록을 새로고침하세요.",
      409: "처리 상태가 변경되었거나 현재 정책에서 허용하지 않습니다. 다시 확인하세요.",
      422: "입력 형식과 허용된 값을 확인하세요.",
      429: "요청이 제한되었습니다. 잠시 후 다시 시도하세요.",
      503: "인증 서비스에 연결할 수 없습니다. 잠시 후 다시 확인하세요."
    };
    super(notices[status] || "처리 결과를 확인하지 못했습니다. 다시 요청하기 전에 현재 상태를 확인하세요.");
    this.status = status;
  }
}

export async function request(path, body, signal) {
  const write = body !== undefined;
  const response = await fetch(path, {
    method: write ? "POST" : "GET",
    credentials: "same-origin", mode: "same-origin", cache: "no-store", redirect: "error",
    headers: write ? {Accept: "application/json", "Content-Type": "application/json"} : {Accept: "application/json"},
    body: write ? JSON.stringify(body) : undefined, signal
  });
  if (!response.ok) throw new AccountError(response.status);
  if (!response.headers.get("content-type")?.includes("application/json")) throw new AccountError(502);
  const result = await response.json();
  if (!result || typeof result !== "object" || result.error) throw new AccountError(502);
  return result;
}

export function failure(element, error) {
  element.textContent = (error instanceof AccountError ? error : new AccountError(0)).message;
  if (error.status === 401) {
    const link = document.createElement("a");
    link.href = "/login";
    link.textContent = "다시 로그인";
    link.className = "source-link";
    element.append(" ", link);
  }
}
