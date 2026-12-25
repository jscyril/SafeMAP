#!/usr/bin/env python3
"""Draw the v4 held-out corpus from GitHub search (research/V4_EVALUATION_PROTOCOL.md).

Structural checks only; no SafeMAP code runs on any candidate. The search result
is saved first, shuffled with SEED, and screened in that order until SAMPLE_SIZE
libraries of different owners qualify.

Usage: scripts/screen_v4_corpus.py WORK_DIR OUT_JSON CORPUS_DIR MANIFEST
"""
from __future__ import annotations

import json
import random
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import screen_v3_corpus as v3  # noqa: E402

SEED = 20261225
SAMPLE_SIZE = 30
STARS = ("20..29", "30..49", "50..99", "100..199", "200..499", "500..5000")
QUERY = "library in:description language:C stars:{} size:<=20000 fork:false archived:false created:<2026-12-01"
MAIN = re.compile(r"^[ \t]*(?:[A-Za-z_]\w*[ \t\n]+)*main[ \t]*\(", re.M)
REPO = Path(__file__).resolve().parents[1]


def used() -> tuple[set[str], set[str]]:
    """Owners and library names of every corpus SafeMAP was run on."""
    owners, names = set(), set(v3.USED)
    for path in [*REPO.glob("external_corpus/*/manifest.json"), *REPO.glob("research/*manifest*.json")]:
        for owner, name in re.findall(r"github\.com/([^/\"\s]+)/([^/\"\s]+)", path.read_text()):
            name = name.lower().removesuffix(".git")
            if (owner.lower(), name) != ("clibs", "clib"):
                owners.add(owner.lower())
                names |= {name, name.removesuffix(".c").removesuffix(".h")}
    return owners, names


def search(saved: Path) -> list[str]:
    if not saved.exists():
        found = set()
        for stars in STARS:
            for page in range(1, 11):
                out = subprocess.run(
                    ["gh", "api", "-X", "GET", "search/repositories", "-f", f"q={QUERY.format(stars)}",
                     "-f", "sort=stars", "-f", "per_page=100", "-f", f"page={page}", "--jq", ".items[].full_name"],
                    capture_output=True, text=True, check=True).stdout.split()
                found |= set(out)
                time.sleep(2.5)  # search allows 30 requests a minute
                if len(out) < 100:
                    break
        saved.write_text(json.dumps(sorted(found, key=str.lower), indent=0) + "\n")
    return json.loads(saved.read_text())


def clone(full: str, work: Path) -> None:
    """Shallow, and links become plain files: nothing outside the clone is read."""
    target = work / full.replace("/", "__")
    if not target.exists():
        try:
            subprocess.run(["git", "clone", "-q", "--depth", "1", "-c", "core.symlinks=false",
                            f"https://github.com/{full}.git", str(target)], capture_output=True, timeout=110,
                           env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin"})
        except subprocess.TimeoutExpired:
            pass  # recorded by screen() as it finds it


def screen(full: str, work: Path, names: set[str]) -> dict:
    row = v3.screen(full, f"https://github.com/{full}", work)
    if not row["qualifies"]:
        return row
    repo = work / full.replace("/", "__")
    source = repo / row["production_file"]
    if source.stem.lower() in names or full.split("/")[1].lower() in names:
        return row | {"qualifies": False, "reason": "already used by SafeMAP"}
    if MAIN.search(source.read_text(errors="replace")):
        return row | {"qualifies": False, "reason": "defines main: a program"}
    if not any(not v3.SKIP_DIRS.search(str(h.relative_to(repo).parent)) for h in repo.rglob("*.h")):
        return row | {"qualifies": False, "reason": "no project header"}
    return row


def main() -> None:
    work, out, corpus, manifest = map(Path, sys.argv[1:5])
    work.mkdir(parents=True, exist_ok=True)
    candidates = search(work / "search.json")
    random.Random(SEED).shuffle(candidates)
    owners, names = used()
    rows, selected = [], []
    with ThreadPoolExecutor(8) as pool:
        for first in range(0, len(candidates), 40):
            batch = candidates[first:first + 40]
            list(pool.map(lambda full: clone(full, work), batch))
            for full in batch:
                if len(selected) == SAMPLE_SIZE:
                    break
                if full.split("/")[0].lower() in owners:
                    rows.append({"name": full, "qualifies": False, "reason": "owner already used or drawn"})
                    continue
                try:
                    row = screen(full, work, names)
                except (subprocess.TimeoutExpired, OSError) as exc:
                    row = {"name": full, "qualifies": False, "reason": f"error: {exc}"}
                rows.append(row)
                if row["qualifies"]:
                    owners.add(full.split("/")[0].lower())
                    names.add(full.split("/")[1].lower())  # corpus folders are named after the library
                    selected.append(row)
            print(f"{len(rows)} screened, {len(selected)} drawn", flush=True)
            if len(selected) == SAMPLE_SIZE:
                break
    out.write_text(json.dumps({"seed": SEED, "sample_size": SAMPLE_SIZE, "query": QUERY, "stars": STARS,
                               "candidates": len(candidates), "screened": rows,
                               "selected": [r["name"] for r in selected]}, indent=1) + "\n")
    selected.sort(key=lambda r: r["name"].lower())
    v3.freeze(selected, work, corpus, manifest, work)
    record = json.loads(manifest.read_text())
    record.update({
        "corpus_schema_version": "safemap.heldout_corpus.v4", "protocol": "research/V4_EVALUATION_PROTOCOL.md",
        "selection": f"GitHub search, shuffled with random.Random({SEED}) and screened in order by "
                     f"scripts/screen_v4_corpus.py until {SAMPLE_SIZE} owners qualified.",
    })
    manifest.write_text(json.dumps(record, indent=1) + "\n")


if __name__ == "__main__":
    main()
