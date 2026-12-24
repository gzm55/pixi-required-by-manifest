#!/usr/bin/env python3
"""Derive `requires-pixi` from how historical pixi releases parse a manifest.

The test matrix is written to a JSON file so the three strategies can be
recomputed without rerunning the historical binaries.
"""

import argparse
import concurrent.futures
import heapq
import itertools
import json
import re
import time
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
SECTION = re.compile(r"^(Project|Workspace)\s*$", re.MULTILINE)
ENFORCED = re.compile(r"requires pixi", re.IGNORECASE)
PARSE_ERROR = re.compile(r"failed to parse|error:.*(?:expected|invalid|unknown)", re.IGNORECASE | re.DOTALL)
IMAGE = "ghcr.io/gzm55/pixi-all-releases:latest"


# ---------- versions ----------

def vkey(version):
    return tuple(int(x) for x in version.split("."))


# ---------- Conda VersionSpec subset accepted by requires-pixi ----------
# or_expr := and_expr ("|" and_expr)*          and_expr := constraint ("," constraint)*
# constraint := ("~=" | ">=" | "<=" | "==" | "!=" | ">" | "<")? version [".*"] | "(" or_expr ")"
# `~=` is accepted here only to read a user-supplied --version-spec; it is deprecated in the
# Conda spec and is never generated in a result.

class SpecParser:
    def __init__(self, text):
        self.text = text.replace(" ", "")
        self.pos = 0

    def peek(self):
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def take(self, token):
        if self.text.startswith(token, self.pos):
            self.pos += len(token)
            return True
        return False

    def parse(self):
        node = self.or_expr()
        if self.pos != len(self.text):
            raise ValueError(f"unsupported version spec near {self.text[self.pos:]!r}")
        return node

    def or_expr(self):
        parts = [self.and_expr()]
        while self.take("|"):
            parts.append(self.and_expr())
        return parts[0] if len(parts) == 1 else ("or", parts)

    def and_expr(self):
        parts = [self.constraint()]
        while self.take(","):
            parts.append(self.constraint())
        return parts[0] if len(parts) == 1 else ("and", parts)

    def constraint(self):
        if self.take("*"):  # `*` matches every release
            return "and", []
        if self.take("("):
            node = self.or_expr()
            if not self.take(")"):
                raise ValueError("missing closing parenthesis")
            return node
        op = next((o for o in ("~=", ">=", "<=", "==", "!=", ">", "<", "=") if self.take(o)), "==")
        m = re.match(r"(\d+(?:\.\d+)*)", self.text[self.pos:])
        if not m:
            raise ValueError(f"expected a version near {self.text[self.pos:]!r}")
        self.pos += m.end()
        numbers = tuple(int(x) for x in m.group(1).split("."))
        # Prefix (fuzzy) match: an explicit `.*`, or `=X` / `!=X` where X has fewer than
        # three segments. In real pixi `=0.44` equals `0.44.*` and `!=0.44` equals `!=0.44.*`.
        fuzzy = self.take(".*") or (op in ("=", "==", "!=") and len(numbers) < 3)
        return ("==" if op == "=" else op), numbers, fuzzy


def _pad(a, b):
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)), b + (0,) * (width - len(b))


def _compare(version, op, numbers, prefix):
    """Compare against one constraint. Semantics verified against real pixi releases."""
    v = vkey(version)
    if prefix:
        # A prefix is compared on its own segments only: `0.72.*` matches 0.72.0 and 0.72.1,
        # and `0.*` matches every 0.x.y release.
        width = len(numbers)
        head = v + (0,) * (width - len(v))
        target = numbers
        same = head[:width] == target[:width]
        if op in ("==", "!="):
            return same if op == "==" else not same
        v, numbers = _pad(v, numbers)
    else:
        if op == "~=":
            # decided on the unpadded length: ~=0.44 -> >=0.44 ; ~=0.44.0 -> >=0.44.0,<0.45
            keep = max(len(numbers) - 1, 1)
            return _pad(v, numbers)[0] >= numbers and v[:keep] == numbers[:keep]
        v, numbers = _pad(v, numbers)
    return {"==": v == numbers, "!=": v != numbers, ">=": v >= numbers,
            "<=": v <= numbers, ">": v > numbers, "<": v < numbers}[op]


