#!/usr/bin/env python3
"""Refresh the catalog and smoke-test newly discovered releases."""

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import plan_build as pb
import release_utils as ru

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "releases.json"
SMOKE_STATE = ROOT / "data" / "smoke_test_progress.json"
# pixi 0.83.0..0.86.0 initialize reqwest with system CA roots; bare scratch images
# have none and panic with "No CA certificates were loaded from the system".
CA_BUNDLE = ROOT / "data" / "ca-certificates.crt"


def docker(*args, check=True, capture=False):
    return ru.docker(*args, check=check, capture=capture)


def refresh_catalog():
    data = pb.build_catalog()
    CATALOG.write_text(json.dumps(data, indent=2) + "\n")
    return data


def parse_version(version):
    try:
        return tuple(int(x) for x in version.split("."))
    except ValueError:
        return (0, 0, 0)


def test_release(rel, n):
    version = rel["version"]
    image = f"pixi-smoke:{version}"
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        binary, _ = ru.ensure_release(rel, n, tmp / "cache")
        ctx = tmp / "ctx"
        ctx.mkdir()
        shutil.copy2(binary, ctx / "pixi")
        (ctx / "pixi").chmod(0o755)
        (ctx / "Dockerfile").write_text(
            'FROM scratch\nCOPY pixi /pixi\nENTRYPOINT ["/pixi"]\n'
        )
        docker("build", "--platform", "linux/amd64", "-q", "-t", image, str(ctx))
        work = tmp / "work"
        home = tmp / "home"
        work.mkdir()
        home.mkdir()

        def run_pixi(*args):
            return subprocess.run(
                ["docker", "run", "--rm", "--platform", "linux/amd64",
                 "-v", f"{work}:/work", "-v", f"{home}:/root",
                 "-v", f"{CA_BUNDLE}:/etc/ssl/certs/ca-certificates.crt:ro",
                 "-w", "/work", image, *args],
                text=True, capture_output=True, timeout=120,
            )

        try:
            init = run_pixi("init", "/work")
            if init.returncode != 0:
                return False, f"init rc={init.returncode}: {(init.stdout + init.stderr).strip()[:300]}"
            if parse_version(version) >= (0, 0, 7):
                info = run_pixi("info")
                out = (info.stdout + info.stderr).strip()
                has_project = "Project" in info.stdout or "Workspace" in info.stdout
                ok = info.returncode == 0 and has_project and "Manifest file" in info.stdout
                return ok, f"info rc={info.returncode}: {out[:300]}"
            probe = run_pixi("run", "/pixi", "--help")
            out = (probe.stdout + probe.stderr).strip()
            # Missing __glibc proves manifest parsing succeeded before resolve.
            ok = "__glibc" in out and "failed to parse" not in out
            return ok, f"probe rc={probe.returncode}: {out[:300]}"
        finally:
            docker("rmi", "-f", image, check=False, capture=True)
            docker("builder", "prune", "-f", check=False, capture=True)


def main():
    parser = argparse.ArgumentParser(description="Refresh catalog and smoke-test new releases")
    parser.add_argument("--refresh", action="store_true", help="refresh data/releases.json first")
    parser.add_argument("--limit", type=int, default=0, help="max number of untested releases (0 = all)")
    parser.add_argument("--fail-on-fail", action="store_true", help="exit non-zero if any release fails this run")
    args = parser.parse_args()

    if args.refresh:
        refresh_catalog()

    state = json.loads(SMOKE_STATE.read_text()) if SMOKE_STATE.exists() else {}
    entries = list(state.get("blacklist", []))
    blocked = {entry["version"] for entry in entries}
    raw_releases = json.loads(CATALOG.read_text())["releases"]
    all_versions = [r["version"] for r in raw_releases]
    tested_through = state.get("tested_through")
    start = all_versions.index(tested_through) + 1 if tested_through in all_versions else 0
    candidates = [r for r in raw_releases[start:] if r["version"] not in blocked]
    if args.limit > 0:
        candidates = candidates[:args.limit]
    if not candidates:
        print("no untested releases")
        return

    print(f"testing {len(candidates)} release(s): {candidates[0]['version']} .. {candidates[-1]['version']}")
    failures = []
    passed = 0
    for rel in candidates:
        n = all_versions.index(rel["version"]) + 1
        ok, detail = test_release(rel, n)
        if ok:
            passed += 1
            print(f"PASS {rel['version']}")
        else:
            failures.append(rel["version"])
            print(f"FAIL {rel['version']}: {detail}")
            if rel["version"] not in blocked:
                entries.append({
                    "version": rel["version"],
                    "reason": "smoke test failed",
                    "detail": detail,
                })
                blocked.add(rel["version"])

    last = candidates[-1]["version"]
    last_pos = all_versions.index(last)
    passed_versions = [
        r["version"] for r in raw_releases[:last_pos + 1] if r["version"] not in blocked
    ]
    latest_passed = passed_versions[-1] if passed_versions else None

    SMOKE_STATE.write_text(json.dumps({
        "tested_through": last,
        "latest_passed": latest_passed,
        "blacklist": entries,
    }, indent=2) + "\n")
    print(f"done: passed={passed}, failed={len(failures)}, "
          f"tested_through={last}, latest_passed={latest_passed}")
    if args.fail_on_fail and failures:
        raise SystemExit(f"smoke test failed for: {', '.join(failures)}")


if __name__ == "__main__":
    main()
