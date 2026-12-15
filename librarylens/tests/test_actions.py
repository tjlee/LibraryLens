"""Tests for actions.py on throw-away git repositories in a temp dir (never touches real repos)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from typing import List, Optional, Set
from unittest import mock

from librarylens import actions

OLD = time.time() - 3600


def git(*args: str, cwd: str = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"})
    cp = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                         "-c", "init.defaultBranch=main"] + list(args),
                        cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    if cp.returncode != 0:
        raise AssertionError("git %s failed: %s" % (" ".join(args), cp.stderr))
    return cp.stdout


def make_repo(parent: str, name: str = "repo", packs: int = 0) -> str:
    """git init + one commit (+ ``packs`` extra commits each repacked into its own pack). Returns .git."""
    wt = os.path.join(parent, name)
    os.makedirs(wt)
    git("init", "-q", wt)
    with open(os.path.join(wt, "a.txt"), "w") as f:
        f.write("hello\n")
    git("-C", wt, "add", "a.txt")
    git("-C", wt, "commit", "-qm", "init")
    for i in range(packs):
        with open(os.path.join(wt, "f%d.txt" % i), "w") as f:
            f.write(os.urandom(2000).hex())
        git("-C", wt, "add", ".")
        git("-C", wt, "commit", "-qm", "c%d" % i)
        git("-C", wt, "repack", "-q")
    return os.path.join(wt, ".git")


def put(path: str, size: int = 50000, mtime: float = OLD) -> str:
    with open(path, "wb") as f:
        f.write(os.urandom(size))
    os.chmod(path, 0o444)  # git leaves them read-only
    os.utime(path, (mtime, mtime))
    return path


# --------------------------------------------------------------------------------------------------
# Bazel fixtures (CONTRACT "Iteration 3 - Bazel reclaim")
# --------------------------------------------------------------------------------------------------

DAY = 86400.0
# md5-shaped directory names: Bazel names an output base after the md5 of the workspace path
MD5 = ("a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6", "b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7",
       "c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8", "d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9")
# a real Bazel server JVM command line (bazel 9.3.1-jb), shortened
SERVER_CMD = ("/Library/Java/JavaVirtualMachines/jbrsdk/Contents/Home/bin/java -XX:+UseParallelGC "
              "-Dfile.encoding=ISO-8859-1 -jar %(install)s/A-server.jar --max_idle_secs=10800 "
              "--output_user_root=%(root)s --install_base=%(install)s --install_md5=%(md5)s "
              "--output_base=%(base)s --workspace_directory=%(ws)s "
              "--failure_detail_out=%(base)s/failure_detail.rawproto --idle_server_tasks")


def alloc(path: str) -> int:
    """Allocated bytes of one file (what actions counts as freed)."""
    return os.lstat(path).st_blocks * 512


def blob(path: str, size: int = 60000) -> str:
    """A file of ``size`` random bytes; parent directories are created."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(os.urandom(size))
    return path


def age_tree(path: str, age_days: float) -> float:
    """Set the mtime of a whole tree (deepest first; symlinks as links). Returns that mtime."""
    mtime = time.time() - age_days * DAY
    for dirpath, dirnames, filenames in os.walk(path, topdown=False):
        for n in filenames + dirnames:
            try:
                os.utime(os.path.join(dirpath, n), (mtime, mtime), follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass
        os.utime(dirpath, (mtime, mtime))
    os.utime(path, (mtime, mtime))
    return mtime


def tree_entries(path: str) -> Set[str]:
    """Every path inside a tree (symlinks as links, never followed)."""
    out = {path}
    for dirpath, dirnames, filenames in os.walk(path):
        for n in dirnames + filenames:
            out.add(os.path.join(dirpath, n))
    return out


def tree_files(path: str) -> List[str]:
    """Non-directory entries of a tree: files plus symlinks (which os.walk lists as dirs)."""
    out = []
    for dirpath, dirnames, filenames in os.walk(path):
        for n in filenames + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
            out.append(os.path.join(dirpath, n))
    return out


def unshared_bytes(path: str) -> int:
    """What deleting a tree really frees: allocated bytes of its files with st_nlink <= 1."""
    return sum(alloc(f) for f in tree_files(path) if os.lstat(f).st_nlink <= 1)


def make_output_base(root: str, md5: str, workspace: Optional[str] = None,
                     readme: Optional[str] = None, install: Optional[str] = None,
                     age_days: float = 90, size: int = 60000) -> str:
    """A fake output base ``<root>/<md5>``: marker, execroot, action_cache, optional README/install."""
    base = os.path.join(root, md5)
    os.makedirs(base)
    with open(os.path.join(base, actions.BAZEL_MARKER), "w") as f:
        f.write((workspace or "") + "\n")
    if readme is not None:
        with open(os.path.join(base, "README"), "w") as f:
            f.write("Output base for Bazel\nWORKSPACE: %s\nINSTALL_BASE: n/a\n" % readme)
    blob(os.path.join(base, "execroot", "_main", "blob.bin"), size)
    blob(os.path.join(base, "action_cache", "ac.bin"), 8000)
    if install:
        os.symlink(install, os.path.join(base, "install"))
    age_tree(base, age_days)
    return base


def make_install_base(root: str, md5: str, age_days: float = 90, size: int = 40000) -> str:
    """A fake unpacked Bazel release in ``<root>/install/<md5>``."""
    p = os.path.join(root, "install", md5)
    os.makedirs(p)
    with open(os.path.join(p, "build-label.txt"), "w") as f:
        f.write("9.3.1-jb\n")
    blob(os.path.join(p, "embedded_tools", "tools.bin"), size)
    age_tree(p, age_days)
    return p


def make_cache_entry(parent: str, name: str, age_days: float, size: int = 20000) -> str:
    """One repository-cache entry directory holding a single file."""
    entry = os.path.join(parent, name)
    blob(os.path.join(entry, "file"), size)
    age_tree(entry, age_days)
    return entry


def make_repo_cache(root: str, old: int = 3, young: int = 5, old_days: float = 90,
                    young_days: float = 20) -> str:
    """``<root>/cache/repos/v1`` with a download cache (content_addressable) and a contents cache."""
    v1 = os.path.join(root, "cache", "repos", "v1")
    ca = os.path.join(v1, "content_addressable", "sha256")
    co = os.path.join(v1, "contents")
    os.makedirs(ca)
    os.makedirs(co)
    for i in range(old):
        make_cache_entry(ca, "%064x" % (0xd00d0000 + i), old_days)
        make_cache_entry(co, "%032x" % (0xc0de0000 + i), old_days)
    for i in range(young):
        make_cache_entry(ca, "%064x" % (0xfeed0000 + i), young_days)
        make_cache_entry(co, "%032x" % (0xbeef0000 + i), young_days)
    return v1


def make_disk_cache(path: str, gc: bool = False) -> str:
    """A ``--disk_cache`` directory: ``ac/`` and ``cas/`` (plus ``gc/`` once Bazel's GC ran)."""
    for n in ("ac", "cas") + (("gc",) if gc else ()):
        os.makedirs(os.path.join(path, n), exist_ok=True)
    blob(os.path.join(path, "cas", "00", "deadbeef"), 30000)
    return path


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="librarylens-actions-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "root")
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.root)
        os.makedirs(self.outside)
        self.log = os.path.join(self.tmp, "logdir", "actions.log")
        p = mock.patch.object(actions, "ACTIONS_LOG", self.log)
        p.start()
        self.addCleanup(p.stop)

    def log_entries(self):
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]

    def hold_open(self, path: str) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c",
                              "import sys,time\nf=open(sys.argv[1],'rb')\nprint('ok',flush=True)\n"
                              "time.sleep(60)", path], stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(p.stdout.readline().strip(), "ok")
        p.stdout.close()
        return p


