// APP owns the HttpOnly cookie, authentication mode, account status and limits.
const invalid = "아이디 또는 비밀번호를 확인해 주세요.";
const unavailable = "인증 서비스에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.";
const missing = "로그인 세션을 확인하지 못했습니다. 쿠키 설정을 확인하고 다시 시도해 주세요.";

export class AuthError extends Error {}

async function request(path, method, credentials, observe = false) {
  const options = {
    method, credentials: "same-origin", mode: "same-origin", cache: "no-store",
    redirect: "error", signal: AbortSignal.timeout(15000),
  };
  if (observe) options.headers = {"X-Upmutok-Session": "observe"};
  if (credentials) {
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(credentials);
  }
  let response;
  try {
    response = await fetch("/api/v1/auth/" + path, options);
  } catch {
    throw new AuthError(unavailable);
  }
  const status = response.status;
  if (path === "logout" && (status === 204 || status === 401)) return;
  if (path === "me" && status === 401) return null;
  if (status === 400 || status === 401) throw new AuthError(invalid);
  if (status === 403) throw new AuthError("현재 이용할 수 없습니다. 계정 상태와 접속 주소를 확인해 주세요.");
  if (status === 429) {
    const body = await response.json().catch(() => null);
    const retry = Number(response.headers.get("Retry-After") ?? body?.error?.retry_after);
    throw new AuthError(Number.isSafeInteger(retry) && retry > 0
      ? retry + "초 후에 다시 시도해 주세요." : "요청이 많습니다. 잠시 후 다시 시도해 주세요.");
  }
  if (status !== 200 || path === "logout") throw new AuthError(unavailable);
  return response.json().catch(() => { throw new AuthError(unavailable); });
}

export async function currentAccount(observe = false) {
  const account = await request("me", "GET", null, observe);
  if (account === null) return null;
  if (!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(account?.user_id)
      || account.user_id === "00000000-0000-0000-0000-000000000000"
      || !["employee", "new_hire", "dept_manager", "admin"].includes(account.role)
      || !Object.hasOwn(account, "dept_code")
      || (account.dept_code !== null && (typeof account.dept_code !== "string" || !/^[A-Za-z0-9_-]{1,32}$/.test(account.dept_code)))
      || typeof account.name !== "string" || !account.name.trim()) {
    throw new AuthError(missing);
  }
  return account;
}

export async function authenticate(identifier, password, statusOnly) {
  identifier = identifier.trim();
  if (!identifier || identifier.length > 64 || /[@\0]/.test(identifier) ||
      !password || password.includes("\0") || new TextEncoder().encode(password).length > 72) {
    throw new AuthError(invalid);
  }
  const data = await request(statusOnly ? "applications/status" : "login", "POST", {identifier, password});
  if (statusOnly) return data?.status;
  if (data?.authenticated !== true || !await currentAccount()) throw new AuthError(missing);
}

export function logout() {
  return request("logout", "POST");
}
