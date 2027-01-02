"""Canonical browser paths. Keep service URLs out of the navigation adapter."""
from urllib.parse import parse_qsl, urlencode, urlsplit

from starlette.responses import RedirectResponse, Response

PREFIXES = (
    ("/account-registration/admin", "/admin/approvals"),
    ("/account-registration/team", "/manager/accounts/new"),
    ("/ui/manager/docs", "/manager/documents"),
    ("/ui/admin/ojt", "/admin/questions"),
    ("/ui/static", "/static"),
    ("/ui/documents", "/documents"),
    ("/ui/manager", "/manager"),
    ("/ui/admin/documents", "/admin/documents"),
    ("/ui/admin/feedback", "/admin/feedback"),
    ("/ui/admin/settings", "/admin/settings"),
    ("/ui/guest", "/guest"),
)
EXACT = {
    "/ui": "/search", "/ui/": "/search", "/ui/search": "/search",
    "/ui/qa": "/chat", "/ui/groupware": "/home", "/ui/feedback": "/feedback",
    "/ui/portal": "/portal",
}
QUERY = frozenset(("q", "query", "view", "selected", "job_id", "doc_id", "chunk_id", "version_id",
                   "dept_filter", "status", "golden", "page", "cursor", "saved", "ojt", "highlight",
                   "mode", "tab", "embed", "widget", "department", "include_archive", "include_benchmark",
                   "doc_version", "version_tag", "workspace"))


def canonical(path):
    if path in EXACT:
        return EXACT[path]
    for old, new in PREFIXES:
        if path == old or path.startswith(old + "/"):
            return new + path[len(old):]
    return path


def local_target(path, query):
    """Never forward a scheme, authority, fragment or credential to a bookmark."""
    pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=64)
    args = urlencode([(k, v) for k, v in pairs if k in QUERY])
    return path + ("?" + args if args else "")


def clean_location(value):
    if not value.startswith(("/ui", "/account-registration/")):
        return value
    target = urlsplit(value)
    try:
        return local_target(canonical(target.path), target.query)
    except ValueError:
        return canonical(target.path)


class BrowserPaths:
    """Keep HTMX and writes on the original ASGI request stream."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        if ("\\" in path or "//" in path or any(x in (".", "..") for x in path.split("/"))
                or any(ord(c) < 32 or c in "#?%" for c in path)):
            return await Response(status_code=404)(scope, receive, send)
        new = canonical(path)
        if path.startswith("/account-api/"):
            new = "/ui" + path  # The reviewed enrollment gateway owns this allowlist.
        if new != path:
            fragment = any(k.lower() == b"hx-request" and v.lower() == b"true" for k, v in scope["headers"])
            machine = new.startswith(("/ui/account-api/", "/documents/jobs/", "/admin/settings/pack",
                                      "/static/"))
            if not (fragment or machine) and scope["method"] in ("GET", "HEAD"):
                try:
                    url = local_target(new, scope["query_string"].decode("ascii"))
                except ValueError:
                    return await Response(status_code=400)(scope, receive, send)
                return await RedirectResponse(url, 308, headers={"Cache-Control": "no-store"})(scope, receive, send)
            scope = dict(scope, path=new, raw_path=new.encode("utf-8"))
        await self.app(scope, receive, send)
