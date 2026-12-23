#!/usr/bin/env python3
"""Shared helpers for Docker and release artifact handling."""

import hashlib
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import plan_build as pb


def run(cmd, check=True, capture=False):
    p = subprocess.run(cmd, text=True, capture_output=capture)
    if check and p.returncode != 0:
        if capture:
            raise RuntimeError(f"{cmd} failed ({p.returncode}):\n{p.stdout}\n{p.stderr}")
        raise SystemExit(p.returncode)
    return p


def docker(*args, check=True, capture=False):
    return run(["docker", *args], check=check, capture=capture)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def fetch(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.run(
        ["curl", "-fLsS", "--retry", "2", "--connect-timeout", "15", "--max-time", "300",
         "-o", str(dest), url],
        text=True, capture_output=True,
    )
    if p.returncode != 0:
        raise RuntimeError(f"download failed: {url}\n{p.stderr.strip()}")


def ensure_release(rel, n, cache_dir):
    version = rel["version"]
    vdir = cache_dir / version
    binary = vdir / "pixi"
    artifact = vdir / rel["artifact"]
    meta = {"version": version, "index": n, "sha256": None, "size": None}
    if not binary.exists():
        urls = []
        mirror = pb.mirror_url(rel["url"])
        for u in (mirror, rel.get("mirror_url"), rel["url"]):
            if u and u not in urls:
                urls.append(u)
        error = None
        for u in urls:
            try:
                fetch(u, artifact)
                break
            except RuntimeError as e:
                error = e
        else:
            raise RuntimeError(str(error))
        if rel.get("sha256"):
            got = sha256_file(artifact)
            if got != rel["sha256"]:
                raise RuntimeError(f"sha256 mismatch for {version}: {got} != {rel['sha256']}")
        if rel.get("extract"):
            with tarfile.open(artifact) as tf:
                members = [m for m in tf.getmembers()
                           if m.isfile() and Path(m.name).name == "pixi"]
                if len(members) != 1:
                    raise RuntimeError(f"{version}: expected one pixi in archive, got {len(members)}")
                binary.write_bytes(tf.extractfile(members[0]).read())
            artifact.unlink(missing_ok=True)
        else:
            artifact.replace(binary)
        binary.chmod(0o755)
    binary_sha = sha256_file(binary)
    with open(binary, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
    meta.update(sha256=binary_sha, size=size)
    return binary, meta
