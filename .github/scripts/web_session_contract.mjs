import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

const source = await readFile("apps/ui/static/login/local-auth.js");
const fixture = {user_id: "00000000-0000-0000-0000-000000000007", name: "Fixture",
                 role: "new_hire", dept_code: "HR"};
let status = 200;
let lastOptions;
globalThis.fetch = async (url, options) => {
  assert.equal(url, "/api/v1/auth/me");
  assert.equal(options.credentials, "same-origin");
  lastOptions = options;
  return {status, json: async () => ({...fixture})};
};
const {currentAccount, AuthError} = await import("data:text/javascript;base64," + source.toString("base64"));
assert.equal((await currentAccount()).role, "new_hire");
assert.equal(lastOptions.headers?.["X-Upmutok-Session"], undefined);
assert.equal((await currentAccount(true)).dept_code, "HR");
assert.equal(lastOptions.headers?.["X-Upmutok-Session"], "observe");
delete fixture.dept_code;
await assert.rejects(currentAccount(), AuthError);
fixture.dept_code = null;
assert.equal((await currentAccount()).dept_code, null);
fixture.role = "unknown";
await assert.rejects(currentAccount(), AuthError);
status = 401;
assert.equal(await currentAccount(), null);
console.log("WEB01 client: new_hire, observe, department, unknown role and expired session passed");