def _eval(node, version):
    if node[0] == "or":
        return any(_eval(n, version) for n in node[1])
    if node[0] == "and":
        return all(_eval(n, version) for n in node[1])
    return _compare(version, *node)


def compile_spec(spec):
    return SpecParser(spec).parse()


def spec_matches(version, spec):
    if not isinstance(spec, tuple):
        spec = compile_spec(spec)
    return _eval(spec, version)


# ---------- pre-checks ----------

def find_manifest(path):
    """Mirror pixi's lookup: walk up from the path; pixi.toml wins over pyproject.toml."""
    start = Path(path).resolve()
    if start.is_file():
        return start
    for directory in (start, *start.parents):
        for name in ("pixi.toml", "pyproject.toml"):
            candidate = directory / name
            if candidate.is_file():
                return candidate
    sys.exit(f"no pixi.toml or pyproject.toml found at or above {start}")


def read_manifest(path):
    """Return the manifest text and whether its TOML parses (errors are reported, not fatal)."""
    import tomllib
    text = path.read_text()
    try:
        tomllib.loads(text)
        return text, None
    except tomllib.TOMLDecodeError as e:
        return text, str(e)


REQUIRES_PIXI_LINE = re.compile(r"^\s*requires-pixi\s*=.*(?:\n\s*)?", re.MULTILINE)


FIRST_WORKSPACE_RELEASE = "0.39.0"
WORKSPACE_HEADER = re.compile(r"^\s*\[(tool\.pixi\.)?workspace\]", re.MULTILINE)


def first_workspace_release(text):
    """Releases before 0.39.0 cannot load a manifest that uses the workspace table."""
    return FIRST_WORKSPACE_RELEASE if WORKSPACE_HEADER.search(text) else None


def strip_requires_pixi(text):
    """Remove `requires-pixi` while keeping the rest of the file byte-for-byte."""
    return REQUIRES_PIXI_LINE.sub("", text)


# ---------- testing ----------

def project_root(manifest_path):
    """Directory mounted as /work: the manifest's own directory."""
    return manifest_path.parent


def overlay_mount(manifest_path, text, tmp, variant="base"):
    """Mount a copy of the manifest over the original file path. Each probe gets its own
    file: reusing one file for several mounts makes concurrent runs read each other's content."""
    directory = Path(tmp) / variant
    directory.mkdir()
    copy = directory / manifest_path.name
    copy.write_text(text)
    inner = f"/work/{manifest_path.name}"
    return copy, ["-v", f"{copy}:{inner}:ro"]


def run_pixi(image, project_dir, mounts, version, *args):
    p = subprocess.run(
        ["docker", "run", "--rm", "--platform", "linux/amd64",
         "-v", f"{project_dir}:/work:ro", *mounts, "-w", "/work", image,
         f"/opt/pixi/{version}/bin/pixi", *args],
        text=True, capture_output=True, timeout=300,
    )
    if p.returncode == 125:
        sys.exit(f"docker could not run {image}:\n{p.stderr.strip()}")
    return p.returncode, ANSI.sub("", p.stdout), ANSI.sub("", p.stderr)


def parsed(image, project_dir, mounts, version):
    """True when the release loads the workspace from the manifest."""
    if vkey(version) < (0, 0, 7):
        pixi = f"/opt/pixi/{version}/bin/pixi"
        rc, out, err = run_pixi(image, project_dir, mounts, version, "run", pixi, "--help")
        return "failed to parse" not in out + err and "__glibc" in out + err, out + err
    rc, out, err = run_pixi(image, project_dir, mounts, version, "info")
    return bool(SECTION.search(out)), out + err


