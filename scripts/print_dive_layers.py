#!/usr/bin/env python3
"""Print per-layer sizes and release ranges from a `dive --json` report."""

import argparse
import json

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", help="path written by `dive --json`")
    args = parser.parse_args()

    report = json.loads(open(args.report).read())
    total = 0
    print(f"image size: {report['image']['sizeBytes']} bytes")
    for layer in report["layer"]:
        size = layer["sizeBytes"]
        total += size
        versions = [
            f["path"].split("/")[2]
            for f in layer["fileList"]
            if f["path"].startswith("opt/pixi/") and f["path"].endswith("/release.json")
        ]
        versions.sort(key=lambda v: tuple(int(x) for x in v.split(".")))
        release_range = f"{versions[0]}..{versions[-1]}" if versions else "-"
        print(f"layer {layer['index']}: {size} bytes  releases={release_range}  cmd={layer['command']}")
    print(f"sum of layers: {total} bytes")


if __name__ == "__main__":
    main()
