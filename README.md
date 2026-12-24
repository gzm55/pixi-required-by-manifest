# pixi-required-by-manifest

Tools built on a mirror of every historical [Pixi](https://pixi.sh) release.

The mirror is one image, `ghcr.io/gzm55/pixi-all-releases`, that contains the
linux-64 build of each Pixi release under `/opt/pixi/<version>/bin/pixi`. Because
every release is available side by side, a manifest can be checked against the
whole release history.

Two things are provided:

- **`pixi-all-releases` image**: all releases in a single, publicly pullable image.
- **`requires-pixi-spec`**: derives a `requires-pixi` constraint for a manifest
  from how real Pixi releases actually parse it.

## Requirements

- [Pixi](https://pixi.sh)
- Docker

## The image

```bash
docker pull ghcr.io/gzm55/pixi-all-releases:latest
```

| Tag | Contents |
|---|---|
| `latest` | Newest image. Points to the newest release that passed the smoke test. |
| `v<version>` | Image whose newest release is `<version>`. |

The image is built `FROM scratch`, so it has no shell. Run a specific release with:

```bash
docker run --rm -v "$PWD:/work" -w /work \
  ghcr.io/gzm55/pixi-all-releases:latest /opt/pixi/0.87.0/bin/pixi --version
```

The newest release in an image can be read without starting a container:

```bash
docker image inspect ghcr.io/gzm55/pixi-all-releases:latest \
  --format '{{index .Config.Labels "org.opencontainers.image.version"}}'
```

## Derive a `requires-pixi` constraint

```bash
pixi run requires-pixi-spec <manifest>
```

`<manifest>` is a `pixi.toml`, a `pyproject.toml`, or a directory. For a directory,
the manifest is located the same way Pixi does: by walking up to the nearest
`pixi.toml` or `pyproject.toml`.

The tool tests the manifest against every historical release and prints three
suggestions. Example output for a project that works from Pixi 0.46.0 up to, but
not including, 0.87.0:

```text
A. Maximal Compatibility
   >=0.46.0,<0.87
   (shortest over generated atoms)
B. Latest Continuous Range
   >=0.46.0,<0.87
C. Oldest Confirmed Release
   ==0.46.0
```

| Strategy | Meaning |
|---|---|
| **A. Maximal Compatibility** | The shortest constraint that accepts exactly the compatible releases. |
| **B. Latest Continuous Range** | The newest unbroken run of compatible releases. |
| **C. Oldest Confirmed Release** | The oldest release that is confirmed to work. |

When A and B accept the same releases, they are shown as a single **A+B** result.

Releases before 0.44.0 do not know the `requires-pixi` field and refuse any
manifest that contains it, so they are incompatible whatever the constraint says.
When every release from 0.44.0 on is compatible, the suggestion is `*`.

### Options

| Option | Effect |
|---|---|
| `--version-spec '<spec>'` | Only test releases matching the spec, for example `'>=0.70\|==0.65.*'`. |
| `--warning-clean` | Treat releases that print warnings as incompatible. |
| `--no-check-requires-pixi` | Do not require the `requires-pixi` field to be enforced. |
| `--matrix <file>` | Where to store the test results. Default: `requires_pixi_matrix.json`. |
| `--reuse-matrix` | Recompute the suggestions from stored results, without rerunning releases. |
| `--workers <n>` | How many releases to test at the same time. Default: 8. |

The manifest is never modified. An existing `requires-pixi` field is removed in a
copy before testing, so an existing constraint does not affect the result.

### Reusing test results

Testing starts one container per release and takes a few minutes. The results are
stored as a matrix, so the suggestions can be recomputed with different options
without testing again:

```bash
pixi run requires-pixi-spec pixi.toml
pixi run requires-pixi-spec pixi.toml --reuse-matrix --warning-clean
pixi run requires-pixi-spec pixi.toml --reuse-matrix --version-spec '>=0.70'
```

A matrix belongs to one manifest. Results computed from a matrix of a different
manifest are not meaningful.

### How a release is tested

1. **Pre-checks.** The manifest is located and its TOML syntax is validated. A
   manifest that uses the `[workspace]` table is not tested against releases
   before 0.39.0, which cannot load it.
2. **Parsing.** Each release loads the manifest. A release that prints warnings is
   compatible unless `--warning-clean` is set.
3. **`requires-pixi` enforcement.** Each compatible release is checked to confirm
   that it enforces the field, by loading a copy with a satisfying constraint and
   refusing a copy with an impossible one.

A release that fails without an error message is reported as `fail`. Pixi skips
the workspace silently in that case, for example when it meets a version such as
`0.1.0-dev` (refused by 0.87.0) or a bare dependency version such as
`libsodium = "1.0.22"` (refused by 0.87.0, a warning in earlier releases).

## Other commands

| Command | Effect |
|---|---|
| `pixi run manifest-report <dir>` | Print, for each release in the image, whether it parses the manifest in `<dir>`: version, result and warnings. |
| `pixi run plan [--base-n N] [--target-m M]` | Print the layer plan for the mirror image. |
| `pixi run mirror --image <name>` | Build and push the image. |
| `pixi run smoke` | Run the smoke test on new releases and record the progress. |
| `pixi run dive-layers <dive.json>` | Print per-layer sizes and release ranges from a `dive --json` report. |

## How the mirror is updated

| Workflow | Trigger | Effect |
|---|---|---|
| `smoke.yml` | Push to `main`, hourly, manual | Tests new releases, records the progress in `data/smoke_test_progress.json`, and commits it. |
| `mirror.yml` | After `smoke.yml` succeeds, manual | Builds the image, reports its layers with [dive](https://github.com/wagoodman/dive), then pushes it. |

The image is built in layers. A layer is never rewritten: new releases are added
on top, and from time to time the newest layers are merged into one so that the
image does not grow one layer per release. The layer rules are described in
[`docs/TAG_SPEC.md`](docs/TAG_SPEC.md).

Releases are only added to the image after they pass the smoke test: `pixi init`
followed by `pixi info` inside the image itself.

## Project layout

```text
data/
  smoke_test_progress.json   Smoke test progress and the list of excluded releases
  ca-certificates.crt        CA bundle needed by Pixi 0.83.0 to 0.86.x
docs/TAG_SPEC.md             Image tags, layer rules and file layout
scripts/
  requires_pixi.py           Derives a requires-pixi constraint
  manifest_report.py         Reports how each release parses a manifest
  plan_build.py              Computes the layer plan
  mirror_update.py           Builds and pushes the image
  smoke_test.py              Tests new releases
.github/workflows/           Automation described above
```

## Known limitations

- The `requires-pixi` suggestions are matched by a VersionSpec implementation
  written for this project, not by Pixi itself. Its results were compared with real
  Pixi releases for the syntax it generates, but not for every possible expression.
- Strategy A finds the shortest constraint built from ranges, exact versions,
  prefix matches and exclusions. It does not search every possible expression, so
  a shorter one may exist.
- A constraint derived from tested releases says nothing about releases that do
  not exist yet. An open upper bound such as `>=0.46.0` means that no newer
  release has failed, not that every future release will work.
