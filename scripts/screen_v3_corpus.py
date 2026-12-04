#!/usr/bin/env python3
"""Screen the clib package registry with the v2 selection rule (v3 held-out).

Structural checks only: license, one production .c file, 150-3,500 lines,
`clang -c` against libc. No SafeMAP code runs on any candidate.

Usage: scripts/screen_v3_corpus.py REGISTRY_WIKI_DIR WORK_DIR OUT_JSON [CORPUS_DIR MANIFEST]

With CORPUS_DIR and MANIFEST, the selected libraries' production source,
project headers and license file are copied to CORPUS_DIR/<name>/ and
recorded with their SHA-256 in MANIFEST.

Selection (fixed in research/V3_EVALUATION_PROTOCOL.md): at most one library
per GitHub owner, then SAMPLE_SIZE owners drawn with random.Random(SEED).
"""
from __future__ import annotations

import hashlib
import json
import random
import shutil
import re
import subprocess
import sys
from pathlib import Path

# Libraries already used by SafeMAP (development, diagnostic or earlier held-out).
USED = {
    "inih", "ini", "cjson", "libcsv", "csv", "parson", "sds", "tinyexpr", "microtar",
    "json-parser", "tiny-regex-c", "tiny-aes-c", "semver", "semver.c", "argparse",
    "printf", "map", "log.c",
}
SEED = 20261201
SAMPLE_SIZE = 20
SKIP_DIRS = re.compile(r"(^|/)(tests?|examples?|bench\w*|deps|vendor|demo|fuzz\w*|docs?|third_party)(/|$)", re.I)
LICENSES = ("MIT", "BSD", "Apache", "zlib", "Unlicense", "ISC", "GNU GENERAL", "GNU LESSER", "Mozilla", "Boost")


def entries(wiki: Path) -> list[tuple[str, str]]:
    text = (wiki / "Packages.md").read_text()
    found = re.findall(r"^ *- \[([^\]]+)\]\((https://github\.com/[^)\s]+)\)", text, re.M)
    seen, out = set(), []
    for name, url in found:
        url = url.rstrip("/").removesuffix(".git")
        if url.lower() not in seen:
            seen.add(url.lower())
            out.append((name, url))
    return out


def license_of(repo: Path) -> str | None:
    for f in sorted(repo.iterdir()):
        if re.match(r"(LICEN[CS]E|COPYING|UNLICENSE)", f.name, re.I) and f.is_file():
            head = f.read_text(errors="replace")[:3000]
            for key in LICENSES:
                if key.lower() in head.lower():
                    return key
            if "permission is hereby granted" in head.lower():
                return "MIT"
    return None  # as in the v2 screen, a license declared only in package.json does not count


def screen(name: str, url: str, work: Path) -> dict:
    row = {"name": name, "repository": url + ".git"}
    short = url.rsplit("/", 1)[1].lower()
    if short in USED or short.removesuffix(".c") in USED:
        return row | {"qualifies": False, "reason": "already used by SafeMAP"}
    repo = work / url.split("github.com/")[1].replace("/", "__")
    if not repo.exists():
        r = subprocess.run(["git", "clone", "-q", "--depth", "1", url + ".git", str(repo)],
                           capture_output=True, text=True, timeout=120,
                           env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin"})
        if r.returncode:
            return row | {"qualifies": False, "reason": "clone failed"}
    row["revision"] = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                     capture_output=True, text=True).stdout.strip()
    lic = license_of(repo)
    if not lic:
        return row | {"qualifies": False, "reason": "no license detected"}
    row["license"] = lic
    sources = [p for p in repo.rglob("*.c")
               if not SKIP_DIRS.search(str(p.relative_to(repo).parent))
               and not re.match(r"(test|example|bench|main)", p.name, re.I)]
    if len(sources) != 1:
        return row | {"qualifies": False, "reason": f"{len(sources)} production .c files"}
    src = sources[0]
    row["production_file"] = str(src.relative_to(repo))
    lines = len(src.read_text(errors="replace").splitlines())
    row["lines"] = lines
    if not 150 <= lines <= 3500:
        return row | {"qualifies": False, "reason": f"{lines} lines"}
    includes = sorted({str(h.parent) for h in repo.rglob("*.h") if not SKIP_DIRS.search(str(h.relative_to(repo).parent))})
    cmd = ["clang", "-c", "-o", "/dev/null", str(src)] + [f"-I{d}" for d in [str(repo)] + includes]
    if subprocess.run(cmd, capture_output=True, timeout=120).returncode:
        return row | {"qualifies": False, "reason": "does not compile with clang -c"}
    return row | {"qualifies": True, "reason": ""}


