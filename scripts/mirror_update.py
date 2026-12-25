#!/usr/bin/env python3
"""Update the Pixi release mirror image using the generated build plan."""

import argparse
import json
import shutil
import tempfile
from pathlib import Path

import plan_build as pb
from release_utils import docker, ensure_release, run

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "releases.json"
# pixi 0.83.0..0.86.x initialize reqwest with system CA roots and fail in a bare
# scratch image unless /etc/ssl/certs/ca-certificates.crt is present. Include
# data/ca-certificates.crt in any layer covering those versions, at the default
# Rust/OpenSSL search path (no env override required).
CA_BUNDLE = ROOT / "data" / "ca-certificates.crt"


def load_catalog(apply_progress=True):
    if not CATALOG.exists():
        print("release catalog missing, fetching from GitHub...", flush=True)
        CATALOG.write_text(json.dumps(pb.build_catalog(), indent=2) + "\n")
        print(f"release catalog written: {CATALOG}", flush=True)
    data = json.loads(CATALOG.read_text())
    blacklist = pb.load_blacklist_entries()
    blocked = {entry["version"] for entry in blacklist}
    releases = [r for r in data["releases"] if r["version"] not in blocked]
    if apply_progress:
        if pb.SMOKE_STATE.exists():
            progress = json.loads(pb.SMOKE_STATE.read_text())
            latest_passed = progress.get("latest_passed")
            if latest_passed:
                versions = [r["version"] for r in releases]
                if latest_passed in versions:
                    releases = releases[:versions.index(latest_passed) + 1]
    return releases



def remote_labels(image):
    """Labels of `image` in the registry, read without downloading any layer."""
    p = run(["docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Image}}"],
            check=False, capture=True)
    if p.returncode != 0:
        return None
    try:
        return (json.loads(p.stdout).get("config") or {}).get("Labels") or {}
    except json.JSONDecodeError:
        return {}


def base_from_labels(labels, catalog):
    """Base release count and layer plan taken from the image labels, or None."""
    latest = labels.get("org.opencontainers.image.version")
    plan = labels.get("sh.pixi.mirror.layer-plan")
    if not latest or not plan:
        return None
    versions = [v["version"] for v in catalog]
    if latest not in versions:
        raise RuntimeError(f"image label version {latest!r} not found in catalog")
    base_blocks = [int(n) for n in plan.split(",")]
    base_n = versions.index(latest) + 1
    if sum(base_blocks) != base_n:
        raise RuntimeError(f"image label layer plan sums to {sum(base_blocks)}, but {latest} is release {base_n}")
    print(f"base version: {latest} (N={base_n}, layers={base_blocks}) [remote labels]", flush=True)
    return base_n, base_blocks, latest


def extract_base(image, catalog):
    """Read the base from the registry first; the image is only pulled when it is needed.

    An up-to-date mirror exits before any pull, and labels are read without layers.
    Images from before labels existed still need a local copy to read index.json.
    """
    ref = f"{image}:latest"
    base = base_from_labels(remote_labels(ref) or {}, catalog)
    if base:
        return base
    if docker("pull", "--platform", "linux/amd64", "-q", ref, check=False, capture=True).returncode != 0:
        print(f"latest image not available ({ref}); starting from cold base", flush=True)
        return 0, [], None
    base = base_from_labels(image_labels(ref) or {}, catalog)
    if base:
        return base
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        cid = docker("create", "--platform", "linux/amd64", ref, "/bin/true", capture=True).stdout.strip()
        try:
            index_file = tmp / "index.json"
            docker("cp", f"{cid}:/opt/pixi/index.json", str(index_file), capture=True)
        finally:
            docker("rm", "-f", cid, check=False, capture=True)
        idx = json.loads(index_file.read_text())
    latest = idx.get("latest")
    versions = [v["version"] for v in catalog]
    if latest not in versions:
        raise RuntimeError(f"latest image version {latest!r} not found in catalog")
    base_n = versions.index(latest) + 1
    base_blocks = idx.get("layer_plan") or pb.canonical_blocks(base_n)
    if sum(base_blocks) != base_n:
        raise RuntimeError(f"index.json layer_plan sum {sum(base_blocks)} != base {base_n}")
    print(f"base version: {latest} (N={base_n}, layers={base_blocks}) [index.json]", flush=True)
    return base_n, list(base_blocks), latest