def warning_blocks(output):
    """Keep each warning with its indented detail lines (newer pixi prints multi-line warnings)."""
    blocks, current = [], None
    for line in output.splitlines():
        if line.lstrip().startswith("WARN"):
            current = [line.strip()]
            blocks.append(current)
        elif current is not None and line[:1] in (" ", "\t") and line.strip():
            current.append(line.strip())
        else:
            current = None
    return ["\n".join(block) for block in blocks]


INJECT_HEADERS = {
    "pyproject.toml": ("[tool.pixi.workspace]", "[tool.pixi.project]"),
    "pixi.toml": ("[workspace]", "[project]"),
}


def inject_requires_pixi(text, name, spec):
    """Insert requires-pixi into the table where pixi reads it for this manifest type."""
    header = next((h for h in INJECT_HEADERS[name] if re.search(rf"^{re.escape(h)}\s*$", text, re.M)), None)
    if header is None:
        return None
    return text.replace(header, f'{header}\nrequires-pixi = "{spec}"', 1)


def test_release(image, version, project_dir, manifest_path, manifest_text, check_requires_pixi):
    """Compatibility comes from the manifest with requires-pixi removed. The project is
    mounted read-only and the stripped manifest overlays the original file; the user's
    files are never modified. Enforcement is probed separately with overlay copies."""
    with tempfile.TemporaryDirectory() as tmp:
        _, mounts = overlay_mount(manifest_path, manifest_text, tmp)
        try:
            ok, output = parsed(image, project_dir, mounts, version)
        except (subprocess.TimeoutExpired, OSError) as e:
            return {"status": "UNKNOWN", "detail": f"{type(e).__name__}: {e}"}

        entry = {"status": "ok" if ok else "fail"}
        warns = warning_blocks(output)
        if warns:
            entry["warnings"] = warns

        if check_requires_pixi:
            # a satisfying constraint must load; an impossible one must be refused
            sat_text = inject_requires_pixi(manifest_text, manifest_path.name, ">0")
            if sat_text is None:
                entry["requires_pixi"] = "UNSUPPORTED"
                return entry
            _, sat_mounts = overlay_mount(manifest_path, sat_text, tmp, "satisfying")
            try:
                sat_ok, _ = parsed(image, project_dir, sat_mounts, version)
            except (subprocess.TimeoutExpired, OSError) as e:
                return {**entry, "status": "UNKNOWN", "detail": f"{type(e).__name__}: {e}"}
            bad_text = inject_requires_pixi(manifest_text, manifest_path.name, ">=999.0")
            _, bad_mounts = overlay_mount(manifest_path, bad_text, tmp, "impossible")
            _, out, err = run_pixi(image, project_dir, bad_mounts, version, "task", "list")
            refused = bool(ENFORCED.search(out + err)) or not SECTION.search(out)
            entry["requires_pixi"] = (
                "ENFORCED" if sat_ok and refused else
                "UNSUPPORTED" if not sat_ok and refused else
                "IGNORED" if sat_ok and not refused else "UNKNOWN"
            )
        return entry


def progress_line(done, total, started):
    """Completion ratio, average time per release and an estimate of the time left."""
    elapsed = time.monotonic() - started
    average = elapsed / done
    left = average * (total - done)
    minutes, seconds = divmod(int(left), 60)
    eta = f"{minutes}m{seconds:02d}s" if minutes else f"{seconds}s"
    return f"  [{done}/{total} {done * 100 // total}%] avg {average:.1f}s/release, ~{eta} left"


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


def build_matrix(image, project_dir, manifest_path, manifest_text, versions, check_requires_pixi, workers):
    results = {}
    total = len(versions)
    started = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(test_release, image, v, project_dir, manifest_path, manifest_text,
                               check_requires_pixi): v for v in versions}
        for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
            version = futures[future]
            results[version] = future.result()
            entry = results[version]
            print(f"tested {version}: {entry['status']}"
                  f"{'/' + entry['requires_pixi'] if 'requires_pixi' in entry else ''}"
                  f"{progress_line(done, total, started)}", flush=True)
    return results


# ---------- strategies ----------

