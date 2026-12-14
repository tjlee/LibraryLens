"""Tests for dockerctl: status classification, df summary, hints, and the restart/prune flows with
the engine, processes and subprocesses faked (nothing touches the real Docker)."""
from __future__ import annotations

import os
import signal
import socket
import tempfile
import threading
import time
import unittest
from typing import List
from unittest import mock

from librarylens import dockerctl as dc

GB = 10 ** 9
APP = "/Applications/Docker.app"
BACKEND = {"pid": 11, "age_s": 9 * 86400.0, "command": APP + "/Contents/MacOS/com.docker.backend"}
UI = {"pid": 12, "age_s": 9 * 86400.0, "command": APP + "/Contents/MacOS/Docker Desktop.app/Contents/MacOS/Docker Desktop"}


class FakeDocker:
    """Docker Desktop that hangs until it is stopped (by the CLI or by signals), then starts on `open`."""

    def __init__(self, cli_stops: bool = False, term_stops: bool = True, alive: bool = False,
                 starts: bool = True) -> None:
        self.procs: List[dict] = [dict(BACKEND), dict(UI)]
        self.cli_stops, self.term_stops, self.alive, self.starts = cli_stops, term_stops, alive, starts
        self.signals: List[tuple] = []
        self.argvs: List[list] = []
        self.api_calls: List[tuple] = []
        self.prune_body = {"CachesDeleted": ["a", "b"], "SpaceReclaimed": 5 * GB}
        self.raw = [50 * GB]

    def processes(self, app):
        return [dict(p) for p in self.procs]

    def kill(self, pid, sig):
        self.signals.append((pid, sig))
        if sig == signal.SIGKILL or self.term_stops:
            self.procs = [p for p in self.procs if p["pid"] != pid]

    def run(self, argv, timeout):
        self.argvs.append(list(argv))
        if argv[1:3] == ["desktop", "stop"]:
            if self.cli_stops:
                self.procs = []
                return 0, ""
            return None, "timed out after %d s" % timeout
        if argv[:2] == ["open", "-a"]:
            if self.starts:
                self.procs = [dict(BACKEND, age_s=1.0)]
                self.alive = True
            return 0, ""
        return 1, "unexpected"

    def api(self, method, path, timeout, sock=None):
        self.api_calls.append((method, path))
        if path == "/_ping":
            return (200, "OK") if self.alive else (None, "timed out after 3 s")
        if path.startswith("/build/prune"):
            self.raw[0] -= 4 * GB
            return 200, self.prune_body
        return 404, {"message": "nope"}

    def raw_disk(self):
        return {"path": "/x/Docker.raw", "allocated": self.raw[0], "max": 64 * GB}

    def patches(self, log_path):
        return [mock.patch.object(dc, "app_path", lambda: APP),
                mock.patch.object(dc, "cli_path", lambda app: APP + "/Contents/Resources/bin/docker"),
                mock.patch.object(dc, "desktop_processes", self.processes),
                mock.patch.object(dc, "_run", self.run),
                mock.patch.object(dc, "api", self.api),
                mock.patch.object(dc, "socket_path", lambda: "/tmp/fake.sock"),
                mock.patch.object(dc, "raw_disk", self.raw_disk),
                mock.patch.object(dc, "free_bytes", lambda p="/": 40 * GB),
                mock.patch.object(dc, "last_enospc", lambda path=None: None),
                mock.patch.object(dc.os, "kill", self.kill),
                mock.patch.object(dc.time, "sleep", lambda s: None),
                mock.patch.object(dc, "ACTIONS_LOG", log_path)]


class DockerTestBase(unittest.TestCase):
    def use(self, fake: FakeDocker) -> FakeDocker:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = os.path.join(tmp.name, "actions.log")
        for p in fake.patches(self.log):
            p.start()
            self.addCleanup(p.stop)
        # _wait polls a deadline on the real clock; make the waits instant
        for name in ("CLI_STOP_TIMEOUT_S", "TERM_WAIT_S", "KILL_WAIT_S", "START_TIMEOUT_S"):
            p = mock.patch.object(dc, name, 0.05)
            p.start()
            self.addCleanup(p.stop)
        return fake


class ClassifyTest(unittest.TestCase):
    def test_states(self) -> None:
        self.assertEqual(dc.classify(True, True, []), "running")
        self.assertEqual(dc.classify(False, False, []), "not_installed")
        self.assertEqual(dc.classify(True, False, []), "stopped")
        self.assertEqual(dc.classify(True, False, [BACKEND, UI]), "unresponsive")
        self.assertEqual(dc.classify(True, False, [dict(BACKEND, age_s=30.0)]), "starting")
        self.assertEqual(dc.classify(True, False, [UI]), "unresponsive")
        self.assertEqual(dc.classify(True, False, None), "unresponsive")  # ps failed

    def test_etime(self) -> None:
        self.assertEqual(dc._etime_s("05:07"), 307.0)
        self.assertEqual(dc._etime_s("01:00:00"), 3600.0)
        self.assertEqual(dc._etime_s("9-02:00:01"), 9 * 86400 + 7201.0)
        self.assertIsNone(dc._etime_s("x"))

    def test_desktop_processes_only_this_bundle(self) -> None:
        out = ("  11 9-00:00:00 %s/Contents/MacOS/com.docker.backend\n"
               "  12   01:02 /Applications/Docker.app.bak/Contents/MacOS/x\n"
               "  13   01:02 /usr/bin/docker-ish %s/Contents/MacOS/com.docker.backend\n"
               "  %d   00:01 %s/Contents/MacOS/me\n" % (APP, APP, os.getpid(), APP))
        with mock.patch.object(dc, "_run", lambda argv, timeout: (0, out)):
            procs = dc.desktop_processes(APP)
        self.assertEqual([p["pid"] for p in procs], [11])
        with mock.patch.object(dc, "_run", lambda argv, timeout: (None, "timed out")):
            self.assertIsNone(dc.desktop_processes(APP))


