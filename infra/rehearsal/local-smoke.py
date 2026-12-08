"""Run LOCAL auth and RAG smoke tests against the isolated WSL listeners."""
import asyncio
import ssl
from uuid import uuid4

import asyncpg
import httpx

ORIGIN = "https://127.0.0.1:28443"
COOKIE = "__Host-upmutok_session"
PAYLOAD = {"identifier": "phase2employee", "password": "phase2-only-password"}
AUTH = "/api/v1/auth"
DB = "postgresql://postgres:phase2-fixture@127.0.0.1:25432/rag_v21_teamdev"


async def expire_fixture_session():
    conn = await asyncpg.connect(DB)
    try:
        await conn.execute("""
            UPDATE upmutok_auth.session SET created_at=created_at-interval '1 day',
                last_seen=last_seen-interval '1 day', expires_at=expires_at-interval '1 day'
            WHERE revoked_at IS NULL AND user_id=(
                SELECT user_id FROM public.user_account WHERE login_id='phase2employee')
        """)
    finally:
        await conn.close()


def verify_client_ips(tls):
    async def execute(sql):
        conn = await asyncpg.connect(DB)
        try:
            return await conn.fetch(sql)
        finally:
            await conn.close()

    asyncio.run(execute("""
        INSERT INTO upmutok_auth.ip_limit (address, created_at, is_allowed)
        SELECT '127.0.0.2'::inet, clock_timestamp(), true FROM generate_series(1, 59)
    """))
    headers = {"Origin": ORIGIN, "X-Forwarded-For": "192.0.2.99", "Forwarded": "for=192.0.2.99"}
    for address, expected in (("127.0.0.2", 429), ("127.0.0.3", 200)):
        transport = httpx.HTTPTransport(verify=tls, local_address=address)
        with httpx.Client(base_url=ORIGIN, transport=transport, headers=headers, trust_env=False) as client:
            wrong = {"identifier": PAYLOAD["identifier"], "password": "wrong-password"}
            assert client.post(AUTH + "/login", json=wrong).status_code == 401
            pending = {"identifier": "phase2pending", "password": PAYLOAD["password"]}
            assert client.post(AUTH + "/applications/status", json=pending).status_code == expected
    # A direct connection from outside the allowlist may not set its own peer address.
    with httpx.Client(base_url="http://127.0.0.1:28000", headers=headers,
                      transport=httpx.HTTPTransport(local_address="127.0.0.3"), trust_env=False) as client:
        assert client.post(AUTH + "/login", json=wrong).status_code == 401
    rows = asyncio.run(execute("""
        SELECT host(address) AS ip, count(*) FILTER (WHERE is_allowed) AS allowed,
               count(*) FILTER (WHERE NOT is_allowed) AS denied
        FROM upmutok_auth.ip_limit
        WHERE address IN ('127.0.0.2', '127.0.0.3', '192.0.2.99')
        GROUP BY address ORDER BY address
    """))
    assert [tuple(row) for row in rows] == [("127.0.0.2", 60, 1), ("127.0.0.3", 3, 0)], rows
    print("PASS: two client IP counters, one-client throttling and forged-header rejection")


def main():
    ctx = ssl.create_default_context(cafile="/fixture/tls.crt")
    with httpx.Client(base_url=ORIGIN, verify=ctx, trust_env=False, timeout=15) as client:
        client.headers["Origin"] = ORIGIN
        assert client.get("/readyz").status_code == 200
        assert client.get("/login").status_code == 200
        assert client.get("/ui/static/login/login.js").status_code == 200
        assert client.post("/ui/search", data={"query": "phase2"}).status_code == 200
        assert client.get("/ui/documents/P2-PUBLIC").status_code == 200
        assert client.get("/ui/documents/P2-PRIVATE").status_code == 404
        protected = client.post("/ui/qa", data={"question": "phase2"})
        assert protected.status_code == 303 and protected.headers["Location"] == "/login"
        assert client.post(AUTH + "/login", json=PAYLOAD, headers={"Origin": "https://other.invalid"}).status_code == 403
        assert client.post("/ui/qa", data={"question": "phase2"},
                           headers={"Origin": "https://other.invalid"}).status_code == 403

        response = client.post(AUTH + "/login", json=PAYLOAD)
        assert response.status_code == 200, response.status_code
        cookie = response.headers["Set-Cookie"].lower()
        assert all(value in cookie for value in ("secure", "httponly", "samesite=lax", "path=/"))
        assert "domain=" not in cookie and client.cookies.get(COOKIE)
        assert client.get(AUTH + "/me").json()["role"] == "employee"
        assert client.get("/ui/documents/P2-PRIVATE").status_code == 200
        assert client.post("/ui/qa", data={"question": "phase2"}).status_code == 200
        assert client.post(AUTH + "/logout").status_code == 204
        assert client.get(AUTH + "/me").status_code == 401
        assert client.get("/ui/documents/P2-PRIVATE").status_code == 404

        assert client.post(AUTH + "/login", json=PAYLOAD).status_code == 200
        asyncio.run(expire_fixture_session())
        assert client.get(AUTH + "/me").status_code == 401
        assert client.cookies.get(COOKIE)
        assert client.get("/ui").status_code == 200
        assert client.get("/readyz").status_code == 200
        assert client.post("/ui/search", data={"query": "phase2"}).status_code == 200
        assert client.get("/ui/documents/P2-PUBLIC").status_code == 200
        assert client.get("/ui/documents/P2-PRIVATE").status_code == 404
        protected = client.post("/ui/qa", data={"question": "phase2"})
        assert protected.status_code == 303 and protected.headers["Location"] == "/login"
        assert client.post("/ui/search", data={"query": "phase2"},
                           headers={"Origin": "https://other.invalid"}).status_code == 403
        fragment = client.post("/ui/qa", data={"question": "phase2"}, headers={"HX-Request": "true"})
        assert fragment.status_code == 204 and fragment.headers["HX-Redirect"] == "/login"
        client.cookies.clear()
        pending = {"identifier": "phase2pending", "password": PAYLOAD["password"]}
        assert client.post(AUTH + "/applications/status", json=pending).json()["status"] == "pending"
        assert client.cookies.get(COOKIE) is None
        incorrect = {"identifier": f"phase2-lock-{uuid4().hex}", "password": "incorrect-fixture"}
        codes = [client.post(AUTH + "/login", json=incorrect).status_code for _ in range(5)]
        assert codes == [401, 401, 401, 401, 429], codes
    verify_client_ips(ctx)
    print("PASS: Nginx TLS, WEB assets and public RAG, authenticated QA/ACL, cookie, CSRF, logout/expiry and lockout")


if __name__ == "__main__":
    main()