class RegexTest(unittest.TestCase):
    def test_garbage_names(self) -> None:
        good = ["tmp_pack_0IrRtI", "tmp_idx_AbC123", "tmp_rev_zzzzzz",
                ".tmp-25929-pack-" + "a" * 40 + ".pack", ".tmp-1-pack-" + "b" * 40 + ".idx", ".tmp-25929-pack"]
        bad = ["tmp_pack_", "tmp_pack_ABC", "tmp_pack_ABCDEFG", "tmp_pack_ABC/EF", "pack-" + "a" * 40 + ".pack",
               "xtmp_pack_ABCDEF", "tmp_pack_ABCDEF.keep", ".tmp-x-pack", "tmp_pack_ABCDE\n", "multi-pack-index"]
        for n in good:
            self.assertTrue(actions.GARBAGE_RE.match(n), n)
        for n in bad:
            self.assertFalse(actions.GARBAGE_RE.match(n), n)

    def test_parse_git_command(self) -> None:
        p = actions._parse_git_command
        self.assertEqual(p("/usr/bin/git -c core.quotepath=false -C /x fetch origin")["sub"], "fetch")
        self.assertEqual(p("/usr/bin/git -c core.quotepath=false -C /x fetch origin")["C"], "/x")
        self.assertEqual(p("/Library/Developer/CommandLineTools/usr/libexec/git-core/git pack-objects --local")
                         ["sub"], "pack-objects")
        self.assertEqual(p("git-remote-https origin https://x")["sub"], "remote-https")
        # global options with a separate value must not be taken for the subcommand
        self.assertEqual(p("git --git-dir /x/.git fetch origin"), {"sub": "fetch", "C": None, "git_dir": "/x/.git"})
        self.assertEqual(p("/usr/bin/git --work-tree /w --namespace ns -c a=b gc --auto")["sub"], "gc")
        self.assertEqual(p("git --git-dir=/x/.git index-pack --stdin")["git_dir"], "/x/.git")
        self.assertIsNone(p("/bin/zsh -c echo git fetch"))
        self.assertIsNone(p("vim notes-about-git"))


