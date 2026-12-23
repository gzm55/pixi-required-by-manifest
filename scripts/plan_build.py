#!/usr/bin/env python3
"""Print the cold-start build plan for the Pixi linux-64 release mirror."""

import argparse
import json
import os
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "releases.json"
SMOKE_STATE = ROOT / "data" / "smoke_test_progress.json"
RELEASES_API = "https://api.github.com/repos/prefix-dev/pixi/releases"
RAW_NAME = "pixi-x86_64-unknown-linux-musl"
ARCHIVE_SUFFIX = "x86_64-unknown-linux-musl.tar.gz"
DEST = "/opt/pixi/{version}/bin/pixi"
CARRY_EVERY = 8
MAX_BATCH_SINGLES = 7
GITHUB_PREFIX = "https://github.com/"


def load_blacklist_entries():
    if not SMOKE_STATE.exists():
        return []
    data = json.loads(SMOKE_STATE.read_text())
    return data.get("blacklist", [])


def mirror_url(url):
    prefix = os.environ.get("MIRROR_GITHUB", "").strip()
    if not prefix:
        return None
    return url.replace(GITHUB_PREFIX, prefix.rstrip("/") + "/", 1)


def get_json(url):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "pixi-required-by-manifest",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def get_text(url):
    with urllib.request.urlopen(url, timeout=60) as resp:
        return resp.read().decode()


def parse_sum_file(text, name):
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[1].lstrip("*") == name:
            return parts[0]
    return None


def is_stale_checksum(asset, target):
    asset_time = asset.get("updated_at")
    target_time = target.get("updated_at")
    if not asset_time or not target_time:
        return False
    from datetime import datetime, timedelta
    parse = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parse(asset_time) < parse(target_time) - timedelta(seconds=60)


def archive_sha(assets, archive):
    if not archive:
        return None, None
    by_name = {a["name"]: a for a in assets}
    sha_asset = by_name.get(archive["name"] + ".sha256")
    if sha_asset and not is_stale_checksum(sha_asset, archive):
        hexdigest = get_text(sha_asset["browser_download_url"]).split()[0]
        return hexdigest, "asset.sha256"
    sum_asset = by_name.get("sha256.sum")
    if sum_asset and not is_stale_checksum(sum_asset, archive):
        hexdigest = parse_sum_file(get_text(sum_asset["browser_download_url"]), archive["name"])
        if hexdigest:
            return hexdigest, "sha256.sum"
    return None, None


def build_catalog():
    releases = []
    page = 1
    while True:
        batch = get_json(f"{RELEASES_API}?per_page=100&page={page}")
        if not batch:
            break
        releases.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    catalog = []
    skipped = []
    for rel in sorted(
        (r for r in releases if not r["prerelease"] and not r["draft"]),
        key=lambda r: r["published_at"],
    ):
        assets = rel["assets"]
        raw = next((a for a in assets if a["name"] == RAW_NAME), None)
        archive = next((a for a in assets if a["name"].endswith(ARCHIVE_SUFFIX)), None)

        raw_sha = None
        raw_source = None
        if raw and (raw.get("digest") or "").startswith("sha256:"):
            raw_sha = raw["digest"].split(":", 1)[1]
            raw_source = "github_asset_digest"

        archive_hash, archive_source = (None, None)
        if raw_sha is None:
            archive_hash, archive_source = archive_sha(assets, archive)

        if raw_sha:
            artifact, sha256, source, extract = raw, raw_sha, raw_source, False
        elif archive_hash:
            artifact, sha256, source, extract = archive, archive_hash, archive_source, True
        elif raw:
            artifact, sha256, source, extract = raw, None, None, False
        else:
            artifact, sha256, source, extract = archive, None, None, True

        if artifact is None:
            skipped.append(rel["tag_name"])
            continue
        version = rel["tag_name"].lstrip("v")
        url = artifact["browser_download_url"]
        entry = {
            "version": version,
            "tag": rel["tag_name"],
            "released_at": rel["published_at"],
            "artifact": artifact["name"],
            "url": url,
            "sha256": sha256,
            "sha256_source": source,
            "extract": extract,
            "dest": DEST.format(version=version),
        }
        mirror = mirror_url(url)
        if mirror:
            entry["mirror_url"] = mirror
        catalog.append(entry)
    return {
        "platform": "linux-64",
        "artifact": RAW_NAME,
        "dest": DEST,
        "skipped": skipped,
        "releases": catalog,
    }


