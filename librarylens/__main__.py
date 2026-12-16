"""CLI entry point: `python3 -m librarylens serve`, `scan`, `history`, `bazel` or `docker`."""

from __future__ import annotations

import argparse
import sys
import time


def human(n: int) -> str:
    """Decimal units, like Finder."""
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def full_scan(max_depth: int, quiet: bool) -> dict:
    """Run the whole pipeline (scan, disk overview, apps, detectors, insights) and save the cache."""
    from . import pipeline

    last = [0.0]
    phase = ["scan"]

    def progress(msg: str) -> None:
        if msg.startswith("phase:"):
            phase[0] = msg[6:]
            msg = ""
        now = time.time()
        if quiet or now - last[0] < 0.5:
            return
        last[0] = now
        sys.stderr.write(f"\r\033[K  [{phase[0]}] " + msg[-100:])
        sys.stderr.flush()

    result = pipeline.run(max_depth=max_depth, progress=progress)
    if not quiet:
        sys.stderr.write("\r\033[K")
    return result


def print_report(result: dict, top: int) -> None:
    s = result.get("summary", {})
    print(f"Scanned in {result.get('duration_s', 0):.0f}s   total {human(s.get('total', 0))}"
          f"   likely reclaimable {human(s.get('reclaimable', 0))}"
          f"   unaccounted {human(s.get('unaccounted', 0))}\n")

    segments = s.get("disk_segments") or []
    if segments:
        print("Disk:")
        for seg in segments:
            print(f"  {human(seg['size']):>10}  {seg['label']}")
        print()

    by_type = s.get("by_content_type") or {}
    if by_type:
        print("By content: " + ", ".join(f"{t} {human(v)}" for t, v in by_type.items()) + "\n")

    print("Roots:")
    for r in sorted(result["roots"], key=lambda r: -r["size"]):
        nested = f"  (inside {r['nested_in']})" if r.get("nested_in") else ""
        print(f"  {human(r['size']):>10}  {r['label']:<28} {r['path']}{nested}")

    print(f"\nTop {top} cleanup candidates:")
    for c in s.get("top_candidates", [])[:top]:
        app = c.get("app") or "?"
        print(f"  {human(c['size']):>10}  [{c['safety']:<7}] {app:<24} {c['path']}")
        print(f"  {'':>10}  {c['reason']}")

    repos = result.get("git_repos") or []
    if repos:
        print("\nGit repositories:")
        for g in repos[:10]:
            promisor = ((", promisor %d%s" % (g["promisor_packs"],
                                              " (not repacked)" if g.get("promisor_overdue") else ""))
                        if g.get("promisor_packs") else "")
            print(f"  {human(g.get('size', 0)):>10}  {g.get('path')}   packs {g.get('packs', '?')}"
                  f"{promisor}, garbage {human(g.get('garbage_size', 0))}, "
                  f"prunable worktrees {len(g.get('prunable_worktrees') or [])}")

    big = result.get("big_files") or []
    if big:
        print("\nBiggest files:")
        for f in big[:10]:
            print(f"  {human(f['size']):>10}  {f['path']}")


# --------------------------------------------------------------------------------------------------
# bazel subcommand
# --------------------------------------------------------------------------------------------------

_BAZEL_STATE_NOTE = {
    "dead": "workspace deleted",
    "stale": "unused",
    "active": "in use",
    "running": "Bazel server running",
    "unreachable": "workspace unreachable",
}


def _bazel_result(cached: bool, depth: int, quiet: bool, stale_days: int) -> dict:
    """Scan (or load the cache) and re-run the detectors with the requested staleness cutoff."""
    from . import detectors, scanner

    if cached:
        result = scanner.load_cache()
        if result is None:
            print("No cached scan yet; run without --cached.", file=sys.stderr)
            return {}
    else:
        result = full_scan(depth, quiet)
    detectors.annotate(result, bazel_stale_days=stale_days)
    return result


def _bazel_items(entry: dict) -> list:
    """(label, item dict) of everything inside one output_user_root that can carry actions."""
    items = [("output base %s" % (item.get("workspace") or item["path"]), item)
             for item in entry.get("output_bases") or []]
    items += [("install base %s" % item["path"], item) for item in entry.get("install_bases") or []]
    rc = entry.get("repo_cache")
    if rc:
        items.append(("repository cache %s" % rc["path"], rc))
    return items