class DeleteTempPacksTest(Base):
    def test_deletes_only_old_unused_strictly_named_files(self) -> None:
        gd = make_repo(self.root)
        pack = os.path.join(gd, "objects", "pack")
        old1 = put(os.path.join(pack, "tmp_pack_AAAAAA"), 200000)
        old2 = put(os.path.join(pack, "tmp_idx_BBBBBB"), 30000)
        old3 = put(os.path.join(pack, ".tmp-123-pack-" + "c" * 40 + ".pack"), 30000)
        fresh = put(os.path.join(pack, "tmp_pack_CCCCCC"), 30000, mtime=time.time() - 60)
        held = put(os.path.join(pack, "tmp_pack_DDDDDD"), 30000)
        odd = put(os.path.join(pack, "tmp_pack_TOOLONG1"), 30000)
        other = put(os.path.join(self.root, "tmp_pack_EEEEEE"), 30000)  # outside objects/pack
        target = put(os.path.join(self.outside, "victim"), 30000)
        link = os.path.join(pack, "tmp_pack_LINKED")
        os.symlink(target, link)
        os.utime(link, (OLD, OLD), follow_symlinks=False)
        self.hold_open(held)

        node = {"path": gd, "kind": "git_dir", "details": dict(actions.list_pack_dir(gd), git_dir=gd)}
        desc = [a for a in actions.available(node) if a["id"] == "git_delete_temp_packs"][0]
        self.assertIsNone(desc["blocked"])
        self.assertFalse(desc["background"])
        self.assertEqual(desc["safety"], "safe")
        self.assertIn("Permanently", desc["confirm"])

        out = []
        res = actions.run("git_delete_temp_packs", gd, [self.root], out.append)
        self.assertTrue(res["ok"], res)
        self.assertEqual(sorted(res["details"]["deleted"]),
                         sorted(os.path.basename(p) for p in (old1, old2, old3)))
        for p in (old1, old2, old3):
            self.assertFalse(os.path.lexists(p))
        for p in (fresh, held, odd, other, target, link):
            self.assertTrue(os.path.lexists(p), p)
        reasons = {s["name"]: s["reason"] for s in res["details"]["skipped"]}
        self.assertIn("10 minutes", reasons["tmp_pack_CCCCCC"])
        self.assertIn("open", reasons["tmp_pack_DDDDDD"])
        self.assertIn("regular", reasons["tmp_pack_LINKED"])
        self.assertGreaterEqual(res["freed"], 200000 + 30000 + 30000)
        self.assertEqual(len(out), 3)
        # repo still healthy
        git("-C", os.path.dirname(gd), "fsck", "--no-progress")
        e = self.log_entries()[-1]
        self.assertEqual(e["action"], "git_delete_temp_packs")
        self.assertTrue(e["ok"])
        self.assertEqual(e["freed"], res["freed"])

    def test_accepts_work_tree_path_and_bare_repo(self) -> None:
        gd = make_repo(self.root)
        f = put(os.path.join(gd, "objects", "pack", "tmp_pack_AAAAAA"))
        res = actions.run("git_delete_temp_packs", os.path.dirname(gd), [self.root])
        self.assertTrue(res["ok"], res)
        self.assertFalse(os.path.exists(f))
        bare = os.path.join(self.root, "b.git")
        git("init", "-q", "--bare", bare)
        f = put(os.path.join(bare, "objects", "pack", "tmp_pack_BBBBBB"))
        res = actions.run("git_delete_temp_packs", bare, [self.root])
        self.assertTrue(res["ok"], res)
        self.assertFalse(os.path.exists(f))

    def test_refuses_outside_root(self) -> None:
        gd = make_repo(self.outside)
        f = put(os.path.join(gd, "objects", "pack", "tmp_pack_AAAAAA"))
        res = actions.run("git_delete_temp_packs", gd, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("outside", res["error"])
        self.assertTrue(os.path.exists(f))
        res = actions.run("git_delete_temp_packs", self.root + "/../outside/repo/.git", [self.root])
        self.assertFalse(res["ok"])
        self.assertTrue(os.path.exists(f))
        res = actions.run("git_delete_temp_packs", gd, [])
        self.assertFalse(res["ok"])
        self.assertTrue(os.path.exists(f))
        self.assertFalse(self.log_entries()[-1]["ok"])

    def test_refuses_symlink_escape(self) -> None:
        gd = make_repo(self.outside)
        f = put(os.path.join(gd, "objects", "pack", "tmp_pack_AAAAAA"))
        os.symlink(os.path.dirname(gd), os.path.join(self.root, "linkrepo"))
        os.symlink(gd, os.path.join(self.root, "linkgit"))
        for p in ("linkrepo", "linkgit", "linkrepo/.git"):
            res = actions.run("git_delete_temp_packs", os.path.join(self.root, p), [self.root])
            self.assertFalse(res["ok"], p)
        self.assertTrue(os.path.exists(f))

    def test_refuses_symlinked_pack_dir(self) -> None:
        gd = make_repo(self.root)
        real_pack = os.path.join(self.outside, "pack")
        os.makedirs(real_pack)
        f = put(os.path.join(real_pack, "tmp_pack_AAAAAA"))
        shutil.rmtree(os.path.join(gd, "objects", "pack"))
        os.symlink(real_pack, os.path.join(gd, "objects", "pack"))
        res = actions.run("git_delete_temp_packs", gd, [self.root])
        self.assertFalse(res["ok"])
        self.assertTrue(os.path.exists(f))

    def test_refuses_non_git_root_itself_and_linked_worktree(self) -> None:
        plain = os.path.join(self.root, "plain")
        os.makedirs(os.path.join(plain, "objects", "pack"))
        self.assertFalse(actions.run("git_delete_temp_packs", plain, [self.root])["ok"])
        gd = make_repo(self.root)
        self.assertFalse(actions.run("git_delete_temp_packs", gd, [gd])["ok"])  # root itself
        self.assertFalse(actions.run("git_delete_temp_packs", "relative/.git", [self.root])["ok"])
        wt = os.path.join(self.root, "wt")
        git("-C", os.path.dirname(gd), "worktree", "add", "-q", wt)
        res = actions.run("git_delete_temp_packs", wt, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("worktree", res["error"])
        self.assertEqual(actions.run("rm_rf", gd, [self.root])["error"], "unknown action")

    def test_blocked_while_gc_or_fetch_running(self) -> None:
        gd = make_repo(self.root)
        f = put(os.path.join(gd, "objects", "pack", "tmp_pack_AAAAAA"))
        with open(os.path.join(gd, "gc.pid"), "w") as fh:
            fh.write("%d host\n" % os.getpid())
        det = dict(actions.list_pack_dir(gd), git_dir=gd, **actions.repo_activity(gd, []))
        self.assertTrue(det["gc_running"])
        acts = {a["id"]: a for a in actions.available({"kind": "git_dir", "path": gd, "details": det})}
        self.assertIn("gc is running", acts["git_delete_temp_packs"]["blocked"])
        res = actions.run("git_delete_temp_packs", gd, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("gc", res["error"])
        self.assertTrue(os.path.exists(f))
        # stale gc.pid (dead pid) is ignored; a fresh lock blocks
        with open(os.path.join(gd, "gc.pid"), "w") as fh:
            fh.write("999999 host\n")
        open(os.path.join(gd, "packed-refs.lock"), "w").close()
        res = actions.run("git_delete_temp_packs", gd, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("fetch", res["error"])
        self.assertTrue(os.path.exists(f))
        os.unlink(os.path.join(gd, "packed-refs.lock"))
        self.assertTrue(actions.run("git_delete_temp_packs", gd, [self.root])["ok"])
        self.assertFalse(os.path.exists(f))

    def test_blocked_when_git_process_in_repo(self) -> None:
        gd = make_repo(self.root)
        procs = [{"pid": 1, "sub": "index-pack", "type": "fetch", "cmd": "git index-pack", "C": None,
                  "git_dir_arg": None, "cwd": os.path.dirname(gd)},
                 {"pid": 2, "sub": "fetch", "type": "fetch", "cmd": "git fetch", "C": None,
                  "git_dir_arg": None, "cwd": self.outside}]
        act = actions.repo_activity(gd, procs)
        self.assertTrue(act["fetch_running"])
        self.assertEqual(len(actions.processes_for_repo(gd, procs)), 1)
        self.assertFalse(actions.repo_activity(gd, procs[1:])["fetch_running"])
        with mock.patch.object(actions, "git_processes", return_value=procs):
            f = put(os.path.join(gd, "objects", "pack", "tmp_pack_AAAAAA"))
            self.assertFalse(actions.run("git_delete_temp_packs", gd, [self.root])["ok"])
            self.assertTrue(os.path.exists(f))


class WorktreePruneTest(Base):
    def test_prune_missing_worktree(self) -> None:
        gd = make_repo(self.root)
        repo = os.path.dirname(gd)
        for name in ("wt1", "wt2"):
            git("-C", repo, "worktree", "add", "-q", os.path.join(self.root, name))
        shutil.rmtree(os.path.join(self.root, "wt1"))
        wt = actions.worktrees(gd)
        self.assertEqual(wt["worktrees"], 2)
        self.assertEqual(wt["prunable_worktrees"], [os.path.join(self.root, "wt1")])
        det = dict(actions.list_pack_dir(gd), git_dir=gd, **wt)
        acts = {a["id"]: a for a in actions.available({"kind": "git_dir", "path": gd, "details": det})}
        self.assertIn("git_worktree_prune", acts)
        self.assertIsNone(acts["git_worktree_prune"]["blocked"])
        res = actions.run("git_worktree_prune", gd, [self.root])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["details"]["pruned"], [os.path.join(self.root, "wt1")])
        after = actions.worktrees(gd)
        self.assertEqual(after["worktrees"], 1)
        self.assertEqual(after["prunable_worktrees"], [])
        self.assertTrue(os.path.isdir(os.path.join(self.root, "wt2")))

    def test_prune_blocked_by_worktree_on_unmounted_drive(self) -> None:
        gd = make_repo(self.root)
        repo = os.path.dirname(gd)
        for name in ("wt1", "ext"):
            git("-C", repo, "worktree", "add", "-q", os.path.join(self.root, name))
        shutil.rmtree(os.path.join(self.root, "wt1"))
        # as if "ext" lived on an external drive that is unplugged right now
        vol = "/Volumes/librarylens-test-%s" % os.urandom(4).hex()
        with open(os.path.join(gd, "worktrees", "ext", "gitdir"), "w") as f:
            f.write(vol + "/ext/.git\n")
        wt = actions.worktrees(gd)
        self.assertEqual(wt["prunable_worktrees"], [os.path.join(self.root, "wt1")])
        self.assertEqual(wt["unreachable_worktrees"], [vol + "/ext"])
        det = dict(actions.list_pack_dir(gd), git_dir=gd, **wt)
        acts = {a["id"]: a for a in actions.available({"kind": "git_dir", "path": gd, "details": det})}
        self.assertIn("disconnected drive", acts["git_worktree_prune"]["blocked"])
        res = actions.run("git_worktree_prune", gd, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("disconnected drive", res["error"])
        for name in ("ext", "wt1"):
            self.assertTrue(os.path.isdir(os.path.join(gd, "worktrees", name)), name)

    def test_worktree_below_an_empty_mount_point_is_unreachable(self) -> None:
        # ~/mnt/nas is where an sshfs share gets mounted; while it isn't, the folder is empty
        gd = make_repo(self.root)
        git("-C", os.path.dirname(gd), "worktree", "add", "-q", os.path.join(self.root, "share"))
        os.makedirs(os.path.join(self.root, "mnt", "nas"))
        with open(os.path.join(gd, "worktrees", "share", "gitdir"), "w") as f:
            f.write(os.path.join(self.root, "mnt", "nas", "wt", ".git") + "\n")
        wt = actions.worktrees(gd)
        self.assertEqual(wt["unreachable_worktrees"], [os.path.join(self.root, "mnt", "nas", "wt")])
        self.assertEqual(wt["prunable_worktrees"], [])
        for p in ("/Network/Servers/nas/wt/.git", "/net/nas/wt/.git"):
            self.assertTrue(actions._out_of_reach(p), p)


class GcTest(Base):
    def test_gc_blocked_when_free_space_insufficient(self) -> None:
        gd = make_repo(self.root, packs=2)
        put(os.path.join(gd, "objects", "pack", "tmp_pack_AAAAAA"))
        det = dict(actions.list_pack_dir(gd), git_dir=gd, loose_count=0)
        self.assertGreaterEqual(det["packs"], 2)
        with mock.patch.object(actions, "free_bytes", return_value=10):
            acts = {a["id"]: a for a in actions.available({"kind": "git_dir", "path": gd, "details": det})}
            g = acts["git_gc"]
            self.assertTrue(g["background"])
            self.assertIn("needs at least", g["blocked"])
            self.assertIn("delete the leftover temp pack files first", g["blocked"])
            before = sorted(os.listdir(os.path.join(gd, "objects", "pack")))
            res = actions.run("git_gc", gd, [self.root])
            self.assertFalse(res["ok"])
            self.assertIn("not enough free space", res["error"])
            self.assertEqual(sorted(os.listdir(os.path.join(gd, "objects", "pack"))), before)

    def test_gc_success_streams_output(self) -> None:
        gd = make_repo(self.root, packs=2)
        self.assertGreaterEqual(actions.list_pack_dir(gd)["packs"], 2)
        lines = []
        res = actions.run("git_gc", gd, [self.root], lines.append)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["details"]["packs_after"], 1)
        self.assertTrue(lines and lines[0].startswith("$ git -C"))
        git("-C", os.path.dirname(gd), "fsck", "--no-progress")
        phases = [e.get("phase") for e in self.log_entries()]
        self.assertIn("start", phases)
        self.assertTrue(self.log_entries()[-1]["ok"])

    def test_gc_keeps_worktrees_that_are_out_of_reach(self) -> None:
        # plain `git gc` prunes worktrees it can't find once they are 3 months old
        gd = make_repo(self.root, packs=2)
        git("-C", os.path.dirname(gd), "worktree", "add", "-q", os.path.join(self.root, "ext"))
        admin = os.path.join(gd, "worktrees", "ext")
        with open(os.path.join(admin, "gitdir"), "w") as f:
            f.write("/Volumes/librarylens-test-%s/ext/.git\n" % os.urandom(4).hex())
        old = time.time() - 200 * 86400
        for name in os.listdir(admin):
            os.utime(os.path.join(admin, name), (old, old))
        res = actions.run("git_gc", gd, [self.root])
        self.assertTrue(res["ok"], res)
        self.assertTrue(os.path.isdir(admin))

    def test_promisor_packs_counted_and_named_in_the_confirm(self) -> None:
        # a partial clone: one .promisor marker per lazily fetched pack. Nothing but a repack merges
        # them, and their number is what every lookup of a missing object has to walk.
        gd = make_repo(self.root)
        pack = os.path.join(gd, "objects", "pack")
        plain = actions.list_pack_dir(gd)
        self.assertEqual(plain["promisor_packs"], 0)
        self.assertFalse(plain["partial_clone"] or plain["promisor_overdue"])

        def add(i: int) -> None:
            h = "%040x" % i
            put(os.path.join(pack, "pack-%s.pack" % h), 1000)
            put(os.path.join(pack, "pack-%s.idx" % h), 100)
            put(os.path.join(pack, "pack-%s.promisor" % h), 0)

        for i in range(actions.PROMISOR_PACK_LIMIT - 1):
            add(i)
        few = actions.list_pack_dir(gd)
        self.assertEqual(few["promisor_packs"], actions.PROMISOR_PACK_LIMIT - 1)
        self.assertEqual(few["packs"], plain["packs"] + actions.PROMISOR_PACK_LIMIT - 1)
        self.assertTrue(few["partial_clone"])
        self.assertFalse(few["promisor_overdue"])          # still under git's own gc.autoPackLimit
        node = {"kind": "git_dir", "path": gd, "details": dict(few, git_dir=gd, loose_count=0)}
        self.assertNotIn("promisor", [a for a in actions.available(node)
                                      if a["id"] == "git_gc"][0]["confirm"])

        add(actions.PROMISOR_PACK_LIMIT)
        many = actions.list_pack_dir(gd)
        self.assertEqual(many["promisor_packs"], actions.PROMISOR_PACK_LIMIT)
        self.assertTrue(many["promisor_overdue"])
        node = {"kind": "git_dir", "path": gd, "details": dict(many, git_dir=gd, loose_count=0)}
        gc = [a for a in actions.available(node) if a["id"] == "git_gc"][0]
        self.assertIn("partial clone with %d promisor packs" % actions.PROMISOR_PACK_LIMIT,
                      gc["confirm"])

    def test_gc_retry_only_once_on_timeout(self) -> None:
        gd = make_repo(self.root, packs=2)
        timeout = (None, [], "timed out after 7200 s")
        for results, expected, ok in [
            ([timeout, (0, [], None)], [7200, 14400], True),
            ([timeout, (None, [], "timed out after 14400 s")], [7200, 14400], False),
            ([(1, ["fatal"], None)], [7200], False),
        ]:
            with mock.patch.object(actions, "_stream", side_effect=results) as stream:
                res = actions._gc(gd, None)
                self.assertEqual([c[0][2] for c in stream.call_args_list], expected)
                self.assertEqual(res["ok"], ok)

    def test_gc_blocked_while_running(self) -> None:
        gd = make_repo(self.root, packs=2)
        with open(os.path.join(gd, "gc.pid"), "w") as fh:
            fh.write("%d host\n" % os.getpid())
        res = actions.run("git_gc", gd, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("gc is running", res["error"])



# --------------------------------------------------------------------------------------------------
# Bazel
# --------------------------------------------------------------------------------------------------

class BazelBase(Base):
    """Base for the Bazel tests: an output_user_root and workspaces, all inside the temp dir."""

    def setUp(self) -> None:
        super().setUp()
        self.ur = os.path.join(self.root, "MonorepoBazel")     # output_user_root
        os.makedirs(self.ur)
        self.wsdir = os.path.join(self.tmp, "ws")
        self.live = os.path.join(self.wsdir, "live")
        os.makedirs(self.live)
        # a sibling so that a deleted workspace reads as "missing", not as an unmounted mount point
        os.makedirs(os.path.join(self.wsdir, "keep"))
        self.gone = os.path.join(self.wsdir, "gone")
        self.unmounted = "/Volumes/librarylens-test-%s/proj" % os.urandom(4).hex()

    def sleeper(self) -> int:
        """PID of a live process that is not us."""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def dead_pid(self) -> int:
        """PID of a process that has exited and been reaped."""
        p = subprocess.Popen([sys.executable, "-c", ""])
        p.wait()
        return p.pid

    def write_lock(self, base: str, pid: int, age_s: float = 0.0) -> str:
        """``<base>/lock`` as Bazel writes it, without changing the base's own mtime."""
        st = os.lstat(base)
        p = os.path.join(base, "lock")
        with open(p, "w") as f:
            f.write("pid=%d\nowner=client\n" % pid)
        t = time.time() - age_s
        os.utime(p, (t, t))
        os.utime(base, (st.st_mtime, st.st_mtime))
        return p


class BazelInspectTest(BazelBase):
    def test_is_output_base_and_workspace(self) -> None:
        base = make_output_base(self.ur, MD5[0], workspace=self.live)
        self.assertTrue(actions.is_output_base(base))
        self.assertEqual(actions.output_base_workspace(base), self.live)
        # empty marker: the README's "WORKSPACE:" line is the fallback
        readme = make_output_base(self.ur, MD5[1], workspace=None, readme=self.live + "/")
        self.assertEqual(actions.output_base_workspace(readme), self.live)
        # neither a marker line nor a README, and a relative path: unknown workspace
        bare = make_output_base(self.ur, MD5[2])
        self.assertIsNone(actions.output_base_workspace(bare))
        with open(os.path.join(bare, actions.BAZEL_MARKER), "w") as f:
            f.write("not/absolute\n")
        self.assertIsNone(actions.output_base_workspace(bare))
        # plain directories and symlinks are not output bases
        plain = os.path.join(self.ur, "plain")
        os.makedirs(plain)
        self.assertFalse(actions.is_output_base(plain))
        link = os.path.join(self.ur, "linked")
        os.symlink(base, link)
        self.assertFalse(actions.is_output_base(link))
        self.assertFalse(actions.is_output_base(os.path.join(self.ur, "nope")))

    def test_bazel_servers_parses_ps(self) -> None:
        base = os.path.join(self.ur, MD5[0])
        install = os.path.join(self.ur, "install", MD5[1])
        server = SERVER_CMD % {"install": install, "root": self.ur, "md5": MD5[1], "base": base,
                               "ws": self.live}
        out = "\n".join([
            "    1 /sbin/launchd",
            " 4242 " + server,
            # a client that only knows its output_user_root: not a server, nothing to hold
            " 4243 /usr/local/bin/bazel --output_user_root=%s build //..." % self.ur,
            " 4244 /usr/local/bin/bazel --install_base=%s info," % install,
            "%5d python3 -c pass --output_base=%s" % (os.getpid(), base),
            "notapid --output_base=/x",
            ""])
        with mock.patch.object(actions, "_run", return_value=(0, out, "")):
            procs = actions.bazel_servers()
        self.assertEqual([p["pid"] for p in procs], [4242, 4244])
        s = procs[0]
        self.assertEqual(s["output_base"], base)
        self.assertEqual(s["install_base"], install)
        self.assertEqual(s["output_user_root"], self.ur)
        self.assertEqual(s["workspace"], self.live)
        self.assertIn("A-server.jar", s["cmd"])
        self.assertIsNone(procs[1]["output_base"])
        self.assertEqual(procs[1]["install_base"], install)   # trailing comma stripped
        # ps failing is not "no servers": callers must assume one may be running
        for bad in ((1, "", "boom"), (None, "", "timed out")):
            with mock.patch.object(actions, "_run", return_value=bad):
                self.assertIsNone(actions.bazel_servers())

    def test_lock_holder(self) -> None:
        base = make_output_base(self.ur, MD5[0], workspace=self.live)
        self.assertIsNone(actions.lock_holder(base))
        pid = self.sleeper()
        self.write_lock(base, pid)
        self.assertEqual(actions.lock_holder(base), pid)
        # a lock older than 24 h survived a crash and means nothing
        self.write_lock(base, pid, age_s=actions.BAZEL_MIN_AGE_S + 60)
        self.assertIsNone(actions.lock_holder(base))
        # a fresh lock of a process that is gone
        self.write_lock(base, self.dead_pid())
        self.assertIsNone(actions.lock_holder(base))
        # our own pid is never a Bazel client
        self.write_lock(base, os.getpid())
        self.assertIsNone(actions.lock_holder(base))
        # a lock that is not a regular file
        os.unlink(os.path.join(base, "lock"))
        os.makedirs(os.path.join(base, "lock"))
        self.assertIsNone(actions.lock_holder(base))

    def test_output_base_info_states(self) -> None:
        install = make_install_base(self.ur, MD5[3])
        dead = make_output_base(self.ur, MD5[0], workspace=self.gone, age_days=90)
        stale = make_output_base(self.ur, MD5[1], workspace=self.live, age_days=90, install=install)
        active = make_output_base(self.ur, MD5[2], workspace=self.live, age_days=5)
        far = make_output_base(self.ur, "e" * 32, workspace=self.unmounted, age_days=90)
        now = time.time()

        d = actions.output_base_info(dead, [], now=now)
        self.assertEqual((d["state"], d["workspace_state"]), ("dead", "missing"))
        self.assertEqual(d["workspace"], self.gone)
        self.assertEqual(d["age_days"], 90)
        self.assertIsNone(d["server_pid"])
        self.assertIsNone(d["client_pid"])
        self.assertIsNone(d["install_base"])
        self.assertFalse(d["servers_unknown"])

        s = actions.output_base_info(stale, [], now=now)
        self.assertEqual((s["state"], s["workspace_state"]), ("stale", "exists"))
        self.assertEqual(s["install_base"], install)
        # the staleness cutoff is a parameter
        self.assertEqual(actions.output_base_info(stale, [], stale_days=365, now=now)["state"], "active")

        a = actions.output_base_info(active, [], now=now)
        self.assertEqual((a["state"], a["age_days"]), ("active", 5))

        f = actions.output_base_info(far, [], now=now)
        self.assertEqual((f["state"], f["workspace_state"]), ("unreachable", "out_of_reach"))
        self.assertTrue(actions.path_out_of_reach(self.unmounted))

        # a running server wins over everything
        servers = [{"pid": 4242, "output_base": stale, "install_base": install}]
        r = actions.output_base_info(stale, servers, now=now)
        self.assertEqual((r["state"], r["server_pid"]), ("running", 4242))
        # so does a live client holding the lock
        pid = self.sleeper()
        self.write_lock(dead, pid)
        c = actions.output_base_info(dead, [], now=now)
        self.assertEqual((c["state"], c["client_pid"]), ("running", pid))
        # ps failed: we must not claim the base is free
        u = actions.output_base_info(stale, None, now=now)
        self.assertEqual(u["state"], "running")
        self.assertTrue(u["servers_unknown"])

    def test_install_base_info(self) -> None:
        ib = make_install_base(self.ur, MD5[3], age_days=90)
        now = time.time()
        free = actions.install_base_info(ib, [], [], now=now)
        self.assertFalse(free["in_use"])
        self.assertIsNone(free["server_pid"])
        self.assertEqual(free["used_by"], [])
        self.assertEqual(free["age_days"], 90)
        used = actions.install_base_info(ib, [], ["/x/" + MD5[0]], now=now)
        self.assertTrue(used["in_use"])
        self.assertEqual(used["used_by"], ["/x/" + MD5[0]])
        run = actions.install_base_info(ib, [{"pid": 99, "install_base": ib}], [], now=now)
        self.assertEqual((run["server_pid"], run["in_use"]), (99, True))
        unknown = actions.install_base_info(ib, None, [], now=now)
        self.assertTrue(unknown["in_use"] and unknown["servers_unknown"])

    def test_measure_tree_hard_links_and_symlinks(self) -> None:
        d = os.path.join(self.tmp, "mt")
        a = blob(os.path.join(d, "sub", "a.bin"), 50000)
        b = os.path.join(d, "sub", "b.bin")
        os.link(a, b)                                   # shared with another name in the same tree
        c = blob(os.path.join(d, "c.bin"), 30000)
        target = blob(os.path.join(self.outside, "keep", "target.bin"), 40000)
        link = os.path.join(d, "out_link")
        os.symlink(os.path.dirname(target), link)       # points out of the tree: never followed

        m = actions.measure_tree(d)
        self.assertEqual(m["files"], 4)                 # a, b, c and the symlink itself
        self.assertEqual(m["size"], alloc(a) + alloc(b) + alloc(c) + alloc(link))
        self.assertEqual(m["unshared"], alloc(c) + alloc(link))
        self.assertEqual(os.lstat(a).st_nlink, 2)
        self.assertLess(m["unshared"], m["size"])
        self.assertFalse(m["truncated"])
        self.assertTrue(os.path.exists(target))         # measuring never touches anything
        self.assertAlmostEqual(                     # the symlink counts as an entry too
            m["newest"], max(os.lstat(p).st_mtime for p in (a, b, c, link)), places=3)

        self.assertTrue(actions.measure_tree(d, limit=0)["truncated"])
        late = actions.measure_tree(d, deadline=time.time() - 1)
        self.assertTrue(late["truncated"])
        self.assertEqual(late["size"], 0)
        self.assertEqual(actions.measure_tree(os.path.join(d, "nope")),
                         {"size": 0, "unshared": 0, "files": 0, "newest": None, "truncated": False})

    def test_cache_stats(self) -> None:
        v1 = make_repo_cache(self.ur, old=3, young=5, old_days=90, young_days=20)
        now = time.time()
        ca = os.path.join(v1, "content_addressable")
        old_files = [os.path.join(ca, "sha256", "%064x" % (0xd00d0000 + i), "file") for i in range(3)]
        old_size = sum(alloc(f) for f in old_files)

        st = actions.cache_stats(ca, "downloads", now=now)
        self.assertEqual(st["kind"], "downloads")
        self.assertEqual(st["path"], ca)
        self.assertEqual(st["entries"], 8)
        self.assertEqual(st["old_entries"], 3)
        self.assertEqual(st["old_size"], old_size)      # exact, never sampled
        self.assertFalse(st["old_estimated"])
        self.assertFalse(st["estimated"])
        self.assertEqual(st["sampled"], 5)
        self.assertEqual(st["max_age_days"], actions.BAZEL_CACHE_MAX_AGE_DAYS)
        self.assertEqual(st["size"], st["freeable"])    # nothing is hard-linked yet
        self.assertLess(st["oldest"], st["newest"])
        self.assertAlmostEqual(st["oldest"], now - 90 * DAY, delta=60)

        # the cutoff is a parameter
        self.assertEqual(actions.cache_stats(ca, "downloads", max_age_days=10, now=now)["old_entries"], 8)
        self.assertEqual(actions.cache_stats(ca, "downloads", max_age_days=365, now=now)["old_entries"], 0)

        # only the cosmetic total is sampled; the old entries stay exact
        sm = actions.cache_stats(ca, "downloads", now=now, sample=2)
        self.assertEqual(sm["sampled"], 2)
        self.assertTrue(sm["estimated"])
        self.assertFalse(sm["old_estimated"])
        self.assertEqual(sm["old_size"], old_size)

        # A deadline stops both passes, but never before MIN_CACHE_SAMPLE entries have been
        # measured: with nothing measured there is no scale factor and the action would promise
        # "frees 0 B". Here all 3 old entries fit in that floor, so the result is still exact.
        late = actions.cache_stats(ca, "downloads", now=now, deadline=time.time() - 1)
        self.assertEqual(late["old_entries"], 3)
        self.assertEqual(late["old_size"], old_size)
        self.assertFalse(late["old_estimated"])

        # past more old entries than the floor the exact pass does stop, and scales what it measured
        many = make_repo_cache(os.path.join(self.root, "many"), old=actions.MIN_CACHE_SAMPLE + 10,
                               young=2, old_days=90, young_days=20)
        many_ca = os.path.join(many, "content_addressable")
        cut = actions.cache_stats(many_ca, "downloads", now=now, deadline=time.time() - 1)
        self.assertEqual(cut["old_entries"], actions.MIN_CACHE_SAMPLE + 10)
        self.assertTrue(cut["old_estimated"])
        self.assertGreater(cut["old_size"], 0)          # never a bogus "frees 0 B"

        # the contents cache is one level shallower, and hard-linked bytes are not freeable
        co = os.path.join(v1, "contents")
        shared = os.path.join(co, "%032x" % 0xc0de0000, "file")
        os.makedirs(os.path.join(self.root, "ext"))
        os.link(shared, os.path.join(self.root, "ext", "shared"))   # as external/ in an output base
        cs = actions.cache_stats(co, "contents", now=now)
        self.assertEqual(cs["entries"], 8)
        self.assertEqual(cs["old_entries"], 3)
        self.assertEqual(cs["old_size"], sum(alloc(os.path.join(co, "%032x" % (0xc0de0000 + i), "file"))
                                             for i in (1, 2)))
        self.assertGreater(cs["size"], cs["freeable"])
        self.assertIsNone(actions.cache_stats(os.path.join(v1, "nope"), "downloads"))

    def test_is_disk_cache(self) -> None:
        dc = make_disk_cache(os.path.join(self.root, "monorepo-bazel-cache"), gc=True)
        self.assertTrue(actions.is_disk_cache(dc))
        self.assertTrue(os.path.isdir(os.path.join(dc, "gc")))
        self.assertFalse(actions.is_disk_cache(self.ur))
        half = os.path.join(self.root, "half")
        os.makedirs(os.path.join(half, "ac"))
        self.assertFalse(actions.is_disk_cache(half))


class BazelValidateTest(BazelBase):
    def setUp(self) -> None:
        super().setUp()
        self.install = make_install_base(self.ur, MD5[3])
        self.base = make_output_base(self.ur, MD5[0], workspace=self.gone, install=self.install)
        self.v1 = make_repo_cache(self.ur, old=1, young=1)

    def test_validate_output_base(self) -> None:
        self.assertEqual(actions.validate_output_base(self.base, [self.root]), (self.base, None))
        link = os.path.join(self.root, "linkbase")
        os.symlink(self.base, link)
        self.assertIn("symlink", actions.validate_output_base(link, [self.root])[1])
        self.assertIn("outside", actions.validate_output_base(self.base, [self.outside])[1])
        self.assertIn("outside", actions.validate_output_base(self.base, [self.base])[1])  # root itself
        no_marker = os.path.join(self.ur, MD5[1])
        os.makedirs(no_marker)
        self.assertIn(actions.BAZEL_MARKER, actions.validate_output_base(no_marker, [self.root])[1])
        f = blob(os.path.join(self.ur, "afile"), 100)
        self.assertEqual(actions.validate_output_base(f, [self.root])[1], "not a directory")
        self.assertEqual(actions.validate_output_base(os.path.join(self.ur, "nope"), [self.root])[1],
                         "path does not exist")
        self.assertIn("absolute", actions.validate_output_base("rel/base", [self.root])[1])
        self.assertEqual(actions.validate_output_base(self.base, [])[1], "no allowed roots")
        # a marker file alone is not enough when nothing around it looks like an output_user_root
        lone = os.path.join(self.outside, "lonely")
        os.makedirs(lone)
        open(os.path.join(lone, actions.BAZEL_MARKER), "w").close()
        self.assertIn("output_user_root", actions.validate_output_base(lone, [self.outside])[1])

    def test_validate_install_base(self) -> None:
        self.assertEqual(actions.validate_install_base(self.install, [self.root]), (self.install, None))
        self.assertIn("outside", actions.validate_install_base(self.install, [self.outside])[1])
        link = os.path.join(self.root, "linkinstall")
        os.symlink(self.install, link)
        self.assertIn("symlink", actions.validate_install_base(link, [self.root])[1])
        # right shape, wrong parent
        wrong = os.path.join(self.ur, "installs", MD5[3])
        os.makedirs(wrong)
        open(os.path.join(wrong, "build-label.txt"), "w").close()
        self.assertIn("install/<md5>", actions.validate_install_base(wrong, [self.root])[1])
        # right place, but not an unpacked release
        empty = os.path.join(self.ur, "install", MD5[2])
        os.makedirs(empty)
        self.assertIn("embedded_tools", actions.validate_install_base(empty, [self.root])[1])
        self.assertEqual(actions.validate_install_base(os.path.join(self.ur, "install", "nope"),
                                                       [self.root])[1], "path does not exist")

    def test_validate_repo_cache(self) -> None:
        ca = os.path.join(self.v1, "content_addressable")
        co = os.path.join(self.v1, "contents")
        self.assertEqual(actions.validate_repo_cache(self.v1, [self.root], "content_addressable"),
                         (ca, None))
        self.assertEqual(actions.validate_repo_cache(ca, [self.root], "content_addressable"), (ca, None))
        self.assertEqual(actions.validate_repo_cache(self.v1, [self.root], "contents"), (co, None))
        self.assertEqual(actions.validate_repo_cache(co, [self.root], "contents"), (co, None))
        self.assertIn("outside", actions.validate_repo_cache(self.v1, [self.outside], "contents")[1])
        # a symlinked subdirectory is refused, not followed
        elsewhere = os.path.join(self.outside, "contents")
        os.makedirs(elsewhere)
        shutil.rmtree(co)
        os.symlink(elsewhere, co)
        self.assertIn("symlink", actions.validate_repo_cache(self.v1, [self.root], "contents")[1])
        self.assertIn("symlink", actions.validate_repo_cache(co, [self.root], "contents")[1])
        os.unlink(co)
        self.assertIn("no contents directory",
                      actions.validate_repo_cache(self.v1, [self.root], "contents")[1])
        # the right-looking subdirectory somewhere that is not a Bazel cache
        weird = os.path.join(self.root, "weird")
        os.makedirs(os.path.join(weird, "contents"))
        self.assertIn("repository cache", actions.validate_repo_cache(weird, [self.root], "contents")[1])

    def test_validate_target_dispatch(self) -> None:
        self.assertEqual(actions.validate_target("bazel_delete_output_base", self.base, [self.root])[0],
                         self.base)
        self.assertEqual(actions.validate_target("bazel_delete_install_base", self.install, [self.root])[0],
                         self.install)
        self.assertEqual(actions.validate_target("bazel_prune_repo_cache", self.v1, [self.root])[0],
                         os.path.join(self.v1, "content_addressable"))
        self.assertEqual(actions.validate_target("bazel_prune_repo_contents", self.v1, [self.root])[0],
                         os.path.join(self.v1, "contents"))
        self.assertEqual(actions.validate_target("nope", self.base, [self.root]),
                         (None, "unknown action"))
        self.assertEqual(set(actions.BAZEL_ACTION_IDS) | set(actions.GIT_ACTION_IDS),
                         set(actions.ACTION_IDS))


class BazelRunTest(BazelBase):
    def setUp(self) -> None:
        super().setUp()
        self.install = make_install_base(self.ur, MD5[3], age_days=90)
        self.dead = make_output_base(self.ur, MD5[0], workspace=self.gone, install=self.install,
                                     age_days=90)
        self.active = make_output_base(self.ur, MD5[1], workspace=self.live, age_days=5)
        self.v1 = make_repo_cache(self.ur, old=3, young=5, old_days=90, young_days=20)
        p = mock.patch.object(actions, "bazel_servers", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def test_dry_run_deletes_nothing(self) -> None:
        before = tree_entries(self.dead)
        expect = unshared_bytes(self.dead)
        out = []
        res = actions.preview("bazel_delete_output_base", self.dead, [self.root], out.append)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["freed"], expect)
        self.assertGreater(res["freed"], 60000)
        self.assertTrue(res["details"]["dry_run"])
        self.assertEqual(res["details"]["would_delete"], [self.dead])
        self.assertEqual(res["details"]["state"], "dead")
        self.assertEqual(tree_entries(self.dead), before)         # nothing was removed
        self.assertTrue(any("would delete" in l for l in out))
        self.assertTrue(any("would free" in l for l in out))
        e = self.log_entries()[-1]
        self.assertTrue(e["dry_run"])
        self.assertTrue(e["ok"])
        self.assertEqual(e["freed"], res["freed"])

    def test_refuses_while_a_server_or_client_holds_the_base(self) -> None:
        server = {"pid": 4242, "output_base": self.dead, "install_base": self.install,
                  "output_user_root": self.ur, "workspace": self.gone, "cmd": "java"}
        with mock.patch.object(actions, "bazel_servers", return_value=[server]):
            res = actions.run("bazel_delete_output_base", self.dead, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("4242", res["error"])
        self.assertIn("bazel shutdown", res["error"])
        # ps failed: refuse rather than assume nothing is running
        with mock.patch.object(actions, "bazel_servers", return_value=None):
            res = actions.run("bazel_delete_output_base", self.dead, [self.root])
        self.assertIn("could not list processes", res["error"])
        # a live client holding <base>/lock
        pid = self.sleeper()
        self.write_lock(self.dead, pid)
        res = actions.run("bazel_delete_output_base", self.dead, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn(str(pid), res["error"])
        self.assertTrue(os.path.isdir(os.path.join(self.dead, "execroot")))

    def test_refuses_recently_used_and_active_bases(self) -> None:
        fresh = make_output_base(self.ur, MD5[2], workspace=self.gone, age_days=0)
        res = actions.run("bazel_delete_output_base", fresh, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("less than 24 hours", res["error"])
        self.assertTrue(os.path.isdir(fresh))

        res = actions.run("bazel_delete_output_base", self.active, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("still exists", res["error"])
        self.assertTrue(os.path.isdir(self.active))
        # and an active base is not even offered as an action
        info = actions.output_base_info(self.active, [])
        self.assertEqual(actions.available({"kind": "bazel_output_base", "path": self.active,
                                            "details": info}), [])

        far = make_output_base(self.ur, "e" * 32, workspace=self.unmounted, age_days=90)
        res = actions.run("bazel_delete_output_base", far, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("cannot be checked right now", res["error"])
        self.assertTrue(os.path.isdir(far))

    def test_refuses_targets_outside_the_allowed_roots(self) -> None:
        for aid, path in (("bazel_delete_output_base", self.dead),
                          ("bazel_delete_install_base", self.install),
                          ("bazel_prune_repo_cache", self.v1),
                          ("bazel_prune_repo_contents", self.v1)):
            res = actions.run(aid, path, [self.outside])
            self.assertFalse(res["ok"], aid)
            self.assertIn("outside", res["error"])
        self.assertEqual(actions.run("bazel_rm_rf", self.dead, [self.root])["error"], "unknown action")
        self.assertTrue(os.path.isdir(self.dead))
        self.assertTrue(os.path.isdir(self.install))
        self.assertEqual(len(os.listdir(os.path.join(self.v1, "contents"))), 8)

    def test_deletes_a_dead_output_base(self) -> None:
        # content hard-linked into the repo contents cache: deleting one link frees nothing
        shared = os.path.join(self.v1, "contents", "%032x" % 0xc0de0000, "file")
        ext = os.path.join(self.dead, "external", "repo", "file")
        os.makedirs(os.path.dirname(ext))
        os.link(shared, ext)
        # a symlink out of the tree: the link goes, the target stays
        precious = blob(os.path.join(self.outside, "precious", "data.bin"), 40000)
        os.symlink(os.path.dirname(precious), os.path.join(self.dead, "execroot", "out_link"))
        age_tree(self.dead, 90)
        expect = unshared_bytes(self.dead)
        files = len(tree_files(self.dead))

        out = []
        res = actions.run("bazel_delete_output_base", self.dead, [self.root], out.append)
        self.assertTrue(res["ok"], res)
        self.assertFalse(os.path.lexists(self.dead))
        self.assertEqual(res["freed"], expect)
        self.assertGreater(res["freed"], 60000)
        self.assertEqual(res["details"]["files"], files)
        self.assertEqual(res["details"]["errors"], [])
        self.assertEqual(res["details"]["state"], "dead")
        self.assertEqual(res["details"]["workspace"], self.gone)
        # nothing outside the base was followed or removed
        self.assertTrue(os.path.exists(precious))
        self.assertTrue(os.path.exists(shared))
        self.assertEqual(os.lstat(shared).st_nlink, 1)
        self.assertTrue(os.path.isdir(self.install))
        self.assertTrue(os.path.isdir(self.active))
        e = self.log_entries()[-1]
        self.assertEqual(e["action"], "bazel_delete_output_base")
        self.assertEqual(e["target"], self.dead)
        self.assertTrue(e["ok"])
        self.assertEqual(e["freed"], res["freed"])
        self.assertNotIn("dry_run", e)

    def test_install_base_blocked_then_deleted(self) -> None:
        # self.dead's "install" symlink points here
        res = actions.run("bazel_delete_install_base", self.install, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("still use this Bazel version", res["error"])
        self.assertTrue(os.path.isdir(self.install))
        os.unlink(os.path.join(self.dead, "install"))

        with mock.patch.object(actions, "bazel_servers",
                               return_value=[{"pid": 99, "install_base": self.install,
                                              "output_base": None}]):
            res = actions.run("bazel_delete_install_base", self.install, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("99", res["error"])

        recent = make_install_base(self.ur, MD5[2], age_days=0)
        res = actions.run("bazel_delete_install_base", recent, [self.root])
        self.assertFalse(res["ok"])
        self.assertIn("less than 24 hours", res["error"])
        self.assertTrue(os.path.isdir(recent))

        expect = unshared_bytes(self.install)
        res = actions.preview("bazel_delete_install_base", self.install, [self.root])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["freed"], expect)
        self.assertTrue(os.path.isdir(self.install))
        res = actions.run("bazel_delete_install_base", self.install, [self.root])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["freed"], expect)
        self.assertFalse(os.path.lexists(self.install))

    def test_prune_repo_cache_cutoff_and_max_age_override(self) -> None:
        ca = os.path.join(self.v1, "content_addressable", "sha256")
        old = [os.path.join(ca, "%064x" % (0xd00d0000 + i)) for i in range(3)]
        young = [os.path.join(ca, "%064x" % (0xfeed0000 + i)) for i in range(5)]
        recent = make_cache_entry(ca, "%064x" % 0x11110000, 2)
        expect = sum(alloc(os.path.join(e, "file")) for e in old)

        out = []
        res = actions.preview("bazel_prune_repo_cache", self.v1, [self.root], out.append)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["freed"], expect)
        self.assertTrue(res["details"]["dry_run"])
        self.assertEqual(res["details"]["old_entries"], 3)
        self.assertEqual(res["details"]["deleted_entries"], 3)
        self.assertEqual(res["details"]["entries"], 9)
        for e in old + young + [recent]:
            self.assertTrue(os.path.isdir(e), e)

        res = actions.run("bazel_prune_repo_cache", self.v1, [self.root])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["freed"], expect)
        self.assertEqual(res["details"]["max_age_days"], actions.BAZEL_CACHE_MAX_AGE_DAYS)
        for e in old:
            self.assertFalse(os.path.lexists(e), e)
        for e in young + [recent]:
            self.assertTrue(os.path.isdir(e), e)
        # the repo contents cache beside it is untouched
        self.assertEqual(len(os.listdir(os.path.join(self.v1, "contents"))), 8)

        res = actions.run("bazel_prune_repo_cache", self.v1, [self.root], max_age_days=10)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["details"]["old_entries"], 5)
        for e in young:
            self.assertFalse(os.path.lexists(e), e)
        self.assertTrue(os.path.isdir(recent))
        # the override never goes below a week
        res = actions.run("bazel_prune_repo_cache", self.v1, [self.root], max_age_days=1)
        self.assertEqual(res["details"]["max_age_days"], 7)
        self.assertEqual(res["details"]["old_entries"], 0)
        self.assertTrue(os.path.isdir(recent))
        self.assertEqual([e["action"] for e in self.log_entries()][:2],
                         ["bazel_prune_repo_cache", "bazel_prune_repo_cache"])

    def test_prune_repo_contents_counts_only_unshared_bytes(self) -> None:
        co = os.path.join(self.v1, "contents")
        old = [os.path.join(co, "%032x" % (0xc0de0000 + i)) for i in range(3)]
        shared = os.path.join(old[0], "file")
        ext = os.path.join(self.dead, "external", "repo", "file")
        os.makedirs(os.path.dirname(ext))
        os.link(shared, ext)                       # also lives in a live output base
        expect = sum(alloc(os.path.join(e, "file")) for e in old[1:])

        res = actions.run("bazel_prune_repo_contents", co, [self.root])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["freed"], expect)
        self.assertEqual(res["details"]["kind"], "contents")
        self.assertEqual(res["details"]["deleted_entries"], 3)
        for e in old:
            self.assertFalse(os.path.lexists(e), e)
        self.assertTrue(os.path.exists(ext))       # the output base still has the data
        self.assertEqual(len(os.listdir(co)), 5)
        self.assertEqual(len(os.listdir(os.path.join(self.v1, "content_addressable", "sha256"))), 8)

    def test_descriptors_for_the_bazel_kinds(self) -> None:
        info = dict(actions.output_base_info(self.dead, []), size=1234, size_estimated=False)
        acts = actions.available({"kind": "bazel_output_base", "path": self.dead, "details": info})
        self.assertEqual([a["id"] for a in acts], ["bazel_delete_output_base"])
        a = acts[0]
        self.assertIsNone(a["blocked"])
        self.assertTrue(a["background"])
        self.assertEqual((a["safety"], a["frees"], a["path"]), ("safe", 1234, self.dead))
        self.assertIn("Permanently delete", a["confirm"])
        self.assertIn("no longer exists", a["confirm"])
        self.assertTrue({"id", "label", "frees", "safety", "blocked", "background", "confirm"} <= set(a))

        iinfo = dict(actions.install_base_info(self.install, [], [self.dead]), size=99)
        ia = actions.available({"kind": "bazel_install_base", "path": self.install,
                                "details": iinfo})[0]
        self.assertIn("still use", ia["blocked"])

        det = {"path": self.v1, "downloads": actions.cache_stats(
                   os.path.join(self.v1, "content_addressable"), "downloads"),
               "contents": actions.cache_stats(os.path.join(self.v1, "contents"), "contents")}
        cacts = {a["id"]: a for a in actions.available({"kind": "bazel_repo_cache", "path": self.v1,
                                                        "details": det})}
        self.assertEqual(set(cacts), {"bazel_prune_repo_cache", "bazel_prune_repo_contents"})
        self.assertEqual(cacts["bazel_prune_repo_cache"]["path"],
                         os.path.join(self.v1, "content_addressable"))
        self.assertEqual(cacts["bazel_prune_repo_cache"]["frees"], det["downloads"]["old_size"])
        self.assertIsNone(cacts["bazel_prune_repo_cache"]["blocked"])
        self.assertIn("--repo_contents_cache_gc_max_age", cacts["bazel_prune_repo_contents"]["confirm"])
        # nothing old left: the action is offered but blocked
        det2 = {"path": self.v1, "downloads": actions.cache_stats(
                    os.path.join(self.v1, "content_addressable"), "downloads", max_age_days=365)}
        blocked = actions.available({"kind": "bazel_repo_cache", "path": self.v1, "details": det2})[0]
        self.assertIn("nothing in this cache", blocked["blocked"])
        # read-only kinds offer nothing
        for kind in ("bazel_root", "bazel_disk_cache"):
            self.assertEqual(actions.available({"kind": kind, "path": self.ur, "details": {}}), [])
        self.assertEqual(actions.workspace_label("/Users/me/IdeaProjects/ultimate"),
                         "IdeaProjects/ultimate")


class GitDryRunTest(Base):
    def test_delete_temp_packs_dry_run(self) -> None:
        gd = make_repo(self.root)
        f = put(os.path.join(gd, "objects", "pack", "tmp_pack_AAAAAA"), 200000)
        out = []
        res = actions.preview("git_delete_temp_packs", gd, [self.root], out.append)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["details"]["would_delete"], ["tmp_pack_AAAAAA"])
        self.assertTrue(res["details"]["dry_run"])
        self.assertGreaterEqual(res["freed"], 200000)
        self.assertTrue(os.path.exists(f))
        self.assertTrue(any("would delete" in l for l in out))
        self.assertTrue(self.log_entries()[-1]["dry_run"])

    def test_worktree_prune_dry_run(self) -> None:
        gd = make_repo(self.root)
        git("-C", os.path.dirname(gd), "worktree", "add", "-q", os.path.join(self.root, "wt1"))
        shutil.rmtree(os.path.join(self.root, "wt1"))
        admin = os.path.join(gd, "worktrees", "wt1")
        lines = []
        res = actions.run("git_worktree_prune", gd, [self.root], lines.append, dry_run=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["details"]["dry_run"])
        self.assertEqual(res["details"]["would_delete"], [os.path.join(self.root, "wt1")])
        self.assertTrue(lines)
        self.assertTrue(os.path.isdir(admin))                       # -n: git changed nothing
        self.assertEqual(actions.worktrees(gd)["prunable_worktrees"], [os.path.join(self.root, "wt1")])
        self.assertTrue(actions.run("git_worktree_prune", gd, [self.root])["ok"])
        self.assertFalse(os.path.exists(admin))

    def test_gc_dry_run(self) -> None:
        gd = make_repo(self.root, packs=2)
        pack = os.path.join(gd, "objects", "pack")
        before = sorted(os.listdir(pack))
        lines = []
        res = actions.preview("git_gc", gd, [self.root], lines.append)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["details"]["dry_run"])
        self.assertTrue(res["details"]["estimated"])
        self.assertTrue(res["details"]["would_run"].startswith("git -C "))
        self.assertTrue(any("would run" in l for l in lines))
        self.assertEqual(sorted(os.listdir(pack)), before)          # gc did not run
        self.assertGreaterEqual(actions.list_pack_dir(gd)["packs"], 2)
        self.assertNotIn("start", [e.get("phase") for e in self.log_entries()])
        self.assertTrue(self.log_entries()[-1]["dry_run"])


if __name__ == "__main__":
    unittest.main()