def runs(versions, order):
    """Split versions (given in release order) into runs of consecutive releases."""
    out = []
    for v in versions:
        if out and order.index(out[-1][-1]) + 1 == order.index(v):
            out[-1].append(v)
        else:
            out.append([v])
    return out


def is_latest(order, version):
    return order.index(version) == len(order) - 1


def _short(version):
    """Drop a trailing `.0` from an exclusive bound: `<0.61` equals `<0.61.0`, but `<0.60`
    must keep its zero (`<0.6` would mean 0.6.0)."""
    parts = version.split(".")
    return ".".join(parts[:-1]) if len(parts) == 3 and parts[-1] == "0" else version


def _upper(order, last):
    """Open upper bound when `last` is the newest tested release, else an exclusive bound."""
    i = order.index(last)
    return "" if i == len(order) - 1 else f",<{_short(order[i + 1])}"


def _clauses(pass_runs, order):
    """Baseline: one >=lower,<upper clause per run of compatible releases."""
    return [f">={r[0]}{_upper(order, r[-1])}" for r in pass_runs]


FIRST_ENFORCING_RELEASE = "0.44.0"


def atom_catalog(order):
    """Canonical, non-deprecated VersionSpec atoms meaningful on `order`.

    `*` is not included: it is the identity for AND, and the all-compatible case is
    answered with `*` before the search starts.
    """
    atoms = set()
    for v in order:
        atoms.update((f"=={v}", f"!={v}", f">={v}", f">{v}", f"<{v}", f"<={v}"))
        # `>0.46` equals `>0.46.0` (verified against real pixi). `!=` and `==` are excluded:
        # `!=0.60` is a prefix exclusion and means something different from `!=0.60.0`.
        if v.endswith(".0"):
            short = v[:-2]
            atoms.update((f">={short}", f">{short}", f"<{short}", f"<={short}"))
        parts = v.split(".")
        for n in (1, 2, 3):
            prefix = ".".join(parts[:n])
            # `=0.44` is the short spelling of the prefix match `0.44.*`
            atoms.update((f"={prefix}", f"!={prefix}", f"{prefix}.*", f"!={prefix}.*"))
    return sorted(atoms, key=len)


def _rank(text):
    """Order equally long spellings so that the plain `==` form is preferred."""
    return (len(text), 0 if text.startswith("==") else 1, text)


def prune_atoms(atoms, req, forb):
    """Drop atoms that can never be part of a shortest term.

    Atom a is dominated by atom b when b is no longer, matches every required release
    that a matches, and matches no forbidden release that a does not match. Replacing a
    with b in any conjunction then keeps the required coverage and never adds a
    forbidden release.
    """
    atoms = sorted(atoms, key=lambda x: _rank(x[1]))
    kept = []
    for mask, text in atoms:
        if any(len(other_text) <= len(text)
               and other & req & mask == mask & req
               and other & forb & ~mask == 0
               for other, other_text in kept):
            continue
        kept.append((mask, text))
    return kept


