# LibraryLens — module contract

Local disk-usage viewer for `~/Library`, dev caches, Bazel output and Docker.
Python 3.9 (system `/usr/bin/python3`), **standard library only**. Every module starts with
`from __future__ import annotations`. No `match`, no runtime `X | Y` unions.

Run: `python3 -m librarylens serve` (browser UI) or `python3 -m librarylens scan --top 30` (CLI).
Run from `~/PycharmProjects/LibraryLens` (the package lives in `librarylens/`).

## Layout / ownership

| File | Owner | Purpose |
|---|---|---|
| `__init__.py`, `__main__.py`, `CONTRACT.md` | lead | CLI entry, wiring |
| `scanner.py` | agent: scanner | roots + filesystem walk + scan cache |
| `resolver.py`, `known_apps.json` | agent: resolver | folder -> app attribution |
| `insights.py` | agent: insights | flags, safety, reclaimable summary |
| `server.py`, `trash.py`, `static/index.html` | agent: ui | HTTP API, Move to Trash, browser UI |

Modules must not import each other except as listed below:
- `server.py` imports `scanner`, `resolver`, `insights`, `trash`.
- `__main__.py` imports everything.
- `scanner`, `resolver`, `insights`, `trash` import nothing from the package (pure, testable in isolation).

## Data model (plain JSON-serialisable dicts)

### Node — one folder (or a single big file) in the tree
```python
{
  "path": "/Users/x/Library/Caches/JetBrains",   # absolute, not symlink-resolved
  "name": "JetBrains",
  "size": 164089036800,      # int bytes, ALLOCATED on disk: sum(st_blocks*512), hard links counted once
  "files": 123456,           # int, number of regular files in subtree
  "mtime": 1761820000.0,     # float epoch, NEWEST mtime of any file/dir in subtree
  "is_dir": True,
  "error": None,             # None | "permission" | "<short message>"; partial sizes still reported
  "children": [Node, ...],   # sorted by size desc; present down to max_depth, else []
  # --- added by resolver.annotate (only on nodes it can attribute; may be absent) ---
  "app": AppInfo | None,
  # --- added by insights.annotate (on every node) ---
  "flags": ["orphaned" | "old_version" | "stale" | "regenerable", ...],
  "safety": "safe" | "caution" | "danger",
  "reason": "human readable one-liner explaining flags/safety",
  "content_type": "cache" | "log" | "config" | "plugin" | "distro",   # insights; absent when unknown
}
```
Children smaller than `min_size` (default 1 MiB) are collapsed into one synthetic child
`{"name": "(N smaller items)", "path": <parent path>, "is_dir": False, "synthetic": True, ...}`.

### Root — a top-level scanned location (a Node plus these keys)
```python
{ **Node, "label": "Caches", "category": <Category>, "nested_in": None | "<label of containing root>" }
```
`Category` is one of:
`"cache" | "app_support" | "container" | "group_container" | "logs" | "dev_cache" | "bazel" | "docker" | "other"`.
`nested_in` is set when the root lies inside another root (e.g. Docker inside Containers); totals must
skip nested roots to avoid double counting.

### ScanResult
```python
{ "scanned_at": 1761820000.0, "duration_s": 42.1, "home": "/Users/x",
  "roots": [Root, ...],
  "summary": {...}   # filled by insights.annotate, see below
}
```

### AppInfo
```python
{ "name": "Slack",                     # display name
  "bundle_id": "com.tinyspeck.slackmacgap" | None,
  "app_path": "/Applications/Slack.app" | None,
  "installed": True,                   # app (or CLI tool) is present on this machine
  "running": False,                    # a matching process is running right now
  "version": "2026.3" | None,          # for versioned folders like IntelliJIdea2026.3
  "installed_versions": ["2027.1"],    # for versioned products, versions actually installed
  "kind": "app" | "cli" | "system",    # system = Apple/macOS component
  "source": "bundle_id" | "container_plist" | "name_match" | "known" | "jetbrains",
}
```

## Module APIs

### scanner.py
```python
def default_roots() -> list[dict]          # [{"label","path","category"}], only existing paths
def scan_path(path: str, max_depth: int = 3, min_size: int = 1 << 20) -> dict   # Node
def scan_all(roots: list[dict] | None = None, max_depth: int = 3, workers: int = 8,
             progress: Callable[[str], None] | None = None) -> dict              # ScanResult (no summary yet)
def save_cache(result: dict) -> None       # ~/.librarylens/scan.json (atomic, owner-only, thread-safe)
def load_cache() -> dict | None
def find_node(result: dict, path: str) -> dict | None
```

### resolver.py
```python
def annotate(result: dict) -> None   # mutates in place: sets node["app"] on attributable nodes
def resolve(path: str, category: str) -> dict | None   # AppInfo for one folder
```

