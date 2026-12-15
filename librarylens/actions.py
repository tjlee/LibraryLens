"""Allow-listed maintenance actions besides Move to Trash (git cleanup and Bazel reclaim).

Pure module: imports nothing from the package. ``detectors`` uses the read-only git inspection helpers
below and ``available()``; the server calls ``run()``.

Safety principles:
- a fixed allow-list of actions, selected by id; every check is redone in ``run()`` (descriptors are
  advisory), and ``dry_run=True`` / ``preview()`` runs every check and measurement but deletes nothing;
- the target must be a real (non-symlink) git directory, Bazel output base, install base or repository
  cache, strictly inside an allowed root;
- Bazel targets are refused while a server or client holds them, symlinks are never followed while
  deleting, and only unshared bytes (``st_nlink <= 1``) are counted as freed;
- subprocesses use argv lists (never a shell), a sanitised environment and timeouts;
- every attempt is appended as one JSON line to ``ACTIONS_LOG``.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import stat
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

ACTIONS_LOG = os.path.expanduser("~/.librarylens/actions.log")

GIT_ACTION_IDS = ("git_delete_temp_packs", "git_worktree_prune", "git_gc")
BAZEL_ACTION_IDS = ("bazel_delete_output_base", "bazel_delete_install_base",
                    "bazel_prune_repo_cache", "bazel_prune_repo_contents")
ACTION_IDS = GIT_ACTION_IDS + BAZEL_ACTION_IDS

TEMP_MIN_AGE_S = 10 * 60          # temp pack files younger than this may still be written
PROMISOR_PACK_LIMIT = 50          # git's own gc.autoPackLimit default: more than this wants a repack
LOCK_FRESH_S = 10 * 60            # a *.lock newer than this means a git command is probably running
GC_PID_STALE_S = 12 * 3600        # git itself ignores gc.pid older than 12 h
GC_SPACE_FACTOR = 1.2
GC_TIMEOUT_S = 2 * 3600
PRUNE_TIMEOUT_S = 120
LSOF_TIMEOUT_S = 10
PS_TIMEOUT_S = 5
LSOF_CHUNK = 200
DRY_RUN_BUDGET_S = 20             # a preview measures at most this long, then extrapolates
MIN_CACHE_SAMPLE = 20             # entries cache_stats measures even when its deadline has passed
BAZEL_MIN_AGE_S = 86400           # never delete Bazel state used in the last 24 h
BAZEL_STALE_DAYS = 30             # output/install bases unused this long may be deleted
BAZEL_CACHE_MAX_AGE_DAYS = 60     # repository cache entries older than this may be pruned

# Strict names of files git writes into objects/pack while receiving/writing a pack. They are only
# renamed to pack-<sha>.* once complete, so leftovers are never referenced by the repository.
GARBAGE_RE = re.compile(
    r"^(?:tmp_(?:pack|idx|rev|bitmap|mtimes)_[A-Za-z0-9]{6}"
    r"|\.tmp-[0-9]+-pack(?:-[0-9a-f]{40}(?:[0-9a-f]{24})?)?(?:\.(?:pack|idx|rev|bitmap|mtimes|keep|promisor))?)\Z")
PACK_RE = re.compile(r"^pack-[0-9a-f]{40}(?:[0-9a-f]{24})?\.(pack|idx|rev|bitmap|mtimes|keep|promisor)\Z")

# git subcommands that write into objects/ (gc-like or transfer-like).
GC_SUBCOMMANDS = {"gc", "repack", "pack-objects", "prune", "prune-packed", "maintenance",
                  "multi-pack-index", "commit-graph"}
FETCH_SUBCOMMANDS = {"fetch", "pull", "clone", "index-pack", "fetch-pack", "unpack-objects",
                     "receive-pack", "remote-http", "remote-https", "remote-ftp", "remote-ftps",
                     "http-fetch", "submodule"}

_log_lock = threading.Lock()


# --------------------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------------------

def _alloc(st: os.stat_result) -> int:
    return int(getattr(st, "st_blocks", 0) or 0) * 512


def human(n: Optional[float]) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1000.0
    return "%.1f TB" % n


def free_bytes(path: str) -> Optional[int]:
    """Free bytes available to the user on the volume holding ``path`` (monkeypatched in tests)."""
    try:
        st = os.statvfs(path)
        return int(st.f_bavail) * int(st.f_frsize)
    except OSError:
        return None


def _git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return env


def _run(argv: List[str], timeout: float) -> Tuple[Optional[int], str, str]:
    """Run a read-only helper; returns (returncode | None on failure/timeout, stdout, stderr)."""
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                            stdin=subprocess.DEVNULL, errors="replace")
        return cp.returncode, cp.stdout or "", cp.stderr or ""
    except subprocess.TimeoutExpired:
        return None, "", "timed out after %ss" % timeout
    except OSError as e:
        return None, "", str(e)


def _within(path: str, parent: str) -> bool:
    """path == parent or inside it (both normalised)."""
    if path == parent:
        return True
    parent = parent.rstrip("/") or "/"
    return path.startswith(parent if parent == "/" else parent + "/")


def _strictly_within(path: str, parent: str) -> bool:
    return path != parent and _within(path, parent)


# --------------------------------------------------------------------------------------------------
# read-only git inspection (shared with detectors)
# --------------------------------------------------------------------------------------------------

def is_git_dir(path: str) -> bool:
    """A real git directory: HEAD file + objects/ and refs/ directories, none of them symlinks."""
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return False
        if not stat.S_ISREG(os.lstat(os.path.join(path, "HEAD")).st_mode):
            return False
        for d in ("objects", "refs"):
            if not stat.S_ISDIR(os.lstat(os.path.join(path, d)).st_mode):
                return False
        return True
    except OSError:
        return False


def worktree_of(git_dir: str) -> str:
    """Work tree for ``git -C``: parent of a ``.git`` dir, the directory itself for a bare repo."""
    return os.path.dirname(git_dir) if os.path.basename(git_dir) == ".git" else git_dir


def list_pack_dir(git_dir: str, now: Optional[float] = None) -> dict:
    """Summarise objects/pack: real packs and temp garbage (lstat only, symlinks ignored).

    A ``.promisor`` file marks a pack fetched from a partial clone's promisor remote. Every lazy
    fetch writes one more, and nothing but a repack merges them, so their count matters on its own,
    apart from their size: it is what every lookup of a missing object has to walk."""
    now = time.time() if now is None else now
    out = {"pack_size": 0, "packs": 0, "promisor_packs": 0, "partial_clone": False,
           "promisor_overdue": False, "largest_pack": 0, "pack_sizes": [],
           "garbage_size": 0, "garbage_files": [], "garbage_old_size": 0, "garbage_old_files": 0,
           "garbage_newest_mtime": None, "pack_dir_error": None}
    pack_dir = os.path.join(git_dir, "objects", "pack")
    try:
        it = os.scandir(pack_dir)
    except OSError as e:
        out["pack_dir_error"] = str(e)
        return out
    garbage = []
    with it:
        for e in it:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            size = _alloc(st)
            name = e.name
            m = PACK_RE.match(name)
            if m:
                out["pack_size"] += size
                ext = m.group(1)
                if ext == "pack":
                    out["packs"] += 1
                    out["pack_sizes"].append(size)
                    out["largest_pack"] = max(out["largest_pack"], size)
                elif ext == "promisor":
                    out["promisor_packs"] += 1
            elif GARBAGE_RE.match(name):
                garbage.append((name, size, st.st_mtime))
    out["partial_clone"] = out["promisor_packs"] > 0
    out["promisor_overdue"] = out["promisor_packs"] >= PROMISOR_PACK_LIMIT
    garbage.sort(key=lambda g: -g[1])
    out["garbage_files"] = [g[0] for g in garbage]
    out["garbage_size"] = sum(g[1] for g in garbage)
    old = [g for g in garbage if now - g[2] > TEMP_MIN_AGE_S]
    out["garbage_old_files"] = len(old)
    out["garbage_old_size"] = sum(g[1] for g in old)
    if garbage:
        out["garbage_newest_mtime"] = max(g[2] for g in garbage)
    out["pack_sizes"].sort(reverse=True)
    # big packs of (almost) the same size are almost certainly the same history fetched again;
    # git gc keeps one copy. Heuristic: >= 100 MB and within 1% of the first pack of the group.
    dup, group_head = 0, None
    for s in out["pack_sizes"]:
        if s < 100 * 10 ** 6:
            break
        if group_head is not None and s >= group_head * 0.99:
            dup += s
        else:
            group_head = s
    out["duplicate_pack_size"] = dup
    return out


def _dir_alloc(path: str, limit: int = 20000) -> int:
    total, n = 0, 0
    for dirpath, dirnames, filenames in os.walk(path):
        for name in filenames:
            n += 1
            if n > limit:
                return total
            try:
                total += _alloc(os.lstat(os.path.join(dirpath, name)))
            except OSError:
                pass
    return total


# autofs roots: network shares, mounted on demand and missing while the server is unreachable
_AUTOFS_ROOTS = ("/Network/", "/net/")


def _out_of_reach(path: str) -> bool:
    """A path that does not look present but may only be out of reach right now: on a /Volumes drive
    or network share that is not mounted, below an empty folder (what an unmounted mount point looks
    like, e.g. an sshfs mount under ~/mnt), or not checkable at all (permissions, privacy protection)."""
    try:
        os.stat(path)
        return False
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return True
    parts = path.split("/")
    if len(parts) > 2 and parts[0] == "" and parts[1] == "Volumes":
        return not os.path.ismount(os.path.realpath("/Volumes/" + parts[2]))
    if path.startswith(_AUTOFS_ROOTS):
        return True
    a = os.path.dirname(path)
    while not os.path.lexists(a) and os.path.dirname(a) != a:
        a = os.path.dirname(a)
    try:
        return os.path.isdir(a) and not [n for n in os.listdir(a) if n != ".DS_Store"]
    except OSError:
        return True


def _unreachable_reason(paths: List[str]) -> str:
    n = len(paths)
    return ("git worktree prune would also drop %d worktree%s on a disconnected drive or share, or in an "
            "unreadable location (%s); connect it first, or protect %s with `git worktree lock`"
            % (n, "" if n == 1 else "s", ", ".join(paths[:5]) + (", ..." if n > 5 else ""),
               "it" if n == 1 else "them"))


def worktrees(git_dir: str) -> dict:
    """Linked worktrees from ``<git_dir>/worktrees/*``; prunable = git's own rule (gitdir file missing,
    or pointing to a non-existent location) unless the worktree is locked. Worktrees git would prune
    that may only be out of reach (unmounted drive, unreadable) are listed as unreachable instead."""
    base = os.path.join(git_dir, "worktrees")
    out = {"worktrees": 0, "prunable_worktrees": [], "prunable_size": 0, "unreachable_worktrees": []}
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return out
    for name in names:
        admin = os.path.join(base, name)
        try:
            if not stat.S_ISDIR(os.lstat(admin).st_mode):
                continue
        except OSError:
            continue
        out["worktrees"] += 1
        if os.path.lexists(os.path.join(admin, "locked")):
            continue
        target = None
        try:
            with open(os.path.join(admin, "gitdir"), "r", encoding="utf-8", errors="replace") as f:
                target = f.read().strip()
        except OSError:
            pass
        if target and not os.path.isabs(target):
            target = os.path.normpath(os.path.join(admin, target))
        if not target or not os.path.exists(target):
            wt = os.path.dirname(target) if target else admin
            if target and _out_of_reach(target):
                out["unreachable_worktrees"].append(wt)
                continue
            out["prunable_worktrees"].append(wt)
            out["prunable_size"] += _dir_alloc(admin)
    return out


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def gc_pid_running(git_dir: str, now: Optional[float] = None) -> Optional[int]:
    """PID from ``gc.pid`` if that process is alive (and the file is not stale), else None."""
    now = time.time() if now is None else now
    p = os.path.join(git_dir, "gc.pid")
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or now - st.st_mtime > GC_PID_STALE_S:
            return None
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            first = (f.read(200).split() or [""])[0]
        pid = int(first)
    except (OSError, ValueError):
        return None
    return pid if _pid_alive(pid) else None


def fresh_locks(git_dir: str, now: Optional[float] = None) -> List[str]:
    """Fresh ``*.lock`` files in the git dir top level and objects/pack (index.lock excluded: IDEs
    take it constantly for `git status`)."""
    now = time.time() if now is None else now
    found = []
    for d in (git_dir, os.path.join(git_dir, "objects", "pack")):
        try:
            with os.scandir(d) as it:
                for e in it:
                    if not e.name.endswith(".lock") or e.name == "index.lock":
                        continue
                    try:
                        if now - e.stat(follow_symlinks=False).st_mtime < LOCK_FRESH_S:
                            found.append(os.path.join(d, e.name))
                    except OSError:
                        pass
        except OSError:
            pass
    return found


# git(1) global options whose value is the next argument (``--git-dir=<path>`` style is handled too)
_GIT_OPTS_WITH_ARG = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix",
                                "--config-env", "--attr-source"})


def _parse_git_command(cmd: str) -> Optional[dict]:
    """Recognise a git process from its `ps` command line -> {"sub", "C", "git_dir"} or None."""
    toks = cmd.split()
    for i, t in enumerate(toks):
        b = os.path.basename(t)
        if b == "git":
            j = i + 1
            info = {"sub": None, "C": None, "git_dir": None}
            while j < len(toks):
                a = toks[j]
                if a in _GIT_OPTS_WITH_ARG and j + 1 < len(toks):
                    if a == "-C":
                        info["C"] = toks[j + 1]
                    elif a == "--git-dir":
                        info["git_dir"] = toks[j + 1]
                    j += 2
                    continue
                if a.startswith("--git-dir="):
                    info["git_dir"] = a.split("=", 1)[1]
                    j += 1
                    continue
                if a.startswith("-"):
                    j += 1
                    continue
                info["sub"] = a
                break
            return info if info["sub"] else None
        if b.startswith("git-") and len(b) > 4:
            return {"sub": b[4:], "C": None, "git_dir": None}
        if i >= 1:  # only the executable (first token or so) may be git
            break
    return None


def git_processes(timeout: float = PS_TIMEOUT_S) -> Optional[List[dict]]:
    """Running git processes that write into object stores: [{"pid","sub","type","cmd","cwd"}].
    None if `ps` failed (callers must then assume something may be running)."""
    rc, out, _ = _run(["ps", "-axo", "pid=,command="], timeout)
    if rc != 0:
        return None
    me = os.getpid()
    procs = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        pid_s, _, cmd = line.partition(" ")
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        if pid == me:
            continue
        info = _parse_git_command(cmd.strip())
        if not info:
            continue
        sub = info["sub"]
        typ = "gc" if sub in GC_SUBCOMMANDS else ("fetch" if sub in FETCH_SUBCOMMANDS else None)
        if not typ:
            continue
        procs.append({"pid": pid, "sub": sub, "type": typ, "cmd": cmd.strip()[:300],
                      "C": info["C"], "git_dir_arg": info["git_dir"], "cwd": None})
    if procs:
        pids = ",".join(str(p["pid"]) for p in procs)
        rc, out, _ = _run(["lsof", "-a", "-d", "cwd", "-p", pids, "-Fpn"], timeout)
        cwd = {}
        cur = None
        for line in out.splitlines():
            if line.startswith("p"):
                try:
                    cur = int(line[1:])
                except ValueError:
                    cur = None
            elif line.startswith("n") and cur is not None:
                cwd[cur] = line[1:]
        for p in procs:
            p["cwd"] = cwd.get(p["pid"])
    return procs


def _proc_dirs(p: dict) -> List[str]:
    dirs = []
    base = p.get("cwd")
    for arg in (p.get("C"), p.get("git_dir_arg")):
        if arg:
            if not os.path.isabs(arg) and base:
                arg = os.path.join(base, arg)
            if os.path.isabs(arg):
                dirs.append(os.path.normpath(arg))
    if base:
        dirs.append(os.path.normpath(base))
    return dirs


def processes_for_repo(git_dir: str, procs: Optional[List[dict]]) -> List[dict]:
    """Processes whose cwd / -C / --git-dir is inside this repo's work tree or git dir. Processes with
    unknown location are returned too (conservative)."""
    if not procs:
        return []
    gd = os.path.realpath(git_dir)
    wt = os.path.realpath(worktree_of(git_dir))
    hits = []
    for p in procs:
        dirs = _proc_dirs(p)
        if not dirs:
            hits.append(p)
            continue
        for d in dirs:
            rd = os.path.realpath(d)
            if _within(rd, gd) or (wt != gd and _within(rd, wt) and not _nested_repo(rd, wt)):
                hits.append(p)
                break
    return hits


def _nested_repo(d: str, wt: str) -> bool:
    """True if d is inside another repo nested in work tree wt (e.g. a vendored sub-repo)."""
    cur = d
    while _strictly_within(cur, wt):
        if os.path.isdir(os.path.join(cur, ".git")) or os.path.isfile(os.path.join(cur, ".git")):
            return True
        cur = os.path.dirname(cur)
    return False


def pack_dir_openers(git_dir: str, timeout: float = LSOF_TIMEOUT_S) -> Optional[List[int]]:
    """PIDs with files in objects/pack open (`lsof -t +d`, non-recursive). None if lsof failed."""
    rc, out, err = _run(["lsof", "-t", "+d", os.path.join(git_dir, "objects", "pack")], timeout)
    if rc is None:
        return None
    if rc != 0 and out.strip() == "":
        return [] if rc == 1 else None
    return sorted({int(x) for x in out.split() if x.isdigit()})


def files_open(paths: List[str], timeout: float = LSOF_TIMEOUT_S) -> Optional[set]:
    """Subset of ``paths`` held open by any process (`lsof -- files`). None if lsof failed."""
    opened = set()
    for i in range(0, len(paths), LSOF_CHUNK):
        chunk = paths[i:i + LSOF_CHUNK]
        by_ino = {}
        for p in chunk:
            try:
                by_ino[os.lstat(p).st_ino] = p
            except OSError:
                pass
        rc, out, err = _run(["lsof", "-F", "pin", "--"] + chunk, timeout)
        if rc is None:
            return None
        if rc != 0 and not out.strip():
            if rc == 1:   # none of the files is open (lsof also warns on stderr for those)
                continue
            return None
        want = set(chunk)
        matched = False
        for line in out.splitlines():
            if line.startswith("n") and line[1:] in want:
                opened.add(line[1:])
                matched = True
            elif line.startswith("i") and line[1:].isdigit() and int(line[1:]) in by_ino:
                opened.add(by_ino[int(line[1:])])
                matched = True
        if not matched and any(l.startswith("p") for l in out.splitlines()):
            opened.update(chunk)  # something is open but we cannot tell which: keep them all
    return opened


def repo_activity(git_dir: str, procs: Optional[List[dict]] = None, check_lsof: bool = False,
                  now: Optional[float] = None) -> dict:
    """{"gc_running","fetch_running","running": [descriptions]} for one repo."""
    now = time.time() if now is None else now
    running = []
    gc_running = False
    fetch_running = False
    pid = gc_pid_running(git_dir, now)
    if pid:
        gc_running = True
        running.append("git gc (pid %d, gc.pid)" % pid)
    for p in processes_for_repo(git_dir, procs):
        if p["type"] == "gc":
            gc_running = True
        else:
            fetch_running = True
        running.append("git %s (pid %d)" % (p["sub"], p["pid"]))
    locks = fresh_locks(git_dir, now)
    if locks:
        fetch_running = True
        running.append("lock file " + ", ".join(os.path.basename(x) for x in locks[:3]))
    if check_lsof and procs:
        openers = pack_dir_openers(git_dir)
        gitpids = {p["pid"]: p for p in procs}
        if openers is None:
            fetch_running = True
            running.append("could not verify objects/pack users (lsof failed)")
        else:
            for op in openers:
                if op in gitpids and not any(op == q["pid"] for q in processes_for_repo(git_dir, procs)):
                    q = gitpids[op]
                    if q["type"] == "gc":
                        gc_running = True
                    else:
                        fetch_running = True
                    running.append("git %s (pid %d) has objects/pack open" % (q["sub"], op))
    if procs is None:
        fetch_running = True
        running.append("could not list processes")
    return {"gc_running": gc_running, "fetch_running": fetch_running, "running": running}


# --------------------------------------------------------------------------------------------------
# Bazel: read-only inspection (shared with detectors)
# --------------------------------------------------------------------------------------------------

BAZEL_MARKER = "DO_NOT_BUILD_HERE"
BAZEL_MD5_RE = re.compile(r"^[0-9a-f]{32}\Z")
BAZEL_HEX_RE = re.compile(r"^[0-9a-f]{8,}\Z")
_BAZEL_WS_RE = re.compile(r"^WORKSPACE:[ \t]*(.+)$", re.M)
_BAZEL_OPT_RE = re.compile(r"--(output_base|install_base|output_user_root|workspace_directory)=(\S+)")
_BAZEL_LOCK_PID_RE = re.compile(r"^pid=(\d+)", re.M)


def _real_dir(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _real_file(path: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def path_out_of_reach(path: str) -> bool:
    """Public name of the "missing, but maybe only unmounted/unreadable" check."""
    return _out_of_reach(path)


def is_output_base(path: str) -> bool:
    """A Bazel output base: a real directory holding the ``DO_NOT_BUILD_HERE`` marker file."""
    return _real_dir(path) and _real_file(os.path.join(path, BAZEL_MARKER))


def _first_line(path: str, limit: int = 4096) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


def output_base_workspace(path: str) -> Optional[str]:
    """Workspace of an output base: ``DO_NOT_BUILD_HERE``, else the README's ``WORKSPACE:`` line."""
    text = _first_line(os.path.join(path, BAZEL_MARKER))
    ws = (text.splitlines() or [""])[0].strip()
    if not ws:
        m = _BAZEL_WS_RE.search(_first_line(os.path.join(path, "README")))
        ws = m.group(1).strip() if m else ""
    return os.path.normpath(ws) if ws.startswith("/") else None


def bazel_servers(timeout: float = PS_TIMEOUT_S) -> Optional[List[dict]]:
    """Running Bazel servers/clients: ``[{"pid","output_base","install_base","workspace","cmd"}]``.

    ``None`` if ``ps`` failed — callers must then assume a server may be running. Bazel server JVMs
    carry ``--output_base=`` / ``--install_base=`` on their command line (there is no pid file in
    current Bazel versions), so this is the authoritative check.
    """
    rc, out, _ = _run(["ps", "-axo", "pid=,command="], timeout)
    if rc != 0:
        return None
    me = os.getpid()
    procs: List[dict] = []
    for line in out.splitlines():
        line = line.strip()
        pid_s, _, cmd = line.partition(" ")
        if not pid_s.isdigit():
            continue
        pid = int(pid_s)
        if pid == me:
            continue
        opts = {}
        for m in _BAZEL_OPT_RE.finditer(cmd):
            opts.setdefault(m.group(1), m.group(2).rstrip(","))
        if not (opts.get("output_base") or opts.get("install_base")):
            continue
        procs.append({
            "pid": pid,
            "output_base": os.path.normpath(opts["output_base"]) if opts.get("output_base") else None,
            "install_base": os.path.normpath(opts["install_base"]) if opts.get("install_base") else None,
            "output_user_root": (os.path.normpath(opts["output_user_root"])
                                 if opts.get("output_user_root") else None),
            "workspace": (os.path.normpath(opts["workspace_directory"])
                          if opts.get("workspace_directory") else None),
            "cmd": cmd[:300]})
    return procs


def lock_holder(output_base: str, now: Optional[float] = None) -> Optional[int]:
    """PID from a fresh ``<output_base>/lock`` whose process is still alive, else None.

    The lock file survives a crash, so a stale one (older than ``BAZEL_MIN_AGE_S``) is ignored;
    a fresh one whose pid is alive means a Bazel client/server is holding the base right now.
    """
    now = time.time() if now is None else now
    p = os.path.join(output_base, "lock")
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or now - st.st_mtime > BAZEL_MIN_AGE_S:
            return None
    except OSError:
        return None
    m = _BAZEL_LOCK_PID_RE.search(_first_line(p, 512))
    if not m:
        return None
    pid = int(m.group(1))
    return pid if pid != os.getpid() and _pid_alive(pid) else None


def _newest_mtime(paths: List[str]) -> Optional[float]:
    newest = None
    for p in paths:
        try:
            m = os.lstat(p).st_mtime
        except OSError:
            continue
        if newest is None or m > newest:
            newest = m
    return newest


def output_base_last_used(path: str) -> Optional[float]:
    """Newest sign of activity in an output base (its own mtime, lock, server dir, last command)."""
    return _newest_mtime([path] + [os.path.join(path, n) for n in
                                   ("lock", "server", "command.profile.gz", "command.log", "action_cache")])


def output_base_info(path: str, servers: Optional[List[dict]] = None,
                     stale_days: int = None, now: Optional[float] = None) -> dict:
    """Everything known about one output base, without measuring its size (see CONTRACT BazelBase)."""
    now = time.time() if now is None else now
    stale_days = BAZEL_STALE_DAYS if stale_days is None else stale_days
    path = os.path.normpath(path)
    ws = output_base_workspace(path)
    install = None
    link = os.path.join(path, "install")
    try:
        if stat.S_ISLNK(os.lstat(link).st_mode):
            install = os.path.normpath(os.path.join(path, os.readlink(link)))
    except OSError:
        pass
    server_pid = None
    unknown_servers = servers is None
    for p in servers or ():
        if p.get("output_base") == path:
            server_pid = p["pid"]
            break
    client_pid = lock_holder(path, now)
    last = output_base_last_used(path)
    age_days = int((now - last) / 86400.0) if last else None
    if ws is None:
        ws_state = "unknown"
    elif os.path.isdir(ws):
        ws_state = "exists"
    elif _out_of_reach(ws):
        ws_state = "out_of_reach"
    else:
        ws_state = "missing"
    if server_pid or client_pid or unknown_servers:
        state = "running"
    elif ws_state == "out_of_reach" or ws_state == "unknown":
        state = "unreachable"
    elif ws_state == "missing":
        state = "dead"
    elif last is not None and now - last > stale_days * 86400.0:
        state = "stale"
    else:
        state = "active"
    return {"path": path, "workspace": ws, "workspace_state": ws_state, "state": state,
            "server_pid": server_pid, "client_pid": client_pid, "install_base": install,
            "last_used": last, "age_days": age_days, "servers_unknown": unknown_servers}


def install_base_info(path: str, servers: Optional[List[dict]] = None, used_by: Optional[List[str]] = None,
                      now: Optional[float] = None) -> dict:
    """State of one ``install/<md5>`` directory."""
    now = time.time() if now is None else now
    path = os.path.normpath(path)
    server_pid = None
    for p in servers or ():
        if p.get("install_base") == path:
            server_pid = p["pid"]
            break
    last = _newest_mtime([path, path + ".lock"])
    return {"path": path, "server_pid": server_pid, "used_by": list(used_by or []),
            "in_use": bool(server_pid) or bool(used_by) or servers is None,
            "servers_unknown": servers is None,
            "last_used": last, "age_days": int((now - last) / 86400.0) if last else None}


def _hex_entries(path: str, min_len: int = 8) -> List[str]:
    """Hash-named child directories of a cache directory (ignores gc_lock, tmp, ...)."""
    out = []
    try:
        with os.scandir(path) as it:
            for e in it:
                if len(e.name) >= min_len and BAZEL_HEX_RE.match(e.name):
                    try:
                        if e.is_dir(follow_symlinks=False):
                            out.append(e.path)
                    except OSError:
                        pass
    except OSError:
        return []
    return out


def cache_entries(path: str, kind: str) -> List[str]:
    """Cache entry directories: ``content_addressable/<algo>/<hash>`` or ``contents/<hash>``."""
    if kind == "downloads":
        out = []
        try:
            with os.scandir(path) as it:
                algos = [e.path for e in it if e.is_dir(follow_symlinks=False)]
        except OSError:
            return []
        for a in sorted(algos):
            out.extend(_hex_entries(a))
        return out
    return _hex_entries(path, min_len=16)


def measure_tree(path: str, limit: int = 20000, deadline: Optional[float] = None) -> dict:
    """``{"size","unshared","files","newest","truncated"}`` of a tree; symlinks are never followed.

    ``size`` is every allocated block, ``unshared`` only files with ``st_nlink <= 1`` — deleting a
    hard-linked file (repo cache content shared with an output base's ``external/``) frees nothing,
    so ``unshared`` is what a deletion really gives back. ``truncated``: the file limit or the
    deadline was hit, so the numbers are a lower bound.
    """
    size = unshared = files = 0
    newest = None
    truncated = False
    stack = [path]
    try:
        newest = os.lstat(path).st_mtime
    except OSError:
        return {"size": 0, "unshared": 0, "files": 0, "newest": None, "truncated": False}
    while stack:
        if files > limit or (deadline is not None and time.time() > deadline):
            truncated = True
            break
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
                        continue
                    files += 1
                    size += _alloc(st)
                    if st.st_nlink <= 1:
                        unshared += _alloc(st)
                    if newest is None or st.st_mtime > newest:
                        newest = st.st_mtime
        except OSError:
            continue
    return {"size": size, "unshared": unshared, "files": files, "newest": newest,
            "truncated": truncated}


def cache_stats(path: str, kind: str, max_age_days: int = None, now: Optional[float] = None,
                sample: int = 1200, deadline: Optional[float] = None) -> Optional[dict]:
    """Size/age statistics of a repository cache directory.

    ``kind`` is ``"downloads"`` (``content_addressable``) or ``"contents"``. Entry ages are exact
    (one ``lstat`` each) and so is ``old_size`` — the bytes a prune would really free — because every
    entry past the cutoff is measured; only the display total ``size`` is extrapolated from a sample
    of the entries that stay, which is why it carries ``estimated``. Entry sizes are heavy-tailed, so
    a sampled total can be several times off; never derive a deletion promise from it. Returns None
    if the directory is not there; a ``deadline`` degrades the exact pass to an estimate instead of
    overrunning (``old_estimated``).
    """
    now = time.time() if now is None else now
    if not _real_dir(path):
        return None
    max_age_days = BAZEL_CACHE_MAX_AGE_DAYS if max_age_days is None else max_age_days
    cutoff = now - max_age_days * 86400.0
    entries = cache_entries(path, kind)
    old: List[str] = []
    young: List[str] = []
    oldest = newest = None
    for e in entries:
        try:
            mt = os.lstat(e).st_mtime
        except OSError:
            continue
        oldest = mt if oldest is None or mt < oldest else oldest
        newest = mt if newest is None or mt > newest else newest
        (old if mt < cutoff else young).append(e)

    old_size = old_total = 0
    measured = 0
    for e in old:                      # exact: this is what the prune action promises to free
        # past the deadline we stop, but never before a few entries have been measured: with no
        # sample at all there is nothing to scale from and the action would promise "frees 0 B"
        if deadline is not None and time.time() > deadline and measured >= MIN_CACHE_SAMPLE:
            break
        m = measure_tree(e, 5000)
        old_size += m["unshared"]
        old_total += m["size"]
        measured += 1
    old_estimated = measured < len(old)
    if old_estimated and measured:
        scale = len(old) / float(measured)
        old_size, old_total = int(old_size * scale), int(old_total * scale)

    chosen = young
    if len(young) > sample:
        step = len(young) / float(sample)
        chosen = [young[int(i * step)] for i in range(sample)]
    young_total = young_free = 0
    sampled = 0
    for e in chosen:                   # cosmetic total only: give up on it when time runs out
        if deadline is not None and time.time() > deadline and sampled >= MIN_CACHE_SAMPLE:
            break
        m = measure_tree(e, 5000)
        young_total += m["size"]
        young_free += m["unshared"]
        sampled += 1
    chosen = chosen[:sampled]
    yscale = (len(young) / float(len(chosen))) if chosen and len(young) > len(chosen) else 1.0
    return {"path": path, "kind": kind, "entries": len(entries),
            "size": int(old_total + young_total * yscale),
            "freeable": int(old_size + young_free * yscale),
            "old_entries": len(old), "old_size": old_size, "old_estimated": old_estimated,
            "max_age_days": max_age_days, "oldest": oldest, "newest": newest,
            "sampled": len(chosen), "estimated": yscale != 1.0 or old_estimated}


def is_disk_cache(path: str) -> bool:
    """A ``--disk_cache`` directory: holds ``ac/`` and ``cas/``."""
    return all(_real_dir(os.path.join(path, n)) for n in ("ac", "cas"))


# --------------------------------------------------------------------------------------------------
# Bazel: validation
# --------------------------------------------------------------------------------------------------

def _validated_path(path: str, allowed_roots: List[str]) -> Tuple[Optional[str], Optional[str]]:
    """Common path checks: absolute, existing, not a symlink, strictly inside an allowed root."""
    if not isinstance(path, str) or not path or not os.path.isabs(path) or "\x00" in path:
        return None, "path must be an absolute path"
    path = os.path.normpath(path)
    roots = [os.path.realpath(r) for r in allowed_roots or []
             if isinstance(r, str) and r and os.path.isabs(r) and "\x00" not in r]
    if not roots:
        return None, "no allowed roots"
    if not os.path.lexists(path):
        return None, "path does not exist"
    if os.path.islink(path):
        return None, "refusing to follow a symlink"
    real = os.path.realpath(path)
    if not any(_strictly_within(real, r) for r in roots):
        return None, "path is outside the scanned locations"
    if not _real_dir(path):
        return None, "not a directory"
    return path, None


def validate_output_base(path: str, allowed_roots: List[str]) -> Tuple[Optional[str], Optional[str]]:
    """A deletable Bazel output base: marker file present, parent looks like an output_user_root."""
    path, err = _validated_path(path, allowed_roots)
    if err:
        return None, err
    if not is_output_base(path):
        return None, "not a Bazel output base (no %s file)" % BAZEL_MARKER
    parent = os.path.dirname(path)
    siblings_ok = _real_dir(os.path.join(parent, "install")) or _real_dir(os.path.join(parent, "cache"))
    if not siblings_ok:
        for other in _hex_entries(parent, min_len=16) or []:
            if other != path and is_output_base(other):
                siblings_ok = True
                break
    if not siblings_ok and not BAZEL_MD5_RE.match(os.path.basename(path)):
        return None, "this does not look like an output base inside a Bazel output_user_root"
    return path, None


def validate_install_base(path: str, allowed_roots: List[str]) -> Tuple[Optional[str], Optional[str]]:
    path, err = _validated_path(path, allowed_roots)
    if err:
        return None, err
    if os.path.basename(os.path.dirname(path)) != "install" or not BAZEL_MD5_RE.match(os.path.basename(path)):
        return None, "not a Bazel install base (expected install/<md5>)"
    if not _real_file(os.path.join(path, "build-label.txt")) and not _real_dir(os.path.join(path, "embedded_tools")):
        return None, "not a Bazel install base (no embedded_tools/build-label.txt)"
    return path, None


def validate_repo_cache(path: str, allowed_roots: List[str], sub: str) -> Tuple[Optional[str], Optional[str]]:
    """Accepts the repo cache dir (``cache/repos/v1``) or the subdirectory itself; returns the subdir."""
    path, err = _validated_path(path, allowed_roots)
    if err:
        return None, err
    cand = path if os.path.basename(path) == sub else os.path.join(path, sub)
    if os.path.islink(cand):
        return None, "refusing to follow a symlink"
    if not _real_dir(cand):
        return None, "no %s directory here" % sub
    if "repos" not in cand.split(os.sep) and "cache" not in cand.split(os.sep):
        return None, "this does not look like a Bazel repository cache"
    return cand, None


# --------------------------------------------------------------------------------------------------
# Bazel: deletion helpers
# --------------------------------------------------------------------------------------------------

class _Stop(Exception):
    """Raised inside a deletion when a Bazel server appeared or the budget ran out."""


def _delete_tree(path: str, dry_run: bool, on_output=None, stop_check=None,
                 budget_s: Optional[float] = None, what: str = "") -> dict:
    """Delete a directory tree without ever following a symlink.

    Files are unlinked while walking, directories removed bottom-up. Freed bytes count allocated
    blocks of files with ``st_nlink <= 1`` only (Bazel hard-links cache content into output bases,
    and those bytes are not freed by removing one of the links). ``stop_check()`` is polled every
    ~2 s and must return a reason string to abort. With ``dry_run`` nothing is removed.
    """
    res = {"freed": 0, "files": 0, "dirs": 0, "errors": [], "stopped": None, "partial": False}
    deadline = (time.time() + budget_s) if budget_s else None
    next_poll = time.time() + 2.0
    dirs: List[str] = []
    stack = [path]
    try:
        while stack:
            d = stack.pop()
            dirs.append(d)
            try:
                it = os.scandir(d)
            except OSError as e:
                res["errors"].append("%s: %s" % (d, e))
                continue
            with it:
                for e in it:
                    now = time.time()
                    if now >= next_poll:
                        next_poll = now + 2.0
                        if deadline and now > deadline:
                            res["partial"] = True
                            raise _Stop("time budget exceeded")
                        reason = stop_check() if stop_check else None
                        if reason:
                            raise _Stop(reason)
                        _emit(on_output, "%s %s: %s in %s files"
                              % ("would delete" if dry_run else "deleted", what or os.path.basename(path),
                                 human(res["freed"]), res["files"]))
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError as err:
                        res["errors"].append("%s: %s" % (e.path, err))
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
                        continue
                    res["files"] += 1
                    if st.st_nlink <= 1:
                        res["freed"] += _alloc(st)
                    if not dry_run:
                        try:
                            os.unlink(e.path)
                        except OSError as err:
                            res["errors"].append("%s: %s" % (e.path, err))
    except _Stop as s:
        res["stopped"] = str(s)
    if not dry_run:
        for d in reversed(dirs):
            try:
                os.rmdir(d)
                res["dirs"] += 1
            except OSError as err:
                if res["stopped"] is None and len(res["errors"]) < 50:
                    res["errors"].append("%s: %s" % (d, err))
    else:
        res["dirs"] = len(dirs)
    return res


def _bazel_stop_check(output_base: Optional[str]):
    """A callable that reports a reason when a Bazel process grabs the target while we delete."""
    if not output_base:
        return None

    def check() -> Optional[str]:
        pid = lock_holder(output_base)
        if pid:
            return "a Bazel client/server (pid %d) started using this output base" % pid
        return None

    return check


def _running_bazel_reason(info: dict, what: str = "output base") -> Optional[str]:
    if info.get("servers_unknown"):
        return "could not list processes, so a running Bazel server cannot be ruled out"
    if info.get("server_pid"):
        return "a Bazel server (pid %d) is using this %s; run `bazel shutdown` first" % (
            info["server_pid"], what)
    if info.get("client_pid"):
        return "a Bazel command (pid %d) is using this %s right now" % (info["client_pid"], what)
    return None

# --------------------------------------------------------------------------------------------------
# descriptors
# --------------------------------------------------------------------------------------------------

def _running_reason(d: dict) -> Optional[str]:
    if d.get("gc_running"):
        return "git gc is running in this repository; wait until it finishes"
    if d.get("fetch_running"):
        return "a git fetch/pack operation is running in this repository; wait until it finishes"
    return None


def gc_space(details: dict, path: str) -> Tuple[int, Optional[int]]:
    need = int((details.get("largest_pack") or 0) * GC_SPACE_FACTOR)
    return need, free_bytes(path)


def _gc_space_reason(need: int, free: Optional[int], details: dict) -> Optional[str]:
    if free is None or free >= need:
        return None
    msg = ("needs at least %s free (1.2 x largest pack %s), only %s free"
           % (human(need), human(details.get("largest_pack")), human(free)))
    if details.get("garbage_size"):
        msg += "; delete the leftover temp pack files first (frees %s)" % human(details["garbage_size"])
    else:
        msg += "; free some space first"
    return msg


def available(node: dict) -> List[dict]:
    """Action descriptors for a node: git cleanup for ``git_dir``, reclaim for the Bazel kinds."""
    if not node:
        return []
    kind = node.get("kind") or ""
    if kind.startswith("bazel_"):
        return bazel_actions(node)
    if kind != "git_dir":
        return []
    d = node.get("details") or {}
    path = d.get("git_dir") or node.get("path")
    if not path:
        return []
    acts = []
    running = _running_reason(d)
    files = d.get("garbage_files") or []
    if files:
        n_old = int(d.get("garbage_old_files") or 0)
        frees = int(d.get("garbage_old_size") or 0)
        blocked = running
        if not blocked and n_old == 0:
            blocked = "the temp files are younger than 10 minutes; a transfer may still be writing them"
        n = n_old or len(files)
        acts.append({
            "id": "git_delete_temp_packs", "path": path,
            "label": "Delete %d leftover fetch temp file%s" % (n, "" if n == 1 else "s"),
            "frees": frees, "safety": "safe", "blocked": blocked, "background": False,
            "confirm": ("Permanently delete %d temporary pack file%s (%s) in %s? They are leftovers of "
                        "interrupted fetches/repacks and are never used by git. Files that are newer "
                        "than 10 minutes or open by a process are skipped. This cannot be undone "
                        "(moving them to the Trash would not free any space)."
                        % (n, "" if n == 1 else "s", human(frees),
                           os.path.join(path, "objects", "pack"))),
        })
    prunable = d.get("prunable_worktrees") or []
    if prunable:
        n = len(prunable)
        unreachable = d.get("unreachable_worktrees") or []
        acts.append({
            "id": "git_worktree_prune", "path": path,
            "label": "Prune %d missing worktree%s" % (n, "" if n == 1 else "s"),
            "frees": int(d.get("prunable_size") or 0), "safety": "safe",
            "blocked": _unreachable_reason(unreachable) if unreachable else None,
            "background": False,
            "confirm": ("Run `git worktree prune -v` in %s? It removes git's bookkeeping for %d worktree%s "
                        "whose directories no longer exist (%s). Existing worktrees are not touched."
                        % (worktree_of(path), n, "" if n == 1 else "s",
                           ", ".join(prunable[:5]) + (", ..." if n > 5 else ""))),
        })
    packs = int(d.get("packs") or 0)
    loose = d.get("loose_count") or 0
    if packs > 1 or loose > 6700:
        need, free = gc_space(d, path)
        blocked = running or _gc_space_reason(need, free, d)
        frees = int(d.get("duplicate_pack_size") or 0) + int((d.get("loose_size") or 0) * 0.5)
        # a partial clone's promisor packs are repacked into one promisor pack, which is the only
        # thing that makes a lookup of a missing object cheap again
        promisor_note = ("This is a partial clone with %d promisor packs, which gc merges into one. "
                         % int(d.get("promisor_packs") or 0)) if d.get("promisor_overdue") else ""
        acts.append({
            "id": "git_gc", "path": path,
            "label": "Run git gc (%d packs%s)" % (packs, ", %d loose objects" % loose if loose else ""),
            "frees": frees, "frees_estimated": True, "safety": "caution", "blocked": blocked,
            "background": True, "needs_free": need, "free": free,
            "confirm": ("Run `git gc` in %s? It repacks all objects into one pack and removes duplicates. "
                        "%sOn a repository this size (%s in packs) it can take a long time and use a lot of "
                        "CPU; it needs about %s of free space while it runs. Do not fetch in this "
                        "repository meanwhile." % (worktree_of(path), promisor_note,
                                                   human(d.get("pack_size")), human(need))),
        })
    return acts


# --------------------------------------------------------------------------------------------------
# Bazel: descriptors
# --------------------------------------------------------------------------------------------------

def _ws_name(info: dict) -> str:
    return workspace_label(info.get("workspace"))


def _age_clause(info: dict) -> str:
    d = info.get("age_days")
    if not d:
        return "last used today"
    return "last used yesterday" if d == 1 else "last used %d days ago" % d


def workspace_label(path: Optional[str]) -> str:
    """Short, still distinguishing name of a workspace: the last two path components."""
    if not path:
        return "an unknown workspace"
    parts = [p for p in path.rstrip("/").split("/") if p]
    return "/".join(parts[-2:]) if len(parts) > 1 else (parts[0] if parts else path)


def bazel_actions(node: dict) -> List[dict]:
    """Action descriptors for the Bazel kinds (see CONTRACT "Bazel actions")."""
    kind = node.get("kind")
    d = node.get("details") or {}
    path = node.get("path") or d.get("path")
    if not path:
        return []
    if kind == "bazel_output_base":
        return _output_base_action(path, d, node)
    if kind == "bazel_install_base":
        return _install_base_action(path, d, node)
    if kind == "bazel_repo_cache":
        return _repo_cache_actions(path, d)
    return []


def _output_base_action(path: str, d: dict, node: dict) -> List[dict]:
    state = d.get("state")
    if state == "active":
        return []        # workspace exists and the base is in use: nothing to offer
    size = int(d.get("size") or node.get("size") or 0)
    ws = d.get("workspace") or "?"
    name = _ws_name(d)
    blocked = _running_bazel_reason(d)
    if not blocked:
        if state == "unreachable":
            blocked = ("the workspace %s cannot be checked right now (unmounted drive, share or "
                       "unreadable location) — connect it first" % ws)
        elif (d.get("age_days") or 0) < 1:
            blocked = "this output base was used less than 24 hours ago"
    if state == "dead":
        label = "Delete output base of deleted workspace %s" % name
        why = "its workspace %s no longer exists" % ws
    elif state == "stale":
        label = "Delete output base %s (unused for %s days)" % (name, d.get("age_days"))
        why = "it belongs to %s, %s" % (ws, _age_clause(d))
    else:
        label = "Delete output base %s" % name
        why = "it belongs to %s" % ws
    return [{
        "id": "bazel_delete_output_base", "path": path, "label": label,
        "frees": size, "frees_estimated": bool(d.get("size_estimated")),
        "safety": "safe", "blocked": blocked, "background": True,
        "confirm": ("Permanently delete the Bazel output base %s (%s)? Bazel keeps one output base per "
                    "workspace path; %s. Bazel recreates it on the next build in that workspace (the "
                    "first build after that is a full one). Symlinks inside it (install, execroot) are "
                    "removed as links, never followed. This cannot be undone."
                    % (path, human(size), why)),
    }]


def _install_base_action(path: str, d: dict, node: dict) -> List[dict]:
    size = int(d.get("size") or node.get("size") or 0)
    used_by = d.get("used_by") or []
    blocked = None
    if d.get("servers_unknown"):
        blocked = "could not list processes, so a running Bazel server cannot be ruled out"
    elif d.get("server_pid"):
        blocked = "a Bazel server (pid %d) is running this version" % d["server_pid"]
    elif used_by:
        blocked = ("%d output base%s still use%s this Bazel version (%s)"
                   % (len(used_by), "" if len(used_by) == 1 else "s", "s" if len(used_by) == 1 else "",
                      ", ".join(os.path.basename(u) for u in used_by[:3])))
    elif (d.get("age_days") or 0) < 1:
        blocked = "this install base was used less than 24 hours ago"
    return [{
        "id": "bazel_delete_install_base", "path": path,
        "label": "Delete unused Bazel install base %s" % os.path.basename(path)[:8],
        "frees": size, "frees_estimated": bool(d.get("size_estimated")),
        "safety": "safe", "blocked": blocked, "background": True,
        "confirm": ("Permanently delete the unpacked Bazel release in %s (%s)? No output base and no "
                    "running server uses it. If that Bazel version is needed again, the client unpacks "
                    "it from its own archive." % (path, human(size))),
    }]


def _repo_cache_actions(path: str, d: dict) -> List[dict]:
    acts = []
    specs = (("downloads", "bazel_prune_repo_cache", "download cache",
              "Downloaded archives Bazel never garbage-collects; whatever a build still needs is "
              "downloaded again."),
             ("contents", "bazel_prune_repo_contents", "repo contents cache",
              "Bazel normally trims this cache itself (--repo_contents_cache_gc_max_age, 14 days by "
              "default); entries shared with a live output base are hard links, so deleting them here "
              "frees only the unshared bytes and breaks nothing."))
    for key, aid, what, note in specs:
        st = d.get(key)
        if not isinstance(st, dict) or not st.get("path"):
            continue
        age = int(st.get("max_age_days") or BAZEL_CACHE_MAX_AGE_DAYS)
        old_entries = int(st.get("old_entries") or 0)
        frees = int(st.get("old_size") or 0)
        blocked = None
        if old_entries <= 0:
            blocked = "nothing in this cache is older than %d days" % age
        acts.append({
            "id": aid, "path": st["path"],
            "label": "Prune %s: %d entr%s older than %d days"
                     % (what, old_entries, "y" if old_entries == 1 else "ies", age),
            "frees": frees, "frees_estimated": bool(st.get("old_estimated")),
            "safety": "safe", "blocked": blocked, "background": True,
            "confirm": ("Permanently delete %d entr%s older than %d days from the Bazel %s in %s "
                        "(frees about %s)? %s"
                        % (old_entries, "y" if old_entries == 1 else "ies", age, what, st["path"],
                           human(frees), note)),
        })
    return acts


# --------------------------------------------------------------------------------------------------
# Bazel: runners
# --------------------------------------------------------------------------------------------------

def _install_users(install_base: str) -> List[str]:
    """Output bases whose ``install`` symlink points at this install base."""
    root = os.path.dirname(os.path.dirname(install_base))
    users = []
    for b in _hex_entries(root, min_len=16):
        if not is_output_base(b):
            continue
        link = os.path.join(b, "install")
        try:
            if stat.S_ISLNK(os.lstat(link).st_mode) and \
                    os.path.normpath(os.path.join(b, os.readlink(link))) == install_base:
                users.append(b)
        except OSError:
            continue
    return users


def _delete_result(res: dict, what: str, extra: dict, dry_run: bool) -> dict:
    details = dict(extra, files=res["files"], dirs=res["dirs"], errors=res["errors"][:20],
                   error_count=len(res["errors"]))
    if dry_run:
        details["dry_run"] = True
        details["would_delete"] = [what]
        if res.get("partial"):
            details["estimated"] = True
    if res.get("stopped"):
        details["stopped"] = res["stopped"]
        return _result(False, "stopped after freeing %s: %s" % (human(res["freed"]), res["stopped"]),
                       res["freed"], details)
    if res["errors"] and not dry_run:
        return _result(False, "could not delete everything (%d errors, first: %s)"
                       % (len(res["errors"]), res["errors"][0]), res["freed"], details)
    return _result(True, None, res["freed"], details)


def _delete_output_base(path: str, on_output=None, dry_run: bool = False,
                        max_age_days: Optional[int] = None) -> dict:
    now = time.time()
    servers = bazel_servers()
    info = output_base_info(path, servers, now=now)
    reason = _running_bazel_reason(info)
    if reason:
        return _result(False, reason)
    if info["state"] == "unreachable":
        return _result(False, "the workspace of this output base cannot be checked right now "
                              "(unmounted drive, share or unreadable location)")
    if info["last_used"] and now - info["last_used"] < BAZEL_MIN_AGE_S:
        return _result(False, "this output base was used less than 24 hours ago")
    if info["state"] == "active":
        return _result(False, "workspace %s still exists and this output base was %s — refusing to "
                              "delete an output base in use" % (info["workspace"], _age_clause(info)))
    _emit(on_output, "%s output base %s (workspace %s, %s)"
          % ("would delete" if dry_run else "deleting", path, info["workspace"], info["state"]))
    res = _delete_tree(path, dry_run, on_output, stop_check=_bazel_stop_check(path),
                       budget_s=DRY_RUN_BUDGET_S if dry_run else None, what="output base")
    out = _delete_result(res, path, {"workspace": info["workspace"], "state": info["state"],
                                     "last_used": info["last_used"]}, dry_run)
    if out["ok"]:
        _emit(on_output, "%s %s" % ("would free" if dry_run else "freed", human(out["freed"])))
    return out


def _delete_install_base(path: str, on_output=None, dry_run: bool = False,
                         max_age_days: Optional[int] = None) -> dict:
    now = time.time()
    servers = bazel_servers()
    users = _install_users(path)
    info = install_base_info(path, servers, users, now=now)
    if info["servers_unknown"]:
        return _result(False, "could not list processes, so a running Bazel server cannot be ruled out")
    if info["server_pid"]:
        return _result(False, "a Bazel server (pid %d) is running this version" % info["server_pid"])
    if users:
        return _result(False, "%d output base(s) still use this Bazel version: %s"
                       % (len(users), ", ".join(users[:3])))
    if info["last_used"] and now - info["last_used"] < BAZEL_MIN_AGE_S:
        return _result(False, "this install base was used less than 24 hours ago")
    _emit(on_output, "%s install base %s" % ("would delete" if dry_run else "deleting", path))
    res = _delete_tree(path, dry_run, on_output, budget_s=DRY_RUN_BUDGET_S if dry_run else None,
                       what="install base")
    return _delete_result(res, path, {"last_used": info["last_used"]}, dry_run)


def _prune_cache_dir(path: str, kind: str, on_output, dry_run: bool,
                     max_age_days: Optional[int]) -> dict:
    now = time.time()
    age = BAZEL_CACHE_MAX_AGE_DAYS if max_age_days is None else max(7, int(max_age_days))
    cutoff = now - age * 86400.0
    entries = cache_entries(path, kind)
    old = []
    for e in entries:
        try:
            mt = os.lstat(e).st_mtime
        except OSError:
            continue
        if mt < cutoff:
            old.append((e, mt))
    old.sort(key=lambda x: x[1])
    _emit(on_output, "%s %d of %d entries older than %d days in %s"
          % ("would delete" if dry_run else "deleting", len(old), len(entries), age, path))
    freed = files = done = 0
    errors: List[str] = []
    deadline = time.time() + DRY_RUN_BUDGET_S if dry_run else None
    stopped = None
    last_emit = time.time()
    for e, _mt in old:
        if deadline and time.time() > deadline:
            stopped = "time budget exceeded"
            break
        res = _delete_tree(e, dry_run, None, what="entry")
        freed += res["freed"]
        files += res["files"]
        errors.extend(res["errors"][:5])
        done += 1
        if time.time() - last_emit >= 1.0:
            last_emit = time.time()
            _emit(on_output, "%s %d/%d entries, %s"
                  % ("measured" if dry_run else "deleted", done, len(old), human(freed)))
    details = {"path": path, "kind": kind, "max_age_days": age, "entries": len(entries),
               "old_entries": len(old), "deleted_entries": done, "files": files,
               "errors": errors[:20], "error_count": len(errors)}
    if dry_run:
        details["dry_run"] = True
        if stopped and done:
            freed = int(freed * len(old) / float(done))   # sampled: scale to all old entries
            details["estimated"] = True
            details["measured_entries"] = done
    elif stopped:
        details["stopped"] = stopped
    _emit(on_output, "%s %s in %d entries" % ("would free" if dry_run else "freed", human(freed), done))
    if errors and not dry_run:
        return _result(False, "could not delete everything (%d errors, first: %s)"
                       % (len(errors), errors[0]), freed, details)
    return _result(True, None, freed, details)


def _prune_repo_cache(path: str, on_output=None, dry_run: bool = False,
                      max_age_days: Optional[int] = None) -> dict:
    return _prune_cache_dir(path, "downloads", on_output, dry_run, max_age_days)


def _prune_repo_contents(path: str, on_output=None, dry_run: bool = False,
                         max_age_days: Optional[int] = None) -> dict:
    return _prune_cache_dir(path, "contents", on_output, dry_run, max_age_days)

# --------------------------------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------------------------------

def _log(entry: dict) -> None:
    try:
        os.makedirs(os.path.dirname(ACTIONS_LOG), exist_ok=True)
        entry = dict(entry)
        entry.setdefault("ts", datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
        with _log_lock:
            with open(ACTIONS_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def validate_git_dir(path: str, allowed_roots: List[str]) -> Tuple[Optional[str], Optional[str]]:
    """Return (real git dir, error). Accepts a ``.git`` dir, a bare repo or a work tree containing a
    ``.git`` directory. Refuses symlinks, linked worktrees and anything not strictly inside a root."""
    if not isinstance(path, str) or not path or not os.path.isabs(path) or "\x00" in path:
        return None, "path must be an absolute path"
    path = os.path.normpath(path)
    roots = []
    for r in allowed_roots or []:
        if isinstance(r, str) and r and os.path.isabs(r) and "\x00" not in r:
            roots.append(os.path.realpath(r))
    if not roots:
        return None, "no allowed roots"
    if not os.path.lexists(path):
        return None, "path does not exist"
    if os.path.islink(path):
        return None, "refusing to follow a symlink"
    real = os.path.realpath(path)
    if not any(_strictly_within(real, r) for r in roots):
        return None, "path is outside the scanned locations"
    cand = real
    if os.path.basename(real) != ".git" and not is_git_dir(real):
        dotgit = os.path.join(real, ".git")
        if os.path.islink(dotgit):
            return None, "refusing to follow a symlinked .git"
        if os.path.isfile(dotgit):
            return None, "this is a linked worktree; run the action on the main repository"
        cand = dotgit
    if os.path.islink(cand):
        return None, "refusing to follow a symlink"
    if not is_git_dir(cand):
        return None, "not a git directory (needs HEAD, objects/, refs/)"
    if not any(_strictly_within(cand, r) for r in roots):
        return None, "path is outside the scanned locations"
    pack = os.path.join(cand, "objects", "pack")
    try:
        if not stat.S_ISDIR(os.lstat(pack).st_mode):
            return None, "objects/pack is not a directory"
    except OSError:
        pass  # a repo without objects/pack is fine for prune/gc; delete reports it
    return cand, None


def _result(ok: bool, error: Optional[str] = None, freed: int = 0, details: Optional[dict] = None) -> dict:
    return {"ok": ok, "error": error, "freed": int(freed or 0), "details": details or {}}


def validate_target(action_id: str, path: str, allowed_roots: List[str]) -> Tuple[Optional[str], Optional[str]]:
    """(target path, error) for one action id: the git dir, output base, install base or cache dir."""
    if action_id in GIT_ACTION_IDS:
        return validate_git_dir(path, allowed_roots)
    if action_id == "bazel_delete_output_base":
        return validate_output_base(path, allowed_roots)
    if action_id == "bazel_delete_install_base":
        return validate_install_base(path, allowed_roots)
    if action_id == "bazel_prune_repo_cache":
        return validate_repo_cache(path, allowed_roots, "content_addressable")
    if action_id == "bazel_prune_repo_contents":
        return validate_repo_cache(path, allowed_roots, "contents")
    return None, "unknown action"


_RUNNERS = {"git_delete_temp_packs": lambda t, o, d, a: _delete_temp_packs(t, o, d),
            "git_worktree_prune": lambda t, o, d, a: _worktree_prune(t, o, d),
            "git_gc": lambda t, o, d, a: _gc(t, o, d),
            "bazel_delete_output_base": _delete_output_base,
            "bazel_delete_install_base": _delete_install_base,
            "bazel_prune_repo_cache": _prune_repo_cache,
            "bazel_prune_repo_contents": _prune_repo_contents}


def preview(action_id: str, path: str, allowed_roots: List[str],
            on_output: Optional[Callable[[str], None]] = None,
            max_age_days: Optional[int] = None) -> dict:
    """Dry run: every check and measurement of ``run()``, but nothing is deleted or started."""
    return run(action_id, path, allowed_roots, on_output, dry_run=True, max_age_days=max_age_days)


def run(action_id: str, path: str, allowed_roots: List[str],
        on_output: Optional[Callable[[str], None]] = None, dry_run: bool = False,
        max_age_days: Optional[int] = None) -> dict:
    """Run one allow-listed action. Returns {"ok","error","freed","details"}. Never raises.

    With ``dry_run`` the action validates and measures but changes nothing; ``freed`` is then what it
    would free. ``max_age_days`` overrides the age cutoff of the repository-cache prune actions.
    """
    t0 = time.time()
    entry = {"action": action_id, "path": path}
    if dry_run:
        entry["dry_run"] = True
    try:
        if action_id not in ACTION_IDS:
            res = _result(False, "unknown action")
        else:
            target, err = validate_target(action_id, path, allowed_roots)
            if err:
                res = _result(False, err)
            else:
                entry["target"] = target
                if action_id in GIT_ACTION_IDS:
                    entry["git_dir"] = target
                if action_id == "git_gc" and not dry_run:
                    _log(dict(entry, phase="start"))
                res = _RUNNERS[action_id](target, on_output, dry_run, max_age_days)
    except Exception as e:  # never let an action crash the server thread
        res = _result(False, "internal error: %s" % e)
    log = dict(entry, ok=res["ok"], error=res["error"], freed=res["freed"],
               duration_s=round(time.time() - t0, 2))
    det = dict(res.get("details") or {})
    for k in ("deleted", "skipped", "output"):
        if isinstance(det.get(k), list) and len(det[k]) > 100:
            det[k] = det[k][:100] + ["... (%d more)" % (len(det[k]) - 100)]
    log["details"] = det
    _log(log)
    return res


def _emit(on_output: Optional[Callable[[str], None]], line: str) -> None:
    if on_output:
        try:
            on_output(line)
        except Exception:
            pass


def _activity_block(git_dir: str) -> Optional[str]:
    procs = git_processes()
    act = repo_activity(git_dir, procs, check_lsof=True)
    if act["gc_running"] or act["fetch_running"]:
        return "%s (%s)" % (_running_reason(act), "; ".join(act["running"][:4]))
    return None


def _delete_temp_packs(git_dir: str, on_output, dry_run: bool = False) -> dict:
    pack_dir = os.path.join(git_dir, "objects", "pack")
    try:
        if not stat.S_ISDIR(os.lstat(pack_dir).st_mode):
            return _result(False, "objects/pack is not a directory")
    except OSError as e:
        return _result(False, "cannot access objects/pack: %s" % e)
    blocked = _activity_block(git_dir)
    if blocked:
        return _result(False, blocked)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dfd = os.open(pack_dir, flags)
    except OSError as e:
        return _result(False, "cannot open objects/pack: %s" % e)
    deleted, skipped = [], []
    freed = 0
    try:
        now = time.time()
        cands = {}
        for name in sorted(os.listdir(dfd)):
            if not GARBAGE_RE.match(name):
                continue
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except OSError as e:
                skipped.append({"name": name, "reason": str(e)})
                continue
            if not stat.S_ISREG(st.st_mode):
                skipped.append({"name": name, "reason": "not a regular file"})
                continue
            if now - st.st_mtime <= TEMP_MIN_AGE_S:
                skipped.append({"name": name, "reason": "modified less than 10 minutes ago"})
                continue
            cands[name] = st
        if not cands:
            return _result(True, None, 0, {"deleted": [], "skipped": skipped, "pack_dir": pack_dir,
                                            "message": "no deletable temp files"})
        paths = [os.path.join(pack_dir, n) for n in cands]
        opened = files_open(paths)
        if opened is None:
            return _result(False, "could not verify that the files are unused (lsof failed)",
                           0, {"skipped": skipped, "pack_dir": pack_dir})
        # last check right before deleting: nothing started meanwhile
        blocked = _activity_block(git_dir)
        if blocked:
            return _result(False, blocked, 0, {"skipped": skipped, "pack_dir": pack_dir})
        for name, st in cands.items():
            if os.path.join(pack_dir, name) in opened:
                skipped.append({"name": name, "reason": "open by a running process"})
                continue
            try:
                st2 = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if (st2.st_ino, st2.st_dev) != (st.st_ino, st.st_dev) or not stat.S_ISREG(st2.st_mode) \
                        or time.time() - st2.st_mtime <= TEMP_MIN_AGE_S:
                    skipped.append({"name": name, "reason": "changed during the check"})
                    continue
                if not dry_run:
                    os.unlink(name, dir_fd=dfd)
            except OSError as e:
                skipped.append({"name": name, "reason": str(e)})
                continue
            size = _alloc(st2) if st2.st_nlink <= 1 else 0
            freed += size
            deleted.append(name)
            _emit(on_output, "%s %s (%s)" % ("would delete" if dry_run else "deleted", name, human(size)))
    finally:
        os.close(dfd)
    details = {"deleted": deleted, "skipped": skipped, "pack_dir": pack_dir}
    if dry_run:
        details = {"dry_run": True, "would_delete": deleted, "skipped": skipped, "pack_dir": pack_dir}
    return _result(True, None, freed, details)


def _worktree_prune(git_dir: str, on_output, dry_run: bool = False) -> dict:
    before = worktrees(git_dir)
    if before["unreachable_worktrees"]:
        # git prunes every worktree it cannot find; it has no way to skip these
        return _result(False, _unreachable_reason(before["unreachable_worktrees"]))
    wt = worktree_of(git_dir)
    argv = ["git", "-C", wt, "worktree", "prune", "-v"] + (["-n"] if dry_run else [])
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=PRUNE_TIMEOUT_S,
                            env=_git_env(), stdin=subprocess.DEVNULL, errors="replace")
    except subprocess.TimeoutExpired:
        return _result(False, "git worktree prune timed out")
    except OSError as e:
        return _result(False, "cannot run git: %s" % e)
    lines = [l for l in ((cp.stdout or "") + (cp.stderr or "")).splitlines() if l.strip()]
    for l in lines:
        _emit(on_output, l)
    after = worktrees(git_dir)
    freed = before["prunable_size"] if dry_run else max(0, before["prunable_size"] - after["prunable_size"])
    details = {"output": lines, "pruned": [p for p in before["prunable_worktrees"]
                                           if dry_run or p not in after["prunable_worktrees"]],
               "worktrees_before": before["worktrees"], "worktrees_after": after["worktrees"]}
    if dry_run:
        details = dict(details, dry_run=True, would_delete=list(before["prunable_worktrees"]))
    if cp.returncode != 0:
        return _result(False, "git worktree prune failed (exit %d): %s"
                       % (cp.returncode, (lines[-1] if lines else "")), freed, details)
    return _result(True, None, freed, details)


def _objects_size(git_dir: str) -> int:
    """Allocated size of objects/ (bounded walk; used for before/after of gc)."""
    total = 0
    for dirpath, dirnames, filenames in os.walk(os.path.join(git_dir, "objects")):
        for n in filenames:
            try:
                total += _alloc(os.lstat(os.path.join(dirpath, n)))
            except OSError:
                pass
    return total


def _gc(git_dir: str, on_output, dry_run: bool = False) -> dict:
    blocked = _activity_block(git_dir)
    if blocked:
        return _result(False, blocked)
    d = list_pack_dir(git_dir)
    need, free = gc_space(d, git_dir)
    reason = _gc_space_reason(need, free, d)
    if reason:
        return _result(False, "not enough free space: " + reason, 0, {"needs_free": need, "free": free})
    if dry_run:
        frees = int(d.get("duplicate_pack_size") or 0)
        _emit(on_output, "would run `git gc` in %s" % worktree_of(git_dir))
        return _result(True, None, frees, {"dry_run": True, "would_run": "git -C %s gc" % worktree_of(git_dir),
                                           "estimated": True, "packs": d.get("packs"),
                                           "duplicate_pack_size": frees, "needs_free": need, "free": free})
    before = _objects_size(git_dir)
    wt = worktree_of(git_dir)
    # gc also prunes worktrees git can't find (gc.worktreePruneExpire, 3 months by default), including
    # ones on an unplugged drive; that is git_worktree_prune's job, with its own checks
    argv = ["git", "-C", wt, "-c", "gc.worktreePruneExpire=never", "gc"]
    _emit(on_output, "$ git -C %s gc" % wt)
    rc, tail, err = _stream(argv, on_output, GC_TIMEOUT_S)
    retried = False
    if err == _timeout_error(GC_TIMEOUT_S):
        timeout = 2 * GC_TIMEOUT_S
        _emit(on_output, "git gc %s, checking whether to retry with %d s" % (err, timeout))
        blocked = _activity_block(git_dir)
        if not blocked:
            packs = list_pack_dir(git_dir)
            reason = _gc_space_reason(*gc_space(packs, git_dir), packs)
            if reason:
                blocked = "not enough free space: " + reason
        if blocked:
            err += ", retry blocked: " + blocked
        else:
            retried = True
            _emit(on_output, "retrying git gc with timeout %d s" % timeout)
            rc, tail, err = _stream(argv, on_output, timeout)
    after = _objects_size(git_dir)
    freed = max(0, before - after)
    details = {"output": tail[-50:], "objects_before": before, "objects_after": after,
               "packs_after": list_pack_dir(git_dir)["packs"]}
    if retried:
        details["retry_after_timeout_s"] = GC_TIMEOUT_S
        details["retry_timeout_s"] = timeout
    if err:
        return _result(False, err, freed, details)
    if rc != 0:
        return _result(False, "git gc failed (exit %s): %s" % (rc, tail[-1] if tail else ""), freed, details)
    _emit(on_output, "done, freed %s" % human(freed))
    return _result(True, None, freed, details)


def _timeout_error(timeout: float) -> str:
    return "timed out after %d s" % timeout


def _stream(argv: List[str], on_output, timeout: float) -> Tuple[Optional[int], List[str], Optional[str]]:
    """Run argv, streaming output lines (progress lines ending in \\r are throttled). Uses a pty so git
    prints progress; falls back to pipes. Returns (returncode, tail lines, error)."""
    import select
    master = slave = None
    try:
        import pty
        master, slave = pty.openpty()
        out_fd = slave
    except Exception:
        out_fd = subprocess.PIPE
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out_fd,
                                stderr=out_fd if slave is not None else subprocess.STDOUT,
                                env=_git_env(), start_new_session=True)
    except OSError as e:
        for fd in (master, slave):
            if fd is not None:
                os.close(fd)
        return None, [], "cannot run git: %s" % e
    if slave is not None:
        os.close(slave)
        rfd = master
    else:
        rfd = proc.stdout.fileno()
    deadline = time.time() + timeout
    tail: List[str] = []
    buf = b""
    last_progress = 0.0
    err = None

    def handle(seg: bytes, final: bool) -> None:
        nonlocal last_progress
        text = seg.decode("utf-8", "replace").strip()
        if not text:
            return
        now = time.time()
        if final or now - last_progress >= 0.5:
            last_progress = now
            _emit(on_output, text)
            if tail and not final and tail[-1].split(":")[0] == text.split(":")[0]:
                tail[-1] = text
            else:
                tail.append(text)
            del tail[:-200]

    try:
        while True:
            if time.time() > deadline:
                err = _timeout_error(timeout)
                try:
                    os.killpg(proc.pid, 15)
                except OSError:
                    pass
                break
            r, _, _ = select.select([rfd], [], [], 1.0)
            if not r:
                if proc.poll() is not None and slave is None:
                    break
                continue
            try:
                chunk = os.read(rfd, 65536)
            except OSError:  # EIO: pty closed after the child exited
                chunk = b""
            if not chunk:
                break
            buf += chunk
            while True:
                idx = [i for i in (buf.find(b"\n"), buf.find(b"\r")) if i >= 0]
                if not idx:
                    break
                i = min(idx)
                sep = buf[i:i + 1]
                seg, buf = buf[:i], buf[i + 1:]
                handle(seg, sep == b"\n" or b"done" in seg)
        if buf:
            handle(buf, True)
        try:
            rc = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, 9)
            except OSError:
                pass
            rc = proc.wait()
    finally:
        if master is not None:
            os.close(master)
        elif proc.stdout:
            proc.stdout.close()
    return rc, tail, err