def image_labels(ref):
    out = docker("image", "inspect", ref, "--format", "{{json .Config.Labels}}", capture=True).stdout
    return json.loads(out) or {}


def simulate_final_blocks(base_n, base_blocks, target_m):
    kept = pb.select_kept_carries(base_n, target_m)
    blocks = list(base_blocks)
    chunk_open = False
    for n in range(base_n + 1, target_m + 1):
        if n in kept:
            blocks.append(1)
            m = 1 << pb.ctz(n)
            total = 0
            while total < m:
                total += blocks.pop()
            if total != m:
                raise RuntimeError(f"cannot squash exactly M={m} at N={n}")
            blocks.append(m)
            chunk_open = False
        elif chunk_open and blocks and blocks[-1] < pb.MAX_BATCH_SINGLES:
            blocks[-1] += 1
        else:
            blocks.append(1)
            chunk_open = True
    return blocks


def build_ops(base_n, base_blocks, target_m, catalog):
    if target_m <= base_n:
        return [], list(base_blocks)

    final_blocks = simulate_final_blocks(base_n, base_blocks, target_m)
    prefix = 0
    while (
        prefix < len(base_blocks)
        and prefix < len(final_blocks)
        and base_blocks[prefix] == final_blocks[prefix]
    ):
        prefix += 1

    ops = []
    position = sum(final_blocks[:prefix])

    def add_layer(start, end, block_end, latest=None):
        releases = list(range(start, end + 1))
        if latest is None:
            latest = catalog[end - 1]["version"]
        ops.append({
            "type": "layer",
            "releases": releases,
            "blocks": final_blocks[:block_end],
            "latest": latest,
        })

    if prefix < len(final_blocks):
        first_end = position + final_blocks[prefix]
        if base_n > position:
            base_tail_layers = len(base_blocks) - prefix
            if first_end > base_n:
                add_layer(base_n + 1, first_end, prefix + 1)
            else:
                add_layer(1, 0, prefix + 1, catalog[first_end - 1]["version"])
            ops.append({
                "type": "squash",
                "n": first_end,
                "m": final_blocks[prefix],
                "top_layers": base_tail_layers + 1,
                "blocks": final_blocks[:prefix + 1],
            })
            start_block = prefix + 1
        else:
            add_layer(position + 1, first_end, prefix + 1)
            start_block = prefix + 1
        position = first_end
        for i in range(start_block, len(final_blocks)):
            end = position + final_blocks[i]
            add_layer(position + 1, end, i + 1)
            position = end
    return ops, final_blocks
def needs_ca(version):
    parts = tuple(int(x) for x in version.split("."))
    return (0, 83, 0) <= parts < (0, 87, 0)


def prepare_layer(op, catalog, ctx_root, cache_dir):
    root = ctx_root / "root"
    (root / "opt" / "pixi").mkdir(parents=True, exist_ok=True)
    for n in op["releases"]:
        rel = catalog[n - 1]
        binary, meta = ensure_release(rel, n, cache_dir)
        vdir = root / "opt" / "pixi" / rel["version"]
        (vdir / "bin").mkdir(parents=True, exist_ok=True)
        shutil.copy2(binary, vdir / "bin" / "pixi")
        (vdir / "bin" / "pixi").chmod(0o755)
        (vdir / "release.json").write_text(json.dumps(meta, indent=2) + "\n")
    end = sum(op["blocks"])
    start = end - op["blocks"][-1] + 1
    if any(needs_ca(r["version"]) for r in catalog[start - 1:end]):
        cert = root / "etc" / "ssl" / "certs" / "ca-certificates.crt"
        cert.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(CA_BUNDLE, cert)
    (root / "opt" / "pixi" / "index.json").write_text(
        json.dumps({"latest": op["latest"], "layer_plan": op["blocks"]}, indent=2) + "\n"
    )
    return root