### insights.py
```python
def annotate(result: dict, stale_days: int = 90, now: float | None = None) -> None
    # sets flags/safety/reason on every node and result["summary"]:
    # {"total": int, "reclaimable": int, "by_flag": {"orphaned": int, ...},
    #  "by_category": {"cache": int, ...}, "top_candidates": [ {"path","size","flags","reason"} x 20 ]}
```

### trash.py
```python
def move_to_trash(path: str, allowed_roots: list[str]) -> dict   # {"ok": bool, "error": str | None}
def reveal_in_finder(path: str) -> None
```

### server.py
```python
def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None
```
(Iteration 2+: `server.py` also imports `pipeline`, `actions` and `disk`, all lazily through
`App.mod(name)`, which is what lets tests inject stubs with `App(modules={...})`.)

The browser API also exposes:
```text
GET /api/history
  -> {"scan": {"previous": Snapshot | null, "current": Snapshot | null},
      "actions": [ActionLogEntry, ...], "error": str | null}
```
`Snapshot` contains `scanned_at`, `duration_s`, `total`, `reclaimable`, and compact `roots`,
`git_repos`, and `top_candidates` arrays. Action entries are the original JSON objects from
`actions.log`, newest first, limited to 100 entries and the last 1 MiB of the log. `error` reports
scan-history persistence/read failures; an unreadable or malformed action log returns HTTP 500.

`serve()` persists scan comparisons in `~/.librarylens/scan-history.json` using an atomic replace.
The file contains `{"version": 1, "previous": Snapshot | null, "current": Snapshot | null}`;
successful full and partial scans update it with the complete resulting scan, while cancelled or
failed scans do not. Existing caches establish a baseline when no history file exists.

---

# Iteration 2 — whole disk, detectors, git cleanup

Goal: account for the WHOLE Data volume (~956 GB), not just ~/Library. Explain where every GB is,
find garbage outside app folders (git leftovers, build outputs, VMs), and offer safe actions beyond
Move to Trash (first: git cleanup). **No admin/sudo, ever**: unreadable places (other users' homes,
parts of /private/var) are reported as "unaccounted", never escalated.

Real findings that motivated this (use them as test expectations):
- `~/IdeaProjects/ultimate/.git` = 394 GB: 73 leftover `objects/pack/tmp_pack_*` files from failed
  fetches (177 GB, `git count-objects -v` "garbage"), 53 real packs (209 GB, several duplicate ~8.3 GB
  packs), 7 prunable worktrees. `ultimate/out` 23.6 GB build output.
- `~/Parallels/Windows 11.pvm` 116 GB VM; `~/Documents/PHOTO` 84 GB personal photos.
- APFS container 987.7 GB used: Data 956 GB, System 13.3, Preboot 11.5, Recovery 1.9, "Nix Store" 3.8;
  OS-update local snapshots exist.

## Ownership (iteration 2)

| File | Owner |
|---|---|
| `pipeline.py`, `__main__.py`, `CONTRACT.md` | lead |
| `scanner.py` (v2) | agent B |
| `disk.py` (new), `insights.py` (v2), `resolver.py`/`known_apps.json` (small additions) | agent A |
| `detectors.py` (new), `actions.py` (new) | agent C |
| `server.py`, `trash.py`, `static/index.html` (v2) | agent D |

New import rules: `server.py` imports `pipeline`, `scanner`, `insights`, `actions`, `trash`, `disk`,
`resolver` (to re-check running apps before a trash).
`pipeline.py` imports scanner, disk, resolver, detectors, insights. `disk`, `detectors`, `actions` import
nothing from the package. Keep existing tests passing (update them if a contract change requires it).

## Pipeline (lead, `pipeline.py`)
```python
def run(prev: dict | None = None, only: list[str] | None = None, max_depth: int = 3,
        progress: Callable[[str], None] | None = None,
        cancel: threading.Event | None = None) -> dict
# scanner.scan_all(only=only, prev=prev, ...) -> disk.overview() -> resolver.annotate
# -> detectors.annotate -> insights.annotate -> scanner.save_cache ; returns the result.
# Phase names reported through progress as "phase:<name>" strings before each step.
```

## Roots v2 (scanner)
`default_roots()` keeps all iteration-1 roots and adds:

| label | path | category | exclude |
|---|---|---|---|
| Home | `~` | home | every other root inside `~` (e.g. `~/Library`, `~/.gradle`, `~/go/pkg`, ...) |
| Library (other) | `~/Library` | library_other | the 5 Library roots (Caches, Application Support, Containers, Group Containers, Logs) |
| Applications | `/Applications` | applications | |
| System Library | `/Library` | system | |
| /opt | `/opt` | dev_cache | |
| /usr/local | `/usr/local` | dev_cache | |
| Shared | `/Users/Shared` | other | |
| Swap & sleepimage | `/private/var/vm` | system | |
| /private/var/tmp | `/private/var/tmp` | other | Bazel output root |

