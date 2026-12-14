"""Docker Desktop: live health, "resurrect" (restart) and allow-listed cleanup.

Pure module: imports nothing from the package. ``server`` and ``__main__`` call ``status()`` and
``run()``.

Docker Desktop dies or hangs when its disk fills up: either the Mac disk is full, so the VM disk
(``Docker.raw``) can't grow, or ``Docker.raw`` reached its size limit. Then the engine socket stops
answering and the ``docker`` CLI (``docker desktop status`` included) hangs forever. So:
- the engine is asked through its unix socket directly (``/_ping``, ``/system/df``, ``/.../prune``)
  with short timeouts, never through the CLI;
- every subprocess runs in its own process group and the whole group is killed on timeout (the CLI
  runs plugins as grandchildren that would keep the pipes open);
- a restart first asks Docker Desktop to stop, then signals only this user's processes of the
  Docker.app bundle that was found (TERM, then KILL), then opens the app and waits for the engine.

Safety principles (as in ``actions``): a fixed set of action ids, every check redone in ``run()``
(descriptors are advisory), no shell, no admin, no volume pruning (volumes hold data such as
databases), and every attempt is appended as one JSON line to ``ACTIONS_LOG``.
"""
from __future__ import annotations

import datetime
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

ACTIONS_LOG = os.path.expanduser("~/.librarylens/actions.log")
APP_PATHS = ("/Applications/Docker.app", "~/Applications/Docker.app")
DATA_DIR = "~/Library/Containers/com.docker.docker/Data"
RAW_PATH = DATA_DIR + "/vms/0/data/Docker.raw"
DOCKERD_LOG = DATA_DIR + "/log/vm/dockerd.log"
SOCKETS = ("~/.docker/run/docker.sock", "/var/run/docker.sock")
# The location shown for jobs and rescanned afterwards (the "Docker Desktop" scan root).
JOB_PATH = "~/Library/Containers/com.docker.docker"

ACTION_IDS = ("docker_restart", "docker_builder_prune", "docker_image_prune", "docker_image_prune_all",
              "docker_container_prune")
PRUNE_IDS = frozenset(ACTION_IDS[1:])

PING_TIMEOUT_S = 3.0
DF_TIMEOUT_S = 10.0
PRUNE_TIMEOUT_S = 30 * 60.0
CLI_STOP_TIMEOUT_S = 60.0
TERM_WAIT_S = 15.0
KILL_WAIT_S = 10.0
OPEN_TIMEOUT_S = 20.0
START_TIMEOUT_S = 240.0
PS_TIMEOUT_S = 5.0
STARTING_GRACE_S = 120.0          # a backend younger than this that does not answer is still starting
LOW_HOST_FREE = 5 * 10 ** 9       # below this Docker can't grow its disk for long
RAW_FULL_RATIO = 0.95
ENOSPC_RECENT_S = 7 * 86400.0
LOG_TAIL_BYTES = 512 * 1024

_TIME_RE = re.compile(r'time="([0-9T:\-]+)(?:\.\d+)?Z"')
_log_lock = threading.Lock()


# --------------------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------------------

def human(n: Optional[float]) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1000:
            if unit == "B":
                return "%d B" % n
            return ("%d %s" % (round(n), unit)) if abs(n) >= 100 else ("%.1f %s" % (n, unit))
        n /= 1000.0
    return "%.2f TB" % n


def _x(p: str) -> str:
    return os.path.expanduser(p)


def app_path() -> Optional[str]:
    for p in APP_PATHS:
        p = _x(p)
        if os.path.isdir(p):
            return p
    return None


def cli_path(app: Optional[str]) -> Optional[str]:
    if app:
        p = os.path.join(app, "Contents", "Resources", "bin", "docker")
        if os.access(p, os.X_OK):
            return p
    return None


def socket_path() -> Optional[str]:
    host = os.environ.get("DOCKER_HOST") or ""
    cands = [host[len("unix://"):]] if host.startswith("unix://") else []
    cands += [_x(s) for s in SOCKETS]
    for s in cands:
        if s and os.path.exists(s):
            return s
    return None


def free_bytes(path: str = "/") -> Optional[int]:
    try:
        st = os.statvfs(path)
        return int(st.f_bavail * st.f_frsize)
    except OSError:
        return None


def raw_disk() -> Optional[dict]:
    """Docker.raw: allocated bytes on the Mac and its size limit (the sparse file's length)."""
    p = _x(RAW_PATH)
    try:
        st = os.lstat(p)
    except OSError:
        return None
    return {"path": p, "allocated": int(getattr(st, "st_blocks", 0) or 0) * 512, "max": int(st.st_size)}