class DfAndHintsTest(unittest.TestCase):
    def test_summarize_df(self) -> None:
        df = {"LayersSize": 30 * GB,
              "Images": [{"RepoTags": ["a:1"], "Size": 10 * GB, "SharedSize": 2 * GB, "Containers": 1},
                         {"RepoTags": ["b:1"], "Size": 6 * GB, "SharedSize": 1 * GB, "Containers": 0},
                         {"RepoTags": ["<none>:<none>"], "Size": 3 * GB, "SharedSize": -1, "Containers": 0},
                         {"RepoTags": None, "Size": 1 * GB, "SharedSize": 0, "Containers": -1}],
              "Containers": [{"State": "running", "SizeRw": 5}, {"State": "exited", "SizeRw": 2 * GB}],
              "Volumes": [{"UsageData": {"Size": 7 * GB}}, {"UsageData": {"Size": -1}}],
              "BuildCache": [{"Size": 4 * GB, "InUse": False, "Shared": False},
                             {"Size": 1 * GB, "InUse": True}, {"Size": 2 * GB, "Shared": True}]}
        s = dc.summarize_df(df)
        self.assertEqual(s["images"]["size"], 30 * GB)
        self.assertEqual(s["images"]["unused"], 5 * GB + 3 * GB)   # Containers == -1: unknown, not counted
        self.assertEqual(s["images"]["unused_count"], 2)
        self.assertEqual(s["images"]["dangling"], 3 * GB + 1 * GB)
        self.assertEqual(s["containers"], {"count": 2, "running": 1, "stopped": 1, "stopped_size": 2 * GB})
        self.assertEqual(s["volumes"]["size"], 7 * GB)
        self.assertEqual(s["build_cache"]["size"], 7 * GB)
        self.assertEqual(s["build_cache"]["reclaimable"], 4 * GB)
        self.assertEqual(dc.summarize_df({})["images"]["count"], 0)

    def test_hints(self) -> None:
        now = 1_800_000_000.0
        st = {"state": "unresponsive", "host_free": 2 * GB, "raw": {"allocated": 63 * GB, "max": 64 * GB},
              "enospc_at": now - 3600}
        h = " | ".join(dc.hints(st, now))
        self.assertIn("Only 2.0 GB free on the Mac", h)
        self.assertIn("Docker's disk is full", h)
        self.assertIn("1 h ago", h)
        self.assertIn("Restart Docker", h)
        self.assertEqual(dc.hints({"state": "running", "host_free": 50 * GB,
                                   "raw": {"allocated": 1, "max": 64 * GB}, "enospc_at": now - 30 * 86400}, now), [])

    def test_available(self) -> None:
        self.assertEqual(dc.available({"state": "not_installed"}), [])
        acts = {a["id"]: a for a in dc.available({"state": "unresponsive", "host_free": 2 * GB})}
        self.assertEqual(set(acts), set(dc.ACTION_IDS))
        self.assertEqual(acts["docker_restart"]["label"], "Restart Docker")
        self.assertIsNone(acts["docker_restart"]["blocked"])
        self.assertIn("free space first", acts["docker_restart"]["confirm"])
        self.assertIn("restart it first", acts["docker_builder_prune"]["blocked"])
        run = {a["id"]: a for a in dc.available({"state": "running", "host_free": 50 * GB, "df": dc.summarize_df(
            {"BuildCache": [{"Size": 4 * GB}]})})}
        self.assertIsNone(run["docker_builder_prune"]["blocked"])
        self.assertEqual(run["docker_builder_prune"]["frees"], 4 * GB)
        self.assertEqual(run["docker_restart"]["safety"], "caution")   # it stops running containers
        self.assertEqual(dc.available({"state": "stopped"})[0]["label"], "Start Docker")
        for a in run.values():  # volumes are never pruned
            self.assertNotIn("volume prune", a["confirm"])


class LogTest(unittest.TestCase):
    def test_last_enospc(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False) as f:
            f.write('time="2026-01-22T14:21:32.3Z" level=info msg="ok"\n'
                    'time="2026-01-22T14:24:51.642087467Z" level=error msg="write x: no space left on device"\n'
                    'time="2026-01-22T15:00:00Z" level=info msg="later"\n')
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(dc.last_enospc(f.name), 1769091891.0)
        self.assertIsNone(dc.last_enospc(f.name + ".missing"))


