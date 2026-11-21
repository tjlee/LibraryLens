"""Tests for detectors.annotate on a fake home with real (temporary) git repos and fixtures."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from typing import List, Optional
from unittest import mock

from librarylens import actions, detectors
from librarylens.tests.test_actions import (MD5, OLD, git, make_disk_cache, make_install_base,
                                            make_output_base, make_repo, make_repo_cache, put)

GIT_KEYS = {"repo", "pack_size", "packs", "largest_pack", "loose_size", "loose_count", "garbage_size",
            "garbage_files", "prunable_worktrees", "worktrees", "gc_running", "fetch_running", "last_commit"}


def find(result: dict, path: str) -> dict:
    """The real tree node with that path (synthetic stubs and link roots are not nodes)."""
    stack = list(result["roots"])
    while stack:
        n = stack.pop()
        if n.get("path") == path and not n.get("synthetic") and not n.get("link_root"):
            return n
        stack.extend(n.get("children") or [])
    raise KeyError(path)


def node(path: str, size: int = 0, children: Optional[List[dict]] = None, **extra) -> dict:
    n = {"path": path, "name": os.path.basename(path), "size": size, "files": 1, "mtime": time.time(),
         "is_dir": True, "error": None, "children": children or []}
    n.update(extra)
    return n


class DetectorsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="librarylens-detectors-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        h = self.home = os.path.join(self.tmp, "home")
        for d in ("Documents", "Downloads", "Library/Mail", "IdeaProjects", "Parallels", "deep/a/b"):
            os.makedirs(os.path.join(h, d))
        # big repo with garbage, two packs and a prunable worktree
        self.proj = os.path.join(h, "IdeaProjects", "ultimate")
        self.gd = make_repo(os.path.join(h, "IdeaProjects"), "ultimate", packs=2)
        put(os.path.join(self.gd, "objects", "pack", "tmp_pack_0IrRtI"), 300000)
        put(os.path.join(self.gd, "objects", "pack", "tmp_pack_FRESH1"), 1000, mtime=time.time())
        git("-C", self.proj, "worktree", "add", "-q", os.path.join(h, "IdeaProjects", "ultimate251"))
        shutil.rmtree(os.path.join(h, "IdeaProjects", "ultimate251"))
        os.makedirs(os.path.join(self.proj, "out"))
        os.makedirs(os.path.join(self.proj, "node_modules"))
        open(os.path.join(self.proj, "package.json"), "w").close()
        old = time.time() - 400 * 86400
        os.utime(os.path.join(self.proj, "package.json"), (old, old))
        # bare repo + deep repo not present in the tree
        self.bare = os.path.join(h, "IdeaProjects", "mirror.git")
        git("init", "-q", "--bare", self.bare)
        self.deep_gd = make_repo(os.path.join(h, "deep", "a", "b"), "small")
        # Parallels VM bundle
        self.vm = os.path.join(h, "Parallels", "Windows 11.pvm")
        os.makedirs(os.path.join(self.vm, "harddisk.hdd"))
        with open(os.path.join(self.vm, "config.pvs"), "w") as f:
            f.write("<ParallelsVirtualMachine><Identification><VmName>Win Test</VmName>"
                    "</Identification></ParallelsVirtualMachine>")
        with open(os.path.join(self.vm, "harddisk.hdd", "DiskDescriptor.xml"), "w") as f:
            f.write("<Snapshots><Shot><GUID>a</GUID></Shot><Shot><GUID>b</GUID></Shot></Snapshots>")
        put(os.path.join(self.vm, "x.mem"), 1000, mtime=OLD)
        self.ext_nm = os.path.join(h, ".vscode", "extensions", "ms-python.python", "node_modules")
        self.app_nm = os.path.join(h, "Applications", "WebStorm.app", "Contents", "plugins", "node_modules")
        self.as_nm = os.path.join(self.tmp, "as", "Code", "User", "node_modules")
        self.result = self.build_result()

    def build_result(self) -> dict:
        h = self.home
        ip = os.path.join(h, "IdeaProjects")
        tree = node(h, 10 ** 9, [
            node(os.path.join(h, "Documents"), 100),
            node(os.path.join(h, "Downloads"), 100),
            node(os.path.join(h, "Library"), 0, link_root="Library (other)"),
            node(ip, 900, [
                node(self.proj, 800, [node(self.gd, 700), node(os.path.join(self.proj, "out"), 50),
                                      node(os.path.join(self.proj, "node_modules"), 40)]),
                node(self.bare, 5),
            ]),
            node(os.path.join(h, "Parallels"), 300, [node(self.vm, 300)]),
            node(os.path.join(h, "deep"), 1),
            {"path": h, "name": "(3 smaller items)", "size": 1, "synthetic": True, "children": [],
             "is_dir": False},
        ], label="Home", category="home", nested_in=None)
        mail = node(os.path.join(h, "Library", "Mail"), 10, label="Mail", category="other", nested_in=None)
        tree["children"].append(node(os.path.join(h, ".vscode"), 5, [node(self.ext_nm, 5)]))
        special = [
            {"path": self.gd, "kind": "git_dir", "size": 700, "files": 10, "mtime": 0, "root": "Home"},
            {"path": self.bare, "kind": "git_dir", "size": 5, "files": 10, "mtime": 0, "root": "Home"},
            {"path": self.deep_gd, "kind": "git_dir", "size": 3, "files": 10, "mtime": 0, "root": "Home"},
            {"path": os.path.join(self.proj, "out"), "kind": "build_output", "size": 50, "files": 1,
             "mtime": 0, "root": "Home"},
            {"path": os.path.join(self.proj, "node_modules"), "kind": "build_output", "size": 40, "files": 1,
             "mtime": 0, "root": "Home"},
            {"path": self.vm, "kind": "vm", "size": 300, "files": 3, "mtime": 0, "root": "Home"},
        ]
        # build-output-looking folders of installed software: an editor extension, an app bundle and app data
        special += [{"path": p, "kind": "build_output", "size": 5, "files": 1, "mtime": 0, "root": root}
                    for p, root in ((self.ext_nm, "Home"), (self.app_nm, "Home"), (self.as_nm, "AS"))]
        support = node(os.path.join(self.tmp, "as"), 5, label="AS", category="app_support", nested_in=None)
        return {"home": h, "roots": [tree, mail, support], "special": special}

    def find(self, path: str) -> dict:
        return find(self.result, path)

    def test_annotate_shape(self) -> None:
        t0 = time.time()
        detectors.annotate(self.result)
        self.assertLess(time.time() - t0, 5)
        h = self.home
        self.assertEqual(self.find(os.path.join(h, "Documents"))["kind"], "user_data")
        self.assertEqual(self.find(os.path.join(h, "Library", "Mail"))["kind"], "user_data")
        self.assertEqual(self.find(os.path.join(h, "Downloads"))["kind"], "downloads")
        self.assertNotIn("kind", self.find(h))

        g = self.find(self.gd)
        self.assertEqual(g["kind"], "git_dir")
        d = g["details"]
        self.assertTrue(GIT_KEYS <= set(d), GIT_KEYS - set(d))
        self.assertEqual(d["repo"], "ultimate")
        self.assertGreaterEqual(d["packs"], 2)
        self.assertGreater(d["largest_pack"], 0)
        self.assertEqual(sorted(d["garbage_files"]), ["tmp_pack_0IrRtI", "tmp_pack_FRESH1"])
        self.assertEqual(d["garbage_old_files"], 1)
        self.assertGreaterEqual(d["garbage_size"], 300000)
        self.assertEqual(d["prunable_worktrees"], [os.path.join(h, "IdeaProjects", "ultimate251")])
        self.assertEqual(d["worktrees"], 1)
        self.assertFalse(d["gc_running"])
        self.assertFalse(d["fetch_running"])
        self.assertIsInstance(d["last_commit"], float)
        ids = {a["id"]: a for a in g["actions"]}
        self.assertEqual(set(ids), {"git_delete_temp_packs", "git_worktree_prune", "git_gc"})
        self.assertEqual(ids["git_delete_temp_packs"]["label"], "Delete 1 leftover fetch temp file")
        self.assertEqual(ids["git_delete_temp_packs"]["frees"], d["garbage_old_size"])
        for a in g["actions"]:
            self.assertTrue({"id", "label", "frees", "safety", "blocked", "background", "confirm"} <= set(a))

        p = self.find(self.proj)
        self.assertEqual(p["kind"], "project")
        self.assertEqual(p["details"]["git_dir"], self.gd)
        out = self.find(os.path.join(self.proj, "out"))
        self.assertEqual(out["kind"], "build_output")
        self.assertEqual(out["details"]["project"], self.proj)
        self.assertIsInstance(out["details"]["project_mtime"], float)

        vm = self.find(self.vm)
        self.assertEqual(vm["kind"], "vm")
        self.assertEqual(vm["details"]["vm_name"], "Win Test")
        self.assertEqual(vm["details"]["snapshots"], 1)
        self.assertTrue(vm["details"]["suspended"])
        self.assertIsNotNone(vm["details"]["last_used"])

        b = self.find(self.bare)
        self.assertEqual(b["kind"], "git_dir")
        self.assertTrue(b["details"]["bare"])
        self.assertNotIn("actions", b)  # empty bare repo: nothing to do

        repos = self.result["git_repos"]
        self.assertEqual([r["git_dir"] for r in repos], [self.gd, self.bare, self.deep_gd])
        self.assertEqual(repos[0]["path"], self.proj)
        self.assertEqual(repos[0]["size"], 700)
        self.assertEqual(repos[1]["path"], self.bare)
        self.assertEqual(repos[2]["path"], os.path.dirname(self.deep_gd))  # deeper than the tree
        self.assertEqual(repos[2]["repo"], "small")
        self.assertTrue(all(isinstance(r["actions"], list) for r in repos))

        projects = {p["path"]: p for p in self.result["projects"]}
        up = projects[self.proj]
        self.assertEqual(up["git_size"], 700)
        self.assertEqual(up["build_size"], 90)
        self.assertEqual(up["size"], 790)
        self.assertEqual([b["name"] for b in up["build_outputs"]], ["out", "node_modules"])
        self.assertIn(os.path.dirname(self.deep_gd), projects)
        self.assertNotIn(self.bare, projects)

    def test_installed_software_is_not_build_output(self) -> None:
        detectors.annotate(self.result)
        self.assertEqual(self.find(os.path.join(self.proj, "node_modules"))["kind"], "build_output")
        self.assertNotIn("kind", self.find(self.ext_nm))
        projects = {p["path"] for p in self.result["projects"]}
        for p in (self.ext_nm, self.app_nm, self.as_nm):
            self.assertNotIn(os.path.dirname(p), projects, p)
        marked = {e["path"] for e in self.result["special"] if e.get("installed")}
        self.assertEqual(marked, {self.ext_nm, self.app_nm, self.as_nm})

    def test_reannotate_clears_stale_keys_and_reflects_changes(self) -> None:
        detectors.annotate(self.result)
        self.assertEqual(len(self.find(self.gd)["details"]["garbage_files"]), 2)
        for n in os.listdir(os.path.join(self.gd, "objects", "pack")):
            if n.startswith("tmp_pack_"):
                os.unlink(os.path.join(self.gd, "objects", "pack", n))
        self.result["special"] = [s for s in self.result["special"] if s["kind"] != "vm"]
        self.find(self.vm)["name"] = "renamed"  # no fallback re-detection by name
        detectors.annotate(self.result)
        g = self.find(self.gd)
        self.assertEqual(g["details"]["garbage_files"], [])
        self.assertNotIn("git_delete_temp_packs", {a["id"] for a in g["actions"]})
        self.assertNotIn("kind", self.find(self.vm))

    def test_gc_running_blocks_actions(self) -> None:
        with open(os.path.join(self.gd, "gc.pid"), "w") as f:
            f.write("%d host\n" % os.getpid())
        detectors.annotate(self.result)
        g = self.find(self.gd)
        self.assertTrue(g["details"]["gc_running"])
        ids = {a["id"]: a for a in g["actions"]}
        self.assertIn("gc is running", ids["git_delete_temp_packs"]["blocked"])
        self.assertIn("gc is running", ids["git_gc"]["blocked"])

    def test_fallback_without_special(self) -> None:
        del self.result["special"]
        detectors.annotate(self.result)
        self.assertEqual(self.find(self.gd)["kind"], "git_dir")
        self.assertEqual(self.find(self.vm)["kind"], "vm")
        self.assertEqual([r["git_dir"] for r in self.result["git_repos"]], [self.gd])

    def test_loose_objects_sampling(self) -> None:
        objs = os.path.join(self.tmp, "fake", "objects")
        for i in range(256):
            d = os.path.join(objs, "%02x" % i)
            os.makedirs(d)
            for j in range(3):
                open(os.path.join(d, "%038x" % j), "w").close()
        with mock.patch.object(detectors, "LOOSE_EXACT_MAX", 100):
            est = detectors.loose_objects(os.path.join(self.tmp, "fake"))
        self.assertTrue(est["loose_estimated"])
        self.assertEqual(est["loose_count"], 768)
        exact = detectors.loose_objects(os.path.join(self.tmp, "fake"))
        self.assertFalse(exact["loose_estimated"])
        self.assertEqual(exact["loose_count"], 768)

    def test_light_mode_after_budget(self) -> None:
        with mock.patch.object(detectors, "TIME_BUDGET_S", -1):
            detectors.annotate(self.result)
        d = self.find(self.gd)["details"]
        self.assertIsNone(d["loose_count"])
        self.assertEqual(len(d["garbage_files"]), 2)

    def test_details_never_mutate_repo(self) -> None:
        def snapshot():
            out = {}
            for dp, dn, fn in os.walk(self.gd):
                for n in fn:
                    st = os.lstat(os.path.join(dp, n))
                    out[os.path.join(dp, n)] = (st.st_size, st.st_mtime)
            return out
        before = snapshot()
        detectors.annotate(self.result)
        self.assertEqual(snapshot(), before)



BAZEL_BASE_KEYS = {"path", "workspace", "workspace_state", "state", "server_pid", "client_pid",
                   "install_base", "last_used", "age_days", "size", "size_estimated", "root"}
CACHE_STAT_KEYS = {"path", "kind", "entries", "size", "freeable", "old_entries", "old_size",
                   "old_estimated", "estimated", "sampled", "max_age_days", "oldest", "newest"}


class BazelDetectorTest(unittest.TestCase):
    """detectors.bazel_annotate on a fake output_user_root (CONTRACT "Iteration 3 - Bazel reclaim")."""

    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="librarylens-bzltest-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.caches = os.path.join(self.tmp, "Caches")
        self.ur = os.path.join(self.caches, "MonorepoBazel")
        os.makedirs(self.ur)
        self.wsdir = os.path.join(self.tmp, "ws")
        self.live = os.path.join(self.wsdir, "live")
        os.makedirs(self.live)
        os.makedirs(os.path.join(self.wsdir, "keep"))   # so "gone" reads as missing, not unmounted
        self.gone = os.path.join(self.wsdir, "gone")
        self.install = make_install_base(self.ur, MD5[3], age_days=90)
        self.spare = make_install_base(self.ur, "f" * 32, age_days=90)
        self.dead = make_output_base(self.ur, MD5[0], workspace=self.gone, install=self.install,
                                     age_days=90)
        self.active = make_output_base(self.ur, MD5[1], workspace=self.live, age_days=5)
        self.stale = make_output_base(self.ur, MD5[2], workspace=self.live, age_days=90)
        self.v1 = make_repo_cache(self.ur, old=2, young=3, old_days=90, young_days=20)
        self.disk_cache = make_disk_cache(os.path.join(self.caches, "monorepo-bazel-cache"), gc=True)
        self.result = self.build_result()
        p = mock.patch.object(actions, "bazel_servers", return_value=[])
        self.servers = p.start()
        self.addCleanup(p.stop)

    def build_result(self) -> dict:
        """A scan tree holding some of the Bazel directories; the rest must be found on disk."""
        cache = os.path.join(self.ur, "cache")
        mono = node(self.ur, 900000, [
            node(self.dead, 1110000),
            node(self.active, 2220000),
            node(os.path.join(self.ur, "install"), 44000, [node(self.install, 44000)]),
            node(cache, 55000, [node(os.path.join(cache, "repos"), 55000, [node(self.v1, 55000)])]),
        ])
        root = node(self.caches, 3000000, [mono, node(self.disk_cache, 33000)],
                    label="Caches", category="dev_cache", nested_in=None)
        return {"home": self.home, "roots": [root], "special": []}

    def test_bazel_shape_and_node_kinds(self) -> None:
        detectors.annotate(self.result)
        self.assertNotIn("bazel_error", self.result)
        self.assertEqual(len(self.result["bazel"]), 1)
        e = self.result["bazel"][0]
        self.assertEqual(e["path"], self.ur)
        self.assertEqual(e["root"], "Caches")
        self.assertEqual(e["size"], 900000)
        self.assertFalse(e["size_estimated"])
        self.assertEqual(e["servers"], [])

        # output bases: biggest first, each one a BazelBase plus its actions
        self.assertEqual([b["path"] for b in e["output_bases"]], [self.active, self.dead, self.stale])
        self.assertEqual([b["state"] for b in e["output_bases"]], ["active", "dead", "stale"])
        active, dead, stale = e["output_bases"]
        self.assertTrue(BAZEL_BASE_KEYS <= set(dead), BAZEL_BASE_KEYS - set(dead))
        self.assertEqual((dead["workspace"], dead["workspace_state"]), (self.gone, "missing"))
        self.assertEqual(dead["install_base"], self.install)
        self.assertEqual(dead["root"], self.ur)
        self.assertEqual(dead["age_days"], 90)
        self.assertEqual(dead["size"], 1110000)
        self.assertFalse(dead["size_estimated"])
        self.assertEqual([a["id"] for a in dead["actions"]], ["bazel_delete_output_base"])
        self.assertIsNone(dead["actions"][0]["blocked"])
        self.assertEqual(dead["actions"][0]["frees"], 1110000)
        self.assertEqual(active["actions"], [])        # an active base is never offered for deletion

        n = find(self.result, self.dead)
        self.assertEqual(n["kind"], "bazel_output_base")
        self.assertEqual(n["details"]["state"], "dead")
        self.assertEqual([a["id"] for a in n["actions"]], ["bazel_delete_output_base"])
        a = find(self.result, self.active)
        self.assertEqual(a["kind"], "bazel_output_base")
        self.assertNotIn("actions", a)

        # install bases
        ibs = {b["path"]: b for b in e["install_bases"]}
        self.assertEqual(set(ibs), {self.install, self.spare})
        self.assertEqual(ibs[self.install]["used_by"], [self.dead])
        self.assertTrue(ibs[self.install]["in_use"])
        self.assertEqual(ibs[self.install]["size"], 44000)
        self.assertIn("still use", ibs[self.install]["actions"][0]["blocked"])
        self.assertFalse(ibs[self.spare]["in_use"])
        self.assertIsNone(ibs[self.spare]["actions"][0]["blocked"])
        self.assertEqual(find(self.result, self.install)["kind"], "bazel_install_base")

        # repository cache
        rc = e["repo_cache"]
        self.assertEqual((rc["path"], rc["root"]), (self.v1, self.ur))
        self.assertFalse(rc["size_estimated"])
        for key, sub in (("downloads", "content_addressable"), ("contents", "contents")):
            st = rc[key]
            self.assertTrue(CACHE_STAT_KEYS <= set(st), CACHE_STAT_KEYS - set(st))
            self.assertEqual(st["path"], os.path.join(self.v1, sub))
            self.assertEqual((st["entries"], st["old_entries"]), (5, 2))
            self.assertFalse(st["old_estimated"])
        ids = {x["id"]: x for x in rc["actions"]}
        self.assertEqual(set(ids), {"bazel_prune_repo_cache", "bazel_prune_repo_contents"})
        self.assertEqual(ids["bazel_prune_repo_cache"]["frees"], rc["downloads"]["old_size"])
        self.assertEqual(ids["bazel_prune_repo_contents"]["path"], os.path.join(self.v1, "contents"))
        self.assertEqual(find(self.result, self.v1)["kind"], "bazel_repo_cache")

        # the disk cache beside the output_user_root is read-only and listed with it
        self.assertEqual([d["path"] for d in e["disk_caches"]], [self.disk_cache])
        dc = e["disk_caches"][0]
        self.assertEqual((dc["root"], dc["gc"], dc["size"]), (self.ur, True, 33000))
        dn = find(self.result, self.disk_cache)
        self.assertEqual(dn["kind"], "bazel_disk_cache")
        self.assertNotIn("actions", dn)

        # the output_user_root itself
        r = find(self.result, self.ur)
        self.assertEqual(r["kind"], "bazel_root")
        self.assertNotIn("actions", r)
        self.assertEqual(r["details"]["output_bases"], 3)
        self.assertEqual(r["details"]["install_bases"], 2)
        self.assertEqual((r["details"]["dead"], r["details"]["stale"], r["details"]["running"]),
                         (1, 1, 0))

        expected = (1110000 + stale["size"] + ibs[self.spare]["size"]
                    + rc["downloads"]["old_size"] + rc["contents"]["old_size"])
        self.assertEqual(e["reclaimable"], expected)
        self.assertEqual(e["reclaimable_estimated"], 0)
        self.assertEqual(r["details"]["reclaimable"], expected)

    def test_size_from_the_tree_or_from_a_bounded_walk(self) -> None:
        detectors.annotate(self.result)
        bases = {b["path"]: b for b in self.result["bazel"][0]["output_bases"]}
        # in the tree: the scanner's number, whatever the disk says
        self.assertEqual(bases[self.dead]["size"], 1110000)
        self.assertFalse(bases[self.dead]["size_estimated"])
        # not in the tree: measured here
        self.assertEqual(bases[self.stale]["size"], actions.measure_tree(self.stale)["size"])
        self.assertGreater(bases[self.stale]["size"], 0)
        self.assertFalse(bases[self.stale]["size_estimated"])

    def test_budget_exhausted_degrades_to_estimates(self) -> None:
        idx = detectors._index(self.result)
        detectors.bazel_annotate(self.result, idx, time.time(), budget_s=-1)
        e = self.result["bazel"][0]
        bases = {b["path"]: b for b in e["output_bases"]}
        self.assertIsNone(e["repo_cache"])                      # no time left to read the cache
        self.assertTrue(bases[self.stale]["size_estimated"])
        self.assertEqual(bases[self.stale]["size"], 0)
        self.assertEqual(bases[self.dead]["size"], 1110000)     # from the tree: no walk needed
        self.assertFalse(bases[self.dead]["size_estimated"])

    def test_running_server_blocks_every_base(self) -> None:
        server = {"pid": 77, "output_base": self.active, "install_base": self.install,
                  "output_user_root": self.ur, "workspace": self.live, "cmd": "java -jar A-server.jar"}
        self.servers.return_value = [server]
        detectors.annotate(self.result)
        e = self.result["bazel"][0]
        self.assertEqual(e["servers"], [{"pid": 77, "output_base": self.active, "workspace": self.live}])
        bases = {b["path"]: b for b in e["output_bases"]}
        self.assertEqual(bases[self.active]["state"], "running")
        self.assertEqual(bases[self.active]["server_pid"], 77)
        self.assertIn("77", bases[self.active]["actions"][0]["blocked"])
        self.assertEqual(find(self.result, self.ur)["details"]["running"], 1)
        self.assertIn("77", {b["path"]: b for b in e["install_bases"]}[self.install]["actions"][0]
                      ["blocked"])

        # ps failed: nothing may be deleted until we can rule a server out
        self.servers.return_value = None
        detectors.annotate(self.result)
        e = self.result["bazel"][0]
        self.assertEqual(e["servers"], [])
        for b in e["output_bases"]:
            self.assertEqual(b["state"], "running", b["path"])
            self.assertIn("could not list processes", b["actions"][0]["blocked"])
        self.assertEqual(e["reclaimable"], e["repo_cache"]["actions"][0]["frees"]
                         + e["repo_cache"]["actions"][1]["frees"])

    def test_discovery_from_an_md5_node_and_a_bazel_scan_root(self) -> None:
        dev = os.path.join(self.tmp, "dev")
        plain = os.path.join(dev, "buildroot")          # nothing in the name says Bazel
        shared = os.path.join(dev, "shared-build-root")
        os.makedirs(plain)
        os.makedirs(shared)
        b1 = make_output_base(plain, MD5[0], workspace=self.gone, age_days=90)
        b2 = make_output_base(shared, MD5[1], workspace=self.gone, age_days=90)
        tree = node(dev, 10, [node(b1, 5)])             # only the md5 child is in the tree
        root = node(shared, 7, [], label="Bazel", category="bazel", nested_in=None)
        result = {"home": self.home, "roots": [tree, root], "special": []}
        detectors.annotate(result)
        self.assertEqual(sorted(x["path"] for x in result["bazel"]), sorted([plain, shared]))
        by_path = {x["path"]: x for x in result["bazel"]}
        self.assertEqual([b["path"] for b in by_path[plain]["output_bases"]], [b1])
        self.assertEqual([b["path"] for b in by_path[shared]["output_bases"]], [b2])
        self.assertEqual(by_path[shared]["root"], "Bazel")
        self.assertEqual(find(result, b1)["kind"], "bazel_output_base")
        self.assertEqual(find(result, shared)["kind"], "bazel_root")
        # a directory that only holds hash-named children is not an output_user_root
        self.assertNotIn(os.path.join(self.ur, "install"), by_path)

    def test_reannotate_drops_a_deleted_output_base(self) -> None:
        detectors.annotate(self.result)
        shutil.rmtree(self.dead)
        detectors.annotate(self.result)
        e = self.result["bazel"][0]
        self.assertEqual([b["path"] for b in e["output_bases"]], [self.active, self.stale])
        self.assertNotIn("kind", find(self.result, self.dead))
        self.assertEqual(find(self.result, self.ur)["details"]["dead"], 0)
        ibs = {b["path"]: b for b in e["install_bases"]}
        self.assertEqual(ibs[self.install]["used_by"], [])
        self.assertIsNone(ibs[self.install]["actions"][0]["blocked"])

    def test_bazel_failure_never_costs_the_rest_of_the_annotation(self) -> None:
        self.servers.side_effect = RuntimeError("boom")
        detectors.annotate(self.result)
        self.assertEqual(self.result["bazel"], [])
        self.assertEqual(self.result["bazel_error"], "RuntimeError: boom")
        self.assertEqual(self.result["git_repos"], [])
        self.assertIn("projects", self.result)
        self.assertIsInstance(self.result["detect_duration_s"], float)

    def test_annotate_never_writes_to_the_bazel_directories(self) -> None:
        def snapshot():
            out = {}
            for dirpath, dirnames, filenames in os.walk(self.caches):
                for n in dirnames + filenames:
                    p = os.path.join(dirpath, n)
                    st = os.lstat(p)
                    out[p] = (st.st_size, st.st_mtime)
            return out
        before = snapshot()
        detectors.annotate(self.result)
        self.assertEqual(snapshot(), before)


if __name__ == "__main__":
    unittest.main()
