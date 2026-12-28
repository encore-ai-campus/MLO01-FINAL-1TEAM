"""Loopback-only WEB01 and APP01 TLS rehearsal. Requires nginx and openssl."""
import http.client
import http.server
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading
import time


PROXY = Path(__file__).resolve().parents[1] / "reverse-proxy"
WEB = "127.0.0.151"
BROWSER = "127.0.0.72"


class Echo(http.server.BaseHTTPRequestHandler):
    def reply(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write("|".join([self.command, self.path, *(
            self.headers.get(name, "") for name in ("X-Forwarded-For", "Forwarded", "X-Real-IP")
        )]).encode())

    do_GET = do_POST = reply

    def log_message(self, *args):
        pass


def run():
    with tempfile.TemporaryDirectory() as temp, http.server.HTTPServer(("127.0.0.1", 0), Echo) as upstream:
        d = Path(temp)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        with socket.socket() as a, socket.socket() as b:
            a.bind(("127.0.0.1", 0))
            b.bind(("127.0.0.1", 0))
            app, web = a.getsockname()[1], b.getsockname()[1]
        fqdn = "app01.ad.officemanlab.com"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-keyout", str(d/"app.key"), "-out", str(d/"app.crt"), "-subj", f"/CN={fqdn}",
                        "-addext", f"subjectAltName=DNS:{fqdn},IP:127.0.0.1"], check=True, stderr=subprocess.DEVNULL)
        internal = (PROXY/"app01-internal-tls.conf.example").read_text()
        internal = internal.replace("192.168.0.158:APP01_TLS_PORT", f"127.0.0.1:{app}")
        internal = internal.replace("192.168.0.151", WEB).replace("APP01_TLS_FQDN", fqdn)
        internal = internal.replace("/etc/nginx/ssl/APP01_INTERNAL_CERT", str(d/"app"))
        internal = internal.replace("127.0.0.1:8000", f"127.0.0.1:{upstream.server_port}")
        with socket.socket() as candidate:
            candidate.bind(("127.0.0.1", 0))
            second = candidate.getsockname()[1]
        legacy = (PROXY/"app01-web02-local-auth.conf.example").read_text()
        legacy = legacy.replace("192.168.0.158:8444", f"127.0.0.1:{second}").replace("192.168.0.210", WEB)
        legacy = legacy.replace("/etc/nginx/ssl/APP01_INTERNAL_CERT", str(d/"app"))
        legacy = legacy.replace("127.0.0.1:18000", f"127.0.0.1:{upstream.server_port}")
        snippet = (PROXY/"upmutok-web-ui-proxy.conf").read_text()
        (d/"ui.inc").write_text(snippet.replace("127.0.0.1:8010", f"127.0.0.1:{upstream.server_port}"))
        public = (PROXY/"web01-ui-candidate.conf").read_text()
        public = public.replace("192.168.0.151:443", f"127.0.0.1:{web}").replace("/etc/nginx/ssl/upmutok", str(d/"app"))
        public = public.replace("upmutok.officemanlab.com", "officemanlab.com")
        old_root = "location = / { return 302 /ui; }"
        assert public.count(old_root) == 1
        public = public.replace(old_root, "")
        public = public.replace("include /etc/nginx/snippets/upmutok-pipe/*.conf;",
                                (PROXY/"web01-local-auth.conf.example").read_text())
        public = public.replace("allow 192.168.0.0/24;", f"allow {BROWSER};")
        public = public.replace("/etc/nginx/snippets/upmutok-web-ui-proxy.conf", str(d/"ui.inc"))
        public = public.replace("https://APP01_TLS_FQDN:APP01_TLS_PORT", f"https://127.0.0.1:{app}")
        public = public.replace("APP01_TLS_FQDN", fqdn).replace("proxy_ssl_name", f"proxy_bind {WEB}; proxy_ssl_name")
        public = public.replace("/usr/local/share/ca-certificates/officemanlab-internal-root-ca.crt", str(d/"app.crt"))
        paths = "".join(f"{n}_temp_path {d}/{n};\n" for n in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
        conf = d/"test.conf"
        conf.write_text(f"pid {d}/pid; error_log stderr; events {{}} http {{ access_log off; {paths}{internal}{legacy}{public} }}")
        args = [os.environ.get("NGINX_BIN", "nginx"), "-p", temp+"/", "-e", "stderr", "-c", str(conf)]
        subprocess.run(args + ["-t"], check=True)
        nginx = subprocess.Popen(args + ["-g", "daemon off;"])
        ctx = ssl.create_default_context(cafile=str(d/"app.crt"))

        def check(port, method, path, peer, status, expected_ip=None):
            c = http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=4, source_address=(peer, 0))
            try:
                c.request(method, path, headers={"Forwarded": "for=203.0.113.9", "X-Real-IP": "203.0.113.9",
                                                 "X-Forwarded-For": "203.0.113.9" if peer != WEB else BROWSER})
                res = c.getresponse()
                data = res.read().decode()
                assert res.status == status, (method, path, res.status)
                if expected_ip:
                    assert data == f"{method}|{path}|{expected_ip}||", data
                print(peer, method, path, status)
            finally:
                c.close()

        try:
            for _ in range(50):
                assert nginx.poll() is None
                try:
                    socket.create_connection(("127.0.0.1", web), timeout=.2).close()
                    break
                except OSError:
                    time.sleep(.04)
            for method, path in (("POST", "login"), ("POST", "logout"), ("GET", "me")):
                check(web, method, "/api/v1/auth/"+path, BROWSER, 200, BROWSER)
            check(web, "GET", "/", BROWSER, 200, BROWSER)
            check(web, "GET", "/", "127.0.0.73", 403)
            check(web, "POST", "/api/v1/auth/me", BROWSER, 403)
            check(web, "GET", "/api/v1/auth/login", BROWSER, 403)
            check(web, "GET", "/api/v1/auth/logout", BROWSER, 403)
            check(web, "GET", "/login", BROWSER, 200, BROWSER)
            check(web, "GET", "/ui/demo", BROWSER, 404)
            check(web, "GET", "/ui/demo/", BROWSER, 404)
            check(web, "GET", "/ui/groupware", BROWSER, 200, BROWSER)
            check(web, "POST", "/api/v1/search/documents", BROWSER, 200, BROWSER)
            check(web, "POST", "/api/v1/auth/applications", BROWSER, 404)
            for method, path in (("GET", "ui/context"), ("POST", "qa/answers"), ("GET", "auth/me")):
                check(app, method, "/api/v1/"+path, WEB, 200, BROWSER)
                check(app, method, "/api/v1/"+path, BROWSER, 403)
            check(app, "POST", "/api/v1/auth/me", WEB, 403)
            revision = "/admin/v1/documents/DOC-1/versions/00000000-0000-4000-8000-000000000001/"
            for path in ("/api/v1/qa/answers", "/api/v1/feedback", revision+"approve", revision+"reject"):
                check(second, "POST", path, WEB, 200, BROWSER)
                check(second, "GET", path, WEB, 403)
                check(second, "POST", path, BROWSER, 403)
            check(second, "GET", "/admin/v1/packs", WEB, 200, BROWSER)
            check(second, "POST", "/admin/v1/packs", WEB, 403)
            check(second, "POST", "/api/v1/auth/applications", WEB, 404)
        finally:
            nginx.terminate()
            nginx.wait(timeout=5)
            upstream.shutdown()


if __name__ == "__main__":
    run()