def _run(argv: List[str], timeout: float) -> Tuple[Optional[int], str]:
    """Run argv in its own process group; kill the whole group on timeout.
    Returns (returncode | None on timeout/failure, combined output)."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as e:
        return None, str(e)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, (out or b"").decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        return None, "timed out after %d s" % timeout


# --------------------------------------------------------------------------------------------------
# engine API over the unix socket
# --------------------------------------------------------------------------------------------------

class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self._path)
        except OSError:
            s.close()
            raise
        self.sock = s


def api(method: str, path: str, timeout: float, sock: Optional[str] = None) -> Tuple[Optional[int], Any]:
    """(HTTP status | None, parsed JSON or text | error message). Never raises."""
    sock = sock or socket_path()
    if not sock:
        return None, "no Docker socket"
    conn = _UnixConnection(sock, timeout)
    try:
        conn.request(method, path, headers={"Host": "docker"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        try:
            return resp.status, json.loads(body)
        except ValueError:
            return resp.status, body
    except socket.timeout:
        return None, "timed out after %d s" % timeout
    except (OSError, http.client.HTTPException) as e:
        return None, str(e) or type(e).__name__
    finally:
        conn.close()


def ping(timeout: float = PING_TIMEOUT_S) -> bool:
    st, body = api("GET", "/_ping", timeout)
    return st == 200


def _dangling(img: dict) -> bool:
    tags = img.get("RepoTags") or []
    return not tags or all(t == "<none>:<none>" for t in tags)


def summarize_df(df: dict) -> dict:
    """What `docker system df` shows, from GET /system/df."""
    imgs = [i for i in df.get("Images") or [] if isinstance(i, dict)]
    ctrs = [c for c in df.get("Containers") or [] if isinstance(c, dict)]
    vols = [v for v in df.get("Volumes") or [] if isinstance(v, dict)]
    cache = [c for c in df.get("BuildCache") or [] if isinstance(c, dict)]

    def sz(x: Any) -> int:
        try:
            return max(0, int(x or 0))
        except (TypeError, ValueError):
            return 0

    unused = [i for i in imgs if sz(i.get("Containers")) == 0 and int(i.get("Containers") or 0) != -1]
    return {
        "images": {"count": len(imgs), "size": sz(df.get("LayersSize")),
                   "dangling": sum(sz(i.get("Size")) - sz(i.get("SharedSize")) for i in imgs if _dangling(i)),
                   "dangling_count": sum(1 for i in imgs if _dangling(i)),
                   "unused": sum(sz(i.get("Size")) - sz(i.get("SharedSize")) for i in unused),
                   "unused_count": len(unused)},
        "containers": {"count": len(ctrs), "running": sum(1 for c in ctrs if c.get("State") == "running"),
                       "stopped": sum(1 for c in ctrs if c.get("State") != "running"),
                       "stopped_size": sum(sz(c.get("SizeRw")) for c in ctrs if c.get("State") != "running")},
        "volumes": {"count": len(vols),
                    "size": sum(sz((v.get("UsageData") or {}).get("Size")) for v in vols)},
        "build_cache": {"count": len(cache), "size": sum(sz(c.get("Size")) for c in cache),
                        "reclaimable": sum(sz(c.get("Size")) for c in cache
                                           if not c.get("InUse") and not c.get("Shared"))},
    }


# --------------------------------------------------------------------------------------------------
# processes and logs
# --------------------------------------------------------------------------------------------------

def _etime_s(s: str) -> Optional[float]:
    """ps etime "[[dd-]hh:]mm:ss" -> seconds."""
    try:
        days = 0
        if "-" in s:
            d, s = s.split("-", 1)
            days = int(d)
        parts = [int(p) for p in s.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        return float(days * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2])
    except ValueError:
        return None


def desktop_processes(app: Optional[str]) -> Optional[List[dict]]:
    """This user's processes started from the Docker.app bundle: [{"pid","age_s","command"}],
    or None when ps fails."""
    if not app:
        return []
    rc, out = _run(["ps", "-x", "-U", str(os.getuid()), "-o", "pid=,etime=,command="], PS_TIMEOUT_S)
    if rc != 0:
        return None
    prefix = app.rstrip("/") + "/Contents/"
    me = os.getpid()
    procs = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        pid, cmd = int(parts[0]), parts[2]
        if pid != me and cmd.startswith(prefix):
            procs.append({"pid": pid, "age_s": _etime_s(parts[1]), "command": cmd})
    return procs


def _backend(procs: List[dict]) -> Optional[dict]:
    for p in procs:
        if "/MacOS/com.docker.backend" in p["command"]:
            return p
    return None


def last_enospc(path: Optional[str] = None) -> Optional[float]:
    """Time of the newest "no space left on device" in the engine log (its tail), or None."""
    path = path or _x(DOCKERD_LOG)
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - LOG_TAIL_BYTES))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    for line in reversed(data.splitlines()):
        if "no space left on device" in line:
            m = _TIME_RE.search(line)
            if m:
                try:
                    return datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(
                        tzinfo=datetime.timezone.utc).timestamp()
                except ValueError:
                    return None
    return None


# --------------------------------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------------------------------

def classify(installed: bool, alive: bool, procs: Optional[List[dict]]) -> str:
    """running | starting | unresponsive | stopped | not_installed."""
    if alive:
        return "running"
    if not installed:
        return "not_installed"
    be = _backend(procs or [])
    if procs is None or (procs and be is None):
        return "unresponsive"  # can't tell / app UI up without a backend
    if not procs:
        return "stopped"
    if be.get("age_s") is not None and be["age_s"] < STARTING_GRACE_S:
        return "starting"
    return "unresponsive"


def hints(st: dict, now: Optional[float] = None) -> List[str]:
    now = time.time() if now is None else now
    out = []
    free = st.get("host_free")
    raw = st.get("raw") or {}
    if free is not None and free < LOW_HOST_FREE:
        out.append("Only %s free on the Mac disk — Docker can't grow its disk and dies; free space first "
                   "(Candidates tab), then restart Docker." % human(free))
    if raw.get("max") and raw.get("allocated", 0) >= RAW_FULL_RATIO * raw["max"]:
        out.append("Docker's disk is full (%s of its %s limit) — prune below, or raise the limit in "
                   "Docker Desktop ▸ Settings ▸ Resources ▸ Disk usage limit."
                   % (human(raw["allocated"]), human(raw["max"])))
    t = st.get("enospc_at")
    if t and now - t < ENOSPC_RECENT_S:
        out.append("The engine logged \"no space left on device\" %s ago." % _ago(now - t))
    if st.get("state") == "unresponsive":
        out.append("Docker Desktop is running but its engine does not answer — use Restart Docker.")
    elif st.get("state") == "stopped":
        out.append("Docker Desktop is not running — Restart Docker starts it.")
    return out


def _ago(s: float) -> str:
    if s < 3600:
        return "%d min" % max(1, s // 60)
    if s < 86400:
        return "%d h" % (s // 3600)
    return "%d days" % (s // 86400)


def available(st: dict) -> List[dict]:
    """Action descriptors for a status dict (advisory; run() re-checks)."""
    state = st.get("state")
    if state == "not_installed":
        return []
    acts = []
    low = st.get("host_free") is not None and st["host_free"] < LOW_HOST_FREE
    acts.append({
        "id": "docker_restart", "label": "Start Docker" if state == "stopped" else "Restart Docker",
        "frees": 0, "safety": "safe" if state in ("stopped", "unresponsive") else "caution",
        "blocked": None, "background": True,
        "confirm": ("Stop Docker Desktop and start it again, then wait until the engine answers (up to "
                    "%d min). Running containers are stopped. If Docker Desktop does not quit within a "
                    "minute, its processes are terminated (then killed), like a crash." % (START_TIMEOUT_S // 60)
                    if state != "stopped" else "Open Docker Desktop and wait until the engine answers.")
                   + (" Only %s is free on the Mac disk: free space first or Docker will die again."
                      % human(st["host_free"]) if low else ""),
    })
    df = st.get("df") or {}
    down = None if state == "running" else "the Docker engine is not responding — restart it first"
    bc, im, ct = df.get("build_cache") or {}, df.get("images") or {}, df.get("containers") or {}
    acts.append({"id": "docker_builder_prune", "label": "Delete unused build cache",
                 "frees": int(bc.get("reclaimable") or 0), "safety": "safe", "blocked": down, "background": True,
                 "confirm": "Run the equivalent of `docker builder prune --all --force`: delete all build cache "
                            "not used by a running build. The next builds are slower until the cache refills."})
    acts.append({"id": "docker_image_prune", "label": "Delete dangling images",
                 "frees": int(im.get("dangling") or 0), "safety": "safe", "blocked": down, "background": True,
                 "confirm": "Run the equivalent of `docker image prune --force`: delete untagged images that no "
                            "container uses (leftovers of rebuilt tags)."})
    acts.append({"id": "docker_container_prune", "label": "Delete stopped containers",
                 "frees": int(ct.get("stopped_size") or 0), "safety": "caution", "blocked": down,
                 "background": True,
                 "confirm": "Run the equivalent of `docker container prune --force`: delete all stopped "
                            "containers with their logs and the files they changed. Their volumes are kept."})
    acts.append({"id": "docker_image_prune_all", "label": "Delete all unused images",
                 "frees": int(im.get("unused") or 0), "frees_estimated": True, "safety": "caution",
                 "blocked": down, "background": True,
                 "confirm": "Run the equivalent of `docker image prune --all --force`: delete every image not "
                            "used by a container (also stopped ones). They are downloaded or built again when "
                            "needed."})
    return acts


def status(with_df: bool = True, now: Optional[float] = None) -> dict:
    """Live Docker Desktop health. Never raises; every field optional on failure."""
    app = app_path()
    sock = socket_path()
    alive = ping() if sock else False
    procs = desktop_processes(app)
    st: Dict[str, Any] = {
        "installed": bool(app), "app_path": app, "socket": sock,
        "state": classify(bool(app), alive, procs),
        "processes": None if procs is None else len(procs),
        "raw": raw_disk(), "host_free": free_bytes("/System/Volumes/Data") or free_bytes("/"),
        "enospc_at": last_enospc(), "df": None, "df_error": None,
        "collected_at": time.time() if now is None else now,
    }
    be = _backend(procs or [])
    st["backend_age_s"] = be.get("age_s") if be else None
    if alive and with_df:
        code, body = api("GET", "/system/df", DF_TIMEOUT_S, sock)
        if code == 200 and isinstance(body, dict):
            st["df"] = summarize_df(body)
        else:
            st["df_error"] = str(body)[:200] if code is None else "HTTP %s" % code
    st["hints"] = hints(st, now)
    st["actions"] = available(st)
    return st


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


def _emit(on_output: Optional[Callable[[str], None]], line: str) -> None:
    if on_output:
        try:
            on_output(line)
        except Exception:
            pass


def _result(ok: bool, error: Optional[str] = None, freed: int = 0, details: Optional[dict] = None) -> dict:
    return {"ok": ok, "error": error, "freed": int(freed or 0), "details": details or {}}


def run(action_id: str, on_output: Optional[Callable[[str], None]] = None) -> dict:
    """Run one allow-listed Docker action. Returns {"ok","error","freed","details"}. Never raises.
    ``freed`` is what the Mac got back (Docker.raw shrinking); details["reclaimed"] is inside Docker."""
    t0 = time.time()
    entry = {"action": action_id, "path": _x(JOB_PATH)}
    try:
        if action_id not in ACTION_IDS:
            res = _result(False, "unknown action")
        elif app_path() is None:
            res = _result(False, "Docker Desktop is not installed")
        elif action_id == "docker_restart":
            _log(dict(entry, phase="start"))
            res = _restart(on_output)
        else:
            res = _prune(action_id, on_output)
    except Exception as e:  # never let an action crash the server thread
        res = _result(False, "internal error: %s" % e)
    _log(dict(entry, ok=res["ok"], error=res["error"], freed=res["freed"],
              duration_s=round(time.time() - t0, 2), details=res.get("details") or {}))
    return res


PRUNE_API = {
    "docker_builder_prune": ("/build/prune?all=1", "CachesDeleted", "build cache record"),
    "docker_image_prune": ("/images/prune", "ImagesDeleted", "image layer"),
    "docker_image_prune_all": ("/images/prune?filters=%7B%22dangling%22%3A%5B%22false%22%5D%7D",
                               "ImagesDeleted", "image layer"),
    "docker_container_prune": ("/containers/prune", "ContainersDeleted", "container"),
}


def _prune(action_id: str, on_output) -> dict:
    if not ping():
        return _result(False, "the Docker engine is not responding — restart it first")
    path, key, noun = PRUNE_API[action_id]
    raw0 = raw_disk() or {}
    _emit(on_output, "$ POST %s  (Docker engine API)" % path.split("?")[0])
    code, body = api("POST", path, PRUNE_TIMEOUT_S)
    if code != 200 or not isinstance(body, dict):
        msg = body.get("message") if isinstance(body, dict) else body
        return _result(False, "Docker refused: %s" % (str(msg)[:300] if code else msg))
    deleted = body.get(key) or []
    reclaimed = int(body.get("SpaceReclaimed") or 0)
    _emit(on_output, "deleted %d %s%s, reclaimed %s inside Docker's disk"
          % (len(deleted), noun, "" if len(deleted) == 1 else "s", human(reclaimed)))
    time.sleep(2)  # Docker trims the freed blocks of Docker.raw shortly after
    raw1 = raw_disk() or {}
    freed = max(0, int(raw0.get("allocated") or 0) - int(raw1.get("allocated") or 0))
    _emit(on_output, "Docker.raw on the Mac: %s → %s%s" % (
        human(raw0.get("allocated")), human(raw1.get("allocated")),
        "" if freed else " (macOS gets the space back as Docker trims its disk; check again in a minute)"))
    return _result(True, None, freed, {"reclaimed": reclaimed, "deleted": len(deleted)})


def _wait(cond: Callable[[], bool], timeout: float, step: float = 1.0) -> bool:
    deadline = time.time() + timeout
    while True:
        if cond():
            return True
        if time.time() >= deadline:
            return False
        time.sleep(step)


def _signal_all(app: str, sig: int) -> List[int]:
    """Send sig to this user's Docker.app processes (re-listed right now). Returns the pids."""
    pids = [p["pid"] for p in desktop_processes(app) or []]
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass
    return pids


