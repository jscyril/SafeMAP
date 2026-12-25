"""Whole-library drafts, tested and repaired with SafeMAP's behaviour tests
(docs/superpowers/specs/2026-12-24-draft-then-repair-design.md)."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..artifacts import ArtifactStore


@dataclass
class DraftScore:
    """What the feedback tests (never the acceptance inputs) say about a file."""
    passed: int
    problems: list[str] = field(default_factory=list)  # what a repair could fix
    compiles: bool = True


REPAIR_PROMPT = """{task}

You already wrote the Rust file below. It was compiled and tested against the C
original, and the problems listed after it were found. Correct all of them, and
keep what works. One wrong type can cause several problems: change the type
then, not each function. Return the complete corrected Rust source file.

Current Rust file:

{rust}

Problems found:

{problems}
"""


def draft_and_repair(task: str, ask, parse, score, store: ArtifactStore, *, calls: int, repair: bool) -> str:
    """The best of at most `calls` whole-library answers.

    `ask(prompt, label)` returns the model's text (None if the request failed),
    `parse(text)` a Rust file or ValueError, `score(rust, label)` a DraftScore.
    With `repair`, every call after the first usable draft sends the best file
    back with its problems; otherwise each call is an independent draft. A file
    replaces the best one only if more units pass; while nothing passes, a repair
    replaces it unless it stops compiling, so the next call sees the new problems."""
    best = best_score = None
    history = []
    for number in range(calls):
        repairing = repair and best is not None
        if repairing and not best_score.problems:
            break
        label = "direct_translation" if number == 0 else f"{'repair' if repairing else 'draft'}_{number}"
        prompt = REPAIR_PROMPT.format(
            task=task, rust=best, problems="\n\n".join(best_score.problems)) if repairing else task
        entry = {"label": label, "passed": None, "problems": None, "kept": False}
        history.append(entry)
        text = ask(prompt, label)
        try:
            rust = parse(text) if text is not None else None
        except ValueError as error:
            entry["rejected"] = str(error)
            rust = None
        if rust is not None:
            result = score(rust, label)
            entry.update(passed=result.passed, problems=len(result.problems))
            if best is None or result.passed > best_score.passed or (
                repairing and best_score.passed == result.passed == 0 and result.compiles >= best_score.compiles
            ):
                best, best_score, entry["kept"] = rust, result, True
        store.write_json("synthesis/drafts.json", history)
    if best is None:
        raise ValueError("No usable draft: " + "; ".join(str(e.get("rejected", "request failed")) for e in history))
    return best