def safe_terms(required, forbidden, order, atoms, deadline, max_len):
    """All shortest AND terms over `atoms` that match no forbidden release.

    Dijkstra over bitsets: a term that already excludes every forbidden release is kept
    and not extended, because adding a conjunct only shrinks coverage and costs characters.
    """
    index = {v: i for i, v in enumerate(order)}
    full = (1 << len(order)) - 1
    req = sum(1 << index[v] for v in required)
    forb = sum(1 << index[v] for v in forbidden)

    # An atom may match forbidden releases on its own (e.g. `>=0.61`); it only has to keep at
    # least one required release, since conjuncts remove the forbidden ones later.
    # keep the shortest spelling per match pattern, ties broken alphabetically so the
    # result does not depend on set/dict iteration order
    masks = {}
    for text in atoms:
        mask = 0
        for v in order:
            if spec_matches(v, text):
                mask |= 1 << index[v]
        if mask & req and (mask not in masks or _rank(text) < _rank(masks[mask])):
            masks[mask] = text
    atoms = prune_atoms(sorted(masks.items(), key=lambda x: _rank(x[1])), req, forb)
    best = {full: ""}
    heap = [(0, "", full)]
    terms = {}
    while heap:
        cost, expr, mask = heapq.heappop(heap)
        if best.get(mask) != expr:
            continue
        if mask & forb:
            # still matches a forbidden release: keep adding conjuncts
            pass
        else:
            # safe now; extending it would only shrink coverage and add characters
            if expr:
                terms[mask & req] = min(terms.get(mask & req, expr), expr, key=len)
            continue
        if time.monotonic() > deadline:
            raise TimeoutError
        # A conjunct always adds characters, so a term already as long as the baseline can
        # never take part in a shorter spec.
        if cost >= max_len:
            continue
        for atom_mask, text in atoms:
            new_mask = mask & atom_mask
            if new_mask == mask or not new_mask & req:
                continue
            new_expr = f"{expr},{text}" if expr else text
            if len(new_expr) < len(best.get(new_mask, "\x7f" * 10_000)) and len(new_expr) <= max_len:
                best[new_mask] = new_expr
                heapq.heappush(heap, (len(new_expr), new_expr, new_mask))
    return sorted(terms.items(), key=lambda x: _rank(x[1]))


def minimum_cover(required_masks, terms, deadline, incumbent):
    """Exact weighted set cover by branch and bound: fewest characters of "t1|t2|..."."""
    covers = [(mask, text) for mask, text in terms if mask]
    # A term covering a subset of another, at no smaller cost, can never be part of a best cover.
    covers.sort(key=lambda t: (_rank(t[1]), -t[0].bit_count()))
    pruned = []
    for mask, text in covers:
        if any(len(other_text) <= len(text) and other & mask == mask for other, other_text in pruned):
            continue
        pruned.append((mask, text))
    covers = pruned
    full = required_masks

    def lower(uncovered, available):
        # every uncovered release needs one term that covers it
        return max((min(len(t) + 1 for m, t in available if m & bit) for bit in bits(uncovered)), default=0)

    def bits(mask):
        while mask:
            low = mask & -mask
            yield low
            mask ^= low

    # the baseline is always a valid cover, so it is the initial incumbent
    best = [incumbent, len("|".join(incumbent)) + 1]

    def search(uncovered, available, cost, chosen):
        if not uncovered:
            if cost < best[1]:
                best[:] = [chosen[:], cost]
            return
        if time.monotonic() > deadline:
            raise TimeoutError
        if cost + lower(uncovered, available) >= best[1]:
            return
        # branch on the uncovered release with the fewest covering terms
        choices = min(([(m, t) for m, t in available if m & bit] for bit in bits(uncovered)), key=len)
        excluded = []
        for mask, text in choices:
            search(uncovered & ~mask, [c for c in available if c not in excluded and c != (mask, text)],
                   cost + len(text) + 1, chosen + [text])
            excluded.append((mask, text))

    search(full, covers, 0, [])
    return best[0]


def maximal(passed, order, check_requires_pixi=True, time_limit=10.0):
    """Shortest DNF spec (terms joined by `|`, conjuncts by `,`) whose accepted releases are
    exactly `passed`. Exact over a fixed catalogue of canonical atoms; nested formulas such
    as `A,(B|C)` are not considered. `~=` is deprecated and never generated.
    """
    unenforced = {v for v in order if check_requires_pixi and vkey(v) < vkey(FIRST_ENFORCING_RELEASE)}
    scope = [v for v in order if v not in unenforced]
    required = {v for v in passed if v in scope}
    forbidden = set(scope) - passed
    if not passed:
        return None, True
    if not forbidden:
        return "*", True

    # Baseline: one range per run of compatible releases. Always correct, and it bounds the
    # search (a spec longer than the baseline is never useful).
    runs_ = runs(sorted(required, key=scope.index), scope)
    best = "|".join(_clauses(runs_, scope))

    # One deadline shared by both phases. If the cover search finishes, the result is the
    # shortest DNF over the atom catalogue; otherwise the best spec found so far is kept.
    deadline = time.monotonic() + time_limit
    complete = False
    try:
        terms = safe_terms(required, forbidden, scope, atom_catalog(scope), deadline, len(best))
        target = sum(1 << scope.index(v) for v in required)
        cover = minimum_cover(target, terms, deadline, _clauses(runs_, scope))
        if cover:
            best = min(best, "|".join(sorted(cover, key=_rank)), key=len)
        complete = True
    except TimeoutError:
        print("  (A: time limit reached, keeping the best spec found so far)", file=sys.stderr)
    return factor_common(best, scope, required), complete


