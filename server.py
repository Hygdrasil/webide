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


def rev(repo, name):
    """Full hash of a commit-ish, or None."""
    code, out, _ = git(repo, "rev-parse", "--verify", "-q", "--end-of-options", name + "^{commit}")
    return out.strip() if code == 0 else None


def full_hash(h):
    if not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", h):
        raise Bad(400, "bad hash")
    return h


def lines(repo, *args):
    code, out, err = git(repo, *args)
    if code:
        raise Bad(500, err.strip() or "git failed")
    return out.splitlines()


def busy(repo):
    """Name of an unfinished git operation (started in a terminal), or None."""
    for f, what in (("rebase-merge", "rebase"), ("rebase-apply/applying", "am"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge"),
                    ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert")):
        if (repo / git(repo, "rev-parse", "--git-path", f)[1].strip()).exists():
            return what


def known_locally(repo, branch):
    """Every commit this local branch ever pointed at (its reflog)."""
    return git(repo, "reflog", "show", "--format=%H", f"refs/heads/{branch}", "--")[1].split()


def foreign(repo, ref, branch):
    """Commits on ref that this branch never contained, i.e. somebody else's work rather than old versions of ours."""
    known = known_locally(repo, branch)
    r = subprocess.run(["git", "-C", str(repo), "rev-list", "--ignore-missing", "--stdin"], capture_output=True, timeout=20,
                       env=GIT_ENV, input="\n".join([rev(repo, ref) or "", "^HEAD", *("^" + h for h in known)]).strip().encode())
    if r.returncode:
        raise Bad(500, r.stderr.decode(errors="replace").strip() or "git failed")
    return set(r.stdout.decode().split())


def short_log(repo, *args):
    return [dict(zip(("id", "hash", "author", "subject"), l.split("\0"))) for l in
            lines(repo, "log", "--pretty=%H%x00%h%x00%an%x00%s", *args, "--")]


# ---- conflicts --------------------------------------------------------------
# A conflict is described by the index stages git reports (1 base, 2 ours, 3 theirs), no matter whether it comes from an
# in-memory merge-tree or from an unfinished merge in the working tree. The client answers per file with {"text": ...} or {"side": ...}.
MARK = 60  # marker length, long enough to never occur in a real file


class Conflict(Exception):
    def __init__(self, data):
        self.data = data


def parse_stages(records):
    files = {}
    for rec in records:
        if rec:
            meta, path = rec.split("\t", 1)
            mode, oid, stage = meta.split()
            files.setdefault(path, {})[int(stage)] = (mode, oid)
    return files


def blob(repo, oid):
    r = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", oid], capture_output=True, timeout=20, env=GIT_ENV)
    if r.returncode:
        raise Bad(500, "cannot read file version")
    return r.stdout


def split_conflicts(repo, ours, base, theirs, style):
    """Merge three blobs line by line into segments: unchanged text, or {ours, base, theirs}."""
    r = subprocess.run(["git", "-C", str(repo), "merge-file", "-p", "--object-id", *style, f"--marker-size={MARK}",
                        "-L", "o", "-L", "b", "-L", "t", ours, base, theirs], capture_output=True, timeout=20, env=GIT_ENV)
    if r.returncode > 127:
        raise ValueError
    merged = r.stdout.decode()
    segs, cur, part = [], [], None
    for l in re.findall(r"[^\n]*\n|[^\n]+", merged):
        m = l.rstrip("\r\n")
        if part is None and m == "<" * MARK + " o":
            if cur:
                segs.append("".join(cur))
            cur, part = {"ours": "", "base": "", "theirs": ""}, "ours"
        elif part and m == "|" * MARK + " b":
            part = "base"
        elif part and m == "=" * MARK:
            part = "theirs"
        elif part and m == ">" * MARK + " t":
            segs.append(cur)
            cur, part = [], None
        elif part:
            cur[part] += l
        else:
            cur.append(l)
    if cur:
        segs.append("".join(cur))
    return segs


def describe(repo, path, st):
    """One conflicted file for the client: segments (unchanged text, or {ours, base, theirs}) or, if it cannot be merged
    line by line, only what each side is."""
    def side(n):
        if n not in st:
            return "deleted"
        return {"120000": "symlink", "160000": "submodule"}.get(st[n][0], "file") + " " + st[n][1][:7]

    d = {"path": path, "ours": side(2), "theirs": side(3), "segments": None}
    if not all(n in st and st[n][0].startswith("100") for n in (2, 3)):
        d["reason"] = "changed on one side, deleted on the other" if (2 in st) != (3 in st) else "not a regular file"
        return d
    ours, theirs = blob(repo, st[2][1]), blob(repo, st[3][1])
    base = st[1][1] if 1 in st and st[1][0].startswith("100") else run_in(repo, ["hash-object", "-w", "--stdin"], b"")
    try:
        if max(len(ours), len(theirs)) > MAX_FILE:
            raise ValueError
        if not is_text(ours) or not is_text(theirs):
            raise ValueError
        ours.decode(), theirs.decode()
        segs, full = (split_conflicts(repo, st[2][1], base, st[3][1], style) for style in ([], ["--zdiff3"]))
    except ValueError:
        d["reason"] = "binary or too large"
        return d
    # the default style splits conflicts finest but lacks the base text; take that from zdiff3 where the conflicts correspond
    a, b = ([x for x in l if isinstance(x, dict)] for l in (segs, full))
    if len(a) == len(b) and all(x["ours"] in y["ours"] and x["theirs"] in y["theirs"] for x, y in zip(a, b)):
        for x, y in zip(a, b):
            x["base"] = y["base"]
    if segs and isinstance(segs[-1], dict):  # git adds a line break before a marker; undo that for files without a final one
        for name, data in (("ours", ours), ("theirs", theirs)):
            if data and not data.endswith(b"\n"):
                segs[-1][name] = re.sub(r"\r?\n\Z", "", segs[-1][name])
    d["segments"] = segs
    return d


def index_resolve(repo, files, answers, env=None):
    """Replace the conflicting entries in the index by the chosen result."""
    info = []
    for path, st in files.items():
        a = answers.get(path)
        if isinstance(a, dict) and isinstance(a.get("text"), str) and 2 in st and 3 in st:
            mode = st[3][0] if 1 in st and st[1][0] == st[2][0] else st[2][0]
            entry_ = (mode, run_in(repo, ["hash-object", "-w", "--stdin"], a["text"].encode()))
        elif isinstance(a, dict) and a.get("side") in ("ours", "theirs"):
            entry_ = st.get(2 if a["side"] == "ours" else 3)
        else:
            raise Bad(400, f"no resolution for {path}")
        info.append(f"0 {'0' * len(next(iter(st.values()))[1])}\t{path}\0")
        if entry_:
            info.append(f"{entry_[0]} {entry_[1]}\t{path}\0")
    run_in(repo, ["update-index", "-z", "--index-info"], "".join(info).encode(), env)


def merge_trees(repo, base, ours, theirs, answers, labels):
    """Merge three trees in memory. Raises Conflict unless `answers` has a resolution for exactly this conflict."""
    code, out, err = git(repo, "merge-tree", "--write-tree", "-z", "--no-messages", f"--merge-base={base}", ours, theirs)
    if code not in (0, 1):
        raise Bad(500, err.strip() or "merge failed")
    tree, *records = out.split("\0")
    if code == 0:
        return tree
    files, key = parse_stages(records), f"{base}:{ours}:{theirs}"
    if key not in answers:
        raise Conflict({"key": key, **labels, "files": [describe(repo, p, st) for p, st in files.items()]})
    if not isinstance(answers[key], dict):
        raise Bad(400, "bad request")
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        run_in(repo, ["read-tree", tree], b"", env)
        index_resolve(repo, files, answers[key], env)
        return run_in(repo, ["write-tree"], b"", env)


def unmerged(repo):
    return parse_stages(git(repo, "ls-files", "-u", "-z", "--full-name")[1].split("\0"))


def stages_key(st):
    return " ".join(f"{n}:{m}:{o}" for n, (m, o) in sorted(st.items()))


# ---- history rewriting ----------------------------------------------------
# New commits are built with merge-tree / commit-tree, without touching the working tree. The branch only moves
# once everything has applied, so a conflict or crash leaves the repo exactly as it was.
rewrite_lock = threading.Lock()


def run_in(repo, args, data, env=None):
    r = subprocess.run(["git", "--no-pager", "-C", str(repo), *args], input=data, capture_output=True, timeout=30,
                       env={**GIT_ENV, **(env or {})})
    if r.returncode:
        raise Bad(500, r.stderr.decode(errors="replace").strip() or "git failed")
    return r.stdout.decode().strip()


def commit_info(repo, h):
    code, out, err = git(repo, "show", "-s", "--date=raw", "--encoding=UTF-8", "--format=%T%x00%P%x00%an%x00%ae%x00%ad%x00%B", h, "--")
    if code:
        raise Bad(400, err.strip() or "unknown commit")
    tree, parents, an, ae, ad, msg = out.split("\0", 5)
    return {"id": h, "tree": tree, "parents": parents.split(), "msg": msg.rstrip("\n") + "\n",
            "env": {"GIT_AUTHOR_NAME": an, "GIT_AUTHOR_EMAIL": ae, "GIT_AUTHOR_DATE": "@" + ad}}


def new_commit(repo, tree, parents, src, msg):
    """Commit `tree` keeping author and date of src."""
    sign = ["-S"] if git(repo, "config", "--type=bool", "commit.gpgsign")[1].strip() == "true" else []
    return run_in(repo, ["commit-tree", *sign, tree, *(a for p in parents for a in ("-p", p)), "-F", "-"],
                  msg.encode(), src["env"])


def clean_msg(m):
    if not isinstance(m, str) or not m.strip() or "\0" in m:
        raise Bad(400, "empty commit message")
    return m.replace("\r\n", "\n").strip() + "\n"


def tree_of(repo, h, empty):
    return lines(repo, "rev-parse", h + "^{tree}")[0] if h else empty


def rewritable(repo, head):
    """Check that history may be rewritten now and that the client saw the current state."""
    if git(repo, "symbolic-ref", "-q", "HEAD")[0]:
        raise Bad(409, "no branch is checked out (detached HEAD); check out or create a branch first")
    op = busy(repo)
    if op:
        raise Bad(409, f"a {op} is in progress in this repository; finish or abort it in the Changes tab first")
    if rev(repo, "HEAD") != full_hash(head):
        raise Bad(409, "the branch changed in the meantime; reload first")


def rebase_range(repo, start):
    """Commits from start (inclusive) to HEAD, oldest first. Must be linear."""
    if git(repo, "merge-base", "--is-ancestor", full_hash(start), "HEAD")[0]:
        raise Bad(400, "commit is not part of the current branch")
    first = commit_info(repo, start)
    if len(first["parents"]) > 1:
        raise Bad(400, "cannot rebase a merge commit; start at a newer commit")
    rng = [f"{first['parents'][0]}..HEAD"] if first["parents"] else ["HEAD"]
    if lines(repo, "rev-list", "--merges", "-1", *rng, "--"):
        raise Bad(400, "there is a merge commit in between; start at a commit after the merge")
    ids = lines(repo, "rev-list", "--reverse", "--topo-order", *rng, "--")
    if len(ids) > 300:
        raise Bad(400, f"{len(ids)} commits are too many to rebase at once (max 300)")
    return (first["parents"] or [None])[0], ids


def replay(repo, base, groups, answers, onto):
    """Apply groups of commits on top of base, each group becoming one commit. Returns (new head, skipped subjects).
    answers: conflict resolutions by conflict key; onto: what to call the already rebuilt side of a conflict."""
    empty = lines(repo, "hash-object", "-t", "tree", "/dev/null")[0]
    tip, tip_tree, skipped = base, tree_of(repo, base, empty), []
    for g in groups:
        infos = [commit_info(repo, h) for h in g["commits"]]
        msg = g["message"] if g["message"] is not None else infos[0]["msg"]
        if len(infos) == 1 and infos[0]["parents"] == ([tip] if tip else []) and msg == infos[0]["msg"]:
            tip, tip_tree = infos[0]["id"], infos[0]["tree"]  # unchanged, keep the commit itself
            continue
        tree, was_empty = tip_tree, True
        for c in infos:
            ptree = tree_of(repo, c["parents"][0] if c["parents"] else None, empty)
            was_empty = was_empty and ptree == c["tree"]
            if ptree == tree:
                tree = c["tree"]
                continue
            what = f"{c['id'][:7]} {c['msg'].splitlines()[0]}"
            tree = merge_trees(repo, ptree, tree, c["tree"], answers, {"title": "applying " + what, "ours": onto, "theirs": what})
        if tree == tip_tree and not was_empty:  # its changes cancelled out
            skipped.append(msg.splitlines()[0])
            continue
        tip, tip_tree = new_commit(repo, tree, [tip] if tip else [], infos[0], msg), tree
    if not tip:
        raise Bad(400, "this would remove every commit of the branch")
    return tip, skipped


def reword(repo, target, msg):
    """New HEAD after changing one message. Trees stay the same, so this also works across merges."""
    if git(repo, "merge-base", "--is-ancestor", target, "HEAD")[0]:
        raise Bad(400, "commit is not part of the current branch")
    c = commit_info(repo, target)
    if msg == c["msg"]:
        return rev(repo, "HEAD")
    todo = lines(repo, "rev-list", "--reverse", "--topo-order", "--ancestry-path", f"{target}..HEAD", "--")
    if len(todo) > 2000:
        raise Bad(400, "commit is too far back in history")
    new = {target: new_commit(repo, c["tree"], c["parents"], c, msg)}
    for h in todo:
        c = commit_info(repo, h)
        new[h] = new_commit(repo, c["tree"], [new.get(p, p) for p in c["parents"]], c, c["msg"])
    return new[rev(repo, "HEAD")]


def move_branch(repo, old, new, confirmed, what):
    """Point the current branch at the rewritten history. If commits that were already pushed would be replaced,
    nothing happens until the client confirms."""
    if new == old:
        return {"unchanged": True}
    try:
        ref = tracking(repo)[0]
    except Bad:
        ref = None
    replaced = short_log(repo, old, "^" + new)
    local = set(lines(repo, "rev-list", old, "^" + new, "--not", "--remotes"))
    pushed = [c for c in replaced if c["id"] not in local]
    in_ref = set()
    if ref and rev(repo, ref):
        in_ref = {c["id"] for c in replaced} - set(lines(repo, "rev-list", old, "^" + new, "^" + rev(repo, ref)))
    if pushed and not confirmed:
        return {"confirm": pushed, "target": ref if in_ref else None}
    if tree_of(repo, old, "") == tree_of(repo, new, ""):  # files are identical: index and working tree stay as they are
        code, _, err = git(repo, "update-ref", "-m", f"webide: {what}", "HEAD", new, old)
    else:
        if git(repo, "diff", "--cached", "--quiet")[0]:
            raise Bad(409, "you have staged changes; commit or unstage them first")
        code, _, err = git(repo, "reset", "-q", "--keep", new)  # refuses to overwrite uncommitted changes
    if code:
        raise Bad(409, (err.strip() or "git failed") + "\nNothing was changed.")
    return {"old": old[:9], "head": new[:9], "force": bool(in_ref)}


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
        if not rel and unmerged(repo):
            raise Bad(409, "resolve the conflicts first")  # add -A would accept files with conflict markers in them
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
        lost, tip = [], None
        if rev(repo, ref) and lines(repo, "rev-list", "-1", f"HEAD..{ref}"):  # diverged: a plain push would be rejected
            code, out, err = git(repo, "fetch", "-q", remote, timeout=90)  # judge by what is on the remote right now
            if code:
                raise Bad(500, (err + out).strip() or "fetch failed")
            tip = rev(repo, ref)
            other = foreign(repo, ref, branch_of(repo))
            lost = [{**c, "foreign": c["id"] in other} for c in short_log(repo, f"HEAD..{ref}")]
        rng = "@{u}..HEAD" if has_up else ("-10" if git(repo, "rev-parse", "--verify", "-q", ref)[0] else ref + "..HEAD")
        _, out, _ = git(repo, "log", "--pretty=%h\t%s", rng)
        commits = [dict(zip(("hash", "subject"), l.split("\t", 1))) for l in out.splitlines()]
        stat = git(repo, "diff", "--stat", rng.replace("..HEAD", "...HEAD"))[1] if ".." in rng else ""
        return {"branch": branch_of(repo), "upstream": ref if has_up else None, "target": ref,
                "remote": remotes(repo).get(remote, ""), "commits": commits, "stat": stat,
                "lost": lost, "tip": tip}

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
        # everything incoming was in this branch before: old versions of commits that were rewritten here
        rewritten = bool(commits) and not foreign(repo, ref, branch_of(repo))
        return {"upstream": ref, "has_upstream": has_up, "exists": exists, "commits": commits, "stat": stat, "rewritten": rewritten,
                "dirty": bool(git(repo, "status", "--porcelain", "-uno")[1].strip())}

    def api_put_pull(self, q):
        repo = repo_of(q.get("path"))
        ref, has_up, remote = tracking(repo)
        self._not_busy(repo)  # otherwise the abort below would hit a rebase started elsewhere
        if int(self.headers.get("Content-Length") or 0):  # retry with conflict resolutions
            return self._pull_replay(repo, ref, has_up, self._json(16 * MAX_FILE))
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
            if busy(repo) == "rebase":
                conflict = bool(unmerged(repo))
                if git(repo, "rebase", "--abort")[0]:  # never leave the repo stuck mid-rebase
                    raise Bad(500, "pull stopped and could not be aborted; see the Changes tab")
                if conflict:
                    return self._pull_replay(repo, ref, has_up, {"head": rev(repo, "HEAD"), "onto": rev(repo, ref)})
            raise Bad(500, (err + out).strip() or "pull failed")
        return {"output": (out + err).strip()}

    def api_put_push(self, q):
        repo = repo_of(q.get("path"))
        ref, has_up, remote = tracking(repo)
        args = [] if has_up else ["-u", remote, "HEAD"]
        if q.get("force") == "1":
            # only overwrite exactly the state the user was shown; anything pushed since then makes git refuse
            if git(repo, "symbolic-ref", "-q", "HEAD")[0]:
                raise Bad(409, "no branch is checked out")
            dst = "refs/heads/" + ref[len(remote) + 1:]
            args = [f"--force-with-lease={dst}:{full_hash(q.get('expect'))}", *([] if has_up else ["-u"]), remote, f"HEAD:{dst}"]
        code, out, err = git(repo, "push", *args, timeout=90)
        if code and "stale info" in err:
            raise Bad(409, "The remote branch changed in the meantime. Nothing was pushed; try again to see the new state.")
        if code and ("non-fast-forward" in err or "fetch first" in err):
            raise Bad(409, "Rejected: the remote has commits you don't have. Pull first.")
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
        for f in files:
            f["conflict"] = "U" in f["x"] + f["y"] or f["x"] + f["y"] in ("AA", "DD")
        return {"repo": str(repo.relative_to(ROOT)), "branch": branch.strip(), "files": files, "op": busy(repo),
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

    def _json(self, limit=1024 * 1024):
        try:
            d = json.loads(self._body(limit))
        except ValueError:
            raise Bad(400, "bad request")
        if not isinstance(d, dict):
            raise Bad(400, "bad request")
        return d

    def api_get_graph(self, q):
        """Commits, children before parents, with parent links and the refs pointing at them."""
        repo = repo_of(q.get("path"))
        try:
            limit = max(1, min(int(q.get("limit", 200)), 5000))
        except ValueError:
            raise Bad(400, "bad limit")
        head = rev(repo, "HEAD")
        code, sym, _ = git(repo, "symbolic-ref", "-q", "--short", "HEAD")
        res = {"head": head, "branch": sym.strip() if code == 0 else None, "commits": [], "more": False}
        what = (["--branches", "--remotes", "--tags"] if q.get("all") == "1" else []) + (["HEAD"] if head else [])
        if not what:
            return res
        refs = {}
        for l in lines(repo, "for-each-ref", "--format=%(objectname)%00%(*objectname)%00%(refname)%00%(symref)",
                       "refs/heads", "refs/remotes", "refs/tags"):
            h, peeled, name, link = l.split("\0")
            if link:  # origin/HEAD
                continue
            _, kind, short = name.split("/", 2)
            refs.setdefault(peeled or h, []).append({"type": kind, "name": short})
        local = set(lines(repo, "rev-list", *what, "--not", "--remotes"))
        out = lines(repo, "log", "--date-order", f"-{limit + 1}", "--pretty=%H%x00%h%x00%P%x00%an%x00%ar%x00%s", *what, "--")
        mine = {head}  # commits of the current branch: only these can be rewritten
        for l in out[:limit]:
            h, short, parents, author, when, subject = l.split("\0")
            parents = parents.split()
            if h in mine:
                mine.update(parents)
            res["commits"].append({"id": h, "hash": short, "parents": parents, "author": author, "when": when, "subject": subject,
                                   "refs": refs.get(h, []), "mine": h in mine, "pushed": h not in local})
        res["more"] = len(out) > limit
        return res

    def api_get_message(self, q):
        repo = repo_of(q.get("path"))
        return {"message": commit_info(repo, full_hash(q.get("hash")))["msg"], "head": rev(repo, "HEAD")}

    def api_put_reword(self, q):
        repo, d = repo_of(q.get("path")), self._json()
        with rewrite_lock:
            rewritable(repo, d.get("head"))
            new = reword(repo, full_hash(d.get("hash")), clean_msg(d.get("message")))
            return move_branch(repo, d["head"], new, d.get("confirm") is True, "reword")

    def api_get_range(self, q):
        """Commits an interactive rebase starting at `hash` would work on, oldest first, with full messages."""
        repo = repo_of(q.get("path"))
        head = rev(repo, "HEAD")
        _, ids = rebase_range(repo, q.get("hash"))
        local = set(lines(repo, "rev-list", "HEAD", "--not", "--remotes"))
        return {"head": head, "commits": [{"id": h, "hash": h[:7], "message": commit_info(repo, h)["msg"], "pushed": h not in local} for h in ids]}

    def api_put_rebase(self, q):
        """Body: {head, start, groups: [{commits: [hash...], message: str|null}...] oldest first, drop: [hash...], confirm}.
        Every commit of the range has to be named exactly once, so nothing gets lost by accident.
        On a conflict nothing changes; the client sends the same request again with `resolutions` {key: {file: answer}}."""
        repo, d = repo_of(q.get("path")), self._json(16 * MAX_FILE)
        groups, drop = d.get("groups"), d.get("drop", [])
        if not isinstance(groups, list) or not isinstance(drop, list):
            raise Bad(400, "bad request")
        todo = []
        for g in groups:
            if not isinstance(g, dict) or not isinstance(g.get("commits"), list) or not g["commits"]:
                raise Bad(400, "bad request")
            m = g.get("message")
            todo.append({"commits": [full_hash(h) for h in g["commits"]], "message": None if m is None else clean_msg(m)})
        with rewrite_lock:
            rewritable(repo, d.get("head"))
            base, ids = rebase_range(repo, d.get("start"))
            if sorted([h for g in todo for h in g["commits"]] + [full_hash(h) for h in drop]) != sorted(ids):
                raise Bad(400, "the list of commits does not match the branch; reload first")
            try:
                new, skipped = replay(repo, base, todo, self._answers(d), "Branch so far")
            except Conflict as e:
                return {"conflict": e.data}
            return {**move_branch(repo, d["head"], new, d.get("confirm") is True, "rebase"), "skipped": skipped}

    # ---- conflicts of an unfinished merge/rebase in the working tree
    def _unmerged(self, q):
        repo, rel = repo_of(q.get("path")), q.get("file", "")
        self._relpath(repo, rel)
        st = unmerged(repo).get(rel)
        if not st:
            raise Bad(409, "this file has no conflict (any more)")
        return repo, rel, st

    def api_get_conflict(self, q):
        repo, rel, st = self._unmerged(q)
        op = busy(repo)
        head = {"merge": "MERGE_HEAD", "rebase": "REBASE_HEAD", "cherry-pick": "CHERRY_PICK_HEAD", "revert": "REVERT_HEAD"}.get(op)
        subject = git(repo, "log", "-1", "--pretty=%h %s", head, "--")[1].strip() if head else ""
        ours = "New base" if op == "rebase" else f"Current branch ({branch_of(repo)})"
        theirs = ("State before " if op == "revert" else "") + (subject or "Incoming changes")
        return {"key": stages_key(st), "title": op or "conflict", "ours": ours, "theirs": theirs, "files": [describe(repo, rel, st)]}

    def api_put_resolve(self, q):
        """Body: {key, answer}, or {key, disk: true} to accept the file as it is on disk."""
        d = self._json(8 * MAX_FILE)
        with rewrite_lock:
            repo, rel, st = self._unmerged(q)
            if d.get("key") != stages_key(st):
                raise Bad(409, "the conflict changed in the meantime; reload first")
            if d.get("disk") is True:
                code, _, err = git(repo, "add", "-A", "--", rel)
                if code:
                    raise Bad(500, err.strip() or "git add failed")
                return {"ok": True}
            index_resolve(repo, {rel: st}, {rel: d.get("answer")})
            if git(repo, "ls-files", "--error-unmatch", "--", rel)[0] == 0:
                code, _, err = git(repo, "checkout-index", "-f", "-u", "--", rel)
                if code:
                    raise Bad(500, err.strip() or "could not write the file")
            else:
                f = repo / rel
                if f.is_symlink() or f.is_file():
                    f.unlink()
        return {"ok": True}

    def api_put_operation(self, q):
        """Continue or abort the unfinished merge / rebase / cherry-pick / revert."""
        repo = repo_of(q.get("path"))
        with rewrite_lock:
            op = busy(repo)
            if not op:
                raise Bad(409, "nothing in progress")
            if op == "am":
                raise Bad(409, "git am is in progress; finish or abort it in a terminal")
            if q.get("action") == "abort":
                code, out, err = git(repo, op, "--abort", timeout=60)
                if code:
                    raise Bad(500, (err + out).strip() or "abort failed")
                return {"done": True}
            if unmerged(repo):
                raise Bad(409, "there are unresolved conflicts")
            code, out, err = git(repo, "-c", "core.editor=true", op, "--continue", timeout=90)
            if code and not unmerged(repo):  # stopping at the next conflict is not an error
                raise Bad(500, (err + out).strip() or "could not continue")
            return {"done": not busy(repo)}

    def _answers(self, d):
        a = d.get("resolutions") or {}
        if not isinstance(a, dict):
            raise Bad(400, "bad request")
        return a

    def _pull_replay(self, repo, ref, has_up, d):
        """What `pull --rebase` does, but in memory and with conflict resolutions."""
        head, onto = full_hash(d.get("head")), full_hash(d.get("onto"))
        with rewrite_lock:
            rewritable(repo, head)
            if rev(repo, ref) != onto:
                raise Bad(409, "the remote branch changed in the meantime; pull again")
            code, fork, _ = git(repo, "merge-base", "--fork-point", ref, "HEAD")  # skips commits dropped upstream, like git pull
            ids = lines(repo, "rev-list", "--reverse", "--topo-order", "--no-merges", "--cherry-pick", "--right-only",
                        f"{onto}...{head}", *(["^" + fork.strip()] if code == 0 else []), "--")
            try:
                new, skipped = replay(repo, onto, [{"commits": [h], "message": None} for h in ids], self._answers(d), f"Remote ({ref})")
            except Conflict as e:
                return {"conflict": e.data, "head": head, "onto": onto}
            move_branch(repo, head, new, True, "pull --rebase")
        if not has_up:
            git(repo, "branch", f"--set-upstream-to={ref}")
        return {"output": "", "skipped": skipped}

    def api_get_branches(self, q):
        repo = repo_of(q.get("path"))
        fmt = "%(refname)%00%(objectname:short)%00%(upstream:short)%00%(upstream:track,nobracket)%00%(HEAD)%00%(symref)%00%(committerdate:relative)%00%(contents:subject)"
        local, remote = [], []
        for l in lines(repo, "for-each-ref", "--sort=-committerdate", "--format=" + fmt, "refs/heads", "refs/remotes"):
            name, h, up, track, cur, link, when, subject = l.split("\0")
            if link:
                continue
            b = {"name": name.split("/", 2)[2], "hash": h, "when": when, "subject": subject}
            if name.startswith("refs/heads/"):
                local.append({**b, "upstream": up, "track": track, "current": cur == "*"})
            else:
                remote.append(b)
        code, sym, _ = git(repo, "symbolic-ref", "-q", "--short", "HEAD")
        return {"current": sym.strip() if code == 0 else None, "local": local, "remote": remote, "remotes": list(remotes(repo))}

    def api_put_fetch(self, q):
        repo = repo_of(q.get("path"))
        if not remotes(repo):
            raise Bad(428, "no remote")
        code, out, err = git(repo, "fetch", "-q", "--all", timeout=90)
        if code:
            raise Bad(500, (err + out).strip() or "fetch failed")
        return {"ok": True}

    def api_put_branch(self, q):
        """Create a branch at `from` (default HEAD) and optionally check it out."""
        repo, name = repo_of(q.get("path")), q.get("name", "").strip()
        if name.startswith("-") or name == "HEAD" or git(repo, "check-ref-format", "refs/heads/" + name)[0]:
            raise Bad(400, "invalid branch name")
        if git(repo, "show-ref", "--verify", "-q", "refs/heads/" + name)[0] == 0:
            raise Bad(409, f"branch {name} already exists")
        at = rev(repo, q.get("from") or "HEAD")
        if not at:
            raise Bad(400, "start point not found (no commits yet?)")
        self._not_busy(repo)
        co = q.get("checkout") == "1"
        code, _, err = git(repo, *(["switch", "-q", "--no-track", "-c"] if co else ["branch", "--no-track"]), name, at, timeout=60)
        if code:
            raise Bad(409, err.strip() or "could not create branch")
        return {"ok": True}

    def api_put_branch_delete(self, q):
        """Delete a local branch, or with remote=1 one on the remote. Without `expect` (the hash the user was shown)
        nothing is deleted; the reply says which commits no other branch or tag contains."""
        repo, name = repo_of(q.get("path")), q.get("name", "")
        far = q.get("remote") == "1"
        full = ("refs/remotes/" if far else "refs/heads/") + name
        if not name or git(repo, "show-ref", "--verify", "-q", full)[0]:
            raise Bad(404, "branch not found")
        if not far and git(repo, "symbolic-ref", "-q", "HEAD")[1].strip() == full:
            raise Bad(409, "this branch is checked out; check out another one first")
        rem = max((r for r in remotes(repo) if name.startswith(r + "/")), key=len, default=None) if far else None
        if far and not rem:
            raise Bad(400, "unknown remote")
        with rewrite_lock:
            if "expect" not in q:
                if far:  # judge by what is on the remote right now
                    code, out, err = git(repo, "fetch", "-q", rem, timeout=90)
                    if code:
                        raise Bad(500, (err + out).strip() or "fetch failed")
                skip = [f"--exclude={full}"] + ([f"--exclude=refs/remotes/{rem}/HEAD"] if far else [])
                return {"hash": rev(repo, full), "lost": short_log(repo, full, "--not", *skip, "--all")}
            expect = full_hash(q["expect"])
            if rev(repo, full) != expect:
                raise Bad(409, "the branch changed in the meantime; nothing was deleted, try again")
            if not far:
                code, out, err = git(repo, "branch", "-D", "--", name)
                if code:
                    raise Bad(409, (err + out).strip() or "could not delete branch")
                return {"ok": True}
            dst = "refs/heads/" + name[len(rem) + 1:]
            code, out, err = git(repo, "ls-remote", rem, dst, timeout=60)
            if code:
                raise Bad(500, (err + out).strip() or "remote not reachable")
            if not any(l.split("\t")[-1] == dst for l in out.splitlines()):  # already gone there, only our copy is left
                code, out, err = git(repo, "branch", "-D", "-r", "--", name)
            else:
                code, out, err = git(repo, "push", f"--force-with-lease={dst}:{expect}", rem, ":" + dst, timeout=90)
            if code and "stale info" in err:
                raise Bad(409, "the remote branch changed in the meantime; nothing was deleted, try again")
            if code:
                raise Bad(500, (err + out).strip() or "could not delete branch")
        return {"ok": True}

    def _not_busy(self, repo):
        op = busy(repo)
        if op:
            raise Bad(409, f"a {op} is in progress in this repository; finish or abort it in the Changes tab first")

    def api_put_checkout(self, q):
        """Check out a local branch, or with remote=1 create a local branch tracking the given remote one.
        Git itself refuses if uncommitted changes would be overwritten."""
        repo, name = repo_of(q.get("path")), q.get("name", "")
        full = ("refs/remotes/" if q.get("remote") == "1" else "refs/heads/") + name
        if name.startswith("-") or git(repo, "show-ref", "--verify", "-q", full)[0]:
            raise Bad(404, "branch not found")
        self._not_busy(repo)
        local = name
        if q.get("remote") == "1":
            r = max((r for r in remotes(repo) if name.startswith(r + "/")), key=len, default=None)
            if not r:
                raise Bad(400, "unknown remote")
            local = name[len(r) + 1:]
            if git(repo, "show-ref", "--verify", "-q", "refs/heads/" + local)[0] == 0:
                raise Bad(409, f"local branch {local} already exists")
            args = ["-c", local, "--track", full]
        else:
            args = [name]
        code, _, err = git(repo, "switch", "-q", *args, timeout=60)
        if code:
            raise Bad(409, err.strip() or "checkout failed")
        return {"branch": local}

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