def print_bazel(result: dict, stale_days: int) -> list:
    """Print what Bazel is using and return the unblocked action descriptors, biggest first."""
    entries = result.get("bazel") or []
    if result.get("bazel_error"):
        print("Bazel detection failed: %s" % result["bazel_error"], file=sys.stderr)
    if not entries:
        print("No Bazel output roots found.")
        return []
    plan = []
    for e in entries:
        est = " (estimated)" if e.get("size_estimated") else ""
        print("\n%s   %s%s   [%s]" % (e["path"], human(e.get("size") or 0), est, e.get("root") or "-"))
        for b in e.get("output_bases") or []:
            note = _BAZEL_STATE_NOTE.get(b.get("state") or "", "")
            print("  %-11s %9s  %-5s  %s%s" % (
                b.get("state") or "?", human(b.get("size") or 0),
                ("%dd" % b["age_days"]) if b.get("age_days") is not None else "?",
                b.get("workspace") or b["path"], "  (%s)" % note if note else ""))
        for i in e.get("install_bases") or []:
            print("  %-11s %9s  %-5s  %s" % (
                "install" + ("*" if i.get("in_use") else ""), human(i.get("size") or 0),
                ("%dd" % i["age_days"]) if i.get("age_days") is not None else "?", i["path"]))
        rc = e.get("repo_cache")
        if rc:
            for key, what in (("downloads", "download cache"), ("contents", "repo contents")):
                s = rc.get(key)
                if not s:
                    continue
                print("  %-11s %9s  %-5s  %s: %d entries, %d older than %dd (%s)" % (
                    "cache", human(s.get("size") or 0), "~" if s.get("estimated") else "",
                    what, s.get("entries") or 0, s.get("old_entries") or 0,
                    s.get("max_age_days") or 0, human(s.get("old_size") or 0)))
        for dc in e.get("disk_caches") or []:
            print("  %-11s %9s  %-5s  %s (Bazel's own GC %s)" % (
                "disk cache", human(dc.get("size") or 0), "", dc["path"],
                "has run" if dc.get("gc") else "not configured"))
        for label, item in _bazel_items(e):
            for a in item.get("actions") or []:
                if a.get("blocked"):
                    print("    - %s: blocked (%s)" % (a.get("label"), a["blocked"]))
                else:
                    plan.append(a)
    plan.sort(key=lambda a: -int(a.get("frees") or 0))
    return plan


def bazel_command(args) -> int:
    from . import actions

    result = _bazel_result(args.cached, args.depth, args.quiet, args.stale_days)
    if not result:
        return 1
    roots = [r["path"] for r in result.get("roots") or [] if r.get("path")]
    plan = print_bazel(result, args.stale_days)
    if not plan:
        print("\nNothing to reclaim: no dead or stale Bazel state found.")
        return 0

    print("\n%s:" % ("Plan" if args.apply else "Dry run (nothing is deleted; pass --apply to run it)"))
    total = 0
    previews = []
    for a in plan:
        res = actions.preview(a["id"], a["path"], roots, max_age_days=args.cache_age)
        previews.append((a, res))
        if not res["ok"]:
            print("  %-10s %s\n             refused: %s" % ("-", a.get("label"), res["error"]))
            continue
        d = res.get("details") or {}
        extra = ""
        if d.get("files"):
            extra = ", %d files" % d["files"]
        if d.get("estimated"):
            extra += " (estimate)"
        print("  %10s  %s%s" % (human(res["freed"]), a.get("label"), extra))
        total += int(res["freed"] or 0)
    print("  %10s  total" % human(total))

    if not args.apply:
        return 0
    runnable = [(a, r) for a, r in previews if r["ok"]]
    if not runnable:
        print("\nNothing can be applied.")
        return 1
    if not args.yes:
        print("\nThis permanently deletes the items above (%s). Bazel regenerates them on the next "
              "build." % human(total))
        try:
            answer = input("Type 'yes' to continue: ").strip().lower()
        except EOFError:
            answer = ""
        if answer != "yes":
            print("Cancelled.")
            return 1
    freed = 0
    failed = 0
    for a, _preview in runnable:
        print("\n==> %s" % a.get("label"))
        res = actions.run(a["id"], a["path"], roots, on_output=lambda s: print("    " + s),
                          max_age_days=args.cache_age)
        if res["ok"]:
            freed += int(res["freed"] or 0)
            print("    freed %s" % human(res["freed"]))
        else:
            failed += 1
            print("    failed: %s" % res["error"], file=sys.stderr)
    print("\nFreed %s%s." % (human(freed), "; %d action(s) failed" % failed if failed else ""))
    return 1 if failed else 0
DOCKER_CMDS = {"restart": "docker_restart", "prune-build": "docker_builder_prune",
               "prune-images": "docker_image_prune", "prune-images-all": "docker_image_prune_all",
               "prune-containers": "docker_container_prune"}


