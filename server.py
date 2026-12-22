#!/usr/bin/env python3
"""webide: phone-friendly file explorer, git diff viewer and editor for ~/projects.

Stdlib only, binds 127.0.0.1. Auth: WEBIDE_TOKEN (open /?t=TOKEN once, a cookie is set).
All URLs in the UI are relative, so it works behind a /webide/ proxy prefix.
"""
import hmac, json, mimetypes, os, subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlparse, parse_qs

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("WEBIDE_ROOT", Path.home() / "projects")).resolve()
HOST = os.environ.get("WEBIDE_HOST", "127.0.0.1")
PORT = int(os.environ.get("WEBIDE_PORT", "8004"))
TOKEN = os.environ.get("WEBIDE_TOKEN", "")
MAX_FILE = 2 * 1024 * 1024
HIDDEN = {".git", "node_modules", "target", "__pycache__", ".pytest_cache", ".direnv"}
GIT_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}


class Bad(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg


def safe(rel, must_exist=True):
    """Resolve a root-relative path; refuse anything outside ROOT or inside .git."""
    p = (ROOT / (rel or "").lstrip("/")).resolve()
    if p != ROOT and ROOT not in p.parents:
        raise Bad(400, "outside root")
    if ".git" in p.relative_to(ROOT).parts:
        raise Bad(403, "forbidden")
    if must_exist and not p.exists():
        raise Bad(404, "not found")
    return p


def repo_of(rel):
    p = safe(rel)
    while p != ROOT:
        if (p / ".git").exists():
            return p
        p = p.parent
    raise Bad(400, "not inside a git repository")


def git(repo, *args):
    r = subprocess.run(["git", "--no-pager", "-c", "core.quotepath=off", "-C", str(repo), *args],
                       capture_output=True, timeout=20, env=GIT_ENV)
    return r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")


def is_text(data):
    return b"\0" not in data[:8192]


class H(BaseHTTPRequestHandler):
    server_version = "webide"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=()):
        if not isinstance(body, bytes):
            body = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _authed(self, q):
        if not TOKEN:
            return True
        c = SimpleCookie(self.headers.get("Cookie", ""))
        got = c["webide"].value if "webide" in c else ""
        return hmac.compare_digest(got, TOKEN)

    def _handle(self, method):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if method == "GET" and u.path == "/" and TOKEN and "t" in q:
                if not hmac.compare_digest(q["t"], TOKEN):
                    raise Bad(404, "not found")
                return self._send(302, b"", extra=[
                    ("Set-Cookie", f"webide={TOKEN}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"),
                    ("Location", "./")])
            if not self._authed(q):
                raise Bad(404, "not found")
            if method == "PUT":  # CSRF guard: same-origin fetches only
                origin = self.headers.get("Origin")
                if origin and urlparse(origin).netloc != self.headers.get("Host"):
                    raise Bad(403, "bad origin")
            if method == "GET" and u.path in ("/", "/index.html"):
                return self._send(200, (HERE / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
            if method == "GET" and u.path.startswith("/static/"):
                f = (HERE / "static" / u.path[8:]).resolve()
                if (HERE / "static") not in f.parents or not f.is_file():
                    raise Bad(404, "not found")
                return self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")
            if u.path.startswith("/api/"):
                return self._send(200, getattr(self, "api_" + method.lower() + "_" + u.path[5:].replace("/", "_"))(q))
            raise Bad(404, "not found")
        except Bad as e:
            self._send(e.code, {"error": e.msg})
        except (AttributeError, KeyError):
            self._send(404, {"error": "not found"})
        except subprocess.TimeoutExpired:
            self._send(504, {"error": "git timed out"})

    def do_GET(self):
        self._handle("GET")

    def do_PUT(self):
        self._handle("PUT")

    # ---- API -------------------------------------------------------------
    def api_get_projects(self, q):
        out = []
        for d in sorted(ROOT.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                n = 0
                if (d / ".git").exists():
                    n = len([l for l in git(d, "status", "--porcelain")[1].splitlines() if l])
                out.append({"name": d.name, "git": (d / ".git").exists(), "changes": n})
        return out

    def api_get_tree(self, q):
        d = safe(q.get("path", ""))
        if not d.is_dir():
            raise Bad(400, "not a directory")
        items = []
        for e in d.iterdir():
            if e.name in HIDDEN:
                continue
            items.append({"name": e.name, "dir": e.is_dir()})
        items.sort(key=lambda i: (not i["dir"], i["name"].lower()))
        return items

    def api_get_file(self, q):
        f = safe(q.get("path"))
        if not f.is_file():
            raise Bad(400, "not a file")
        st = f.stat()
        if st.st_size > MAX_FILE:
            return {"binary": True, "size": st.st_size, "reason": "too large"}
        data = f.read_bytes()
        if not is_text(data):
            return {"binary": True, "size": st.st_size, "reason": "binary"}
        return {"text": data.decode(errors="replace"), "mtime": st.st_mtime_ns, "size": st.st_size}

    def api_put_file(self, q):
        f = safe(q.get("path"))
        if not f.is_file():
            raise Bad(400, "not a file")
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_FILE:
            raise Bad(413, "too large")
        body = self.rfile.read(n)
        if str(f.stat().st_mtime_ns) != q.get("mtime"):
            raise Bad(409, "file changed on disk since you opened it; reload first")
        tmp = f.with_name(f".{f.name}.webide.tmp")
        tmp.write_bytes(body)
        os.chmod(tmp, f.stat().st_mode & 0o7777)
        os.replace(tmp, f)
        return {"mtime": f.stat().st_mtime_ns}

    def api_get_status(self, q):
        repo = repo_of(q.get("path"))
        code, out, err = git(repo, "status", "--porcelain=v1", "-uall")
        if code:
            raise Bad(500, err.strip())
        files = [{"x": l[0], "y": l[1], "path": l[3:].split(" -> ")[-1]} for l in out.splitlines() if len(l) > 3]
        _, branch, _ = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        return {"repo": str(repo.relative_to(ROOT)), "branch": branch.strip(), "files": files}

    def api_get_diff(self, q):
        repo = repo_of(q.get("path"))
        rel = q.get("file", "")
        args = ["diff", "--no-color", "-U3"]
        if q.get("staged") == "1":
            args.append("--cached")
        elif q.get("untracked") == "1":
            args = ["diff", "--no-color", "--no-index", "-U3", "--", "/dev/null", str(safe(str(repo.relative_to(ROOT) / rel)).relative_to(repo))]
            _, out, _ = git(repo, *args)
            return {"diff": out[:600000]}
        elif q.get("head") == "1":
            args.append("HEAD")
        if rel:
            args += ["--", rel]
        code, out, err = git(repo, *args)
        if code > 1:
            raise Bad(500, err.strip())
        return {"diff": out[:600000]}

    def api_get_log(self, q):
        repo = repo_of(q.get("path"))
        _, out, _ = git(repo, "log", "-30", "--pretty=%h\t%an\t%ar\t%s")
        return [dict(zip(("hash", "author", "when", "subject"), l.split("\t", 3))) for l in out.splitlines()]

    def api_get_show(self, q):
        repo = repo_of(q.get("path"))
        h = q.get("hash", "")
        if not h.isalnum():
            raise Bad(400, "bad hash")
        _, out, _ = git(repo, "show", "--no-color", "--stat", "--patch", h)
        return {"diff": out[:600000]}


if __name__ == "__main__":
    if HOST not in ("127.0.0.1", "::1", "localhost"):
        raise SystemExit("refusing to bind to non-loopback address")
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