def compacts(blocks):
    parts = []
    i = 0
    while i < len(blocks):
        j = i
        while j < len(blocks) and blocks[j] == blocks[i]:
            j += 1
        parts.append(f"{blocks[i]}×{j - i}" if j - i > 1 else str(blocks[i]))
        i = j
    return "[" + ", ".join(parts) + "]"


def ctz(n):
    return (n & -n).bit_length() - 1


def canonical_ge8_blocks(n):
    base = n - (n % CARRY_EVERY)
    blocks = []
    if base:
        p = 1 << (base.bit_length() - 1)
        while p >= CARRY_EVERY:
            if base >= p:
                blocks.append(p)
                base -= p
            p >>= 1
    return blocks


def canonical_blocks(n):
    r = n % CARRY_EVERY
    return canonical_ge8_blocks(n) + ([r] if r else [])


def release_at(catalog, n):
    if 1 <= n <= len(catalog):
        return catalog[n - 1]
    return {
        "version": f"#{n}",
        "tag": f"#{n}",
        "sha256": None,
        "sha256_source": None,
        "extract": False,
        "dest": f"/opt/pixi/<release-{n}>/bin/pixi",
        "placeholder": True,
    }


def version_at(catalog, n):
    if 1 <= n <= len(catalog):
        return catalog[n - 1]["version"]
    return f"#{n}"


def select_kept_carries(base_n, target_m):
    kept = []
    cover_start = None
    boundaries = [n for n in range(base_n + 1, target_m + 1) if n % CARRY_EVERY == 0]
    for n in reversed(boundaries):
        if cover_start is not None and n > cover_start:
            continue
        m = 1 << ctz(n)
        kept.append(n)
        cover_start = n - m
    return set(reversed(kept))


def plan(catalog, base_n=0, target_m=None):
    if target_m is None:
        target_m = len(catalog)
    if base_n < 0 or target_m < base_n:
        raise ValueError(f"invalid plan range: base_n={base_n}, target_m={target_m}")
    base_blocks = canonical_blocks(base_n)
    blocks = base_blocks[:]
    chunk_open = False
    steps = []
    carries = []
    kept_carries = select_kept_carries(base_n, target_m)
    for n in range(base_n + 1, target_m + 1):
        rel = release_at(catalog, n)
        carry = None
        if n in kept_carries:
            blocks.append(1)
            m = 1 << ctz(n)
            before = blocks[:]
            total = 0
            top_layers = 0
            while total < m:
                total += blocks.pop()
                top_layers += 1
            assert total == m, (n, m, total)
            blocks.append(m)
            chunk_open = False
            carry = {
                "n": n,
                "m": m,
                "ctz": ctz(n),
                "top_layers": top_layers,
                "before": before,
                "after": blocks[:],
            }
            carries.append(carry)
        elif chunk_open and blocks and blocks[-1] < MAX_BATCH_SINGLES:
            blocks[-1] += 1
        else:
            blocks.append(1)
            chunk_open = True
        steps.append({"n": n, "release": rel, "blocks": blocks[:], "carry": carry})
    return steps, carries, base_blocks, blocks[:], target_m


