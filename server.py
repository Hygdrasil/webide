#!/usr/bin/env python3
"""webide: phone-friendly file explorer, git diff viewer and editor for ~/projects.

Stdlib only, binds 127.0.0.1. Auth: WEBIDE_TOKEN (open /?t=TOKEN once, a cookie is set).
All URLs in the UI are relative, so it works behind a /webide/ proxy prefix.
"""
import hmac, json, mimetypes, os, re, shutil, subprocess, sys, tempfile, threading, time, zipfile
from urllib.parse import quote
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
MAX_UPLOAD = 500 * 1024 * 1024
HIDDEN = {".git", "node_modules", "target", "__pycache__", ".pytest_cache", ".direnv"}
GIT_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}


SELF = Path(__file__).resolve()
active, active_lock = 0, threading.Lock()  # requests being handled; a restart waits for them


def self_mtime():
    try:
        return SELF.stat().st_mtime_ns
    except OSError:  # briefly missing while being replaced
        return None


def wait_idle():
    while active:
        time.sleep(0.1)


def watch_self(server, started):
    """Stop the server once server.py has changed, is fully written and compiles; main then re-executes it."""
    seen = started
    while True:
        time.sleep(1)
        now = self_mtime()
        if now is None or now == started:
            continue
        if now != seen:  # just changed: look again next round, it may still be being written
            seen, checked = now, False
            continue
        if checked:
            continue
        checked = True
        try:
            compile(SELF.read_bytes(), str(SELF), "exec")
        except (OSError, SyntaxError, ValueError) as e:
            print(f"server.py changed but is not valid, keeping the old version: {e}", file=sys.stderr, flush=True)
            continue
        wait_idle()
        print("server.py changed, restarting", file=sys.stderr, flush=True)
        server.shutdown()
        return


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


def git(repo, *args, timeout=20):
    r = subprocess.run(["git", "--no-pager", "--literal-pathspecs", "-c", "core.quotepath=off", "-C", str(repo), *args],
                       capture_output=True, timeout=timeout, env=GIT_ENV)
    return r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")


def remotes(repo):
    d = {}
    for l in git(repo, "remote", "-v")[1].splitlines():
        p = l.split()
        if len(p) >= 2 and p[0] not in d:
            d[p[0]] = p[1]
    return d


def ahead(repo):
    """Commits not pushed yet: vs upstream if set, else not on any remote. all commits if the repo has no remote."""
    code, out, _ = git(repo, "rev-list", "--count", "@{u}..HEAD")
    if code != 0:
        if not remotes(repo):  # no remote at all: everything is unpushed
            code, out, _ = git(repo, "rev-list", "--count", "HEAD")
        else:
            code, out, _ = git(repo, "rev-list", "--count", "HEAD", "--not", "--remotes")
    return int(out.strip() or 0) if code == 0 else 0


def find_repos(base):
    """Git repos under base (base itself plus nested repos / submodules)."""
    found, seen = [], 0

    def scan(d, depth):
        nonlocal seen
        seen += 1
        if (d / ".git").exists():
            found.append(d)
        if depth >= 5 or seen > 4000:
            return
        try:
            kids = sorted(d.iterdir())
        except OSError:
            return
        for e in kids:
            if e.name in HIDDEN or e.name.startswith(".") or e.is_symlink() or not e.is_dir():
                continue
            scan(e, depth + 1)

    scan(base, 0)
    return found


def branch_of(repo):
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD")[1].strip()


def tracking(repo):
    """(remote ref, has_upstream, remote name). Raises 428 'no remote' if the repo has no remote at all."""
    code, up, _ = git(repo, "rev-parse", "--abbrev-ref", "@{u}")
    if code == 0:
        return up.strip(), True, up.strip().split("/")[0]
    rm = remotes(repo)
    if not rm:
        raise Bad(428, "no remote")
    r = "origin" if "origin" in rm else next(iter(rm))
    return f"{r}/{branch_of(repo)}", False, r


def good_name(name):
    if not name or any(c in name for c in "/\\\0") or name in (".", "..") or len(name.encode()) > 240:
        raise Bad(400, "bad name")
    if name == ".git":
        raise Bad(403, "forbidden")
    return name


