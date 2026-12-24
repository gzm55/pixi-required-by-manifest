#!/usr/bin/env python3
"""One-off: add image labels to already-published mirror tags without rebuilding layers."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

IMAGE = "ghcr.io/gzm55/pixi-all-releases"


def docker(*args, check=True):
    p = subprocess.run(["docker", *args], text=True, capture_output=True)
    if check and p.returncode != 0:
        sys.exit(f"docker {' '.join(args)} failed ({p.returncode}):\n{p.stderr.strip()}")
    return p


def index_json(ref):
    cid = docker("create", "--platform", "linux/amd64", ref, "/bin/true").stdout.strip()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "index.json"
            p = docker("cp", f"{cid}:/opt/pixi/index.json", str(target), check=False)
            return json.loads(target.read_text()) if p.returncode == 0 else None
    finally:
        docker("rm", "-f", cid, check=False)


def main():
    for tag in sys.argv[1:] or ["latest", "v0.87.0"]:
        ref = f"{IMAGE}:{tag}"
        docker("pull", "--platform", "linux/amd64", "-q", ref)
        state = index_json(ref)
        if not state:
            sys.exit(f"{ref}: /opt/pixi/index.json not found")
        plan = ",".join(str(n) for n in state["layer_plan"])
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Dockerfile").write_text(
                f"FROM {ref}\n"
                f'LABEL org.opencontainers.image.version="{state["latest"]}" \\\n'
                f'      sh.pixi.mirror.layer-plan="{plan}"\n'
            )
            docker("build", "--platform", "linux/amd64", "-q", "-t", ref, tmp)
        print(f"relabeled {tag}: latest={state['latest']} layer_plan={plan}", flush=True)
        docker("push", "-q", ref)


if __name__ == "__main__":
    main()