def _restart(on_output) -> dict:
    app = app_path()
    if app is None:
        return _result(False, "Docker Desktop is not installed")
    t0 = time.time()
    def gone() -> bool:
        return desktop_processes(app) == []  # a ps failure (None) counts as "still running"

    steps = []
    procs = desktop_processes(app)
    if procs is None:
        return _result(False, "cannot list processes (ps failed)")
    if procs:
        cli = cli_path(app)
        if cli:
            _emit(on_output, "Asking Docker Desktop to stop…")
            rc, out = _run([cli, "desktop", "stop", "--timeout", str(int(CLI_STOP_TIMEOUT_S - 10))],
                           CLI_STOP_TIMEOUT_S)
            steps.append("cli stop: %s" % ("exit %s" % rc if rc is not None else out))
            if rc is None:
                _emit(on_output, "`docker desktop stop` did not finish in %d s" % CLI_STOP_TIMEOUT_S)
        if not _wait(gone, TERM_WAIT_S if cli else 0):
            pids = _signal_all(app, signal.SIGTERM)
            _emit(on_output, "Docker Desktop did not quit — sent SIGTERM to %d processes" % len(pids))
            steps.append("TERM %d" % len(pids))
            if not _wait(gone, TERM_WAIT_S):
                pids = _signal_all(app, signal.SIGKILL)
                _emit(on_output, "still running — sent SIGKILL to %d processes" % len(pids))
                steps.append("KILL %d" % len(pids))
                if not _wait(gone, KILL_WAIT_S):
                    left = [p["pid"] for p in desktop_processes(app) or []]
                    return _result(False, "could not stop Docker Desktop (pids %s)" % left, 0, {"steps": steps})
        _emit(on_output, "Docker Desktop stopped")
    free = free_bytes("/System/Volumes/Data") or free_bytes("/")
    if free is not None and free < LOW_HOST_FREE:
        _emit(on_output, "warning: only %s free on the Mac disk" % human(free))
    _emit(on_output, "Starting Docker Desktop…")
    rc, out = _run(["open", "-a", app], OPEN_TIMEOUT_S)
    if rc != 0:
        return _result(False, "could not open Docker Desktop: %s" % out.strip()[:200], 0, {"steps": steps})
    start = time.time()
    last = [start]

    def up() -> bool:
        if ping():
            return True
        if time.time() - last[0] >= 15:
            last[0] = time.time()
            _emit(on_output, "waiting for the Docker engine… %d s" % (time.time() - start))
        return False

    if not _wait(up, START_TIMEOUT_S, 2.0):
        return _result(False, "Docker Desktop started but its engine did not answer within %d s — check "
                              "Docker Desktop's window; free disk space if it complains" % START_TIMEOUT_S,
                       0, {"steps": steps})
    _emit(on_output, "Docker engine is up (%d s)" % (time.time() - t0))
    return _result(True, None, 0, {"steps": steps, "duration_s": round(time.time() - t0, 1)})


if __name__ == "__main__":
    print(json.dumps(status(), indent=2, default=str))