def docker_cmd(cmd: str, yes: bool) -> int:
    """`docker status` prints the health; the others run one dockerctl action after a [y/N] prompt."""
    from . import dockerctl
    st = dockerctl.status()
    raw = st.get("raw") or {}
    print(f"Docker Desktop: {st['state']}   Docker.raw {human(raw.get('allocated') or 0)}"
          f" of {human(raw.get('max') or 0)}   free on the Mac {human(st.get('host_free') or 0)}")
    df = st.get("df") or {}
    if df:
        bc, im, ct, vo = df["build_cache"], df["images"], df["containers"], df["volumes"]
        print(f"  build cache {human(bc['size'])} ({human(bc['reclaimable'])} reclaimable)   images "
              f"{human(im['size'])} ({im['unused_count']} unused, {human(im['unused'])})   stopped containers "
              f"{ct['stopped']} ({human(ct['stopped_size'])})   volumes {human(vo['size'])}")
    for h in st.get("hints") or []:
        print("  ! " + h)
    if cmd == "status":
        return 0
    act = next((a for a in st.get("actions") or [] if a["id"] == DOCKER_CMDS[cmd]), None)
    if act is None:
        print("Not available: Docker Desktop is not installed.", file=sys.stderr)
        return 1
    if act.get("blocked"):
        print("Blocked: " + act["blocked"], file=sys.stderr)
        return 1
    print(f"\n{act['label']}: {act['confirm']}")
    if not yes:
        if not sys.stdin.isatty():
            print("No terminal to confirm in; pass --yes.", file=sys.stderr)
            return 1
        if input("Proceed? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
    res = dockerctl.run(act["id"], on_output=lambda s: print("  " + s, flush=True))
    if not res["ok"]:
        print("Failed: " + str(res["error"]), file=sys.stderr)
        return 1
    print("Done.")
    return 0


def history_report(as_json: bool) -> int:
    import json
    from . import actions, history

    try:
        with open(actions.ACTIONS_LOG, "rb") as log:
            report = history.summarize(log)
    except FileNotFoundError:
        report = history.summarize([])
    except OSError as exc:
        print(f"Cannot read action history: {exc}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(report, indent=2))
        return 0
    print(f"{len(report['groups'])} targets, {report['previews']} previews excluded, "
          f"{report['skipped']} invalid records skipped")
    for row in report["groups"]:
        print(f"\n{row['action']}  {row['path']}")
        rate = row["success_rate"]
        percent = f" ({rate:.0%})" if rate is not None else ""
        print(f"  {row['successes']}/{row['attempts']} succeeded{percent}, {row['retries']} retries")
        if row["last_success"]:
            gap = row["median_gap_days"]
            interval = f", median gap {gap:g} days" if gap is not None else ""
            print(f"  Last success {row['last_success']}, {row['successful_days']} distinct days{interval}")
        if row["total_bytes"] is not None:
            print(f"  {human(row['total_bytes'])} {row['byte_metric']}, mean {human(row['mean_bytes'])}")
        for error, count in row["errors"].items():
            print(f"  {count} × {error}")
        for stamp in row["unmatched_starts"]:
            print(f"  Start without completion: {stamp}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="librarylens", description=__doc__)
    sub = p.add_subparsers(dest="cmd")
    sp = sub.add_parser("serve", help="start the browser UI (default)")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--no-browser", action="store_true")
    sc = sub.add_parser("scan", help="scan and print a report in the terminal")
    sc.add_argument("--top", type=int, default=30)
    sc.add_argument("--depth", type=int, default=3)
    sc.add_argument("--cached", action="store_true", help="use the last scan instead of rescanning")
    sc.add_argument("-q", "--quiet", action="store_true")
    sb = sub.add_parser("bazel", help="report Bazel output bases and caches, and reclaim the dead ones")
    sb.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    sb.add_argument("--yes", action="store_true", help="with --apply, skip the confirmation prompt")
    sb.add_argument("--stale-days", type=int, default=30, dest="stale_days",
                    help="an output base unused this long counts as stale (default: 30)")
    sb.add_argument("--cache-age", type=int, default=None, dest="cache_age",
                    help="prune repository cache entries older than N days (default: 60, minimum 7)")
    sb.add_argument("--cached", action="store_true", help="use the last scan instead of rescanning")
    sb.add_argument("--depth", type=int, default=3)
    sb.add_argument("-q", "--quiet", action="store_true")
    dk = sub.add_parser("docker", help="Docker Desktop health, restart and cleanup")
    dk.add_argument("what", nargs="?", default="status", choices=["status"] + list(DOCKER_CMDS))
    dk.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    history = sub.add_parser("history", help="summarize cleanup history by action and path")
    history.add_argument("--json", action="store_true", help="print machine-readable statistics")
    args = p.parse_args(argv)

    if args.cmd == "history":
        return history_report(args.json)

    if args.cmd == "bazel":
        return bazel_command(args)
    if args.cmd == "docker":
        return docker_cmd(args.what, args.yes)

    if args.cmd == "scan":
        if args.cached:
            from . import scanner
            result = scanner.load_cache()
            if result is None:
                print("No cached scan yet; run without --cached.", file=sys.stderr)
                return 1
        else:
            result = full_scan(args.depth, args.quiet)
        print_report(result, args.top)
        return 0

    from . import server
    server.serve(port=getattr(args, "port", 8765), open_browser=not getattr(args, "no_browser", False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