def main():
    parser = argparse.ArgumentParser(description="Print the Pixi linux-64 mirror build plan")
    parser.add_argument("--base-n", "--base", dest="base_n", type=int, default=0,
                        help="existing release count N in base image (default: 0)")
    parser.add_argument("--target-m", "--target", dest="target_m", type=int, default=None,
                        help="target release count M (default: catalog size)")
    args = parser.parse_args()

    if CATALOG.exists():
        data = json.loads(CATALOG.read_text())
    else:
        data = build_catalog()
        CATALOG.write_text(json.dumps(data, indent=2) + "\n")
    blacklist = load_blacklist_entries()
    blocked = {entry["version"] for entry in blacklist}
    catalog = [r for r in data["releases"] if r["version"] not in blocked]

    total = len(catalog)
    target_m = total if args.target_m is None else args.target_m
    if args.base_n < 0 or target_m < args.base_n:
        parser.error(f"require 0 <= base-n <= target-m (got {args.base_n} -> {target_m})")

    steps, carries, base_blocks, final_blocks, target_m = plan(catalog, args.base_n, target_m)

    raw_count = sum(1 for r in catalog if not r["extract"])
    archive_count = total - raw_count
    sources = {}
    for r in catalog:
        key = r["sha256_source"] or "none"
        sources[key] = sources.get(key, 0) + 1
    official = total - sources.get("none", 0)
    hash_summary = ", ".join(f"{k}={v}" for k, v in sorted(sources.items()) if k != "none")

    print("Pixi Release Mirror — Build Plan")
    print("=" * 70)
    print("platform : linux-64 (x86_64-unknown-linux-musl)")
    skipped = data.get("skipped", [])
    skipped_note = f" (excluded no-artifact: {', '.join(skipped)})" if skipped else ""
    print(f"releases : {total} stable ({catalog[0]['version']} .. {catalog[-1]['version']}){skipped_note}")
    print(f"layout   : {DEST} + release.json + /opt/pixi/index.json")
    print(f"artifacts: raw={raw_count}, archive={archive_count}")
    print(f"sha256   : {official}/{total} official ({hash_summary}); {sources.get('none', 0)} pending computed hash")
    print(f"catalog  : {CATALOG}")
    if blacklist:
        versions = ", ".join(entry["version"] for entry in blacklist)
        print(f"blacklist: {len(blacklist)} excluded ({versions})")
    print(f"plan     : base N={args.base_n} -> target M={target_m} (delta={target_m - args.base_n})")
    if target_m == args.base_n:
        print("operations: 0 (target == base; idempotent skip)")
        return
    if args.base_n:
        r = args.base_n % CARRY_EVERY
        combos = 1 if r == 0 else 1 << (r - 1)
        print(f"base >=8 : {compacts(canonical_ge8_blocks(args.base_n))} (canonical binary decomposition)")
        if r:
            print(f"base mod8: r={r}, {combos} possible groupings; assumed {compacts([r])}")
        else:
            print("base mod8: r=0")
    print()
    print("Batch rule : up to 7 consecutive new single-release layers can be merged into one.")
    print("Base rule  : layers >=8 are canonical binary decomposition; mod8 tail is non-unique.")
    print("Carry rule : when N % 8 == 0, M = 2^ctz(N) releases; squash the top")
    print("             filesystem layers whose release counts sum to M.")
    print("             top_layers is the actual docker-squash layer count (not M).")
    print()

    print("Build steps:")
    for step in steps:
        rel = step["release"]
        sha = rel["sha256"][:12] + "…" if rel["sha256"] else "-"
        kind = "tar" if rel["extract"] else "raw"
        line = (
            f"[{step['n']:03d}] {rel['version']:8s} {kind:3s} sha256={sha:15s}"
            f" COPY -> {rel['dest']}  layers={compacts(step['blocks'])}"
        )
        if step["carry"]:
            c = step["carry"]
            line += (
                f"  CARRY M={c['m']} ctz={c['ctz']} squash_top={c['top_layers']}"
                f" {compacts(c['before'])}->{compacts(c['after'])}"
            )
        print(line)
    print()

    print("Built layer index.json snapshots (each new/merged layer):")
    snapshots = [(c["n"], c["after"]) for c in carries]
    if target_m > args.base_n and (not carries or carries[-1]["n"] != target_m):
        snapshots.append((target_m, final_blocks))
    if snapshots:
        for n, blocks in snapshots:
            print(f"  N={n:3d}  latest={version_at(catalog, n):8s}  layer_plan={compacts(blocks)}  releases=N1..N{n}")
    else:
        print("  (none)")
    print()

    print("Layer plan checkpoints:")
    by_n = {s["n"]: s["blocks"] for s in steps}
    checkpoints = {target_m}
    if args.base_n:
        checkpoints.add(args.base_n)
    for n in (7, 8, 13, 16, 24, 32, 40, 48, 56, 64, 128, 152):
        if args.base_n < n <= target_m:
            checkpoints.add(n)
    for n in sorted(checkpoints):
        blocks = base_blocks if n == args.base_n else by_n.get(n)
        if blocks is not None:
            print(f"  N={n:3d}  {compacts(blocks)}  -> {len(blocks)} filesystem layer(s)")
    print()

    print(f"Final layer plan (N={target_m}, bottom -> top):")
    layer_no = 0
    start = 1
    for size in final_blocks:
        layer_no += 1
        end = start + size - 1
        print(
            f"  layer {layer_no}: {size:3d} release(s)"
            f"  {version_at(catalog, start)} .. {version_at(catalog, end)}"
        )
        start = end + 1
    print("  (+ /opt/pixi/index.json is written into the newest layer)")
    print()
    print(f"Carry events: {len(carries)}; final filesystem layers: {len(final_blocks)}; "
          f"releases per final layer: {final_blocks}")


if __name__ == "__main__":
    main()