def factor_common(spec, scope, required):
    """Try to shorten `a1,a2|b1,a2` by factoring the shared conjunct: `a2,(a1|b1)`.

    Factoring changes meaning when a shared conjunct must apply to one branch only, so
    every candidate is re-checked against the required releases before it is accepted.
    """
    branches = [b.split(",") for b in spec.split("|")]
    if len(branches) < 2:
        return spec
    common = set(branches[0])
    for branch in branches[1:]:
        common &= set(branch)
    # try the shared conjuncts from the longest to the shortest, alone and combined
    shared = sorted(common, key=lambda c: (-len(c), c))
    options = []
    for n in range(1, len(shared) + 1):
        for group in itertools.combinations(shared, n):
            rest = "|".join(",".join(c for c in branch if c not in group) for branch in branches)
            options.append(",".join([*group]) + ",(" + rest + ")")
    options = [o for o in options if "||" not in o and ",," not in o]
    best_option = spec
    for option in sorted(options, key=len):
        if len(option) >= len(best_option):
            break
        try:
            if {v for v in scope if spec_matches(v, option)} == required:
                best_option = option
                break
        except ValueError:
            continue
    return best_option
def latest_continuous(passed, order, check_requires_pixi=True):
    """Shortest spec covering exactly the newest run of consecutive compatible releases.

    The range is fixed by the run; only the spelling is minimized (dropping an upper
    bound that is implied, or `*` when every release that knows requires-pixi is
    compatible). `~=` is deprecated and is not generated.
    """
    good_runs = runs([v for v in order if v in passed], order)
    if not good_runs:
        return None
    run = good_runs[-1]
    unenforced = {v for v in order if check_requires_pixi and vkey(v) < vkey(FIRST_ENFORCING_RELEASE)}
    if set(run) | unenforced == set(order):
        return "*"

    first, last = run[0], run[-1]
    target = set(run) | unenforced
    candidates = [f">={first}{_upper(order, last)}"]
    for spec in sorted(candidates, key=len):
        if {v for v in order if spec_matches(v, spec)} | unenforced == target:
            return spec
    return None


def oldest_confirmed(passed, order):
    good = [v for v in order if v in passed]
    return f"=={good[0]}" if good else None


# ---------- CLI ----------

def compatible_versions(matrix, order, warning_clean, check_requires_pixi):
    ok = []
    for v in order:
        entry = matrix.get(v)
        if not entry or entry["status"] != "ok":
            continue
        if warning_clean and entry.get("warnings"):
            continue
        if check_requires_pixi and entry.get("requires_pixi") != "ENFORCED":
            continue
        ok.append(v)
    return ok


