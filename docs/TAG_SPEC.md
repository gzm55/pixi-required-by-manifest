# Pixi Mirror Specification

## Tags

OCI layers have no tags; tags belong to image manifests. Build bases must use immutable digests.

| Tag | Meaning |
|---|---|
| `latest` | Mutable newest image; never use as a build base |
| `v<version>` | Immutable snapshot of smoke-tested, non-blacklisted releases `<= version` |

The mirror targets `linux-64` only; the image repository is `ghcr.io/<owner>/pixi-all-releases` and must be public for unauthenticated pulls.

## Build Flow

1. Refresh the release catalog and smoke-test new releases first. Update `data/smoke_test_progress.json` without building the image.
2. Pull `latest` and read `/opt/pixi/index.json`. If `latest` is unavailable (cold start), use `base N=0` and `FROM scratch`.
3. If no releases are missing, exit without building or pushing.
4. Apply the layer aggregation rules below, build the image, and push `v<version>` and `latest` with the same digest.

## Layer Aggregation

- Each new release adds one top layer unless batched.
- Layers `>= 8` are canonical: binary decomposition of `B = N - (N % 8)` (powers of two `>= 8`, descending bottom-to-top).
- At `N % 8 == 0`, carry size `M = 2^ctz(N)`. Squash the minimal top contiguous layers whose release counts sum to `M` into one layer of `M` releases.
- Lower layers are never rewritten. For a batch, skip intermediate carries covered by a later larger carry and squash only at the retained boundaries.
- Remaining `mod 8` releases are built together: at most 7 single-release layers may be merged into one layer.

## Layout and Schemas

```text
/opt/pixi/
├── index.json
└── <version>/
    ├── bin/pixi
    └── release.json
```

`release.json` and `bin/pixi` stay in the same layer:

```json
{"version": "0.87.0", "index": 153, "sha256": "<binary sha256>", "size": 76234567}
```

Every built layer contains a correct `/opt/pixi/index.json` for its state:

```json
{"latest": "0.87.0", "layer_plan": [128, 16, 8, 1]}
```

- New/batch layer: state after adding the layer.
- Squashed layer: recompute `latest` and `layer_plan` from the final result.
- `latest` is the newest release at that layer state, not necessarily the final image's latest.
- Layer version ranges are inferred from the `release.json` files in that layer.
- Layers covering pixi `0.83.0..0.86.x` also include `/etc/ssl/certs/ca-certificates.crt` (default Rust/OpenSSL search path).
- Source metadata (hashes, URLs, timestamps) stays in `data/releases.json`.

Every layer also stores its state as image labels, so the newest version can be read without starting a container:

```bash
docker image inspect ghcr.io/<owner>/pixi-all-releases:latest \
  --format '{{index .Config.Labels "org.opencontainers.image.version"}}'
```

| Label | Value |
|---|---|
| `org.opencontainers.image.version` | Standard OCI label: newest release in the image (same as `index.json` `latest`) |
| `sh.pixi.mirror.layer-plan` | Release counts per layer, comma-separated (e.g. `128,16,8,1`) |