def apply_ops(ops, base_image, catalog, work_root, cache_dir):
    current = base_image
    counter = 0
    for op in ops:
        counter += 1
        if op["type"] == "layer":
            ctx = work_root / f"layer-{counter}"
            ctx.mkdir(parents=True, exist_ok=True)
            prepare_layer(op, catalog, ctx, cache_dir)
            base = current or "scratch"
            plan = ",".join(str(n) for n in op["blocks"])
            (ctx / "Dockerfile").write_text(
                f"FROM {base}\n"
                f'LABEL org.opencontainers.image.version="{op["latest"]}" \\\n'
                f'      sh.pixi.mirror.layer-plan="{plan}"\n'
                "COPY root/ /\n"
            )
            tag = f"mirror-work:{counter}"
            rel = op["releases"]
            rel_range = f"{rel[0]}..{rel[-1]}" if rel else "metadata-only"
            print(f"[layer {counter}/{len(ops)}] latest={op['latest']} "
                  f"releases={rel_range} layers={op['blocks']}", flush=True)
            docker("build", "--platform", "linux/amd64", "-t", tag, str(ctx))
            current = tag
        elif op["type"] == "squash":
            counter += 1
            tag = f"mirror-work:{counter}"
            print(f"[squash {counter}/{len(ops)}] N={op['n']} M={op['m']} "
                  f"top_layers={op['top_layers']} layers={op['blocks']}", flush=True)
            run(["docker-squash", "-f", str(op["top_layers"]), "-t", tag, current])
            current = tag
        else:
            raise RuntimeError(f"unknown op: {op}")
    return current


LOCAL_TAG = "pixi-all-releases:local"


def newest_release():
    data = json.loads(CATALOG.read_text())
    blocked = {entry["version"] for entry in pb.load_blacklist_entries()}
    versions = [r["version"] for r in data["releases"] if r["version"] not in blocked]
    return versions[-1] if versions else None


def push_tags(current, image, version):
    docker("tag", current, f"{image}:v{version}")
    print(f"push {image}:v{version}", flush=True)
    docker("push", f"{image}:v{version}")

    newest = newest_release()
    if version != newest:
        print(f"skip latest: {version} is not the newest release ({newest})", flush=True)
        return
    docker("tag", current, f"{image}:latest")
    print(f"push {image}:latest", flush=True)
    docker("push", f"{image}:latest")


def main():
    parser = argparse.ArgumentParser(description="Plan and apply Pixi mirror image update")
    parser.add_argument("--image", required=True, help="target image repository (without tag)")
    parser.add_argument("--build-only", action="store_true",
                        help="build and tag locally as pixi-all-releases:local, do not push")
    parser.add_argument("--push-only", action="store_true",
                        help="skip building and push the existing pixi-all-releases:local")
    parser.add_argument("--dry-run", action="store_true", help="print plan operations only")
    args = parser.parse_args()

    catalog = load_catalog()
    target_m = len(catalog)
    if args.push_only:
        push_tags(LOCAL_TAG, args.image, catalog[-1]["version"])
        return
    base_n, base_blocks, base_version = extract_base(args.image, catalog)
    print(f"target latest: {catalog[-1]['version']} (M={target_m})", flush=True)
    if target_m <= base_n:
        print(f"operations: 0 (image latest {base_version} is at or ahead of tested target "
              f"{catalog[-1]['version']}; idempotent skip)", flush=True)
        raise SystemExit(3)
    ops, final_blocks = build_ops(base_n, base_blocks, target_m, catalog)
    print(f"generated {len(ops)} operation(s); final layers={final_blocks}", flush=True)
    for i, op in enumerate(ops, 1):
        if op["type"] == "layer":
            rel = op["releases"]
            rel_range = f"{rel[0]}..{rel[-1]}" if rel else "metadata-only"
            print(f"  op {i}: layer releases={rel_range} latest={op['latest']} plan={op['blocks']}", flush=True)
        else:
            print(f"  op {i}: squash N={op['n']} M={op['m']} top_layers={op['top_layers']} plan={op['blocks']}", flush=True)
    if args.dry_run:
        return

    image = args.image
    base_image = f"{image}:latest" if base_n else None
    if base_image:
        # the base is only downloaded now that a build is known to be needed
        docker("pull", "--platform", "linux/amd64", "-q", base_image)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        current = apply_ops(ops, base_image, catalog, tmp / "ctx", tmp / "cache")
    docker("tag", current, LOCAL_TAG)
    if not args.build_only:
        push_tags(LOCAL_TAG, image, catalog[target_m - 1]["version"])


if __name__ == "__main__":
    main()