def load_versions(catalog_path):
    releases = json.loads(Path(catalog_path).read_text())["releases"]
    return sorted((r["version"] for r in releases), key=vkey)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", help="pixi.toml, pyproject.toml, or a directory to search from")
    parser.add_argument("--version-spec", help="only test releases matching this spec (e.g. '>=0.70|==0.65.*')")
    parser.add_argument("--warning-clean", action="store_true", help="treat warnings as incompatible")
    parser.add_argument("--no-check-requires-pixi", action="store_true", help="ignore requires-pixi enforcement")
    parser.add_argument("--matrix", default="requires_pixi_matrix.json", help="test matrix cache file")
    parser.add_argument("--catalog", default=str(ROOT / "data" / "releases.json"))
    parser.add_argument("--image", default=IMAGE, help="mirror image containing historical pixi releases")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--reuse-matrix", action="store_true", help="do not run tests, reuse the matrix file")
    args = parser.parse_args()

    # pre-checks: locate the manifest like pixi does, validate TOML, then strip requires-pixi
    manifest_path = find_manifest(args.manifest)
    project_dir = project_root(manifest_path)
    raw_text, toml_error = read_manifest(manifest_path)
    had_requires_pixi = bool(REQUIRES_PIXI_LINE.search(raw_text))
    print(f"manifest: {manifest_path}")
    print(f"  toml syntax: {'INVALID: ' + toml_error if toml_error else 'ok'}")
    print(f"  requires-pixi in input: {'removed for testing' if had_requires_pixi else 'not present'}")
    if toml_error:
        sys.exit("cannot analyze a manifest that is not valid TOML")

    refresh_image(args.image)
    all_versions = load_versions(args.catalog)
    in_scope = [v for v in all_versions if not args.version_spec or spec_matches(v, args.version_spec)]
    skipped = 0
    first = first_workspace_release(strip_requires_pixi(raw_text))
    if first:
        before = len(in_scope)
        in_scope = [v for v in in_scope if vkey(v) >= vkey(first)]
        skipped = before - len(in_scope)
        print(f"  workspace table:    releases before {first} cannot load it, skipping {skipped}")
    order = in_scope

    matrix_path = Path(args.matrix)
    if args.reuse_matrix and matrix_path.exists():
        matrix = json.loads(matrix_path.read_text())
        missing = [v for v in order if v not in matrix]
        if missing:
            sys.exit(f"matrix does not cover: {', '.join(missing)}")
    else:
        matrix = build_matrix(args.image, project_dir, manifest_path, strip_requires_pixi(raw_text),
                              order, not args.no_check_requires_pixi, args.workers)
        matrix_path.write_text(json.dumps(matrix, indent=2) + "\n")
        print(f"matrix written to {matrix_path}")

    compatible = compatible_versions(matrix, order, args.warning_clean, not args.no_check_requires_pixi)
    failed = [v for v in order if matrix[v]["status"] == "fail"]
    unknown = [v for v in order if matrix[v]["status"] == "unknown"]

    a, complete = maximal(set(compatible), order, not args.no_check_requires_pixi)
    b = latest_continuous(set(compatible), order, not args.no_check_requires_pixi)
    c = oldest_confirmed(set(compatible), order)
    same = a and b and {v for v in order if spec_matches(v, a)} == {v for v in order if spec_matches(v, b)}
    # "DNF optimal" is exact over the generated atom catalogue; nested formulas are not searched
    optimality = "shortest over generated atoms" if complete else "best effort (time limit reached)"

    print()
    print("Pixi Compatibility Analysis")
    print(f"  manifest:          {manifest_path}")
    print(f"  tested releases:   {len(order)}")
    print(f"  compatible/failed: {len(compatible)} / {len(failed)}")
    print(f"  unknown:           {len(unknown)}")
    print(f"  warning policy:    {'warning_clean' if args.warning_clean else 'allow warnings'}")
    print(f"  requires-pixi:     {'ignored' if args.no_check_requires_pixi else 'enforced'}")
    print()
    if same:
        print(f"A+B. Maximal Compatibility / Latest Continuous Range\n   {a}")
    else:
        print(f"A. Maximal Compatibility\n   {a or 'no compatible release'}\n   ({optimality})")
        print(f"B. Latest Continuous Range\n   {b or 'no compatible release'}")
    print(f"C. Oldest Confirmed Release\n   {c or 'no compatible release'}")
    if not args.no_check_requires_pixi and any(vkey(v) < vkey("0.44.0") for v in order):
        print("\nnote: releases before 0.44.0 refuse any manifest containing requires-pixi, "
              "so they are incompatible regardless of the spec")
    if unknown:
        print(f"\nunknown (not used by the strategies): {', '.join(unknown)}")


if __name__ == "__main__":
    main()
