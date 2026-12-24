#!/usr/bin/env python3
"""Report how each pixi release in the mirror image parses a manifest.

Columns: version, result, warning. Releases before 0.0.7 have no `info`
command and are checked with `pixi run <pixi> --help` instead.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
SECTION = re.compile(r"^(Project|Workspace)\s*$", re.MULTILINE)


def version_key(version):
    return tuple(int(x) for x in version.split("."))


def classify(returncode, stdout, stderr):
    """A release passes when it parses the manifest and gets to its normal output."""
    if returncode == 127 or "no such file or directory" in stderr:
        return "missing", "no"
    text = ANSI.sub("", stderr)
    if "failed to parse" in text:
        return "fail", "no"
    if returncode != 0:
        return "fail", "no"
    warned = any(line.lstrip().startswith("WARN") for line in text.splitlines())
    return ("ok" if SECTION.search(stdout) else "fail"), ("yes" if warned else "no")


def classify_help(returncode, stdout, stderr):
    """Releases before 0.0.7 have no `info`; `pixi run <pixi> --help` parses the
    manifest first and then stops at the __glibc check inside a scratch image."""
    if returncode == 127 or "no such file or directory" in stderr:
        return "missing", "no"
    text = ANSI.sub("", stdout + stderr)
    if "failed to parse" in text:
        return "fail", "no"
    return ("ok" if "__glibc" in text else "fail"), "no"


def refresh_image(image):
    """Make sure the local copy of the image is current.

    `docker run` reuses a local image without checking the registry, so a stale `latest`
    would silently be tested against. The registry is checked once here; later runs
    reuse the local copy.
    """
    p = subprocess.run(["docker", "pull", "--platform", "linux/amd64", "-q", image],
                       text=True, capture_output=True)
    if p.returncode != 0:
        sys.exit(f"could not refresh {image}:\n{p.stderr.strip()}")
    p = subprocess.run(["docker", "image", "inspect", image, "--format",
                        '{{index .Config.Labels "org.opencontainers.image.version"}}'],
                       text=True, capture_output=True)
    version = p.stdout.strip()
    print(f"image {image} is up to date ({'newest release ' + version if version else 'ready'})", flush=True)


def run_release(image, project_dir, version, args):
    pixi = f"/opt/pixi/{version}/bin/pixi"
    p = subprocess.run(
        ["docker", "run", "--rm", "--platform", "linux/amd64",
         "-v", f"{project_dir}:/work:ro", "-w", "/work", image, *args],
        text=True, capture_output=True,
    )
    if p.returncode == 125:
        sys.exit(f"docker could not run {image}:\n{p.stderr.strip()}")
    return p


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_dir", help="directory containing pixi.toml to parse")
    parser.add_argument("--image", default="ghcr.io/gzm55/pixi-all-releases:latest")
    parser.add_argument("--catalog", default=str(ROOT / "data" / "releases.json"))
    parser.add_argument("--all", action="store_true", help="do not skip blacklisted releases")
    args = parser.parse_args()

    releases = json.loads(Path(args.catalog).read_text())["releases"]
    blocked = set()
    if not args.all:
        state = ROOT / "data" / "smoke_test_progress.json"
        if state.exists():
            blocked = {e["version"] for e in json.loads(state.read_text()).get("blacklist", [])}
    versions = sorted((r["version"] for r in releases if r["version"] not in blocked), key=version_key)

    refresh_image(args.image)
    project_dir = str(Path(args.project_dir).resolve())
    print(f"{'version':10} {'result':14} warning")
    missing = []
    for v in versions:
        pixi = f"/opt/pixi/{v}/bin/pixi"
        if version_key(v) < (0, 0, 7):
            p = run_release(args.image, project_dir, v, [pixi, "run", pixi, "--help"])
            result, warning = classify_help(p.returncode, p.stdout, p.stderr)
        else:
            p = run_release(args.image, project_dir, v, [pixi, "info"])
            result, warning = classify(p.returncode, p.stdout, p.stderr)
        print(f"{v:10} {result:14} {warning}", flush=True)
        if result == "missing":
            missing.append(v)

    if missing:
        sys.exit(f"error: {len(missing)} release(s) missing from {args.image}: {', '.join(missing)}")


if __name__ == "__main__":
    main()