def entry(rel):
    """Resolve an existing entry WITHOUT following a final symlink (so deleting/renaming a link acts on the link).
    Refuses project roots and ROOT itself."""
    rel = (rel or "").strip("/")
    if "/" not in rel:
        raise Bad(400, "cannot modify a project root")
    parent, name = rel.rsplit("/", 1)
    p = safe(parent) / good_name(name)
    if not os.path.lexists(p):
        raise Bad(404, "not found")
    return p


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
            if method == "GET" and u.path == "/api/download":
                return self._download(q)
            if u.path.startswith("/api/"):
                return self._send(200, getattr(self, "api_" + method.lower() + "_" + u.path[5:].replace("/", "_"))(q))
            raise Bad(404, "not found")
        except Bad as e:
            self._send(e.code, {"error": e.msg})
        except (AttributeError, KeyError):
            self._send(404, {"error": "not found"})
        except subprocess.TimeoutExpired:
            self._send(504, {"error": "git timed out"})

    def _tracked(self, method):
        global active
        with active_lock:
            active += 1
        try:
            self._handle(method)
        finally:
            with active_lock:
                active -= 1

    def do_GET(self):
        self._tracked("GET")

    def do_PUT(self):
        self._tracked("PUT")

    def _download(self, q):
        p = safe(q.get("path"))
        if p.is_dir():
            f = tempfile.TemporaryFile()
            total = 0
            with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as zf:
                for dp, dn, fn in os.walk(p):
                    dn[:] = [d for d in dn if d not in HIDDEN and not os.path.islink(os.path.join(dp, d))]
                    for n in fn:
                        fp = os.path.join(dp, n)
                        if os.path.islink(fp):
                            continue
                        total += os.path.getsize(fp)
                        if total > MAX_UPLOAD:
                            raise Bad(413, "directory too large to zip")
                        zf.write(fp, os.path.relpath(fp, p.parent))
            name, ctype = (p.name or "root") + ".zip", "application/zip"
            size = f.seek(0, 2)
            f.seek(0)
        else:
            f = open(p, "rb")
            name, ctype = p.name, "application/octet-stream"
            size = os.fstat(f.fileno()).st_size
        with f:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            while chunk := f.read(65536):
                self.wfile.write(chunk)

    # ---- API -------------------------------------------------------------
    def api_put_upload(self, q):
        d = safe(q.get("path", ""))
        if not d.is_dir():
            raise Bad(400, "not a directory")
        name = q.get("name", "")
        if not name or any(c in name for c in "/\\\0") or name in (".", "..") or len(name.encode()) > 240:
            raise Bad(400, "bad file name")
        dest = d / name
        if ".git" in dest.relative_to(ROOT).parts:
            raise Bad(403, "forbidden")
        if dest.is_symlink() or dest.is_dir() or (dest.exists() and q.get("overwrite") != "1"):
            raise Bad(409, "exists")
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_UPLOAD:
            raise Bad(413, "too large")
        tmp = d / f".{name}.webide.up"
        try:
            with open(tmp, "wb") as out:
                left = n
                while left:
                    b = self.rfile.read(min(65536, left))
                    if not b:
                        raise Bad(400, "truncated upload")
                    out.write(b)
                    left -= len(b)
            if dest.exists():
                os.chmod(tmp, dest.stat().st_mode & 0o7777)
            os.replace(tmp, dest)
        finally:
            if tmp.exists():
                tmp.unlink()
        return {"ok": True, "size": n}

    def api_put_create(self, q):
        d = safe(q.get("path", ""))
        if not d.is_dir():
            raise Bad(400, "not a directory")
        dest = d / good_name(q.get("name", ""))
        if os.path.lexists(dest):
            raise Bad(409, "exists")
        if q.get("type") == "dir":
            dest.mkdir()
        else:
            dest.touch()
        return {"ok": True}

    def api_put_rename(self, q):
        p = entry(q.get("path"))
        dest = p.with_name(good_name(q.get("name", "")))
        if os.path.lexists(dest):
            raise Bad(409, "exists")
        os.rename(p, dest)
        return {"ok": True}

    def _dest(self, src, q):
        """Destination for move/copy: `to` is a root-relative full path (parent must exist, name must be free)."""
        to = (q.get("to") or "").strip("/")
        if "/" not in to:
            raise Bad(400, "bad destination")
        parent, name = to.rsplit("/", 1)
        d = safe(parent)
        if not d.is_dir():
            raise Bad(400, "destination folder does not exist")
        dest = d / good_name(name)
        if os.path.lexists(dest):
            raise Bad(409, "exists")
        if src.is_dir() and not src.is_symlink() and (d == src or src in d.parents):
            raise Bad(400, "cannot put a folder inside itself")
        return dest

    def api_put_move(self, q):
        src = entry(q.get("path"))
        shutil.move(src, self._dest(src, q))
        return {"ok": True}

    def api_put_copy(self, q):
        src = entry(q.get("path"))
        dest = self._dest(src, q)
        if src.is_dir() and not src.is_symlink():
            shutil.copytree(src, dest, symlinks=True)
        else:
            shutil.copy2(src, dest, follow_symlinks=False)
        return {"ok": True}

    def api_put_delete(self, q):
        p = entry(q.get("path"))
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
        return {"ok": True}

    def api_get_projects(self, q):
        out = []
        for d in sorted(ROOT.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                n = up = 0
                if (d / ".git").exists():
                    n = len([l for l in git(d, "status", "--porcelain")[1].splitlines() if l])
                    up = ahead(d)
                repos = find_repos(d)
                # summary over the project and all nested repos, most important first: dirty > unpushed > clean
                state = "none"
                if repos:
                    state = "clean"
                    for r in repos:
                        c, a = (n, up) if r == d else (len([l for l in git(r, "status", "--porcelain")[1].splitlines() if l]), ahead(r))
                        if c:
                            state = "dirty"
                            break
                        if a:
                            state = "unpushed"
                out.append({"name": d.name, "git": (d / ".git").exists(), "changes": n, "ahead": up, "repos": len(repos), "state": state})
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

    def _body(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise Bad(413, "too large")
        return self.rfile.read(n)

    def _relpath(self, repo, rel):
        """Validate a repo-relative path from the client (no escaping the repo, no .git)."""
        safe(str(repo.relative_to(ROOT) / rel), must_exist=False)
        return rel

    def api_put_stage(self, q):
        repo = repo_of(q.get("path"))
        rel = q.get("file", "")
        unstage = q.get("action") == "unstage"
        has_head = git(repo, "rev-parse", "--verify", "-q", "HEAD")[0] == 0
        if rel:
            self._relpath(repo, rel)
        spec = ["--", rel] if rel else []
        if not unstage:
            code, _, err = git(repo, "add", "-A", *(spec or ["--", "."]))
        elif has_head:
            code, _, err = git(repo, "reset", "-q", "HEAD", *spec)
        else:
            code, _, err = git(repo, "rm", "-r", "--cached", "-q", "--ignore-unmatch", *(spec or ["--", "."]))
        if code:
            raise Bad(500, err.strip() or "git failed")
        return {"ok": True}

    def api_put_hunk(self, q):
        repo = repo_of(q.get("path"))
        patch = self._body(1024 * 1024)
        if not patch.startswith(b"diff --git "):
            raise Bad(400, "not a patch")
        args = ["apply", "--cached", "--recount"] + (["--reverse"] if q.get("reverse") == "1" else []) + ["-"]
        r = subprocess.run(["git", "--no-pager", "-C", str(repo), *args], input=patch,
                           capture_output=True, timeout=20, env=GIT_ENV)
        if r.returncode:
            raise Bad(409, r.stderr.decode(errors="replace").strip() or "patch failed (file changed?)")
        return {"ok": True}

    def api_put_commit(self, q):
        repo = repo_of(q.get("path"))
        msg = self._body(64 * 1024).decode(errors="replace").strip()
        if not msg:
            raise Bad(400, "empty commit message")
        if git(repo, "diff", "--cached", "--quiet")[0] == 0 and git(repo, "rev-parse", "--verify", "-q", "HEAD")[0] == 0:
            raise Bad(400, "nothing staged")
        r = subprocess.run(["git", "--no-pager", "-C", str(repo), "commit", "-q", "-F", "-"], input=msg.encode(),
                           capture_output=True, timeout=90, env=GIT_ENV)
        if r.returncode:
            raise Bad(500, (r.stderr + r.stdout).decode(errors="replace").strip() or "commit failed")
        return {"hash": git(repo, "rev-parse", "--short", "HEAD")[1].strip()}

    def api_get_repos(self, q):
        """The project's git repos: the project itself plus nested repos / submodules (path relative to project)."""
        base = safe(q.get("path"))
        out = []
        for r in find_repos(base):
            _, br, _ = git(r, "rev-parse", "--abbrev-ref", "HEAD")
            n = len([l for l in git(r, "status", "--porcelain")[1].splitlines() if l])
            out.append({"path": str(r.relative_to(base)) if r != base else "", "branch": br.strip(), "changes": n, "ahead": ahead(r)})
        return out

    def api_get_outgoing(self, q):
        repo = repo_of(q.get("path"))
        ref, has_up, remote = tracking(repo)
        rng = "@{u}..HEAD" if has_up else ("-10" if git(repo, "rev-parse", "--verify", "-q", ref)[0] else ref + "..HEAD")
        _, out, _ = git(repo, "log", "--pretty=%h\t%s", rng)
        commits = [dict(zip(("hash", "subject"), l.split("\t", 1))) for l in out.splitlines()]
        stat = git(repo, "diff", "--stat", rng.replace("..HEAD", "...HEAD"))[1] if ".." in rng else ""
        return {"branch": branch_of(repo), "upstream": ref if has_up else None, "target": ref,
                "remote": remotes(repo).get(remote, ""), "commits": commits, "stat": stat}

    def api_put_remote(self, q):
        """Add a remote (used when push/pull find none configured)."""
        repo = repo_of(q.get("path"))
        name, url = q.get("name", "origin").strip(), q.get("url", "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name) or name.startswith("-"):
            raise Bad(400, "bad remote name")
        if not url or url.startswith("-") or any(c.isspace() or ord(c) < 32 for c in url):
            raise Bad(400, "bad remote URL")
        if name in remotes(repo):
            raise Bad(409, f"remote {name} already exists")
        code, _, err = git(repo, "remote", "add", name, url)
        if code:
            raise Bad(500, err.strip() or "git remote add failed")
        return {"ok": True}

    def api_get_incoming(self, q):
        repo = repo_of(q.get("path"))
        ref, has_up, remote = tracking(repo)
        code, out, err = git(repo, "fetch", "-q", *([] if has_up else [remote]), timeout=90)
        if code:
            raise Bad(500, (err + out).strip() or "fetch failed")
        exists = git(repo, "rev-parse", "--verify", "-q", ref)[0] == 0
        commits, stat = [], ""
        if exists:
            _, out, _ = git(repo, "log", "--pretty=%h\t%an\t%s", f"HEAD..{ref}")
            commits = [dict(zip(("hash", "author", "subject"), l.split("\t", 2))) for l in out.splitlines()]
            stat = git(repo, "diff", "--stat", f"HEAD...{ref}")[1]
        return {"upstream": ref, "has_upstream": has_up, "exists": exists, "commits": commits, "stat": stat,
                "dirty": bool(git(repo, "status", "--porcelain", "-uno")[1].strip())}

    def api_put_pull(self, q):
        repo = repo_of(q.get("path"))
        ref, has_up, remote = tracking(repo)
        if has_up:
            code, out, err = git(repo, "pull", "--rebase", timeout=90)
        else:
            git(repo, "fetch", "-q", remote, timeout=90)
            if git(repo, "rev-parse", "--verify", "-q", ref)[0]:
                raise Bad(400, f"{ref} does not exist on the remote yet; push first")
            code, out, err = git(repo, "pull", "--rebase", remote, ref[len(remote) + 1:], timeout=90)
            if code == 0:
                git(repo, "branch", f"--set-upstream-to={ref}")
        if code:
            if (repo / ".git" / "rebase-merge").exists() or (repo / ".git" / "rebase-apply").exists():
                git(repo, "rebase", "--abort")  # never leave the repo stuck mid-rebase
                err += "\nRebase conflicted and was aborted; nothing changed. Resolve in a terminal."
            raise Bad(500, (err + out).strip() or "pull failed")
        return {"output": (out + err).strip()}

    def api_put_push(self, q):
        repo = repo_of(q.get("path"))
        ref, has_up, remote = tracking(repo)
        code, out, err = git(repo, "push", *([] if has_up else ["-u", remote, "HEAD"]), timeout=90)
        if code:
            raise Bad(500, (err + out).strip() or "push failed")
        return {"output": (err + out).strip()}

    def api_get_status(self, q):
        repo = repo_of(q.get("path"))
        code, out, err = git(repo, "status", "--porcelain=v1", "-uall")
        if code:
            raise Bad(500, err.strip())
        files = [{"x": l[0], "y": l[1], "path": l[3:].split(" -> ")[-1]} for l in out.splitlines() if len(l) > 3]
        _, branch, _ = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        c2, ahead, _ = git(repo, "rev-list", "--count", "@{u}..HEAD")
        return {"repo": str(repo.relative_to(ROOT)), "branch": branch.strip(), "files": files,
                "ahead": int(ahead) if c2 == 0 else None}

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
    mtime = self_mtime()
    srv = ThreadingHTTPServer((HOST, PORT), H)
    threading.Thread(target=watch_self, args=(srv, mtime), daemon=True).start()
    srv.serve_forever()
    wait_idle()  # requests accepted just before the shutdown
    os.execv(sys.executable, [sys.executable, str(SELF), *sys.argv[1:]])