def select(rows: list[dict]) -> list[dict]:
    rng = random.Random(SEED)
    owners: dict[str, list[dict]] = {}
    for row in rows:
        if row["qualifies"]:
            owners.setdefault(row["repository"].split("/")[3].lower(), []).append(row)
    chosen = [rng.choice(owners[owner]) for owner in sorted(owners)]
    return sorted(rng.sample(chosen, min(SAMPLE_SIZE, len(chosen))), key=lambda r: r["name"].lower())


def freeze(selected: list[dict], work: Path, corpus: Path, manifest: Path, wiki: Path) -> None:
    projects = []
    for row in selected:
        repo = work / row["repository"].removesuffix(".git").split("github.com/")[1].replace("/", "__")
        name = row["repository"].removesuffix(".git").rsplit("/", 1)[1]
        files = [(repo / row["production_file"], "production_source")]
        files += [(h, "production_header") for h in sorted(repo.rglob("*.h"))
                  if not SKIP_DIRS.search(str(h.relative_to(repo).parent))]
        files += [(f, "license") for f in sorted(repo.iterdir())
                  if f.is_file() and re.match(r"(LICEN[CS]E|COPYING|UNLICENSE)", f.name, re.I)]
        entries = []
        for path, role in files:
            rel = path.relative_to(repo)
            (corpus / name / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, corpus / name / rel)
            data = path.read_bytes()
            entries.append({"lines": len(data.decode(errors="replace").splitlines()), "path": str(rel),
                            "role": role, "sha256": hashlib.sha256(data).hexdigest()})
        projects.append({"files": entries, "license": row["license"], "name": name,
                         "repository": row["repository"], "revision": row["revision"]})
    registry = subprocess.run(["git", "-C", str(wiki), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    manifest.write_text(json.dumps({
        "corpus_schema_version": "safemap.heldout_corpus.v3",
        "execution_status": "selected, not sealed",
        "protocol": "research/V3_EVALUATION_PROTOCOL.md",
        "function_selection": "Retain every function definition in each listed production C source file; do not filter by SafeMAP outcome.",
        "selection": (f"clib package registry (https://github.com/clibs/clib/wiki/Packages, wiki revision {registry}), "
                      f"screened by scripts/screen_v3_corpus.py with the v2 rule; at most one library per owner; "
                      f"{len(projects)} owners drawn with random.Random({SEED})."),
        "projects": projects,
    }, indent=1) + "\n")


def main() -> None:
    wiki, work, out = map(Path, sys.argv[1:4])
    work.mkdir(parents=True, exist_ok=True)
    rows = []
    for name, url in entries(wiki):
        try:
            rows.append(screen(name, url, work))
        except (subprocess.TimeoutExpired, OSError) as exc:
            rows.append({"name": name, "repository": url + ".git", "qualifies": False, "reason": f"error: {exc}"})
        print(f"{rows[-1]['qualifies']!s:5} {name}: {rows[-1]['reason']}", flush=True)
    selected = select(rows)
    out.write_text(json.dumps({"seed": SEED, "sample_size": SAMPLE_SIZE, "screened": rows,
                               "selected": [r["name"] for r in selected]}, indent=1) + "\n")
    print(f"{sum(r['qualifies'] for r in rows)} / {len(rows)} qualify")
    for row in selected:
        print(f"  {row['name']:36} {row['license']:10} {row['lines']:5} {row['production_file']}")
    if len(sys.argv) > 5:
        freeze(selected, work, Path(sys.argv[4]), Path(sys.argv[5]), wiki)


if __name__ == "__main__":
    main()