New Root key `"exclude": [paths]`: the walk skips those paths. In their place the parent gets a stub
child `{"name", "path", "size": 0, "files": 0, "is_dir": True, "children": [], "link_root": "<label>"}`
so the UI can show "scanned separately → <label>". Excluded subtrees are NOT counted in this root, so
no double counting. `nested_in` is computed only from containing roots that do NOT exclude the path
(e.g. Docker stays nested in Containers; `~/.gradle` is excluded from Home, so `nested_in` is None).
Category list grows: `home`, `library_other`, `applications`, `system` (plus iteration-1 ones).

Note: `~` contains `~/Library` which is excluded from Home, while `Library (other)` covers `~/Library`
minus its 5 roots. Totals: sum of non-nested roots.

## Scanner v2 additions
```python
def scan_all(roots=None, max_depth=3, workers=8, progress=None, min_size=1<<20,
             only: list[str] | None = None,      # labels to rescan; others copied from prev
             prev: dict | None = None,
             cancel: threading.Event | None = None,   # set -> stop ASAP, raise scanner.Cancelled
             big_file_min: int = 500 * 10**6, big_files_limit: int = 200) -> dict
```
- Each Root gets `"scanned_at"` and `"duration_s"` (per-root rescan merges into `prev`).
- Each walked non-nested Root gets `"shared_hardlinks"`: how many hard-linked files it counted that also
  have links in another root. A partial rescan treats those as already counted (the inodes are kept in
  memory per process), or rescans that root too when they are not known (e.g. `prev` from the cache,
  or `scanner.forget_shared_links(path)` was called because a trash changed the root's tree).
- A Root whose path contains a symlink gets `"real"` (its path with symlinks resolved), which is where it
  appears in other roots' trees. A root that is itself a symlink to a folder on the same volume is
  walked through the link (its node paths keep the link); other symlinks are never followed.
- `result["big_files"]`: up to `big_files_limit` largest regular files ≥ `big_file_min` across all roots,
  sorted desc: `{"path","size","mtime","root": label}` (collected during the walk, heap-based).
- `result["special"]`: special directories found at ANY depth (outermost match only, i.e. don't record
  `node_modules` inside `node_modules`), each `{"path","kind","size","files","mtime","root": label}`
  with exact subtree size:
  - `git_dir`: a directory named `.git` (or a bare repo: dir containing `HEAD`, `objects/`, `refs/`).
  - `build_output`: `node_modules`, `target` (if sibling `pom.xml`/`Cargo.toml`/`build.sbt`), `build`
    (if sibling `build.gradle*`/`CMakeLists.txt`/`package.json`), `out` (if sibling `.idea`, `.git`,
    `build.gradle*`, `BUILD.bazel`/`WORKSPACE`/`MODULE.bazel`, or `*.iml`), `.gradle` (project-level,
    not `~/.gradle`), `__pycache__` (skip — too many; don't record), `.venv`/`venv` (has `pyvenv.cfg`),
    `cmake-build-*`, `DerivedData`, `.next`, `.nuxt`, `dist` (if sibling `package.json`), `.tox`, `.pytest_cache`? (skip small), `bazel-out` is a symlink → skip (Bazel output already a root).
  - `vm`: bundles/dirs/files ending `.pvm`, `.utm`, `.vmwarevm`, `.vbox`-dir, Docker.raw is NOT (Docker root).
  - `disk_image`: files `*.iso`, `*.dmg`, `*.img`, `*.vmdk`, `*.qcow2` ≥ 100 MB.
  - `photos_library`: `*.photoslibrary`; `ios_backup`: `~/Library/Application Support/MobileSync/Backup/*`.
- Performance target: whole scan of ~1 TB / several million files in ≤ ~5 min; progress throttled;
  cancel honoured within ~1 s.

## Disk overview (agent A, `disk.py`)
```python
def overview() -> dict
# {"container": {"size","used","free"}, "data_volume": {"name","used"},
#  "volumes": [{"name","role","used"}],          # from `diskutil apfs list -plist`
#  "snapshots": [{"name","kind": "os_update"|"time_machine"|"other"}],  # `tmutil listlocalsnapshots /`
#  "purgeable": int | None,                       # important-usage free minus free, if obtainable w/o admin
#  "users": [{"name","home","readable": bool}],   # /Users/* other than Shared
#  "collected_at": float}
```
No admin. Must not hang: subprocess timeouts ≤ 10 s, every field optional on failure.

## Detectors (agent C, `detectors.py`)
```python
def annotate(result: dict) -> None
```
Sets on nodes (tree nodes at the matching path, if present) and builds `result["projects"]`/`result["git_repos"]`:
- `node["kind"]`: `"git_repo" | "git_dir" | "build_output" | "vm" | "disk_image" | "user_data" |
  "photos_library" | "ios_backup" | "downloads" | "project"`; inherited by insights for safety.
  `user_data` = `~/Documents`, `~/Pictures`, `~/Movies`, `~/Music`, `~/Desktop`, `~/Library/Mobile Documents`
  (iCloud Drive), `~/Library/Mail`, `~/Library/Messages`. `downloads` = `~/Downloads`. `project` = repo
  work tree (parent of a `git_dir`).
- `node["details"]`: kind-specific dict, e.g. git: `{"repo","pack_size","packs","largest_pack",
  "promisor_packs","partial_clone": bool,"promisor_overdue": bool,
  "loose_size","loose_count","garbage_size","garbage_files": [names],"prunable_worktrees": [paths],
  "unreachable_worktrees": [paths],"worktrees": n,"gc_running": bool,"fetch_running": bool,"last_commit": epoch|None}` (read the
  filesystem directly: list `objects/pack`, `worktrees/*/gitdir` targets missing → prunable,
  unless only out of reach (unmounted `/Volumes` drive, unreadable) → unreachable;
  `gc.pid`/`*.lock` → running; use `git` CLI only with timeouts, `-C`, never mutating);
  vm: `{"vm_name","last_used","snapshots": n}`; build_output: `{"project","project_mtime"}`.
- `node["actions"]`: list of available actions (see below), only for kinds that have them.
- `result["git_repos"]`: list of the git `details` dicts (+ `"path"` of the work tree, `"size"` of .git).
- Build-output-looking folders of installed software (dev_cache roots `/opt`, `/usr/local`, app data,
  hidden home folders, `*.app` bundles) get no kind and no project; their `special` entry gets
  `"installed": true` and is left out of `summary["by_kind"]`.
Must be fast (< 5 s total; filesystem reads only on special dirs, not the whole tree).

## Actions (agent C, `actions.py`) — allow-listed operations besides Move to Trash
Action descriptor on a node:
`{"id": "git_delete_temp_packs", "label": "Delete 73 leftover fetch temp files", "frees": int,
  "safety": "safe"|"caution", "blocked": None | "reason", "background": bool, "confirm": "text"}`
```python
def available(node: dict) -> list[dict]          # used by detectors to fill node["actions"]
def run(action_id: str, path: str, allowed_roots: list[str],
        on_output: Callable[[str], None] | None = None) -> dict
# {"ok","error","freed","details"}; re-validates EVERYTHING at run time; logs to ~/.librarylens/actions.log
```
Actions:
- `git_delete_temp_packs` — permanently delete `objects/pack/tmp_pack_*`, `tmp_idx_*`, `.tmp-*-pack*`
  ONLY if: path is a git dir inside allowed roots; file name matches strictly; file mtime older than
  10 min; file not open by any process (`lsof -t -- file...`, timeout); no `git fetch`/`index-pack`/
  `gc`/`repack` process with this repo (check `gc.pid` and `ps` + `lsof -t +D objects/pack`… keep it
  bounded). These files are never referenced by git, so deletion is safe; Trash would not free space.
- `git_worktree_prune` — `git -C <worktree> worktree prune -v`; blocked if any worktree is unreachable
  (git would prune it too).
- `git_gc` — background `git -C <worktree> gc` with streamed progress; blocked if gc/fetch running or
  free space < largest pack × 1.2 (message says how much is needed and suggests deleting temp packs first).
  In a partial clone (`promisor_overdue`) the confirm text also says how many promisor packs it merges.
- `git_maintenance_off`? no. `docker_prune`? not now. Keep the list to the three above.

## Insights v2 (agent A)
- Kind-aware safety (node kind inherited down the tree): `user_data`/`photos_library`/`ios_backup` →
  caution, never candidates ("personal data — move to an external drive instead");
  `vm` → caution, candidate only if `last_used` older than stale_days; `disk_image` in Downloads → safe
  candidate if stale; `build_output` → safe + `regenerable`, candidate if project mtime older than
  stale_days (else not, "project is active"), except in installed software (`installed`/app-data
  categories, hidden home folders, `*.app` bundles), where the category rules apply; `git_dir` → danger for trash (use the git actions);
  `applications`/`system` categories → danger.
- A `git_dir` with `promisor_overdue` (a partial clone with at least `actions.PROMISOR_PACK_LIMIT` = 50
  promisor packs, git's own `gc.autoPackLimit` default) gets the clause
  "N promisor packs (every lookup of a missing object walks them all)" and, instead of the usual
  "best unblocked action" note, `GIT_PROMISOR_NOTE`, which points at `git gc`: here the cost is the
  pack count (any missing object makes git enumerate every object in all of them), not the bytes a
  bigger action would free.
- Actions count toward reclaimable: `summary["actions_reclaimable"]` = sum of `frees` of unblocked
  actions; `summary["reclaimable"]` includes it (no overlap with trash candidates: a git_dir is never a
  trash candidate). `top_candidates` entries may carry `"action": {...}` instead of being trash items.
- `summary["by_kind"]`: bytes per detector kind (maximal nodes).

## Content types (insights)
`node["content_type"]` says what a folder holds, like jbdu's types: `cache`, `log`, `config` (settings),
`plugin` (plugins/extensions), `distro` (installed toolchain, JDK or IDE). Set on every node where known
and inherited down the tree; the nearest rule wins (tables at the top of `insights.py`):
1. path suffixes (`PATH_CONTENT`): Toolbox `apps`, `~/Library/Java/JavaVirtualMachines`, `.jdks`,
   `.rustup/toolchains`, `.nvm/versions`, `.pyenv/versions`, ... → `distro`; `~/.config` → `config`;
2. a root (also a nested root reached through its parent) takes its category's type: `cache`/`dev_cache`/
   `bazel` → `cache`, `logs` → `log`;
3. inside `plugin`/`distro` the type never changes (folder names inside installed software mean nothing);
4. folder names (`NAME_CONTENT`: `Cache`, `CachedData`, `logs`, `Crashpad`, `options`, `Preferences`,
   `plugins`, `extensions`, ...) and versioned IDE config folders (`Application Support/JetBrains/
   IntelliJIdea2026.3`) → only in app data (Application Support, containers, `~/Library`, hidden home
   folders except credentials and the Trash), never in caches, user content, installed software,
   `node_modules` or `*.app` bundles.

Effects: a `cache`/`log` folder inside app data is rated with the `cache`/`logs` category rules (safe,
`regenerable`, "Cache of X"; still bumped when the app runs; macOS components stay danger).
`config`/`plugin`/`distro` are never `regenerable` and at least caution; `distro` says to remove it with
the tool that installed it. `summary["by_content_type"]`: bytes per type, exclusive (a plugins folder
inside an IDE config folder counts as `plugin` only; nested roots once), in `CONTENT_TYPES` order.
`top_candidates` entries carry `"content_type"`.
- `summary["unaccounted"]` = `disk.data_volume.used − summary.total` (≥ 0) when `result["disk"]` exists,
  plus `summary["disk_segments"]`: ordered list for the stacked bar:
  `[{"key","label","size"}]` — System volumes (non-Data APFS volumes), then by category groups
  (Library, Home/projects, VMs, Personal, Dev caches & Bazel, Docker, Applications & system, Other),
  Unaccounted, Free. Sizes must sum to `container.size` (approximately; clamp at 0).

## Server/UI v2 (agent D)
- Scans run via `pipeline.run(...)`; `POST /api/scan {"only": [labels]?}`; `POST /api/scan/cancel`.
- `GET /api/disk` → live `disk.overview()`.
- `POST /api/action {"path","action","confirm": true}` → `actions.run(...)`; background actions become
  jobs: `GET /api/jobs` → `[{"id","action","path","state": running|done|failed,"output_tail","started_at"}]`.
  After success: rescan only the affected root (`only=[label]`) in the background. A partial scan gets a
  private copy of the result as `prev`; trashes made while a scan runs are replayed onto its result
  (roots whose walk overlapped the trash are rescanned), and the trash response lists any `"rescan"`.
  Trashing a folder that contains other roots moves them too: they are checked for running apps,
  counted in `freed` and dropped from the result.
- UI: new **Disk** tab (default) with the stacked bar from `summary.disk_segments` + volume/snapshot list
  + "unaccounted" explanation (other users' homes unreadable without admin, snapshots, purgeable);
  **Big files** tab (`result.big_files`, Reveal/Trash); **Git repos** tab (`result.git_repos` with sizes,
  garbage, packs, prunable worktrees, action buttons with confirm modals and live job output);
  kind badges in the folder table; per-root rescan button; cancel scan button; link stubs
  (`link_root`) navigate to the other root.

---

# Iteration 3 — Bazel reclaim

Goal: account for Bazel's disk use the way it is actually laid out, and offer safe cleanup of the parts
Bazel never cleans by itself. Measured on this machine (2026-11-20, ~107 GB of Bazel data):

| Place | Size | Cleaned by Bazel? |
|---|---|---|
| `~/Library/Caches/JetBrains/MonorepoBazel/<md5>` x 8 (output bases) | 35 GB | no |
| `…/MonorepoBazel/cache/repos/v1/content_addressable` (download cache) | 26 GB | **no GC at all** |
| `…/MonorepoBazel/cache/repos/v1/contents` (repo contents cache) | 13 GB | yes, `--repo_contents_cache_gc_max_age` (14d) |
| `…/MonorepoBazel/install/<md5>` x 4 (install bases) | 0.4 GB | yes, `--experimental_install_base_gc_max_age` (30d) |
| `~/Library/Caches/JetBrains/monorepo-bazel-cache` (disk cache) | 25 GB | yes, repo sets `gc_max_size=32G`, `gc_max_age=28d` |
| `/private/var/tmp/_bazel_<user>` (default root, unused since 2025-08) | 3.3 GB | no |

One output base belonged to a deleted workspace (`~/IdeaProjects/ultimate263`) and six to worktrees of
a Branch Deck pool: **one output base per workspace path** is what multiplies the cost.

Layout facts the code relies on (verified, Bazel 9.3.1-jb):
- An output base contains `DO_NOT_BUILD_HERE` (one line: the workspace path) and `README` whose first
  line is `WORKSPACE: <path>`; its `install` entry is a **symlink** to `<root>/install/<md5>`, and
  `external/` holds files **hard-linked** into the repo contents cache. Never follow symlinks here, and
  count only `st_nlink <= 1` files as freed.
- A server leaves `<base>/server/cmdline` + `jvm.out`, and `<base>/lock` with `pid=<n>` / `owner=client`.
  There is no `server.pid.txt` in this version, so liveness must come from `ps` (a server JVM has
  `--output_base=<path>` and `--install_base=<path>` on its command line); the `lock` pid is a second,
  cheap signal.
- Repo download cache entries are `content_addressable/<algo>/<hash>/file` (copies, `nlink == 1`);
  repo contents cache entries are `contents/<hash>/{<uuid>/,<uuid>.recorded_inputs}` (shared with
  `external/` by hard links, so deleting one never breaks a live output base).
- A disk cache directory has `ac/` and `cas/` children (and `gc/` once GC ran).

## Ownership (iteration 3)

| File | Owner |
|---|---|
| `actions.py` (bazel actions), `detectors.py` (bazel detection), `CONTRACT.md` | lead |
| `insights.py` (bazel kinds) | agent A |
| `server.py`, `static/index.html` | agent D |
| `__main__.py` (`bazel` subcommand) | lead |

No new modules and no new imports between modules: detection lives in `detectors.py` (which already
imports `actions`), the operations in `actions.py` (still importing nothing from the package).

## Detector kinds (detectors.py)

`node["kind"]` gains five Bazel kinds, each with `node["details"]`:

- `bazel_root` — an `output_user_root`: a directory with at least one output-base child, or with
  `install/<md5>` plus `cache/repos`. Details: `{"output_bases": n, "install_bases": n,
  "dead": n, "stale": n, "running": n, "reclaimable": int}`.
- `bazel_output_base` — a directory holding `DO_NOT_BUILD_HERE`. An `active` one (workspace there,
  recently used) gets **no** action descriptor at all; the other states get one, blocked or not.
  Details (= one `BazelBase`):
  ```python
  {"path": "/Users/x/Library/Caches/.../<md5>",
   "workspace": "/Users/x/proj",            # from DO_NOT_BUILD_HERE, else README "WORKSPACE:"
   "workspace_state": "exists" | "missing" | "out_of_reach" | "unknown",  # unknown: no marker content
   "state": "running" | "dead" | "stale" | "active" | "unreachable",
   "servers_unknown": bool,       # `ps` failed: treated as "running", i.e. nothing may be deleted
   "server_pid": int | None,      # bazel server JVM found in `ps` for this output base
   "client_pid": int | None,      # pid= from <base>/lock, if that process is alive
   "install_base": str | None,    # target of the `install` symlink
   "last_used": float | None,     # newest of: base mtime, lock, command.profile.gz, server/
   "age_days": int | None, "size": int, "size_estimated": bool, "root": "<output_user_root>"}
  ```
  `state`: `running` if a server/client is alive **or if `ps` failed** (`servers_unknown`, so a server
  cannot be ruled out); else `unreachable` if the workspace is out of reach or unknown;
  else `dead` if the workspace is gone; else `stale` if `last_used` is older than `BAZEL_STALE_DAYS`
  (30, parameter of `annotate`); else `active`.
- `bazel_install_base` — `<root>/install/<md5>`. Details: `{"path", "root", "in_use": bool, "used_by":
  [paths of output bases whose `install` symlink points here], "server_pid": int | None,
  "servers_unknown": bool, "last_used", "age_days", "size", "size_estimated"}`.
- `bazel_repo_cache` — `<root>/cache/repos/v1` (or `<root>/cache` when `repos/v1` is absent). Details:
  `{"path", "root", "size", "size_estimated", "downloads": CacheStats | None,
  "contents": CacheStats | None}` where
  ```python
  CacheStats = {"path", "kind", "entries": int,
                "size": int,          # total allocated bytes, EXTRAPOLATED from `sampled` entries
                "freeable": int,      # same, counting only st_nlink <= 1 bytes
                "old_entries": int, "old_size": int,   # EXACT unless old_estimated
                "old_estimated": bool, "estimated": bool, "sampled": int,
                "max_age_days": int, "oldest": float | None, "newest": float | None}
  ```
  `old_*` counts entries whose mtime is older than `max_age_days` (`BAZEL_CACHE_MAX_AGE_DAYS`, 60).
  Entry sizes are heavy-tailed (a sample of 200 of 26 576 repo-contents entries said 1.6 GB where the
  truth was 13.4 GB), so **every old entry is measured for real** and only the cosmetic `size` total is
  sampled. An action's `frees` therefore comes from `old_size`, and `frees_estimated` from
  `old_estimated` (set only when a deadline cut the exact pass short).
- `bazel_disk_cache` — a directory with `ac/` and `cas/`. Details: `{"path", "root": str | None,
  "gc": bool, "size", "size_estimated"}` (`gc`: a `gc/` subdirectory exists, i.e. Bazel's own GC has
  run). **Read-only: no action.**

`result["bazel"]`: one entry per `output_user_root`, biggest first:
```python
{"path", "root": "<scan root label>", "size": int, "size_estimated": bool,
 "output_bases": [BazelBase + {"actions": [...]}, ...],      # biggest first
 "install_bases": [...], "repo_cache": {...} | None, "disk_caches": [{"path","root","size","size_estimated","gc"}],
 "reclaimable": int,                    # exact frees of its unblocked actions
 "reclaimable_estimated": int,          # the estimated ones, kept apart (as insights does)
 "servers": [{"pid", "output_base", "workspace"}]}
```
Discovery must stay cheap (whole bazel pass ≤ ~2 s, budget-checked, never a full tree walk): candidates
are scan roots of category `bazel`, tree nodes whose name contains `bazel` (case-insensitive) or is
32 hex characters, and the parents of those; each candidate gets one `os.scandir`. Sizes come from the
scan tree when the node is there; otherwise from a bounded walk (`size_estimated: True`), and cache
statistics are sampled when a cache has more entries than the budget allows.

## Bazel actions (actions.py)

```python
BAZEL_ACTION_IDS = ("bazel_delete_output_base", "bazel_delete_install_base",
                    "bazel_prune_repo_cache", "bazel_prune_repo_contents")
ACTION_IDS = ("git_delete_temp_packs", "git_worktree_prune", "git_gc") + BAZEL_ACTION_IDS
BAZEL_MIN_AGE_S = 86400          # never delete anything used in the last 24 h
BAZEL_STALE_DAYS = 30            # output/install bases older than this may be deleted
BAZEL_CACHE_MAX_AGE_DAYS = 60    # repo cache entries older than this may be pruned
```
All four delete permanently and in the background (`"background": True`), because these are build
caches that Bazel regenerates and because a Trash entry would not free the space. Every one of them:
- re-validates the target at run time (`validate_bazel_*`), refusing symlinks, anything not strictly
  inside an allowed root, and anything that does not carry its marker file/structure;
- refuses while a Bazel server or client holds the target (`bazel_servers()` from `ps`, `<base>/lock`),
  re-checking during a long deletion and stopping if one appears;
- never follows a symlink while deleting and counts freed bytes only for `st_nlink <= 1`;
- appends one JSON line to `~/.librarylens/actions.log`.

```python
def run(action_id, path, allowed_roots, on_output=None, dry_run=False, max_age_days=None) -> dict
def preview(action_id, path, allowed_roots, on_output=None, max_age_days=None) -> dict
def validate_target(action_id, path, allowed_roots) -> (target, error)   # per-action validation
def measure_tree(path, limit=20000, deadline=None) -> {"size","unshared","files","newest","truncated"}
```
`max_age_days` (>= 7) overrides the cutoff of the two prune actions; the server does not pass it,
the CLI does.
The two repo-cache actions hang off the `bazel_repo_cache` node but their descriptor `path` is the
**subdirectory** they prune (`<cache>/content_addressable`, `<cache>/contents`), not the node path —
UI and CLI must post `action["path"]`, not the node's. Bazel items also often lie deeper than the
scan tree (`max_depth`), so they have no node at all: `server.App._descriptors` therefore falls back
to the descriptors in `result["bazel"]` (output bases, install bases, repo cache) after the node and
`git_repos` lookups. Without that fallback no Bazel action can be posted.

`dry_run=True` performs every check and every measurement but no deletion, and returns
`{"ok", "error", "freed": <would free>, "details": {"dry_run": True, "would_delete": [...], ...}}`.
It is logged with `"dry_run": true`. The git actions accept the flag too
(`git_gc` reports `"dry_run"` without running gc).

- `bazel_delete_output_base` — path = the output base. Blocked when a server/client is alive, when
  the workspace exists and `last_used` is newer than `BAZEL_STALE_DAYS`, when the workspace is out of
  reach, or when `last_used` is newer than `BAZEL_MIN_AGE_S`. `frees` = size of the base.
- `bazel_delete_install_base` — path = `install/<md5>`. Blocked when a running server uses it, when an
  existing output base's `install` symlink points at it, or when it is newer than `BAZEL_MIN_AGE_S`.
- `bazel_prune_repo_cache` — path = the repo cache dir (or its `content_addressable`). Deletes
  `content_addressable/<algo>/<hash>` entries older than `BAZEL_CACHE_MAX_AGE_DAYS`. Not blocked by a
  running server (entries are copies); the next build re-downloads what it needs.
- `bazel_prune_repo_contents` — path = the repo cache dir (or its `contents`). Deletes
  `contents/<hash>` entries older than `BAZEL_CACHE_MAX_AGE_DAYS`. Its `confirm` text says Bazel
  normally does this itself (`--repo_contents_cache_gc_max_age`, 14 d).

## Insights (agent A)

- `bazel_output_base`: `safe` + `regenerable`. Subject `Bazel output base for <workspace name>`, with
  the state as a clause (`workspace is gone`, `not used for N days`, `in use by a running Bazel server`).
  Not a trash candidate (`is_candidate` → False): deletion goes through the action, like git.
- `bazel_install_base`, `bazel_repo_cache`: `safe` + `regenerable`, not trash candidates.
- `bazel_disk_cache`: `safe`, not a candidate, note "Bazel trims this cache itself when
  `--experimental_disk_cache_gc_max_size` is set" (plus "GC has run" when `details["gc"]`).
- `bazel_root`: `caution`, note "clean individual output bases / caches inside it", not a candidate.
- Children of these kinds inherit the kind (nearest wins) and get "Part of …" subjects, never candidates.
- `summary["by_kind"]` gains the new kinds; their `frees` already flows into `actions_reclaimable`.

## Server / UI / CLI

- `POST /api/action` accepts `"preview": true` — runs `actions.preview(...)` synchronously (outside
  every lock: it walks files), creates no job and changes no state. `confirm` is not required, and a
  blocked descriptor may be previewed (seeing why is the point). Body:
  `{"ok","preview":true,"action","path","freed","details","error","label","confirm","safety",
  "background","frees","frees_estimated"}` plus `"blocked"` when the descriptor is blocked. A dry run
  that reports `ok:false` is still HTTP 200 (information, not a server error).
- UI: a **Bazel** tab from `result["bazel"]` — per output_user_root, a table of output bases (workspace,
  state badge, size, last used) with per-row actions, plus the repo cache, install bases and the
  (read-only) disk cache. Action buttons first show the preview, then ask for confirmation.
- CLI: `python3 -m librarylens bazel [--cached] [--apply] [--stale-days N] [--cache-age N]`.
  Without `--apply` it is a dry run and prints what would be deleted; `--apply` runs the unblocked
  actions in the same order and prints what each one freed.
# Docker Desktop (`dockerctl.py`)

Docker Desktop dies or hangs when its disk fills up (the Mac disk, so `Docker.raw` can't grow, or
`Docker.raw` reaching its limit). Then the engine socket stops answering and the `docker` CLI hangs.
`dockerctl` imports nothing from the package; `server` and `__main__` use it.

```python
def status(with_df: bool = True) -> dict      # live, never raises, ~3 s when the engine hangs
# {"installed","app_path","socket","state": "running"|"starting"|"unresponsive"|"stopped"|"not_installed",
#  "processes": int|None, "backend_age_s", "raw": {"path","allocated","max"}|None, "host_free",
#  "enospc_at": epoch|None,  # newest "no space left on device" in the engine log's tail
#  "df": {"images": {"count","size","dangling","dangling_count","unused","unused_count"},
#         "containers": {"count","running","stopped","stopped_size"}, "volumes": {"count","size"},
#         "build_cache": {"count","size","reclaimable"}} | None, "df_error",
#  "hints": [str], "actions": [descriptor], "collected_at"}
def run(action_id: str, on_output=None) -> dict    # {"ok","error","freed","details"}; never raises
ACTION_IDS = ("docker_restart", "docker_builder_prune", "docker_image_prune", "docker_image_prune_all",
              "docker_container_prune")
```
- Descriptors look like git action descriptors (`id`, `label`, `frees`, `frees_estimated`, `safety`,
  `blocked`, `background: True`, `confirm`). Prunes are blocked unless the engine answers.
- Engine calls go over the unix socket (`$DOCKER_HOST` `unix://`, `~/.docker/run/docker.sock`,
  `/var/run/docker.sock`): `GET /_ping` (3 s), `GET /system/df` (10 s), `POST /build/prune?all=1`,
  `/images/prune` (dangling, or `dangling=false` for all unused), `/containers/prune` (30 min).
  No volume pruning, ever.
- `docker_restart`: `docker desktop stop` (process group killed after 60 s), then SIGTERM, then SIGKILL
  to this user's processes whose command starts with `<Docker.app>/Contents/` (re-listed before each
  signal), then `open -a <Docker.app>`, then wait for `/_ping` (up to 4 min). A `ps` failure never
  counts as "stopped".
- `freed` = how much `Docker.raw` shrank on the Mac; `details["reclaimed"]` = the engine's
  `SpaceReclaimed` inside its disk.

Server: `GET /api/docker` (status, cached 5 s, plus `"job"`: the running Docker job or None) and
`POST /api/docker/action {"action","confirm": true}` (re-reads the status, refuses blocked or
unavailable actions and a second Docker job, runs it as a background job on `JOB_PATH`; after a
successful prune, the `docker` category roots are rescanned). Docker ids are not accepted by
`/api/action`. UI: **Docker** tab. CLI: `python3 -m librarylens docker [status|restart|prune-...] [-y]`.