class RunTest(DockerTestBase):
    def test_unknown_action(self) -> None:
        self.use(FakeDocker())
        self.assertEqual(dc.run("docker_volume_prune")["error"], "unknown action")

    def test_restart_hung_docker_escalates_to_signals(self) -> None:
        fake = self.use(FakeDocker(cli_stops=False, term_stops=False))
        out: List[str] = []
        res = dc.run("docker_restart", on_output=out.append)
        self.assertTrue(res["ok"], res)
        self.assertEqual([a[1:3] for a in fake.argvs if a[0] != "open"], [["desktop", "stop"]])
        self.assertEqual(fake.argvs[-1], ["open", "-a", APP])
        sigs = [s for _, s in fake.signals]
        self.assertEqual(sigs, [signal.SIGTERM, signal.SIGTERM, signal.SIGKILL, signal.SIGKILL])
        self.assertTrue(any("SIGKILL" in line for line in out))
        self.assertIn("Docker engine is up", out[-1])
        with open(self.log) as f:
            self.assertIn('"phase": "start"', f.read())

    def test_restart_graceful(self) -> None:
        fake = self.use(FakeDocker(cli_stops=True))
        self.assertTrue(dc.run("docker_restart")["ok"])
        self.assertEqual(fake.signals, [])

    def test_start_when_stopped(self) -> None:
        fake = self.use(FakeDocker())
        fake.procs = []
        self.assertTrue(dc.run("docker_restart")["ok"])
        self.assertEqual(fake.argvs, [["open", "-a", APP]])

    def test_restart_engine_never_answers(self) -> None:
        fake = self.use(FakeDocker(cli_stops=True, starts=False))
        res = dc.run("docker_restart")
        self.assertFalse(res["ok"])
        self.assertIn("did not answer", res["error"])

    def test_restart_ps_failure_is_not_success(self) -> None:
        fake = self.use(FakeDocker())
        with mock.patch.object(dc, "desktop_processes", lambda app: None):
            res = dc.run("docker_restart")
        self.assertFalse(res["ok"])
        self.assertEqual(fake.signals, [])

    def test_prune_needs_engine(self) -> None:
        fake = self.use(FakeDocker(alive=False))
        res = dc.run("docker_builder_prune")
        self.assertFalse(res["ok"])
        self.assertIn("not responding", res["error"])
        self.assertNotIn(("POST", "/build/prune?all=1"), fake.api_calls)

    def test_prune(self) -> None:
        fake = self.use(FakeDocker(alive=True))
        out: List[str] = []
        res = dc.run("docker_builder_prune", on_output=out.append)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["freed"], 4 * GB)              # Docker.raw shrink on the Mac
        self.assertEqual(res["details"], {"reclaimed": 5 * GB, "deleted": 2})
        self.assertIn(("POST", "/build/prune?all=1"), fake.api_calls)
        self.assertTrue(any("reclaimed 5.0 GB" in line for line in out))

    def test_prune_refused(self) -> None:
        fake = self.use(FakeDocker(alive=True))
        res = dc.run("docker_container_prune")
        self.assertFalse(res["ok"])
        self.assertIn("nope", res["error"])


class SubprocessTest(unittest.TestCase):
    def test_run_kills_the_whole_group_on_timeout(self) -> None:
        # the child leaves a grandchild holding stdout open, like `docker` running a CLI plugin
        t0 = time.time()
        rc, out = dc._run(["/bin/sh", "-c", "sleep 30 & sleep 30"], 0.5)
        self.assertIsNone(rc)
        self.assertIn("timed out", out)
        self.assertLess(time.time() - t0, 10)


class ApiTest(unittest.TestCase):
    def serve_once(self, response: bytes, delay: float = 0.0) -> str:
        d = tempfile.mkdtemp()
        path = os.path.join(d, "d.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)

        def handle() -> None:
            c, _ = srv.accept()
            c.recv(65536)
            time.sleep(delay)
            try:
                c.sendall(response)
            except OSError:
                pass
            c.close()
            srv.close()

        threading.Thread(target=handle, daemon=True).start()
        self.addCleanup(lambda: (os.path.exists(path) and os.unlink(path), os.rmdir(d)))
        return path

    def test_json(self) -> None:
        body = b'{"SpaceReclaimed": 7}'
        sock = self.serve_once(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s"
                               % (len(body), body))
        self.assertEqual(dc.api("POST", "/build/prune", 2, sock), (200, {"SpaceReclaimed": 7}))

    def test_timeout(self) -> None:
        sock = self.serve_once(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK", delay=1.0)
        st, msg = dc.api("GET", "/_ping", 0.2, sock)
        self.assertIsNone(st)
        self.assertIn("timed out", msg)

    def test_no_socket(self) -> None:
        self.assertEqual(dc.api("GET", "/_ping", 1, "/nonexistent/docker.sock")[0], None)


if __name__ == "__main__":
    unittest.main()
