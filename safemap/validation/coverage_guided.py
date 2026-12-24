"""Coverage-guided input selection for the per-unit differential harness.

Random inputs rarely reach branches guarded by one specific value (a keyword,
a character class, an exact length): most mutants that survived the harness
were such input gaps. Before the differential run, the C oracle is built with
SanitizerCoverage on the target functions only. Every case reports the edges
of its function that it reached; inputs that reach a new edge are kept and
mutated for a few rounds. The kept inputs are appended to the seeded random
cases, which stay unchanged, and edge coverage is recorded per unit both for
the random cases alone and with the guided ones.

The coverage build omits UBSan: its checks add error-path edges to every
arithmetic operation that only undefined behavior reaches, so they would
count as uncoverable edges. Undefined-behavior inputs are still found by the
ASan+UBSan differential build, and coverage is counted over defined cases only.
"""
from __future__ import annotations

import copy
import dataclasses
import os
import random
import re
from pathlib import Path

from ..process import run_command, run_parallel

ROUNDS = 6
CANDIDATES_PER_ROUND = 400
MAX_TEXT = 40
BOUNDARY_CASES = 48  # kept whether or not they reach a new edge
MAX_MINED_LENGTH = 4096
# Text the seeded random cases never contain: control and non-ASCII characters
# (1-, 2-, 3- and 4-byte UTF-8).
EXTRA_TEXT = ["\x01", "\x1f", "\x7f", "\u00e9", "\u20ac", "\U0001f600"]
# Bytes at the edges of ASCII and UTF-8: NUL, DEL, continuation, overlong and
# invalid lead bytes, surrogate lead.
SPECIAL_BYTES = [0x00, 0x01, 0x7F, 0x80, 0xBF, 0xC0, 0xC1, 0xC2, 0xDF, 0xE0, 0xED, 0xEF,
                 0xF0, 0xF4, 0xF5, 0xFF]

RUNTIME = r"""
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
static uint32_t sm_n, sm_nhits, *sm_hits; static uint8_t *sm_seen; static FILE *sm_out;
static const uintptr_t *sm_pcs; static size_t sm_npcs;
void __sanitizer_cov_trace_pc_guard_init(uint32_t *a, uint32_t *b) {
    if (a == b || *a) return;
    for (uint32_t *x = a; x < b; x++) *x = ++sm_n;
    sm_seen = calloc(sm_n + 1, 1); sm_hits = malloc(sizeof *sm_hits * (sm_n + 1));
}
void __sanitizer_cov_pcs_init(const uintptr_t *a, const uintptr_t *b) { sm_pcs = a; sm_npcs = (size_t)(b - a) / 2; }
void __sanitizer_cov_trace_pc_guard(uint32_t *g) {
    uint32_t id = *g; if (!id || !sm_seen || sm_seen[id]) return;
    sm_seen[id] = 1; sm_hits[sm_nhits++] = id;
}
void sm_cov_case(int k) {
    if (!sm_out) {
        const char *p = getenv("SM_COV_FILE"); sm_out = fopen(p ? p : "/dev/null", "a");
        fprintf(sm_out, "E %u", sm_n);
        for (size_t i = 0; i < sm_npcs; i++) if (sm_pcs[2 * i + 1] & 1) fprintf(sm_out, " %zu", i + 1);
        fprintf(sm_out, "\n");
        for (size_t i = 0; i < sm_npcs; i++) if (sm_pcs[2 * i + 1] & 1) fprintf(sm_out, "F %zu %lx\n", i + 1, (unsigned long)sm_pcs[2 * i]);
    }
    fprintf(sm_out, "%d", k);
    for (uint32_t i = 0; i < sm_nhits; i++) { fprintf(sm_out, " %u", sm_hits[i]); sm_seen[sm_hits[i]] = 0; }
    fprintf(sm_out, "\n"); fflush(sm_out); sm_nhits = 0;
}
"""


def guide(specs, c_source: Path, work: Path, include_dirs: list[str], seed: int) -> None:
    """Extend each spec's values with coverage-increasing inputs and set
    `spec.coverage` to {"edges", "random_cases", "guided_cases", "per_case"},
    where per_case[k] is the set of function edges case k reached. Units whose
    coverage build fails keep their random cases and get no coverage."""
    from .unit_harness import _build_c  # circular at import time

    flags, runtime = _instrumentation(work, specs)
    active = [s for s in specs if s.function.parameters]
    for spec in specs:
        spec.coverage = {}
    enums = _enum_table(c_source)
    state = {}
    for s in active:
        constants = sorted(set(s.constants) | set(_enum_constants(s.function.body, enums)))
        state[id(s)] = {"corpus": [], "covered": set(), "range": None, "random_edges": {}, "added": [],
                        "rng": random.Random(f"{seed}:guided:{s.function.name}"),
                        "constants": constants, "text": _text_pieces(s.function.body, constants)}
    batches = {id(s): s.values for s in active}
    for round_index in range(ROUNDS + 1):
        pairs = [(s, dataclasses.replace(s, values=batches[id(s)])) for s in active if batches.get(id(s))]
        if not pairs:
            break
        built, kept = _build_c(c_source, work, [t for _, t in pairs], {}, include_dirs, seed,
                               extra_flags=flags, extra_sources=[runtime])
        originals = {id(t): s for s, t in pairs}
        for t, hits in _run_all(built, kept, work):
            spec = originals[id(t)]
            st = state[id(spec)]
            if hits is None:
                continue
            entries, total, per_case = hits
            if st["range"] is None:
                st["range"] = _function_range(per_case, entries, total)
            if st["range"] is None:
                continue
            low, high = st["range"]
            for k, edges in per_case.items():
                edges = {e for e in edges if low <= e < high}
                if round_index == 0:
                    st["covered"] |= edges
                    st["random_edges"][k] = edges
                    continue
                if edges - st["covered"]:
                    st["covered"] |= edges
                    st["corpus"].append(t.values[k])
                    st["added"].append(edges)
            if round_index == 0:
                st["corpus"] = [t.values[k] for k in _greedy(per_case, low, high)]
                st["seeds"] = len(st["corpus"])
        batches = {}
        if round_index < ROUNDS:
            for spec in active:
                st = state[id(spec)]
                if st["range"] is None or len(st["covered"]) >= st["range"][1] - st["range"][0]:
                    continue
                batches[id(spec)] = [_candidate(spec, st) for _ in range(CANDIDATES_PER_ROUND)]
    _add_boundary_cases(c_source, work, active, state, include_dirs, seed, flags, runtime)
    for spec in active:
        st = state[id(spec)]
        if st["range"] is None:
            continue
        added = st["corpus"][st.get("seeds", 0):]
        random_cases = len(spec.values)
        spec.values = spec.values + added
        spec.coverage = {
            "edges": st["range"][1] - st["range"][0],
            "random_cases": random_cases,
            "guided_cases": len(added),
            "per_case": [st["random_edges"].get(k, set()) for k in range(random_cases)] + st["added"],
            "range": st["range"],
        }


def _instrumentation(work: Path, specs) -> tuple[list[str], Path]:
    work.mkdir(parents=True, exist_ok=True)
    runtime = work / "sm_cov_runtime.c"
    runtime.write_text(RUNTIME, encoding="utf-8")
    allow = work / "allowlist.txt"
    allow.write_text("src:*\n" + "".join(f"fun:{_c_name(s)}\n" for s in specs), encoding="utf-8")
    return ["-fno-sanitize=undefined", "-fsanitize-coverage=trace-pc-guard,pc-table",
            f"-fsanitize-coverage-allowlist={allow}"], runtime


def measure(batches, c_source: Path, work: Path, include_dirs: list[str], seed: int) -> dict:
    """`batches` is a list of (spec, inputs) for specs that `guide` measured.
    Returns, per spec id, the function edges each input reached (None for an
    input that aborted under ASan), in one coverage build."""
    from .unit_harness import _build_c

    out = {id(s): [None] * len(v) for s, v in batches}
    pairs = [(s, dataclasses.replace(s, values=v)) for s, v in batches if v and s.coverage.get("range")]
    if not pairs:
        return out
    flags, runtime = _instrumentation(work, [s for s, _ in pairs])
    built, kept = _build_c(c_source, work, [t for _, t in pairs], {}, include_dirs, seed,
                           extra_flags=flags, extra_sources=[runtime])
    originals = {id(t): s for s, t in pairs}
    for t, hits in _run_all(built, kept, work):
        spec = originals[id(t)]
        if hits is None:
            continue
        low, high = spec.coverage["range"]
        for k, edges in hits[2].items():
            out[id(spec)][k] = {e for e in edges if low <= e < high}
    return out


def _add_boundary_cases(c_source, work, active, state, include_dirs, seed, flags, runtime) -> None:
    """Boundary values (a string of exactly 255 bytes, a size of 1 << 16) often
    reach no new edge, so the coverage filter would drop them. A fixed number
    of mutated inputs per unit is kept regardless; their edges are measured
    like the others."""
    from .unit_harness import _build_c

    pairs = []
    for spec in active:
        st = state[id(spec)]
        if st["range"] is not None:
            batch = [_candidate(spec, st) for _ in range(BOUNDARY_CASES)]
            pairs.append((spec, dataclasses.replace(spec, values=batch)))
    if not pairs:
        return
    built, kept = _build_c(c_source, work, [t for _, t in pairs], {}, include_dirs, seed,
                           extra_flags=flags, extra_sources=[runtime])
    originals = {id(t): s for s, t in pairs}
    for t, hits in _run_all(built, kept, work):
        st = state[id(originals[id(t)])]
        if hits is None:
            continue
        low, high = st["range"]
        for k, edges in hits[2].items():  # cases that aborted under ASan are left out
            edges = {e for e in edges if low <= e < high}
            st["covered"] |= edges
            st["corpus"].append(t.values[k])
            st["added"].append(edges)


def _enum_table(c_source: Path) -> dict[str, str]:
    """Named constants that are not macros: enumerators (`SYMBOL_LT = 0x3c`)
    and constant variables (`static const size_t MAX_SIZE = sizeof(char) * 255;`)
    of the source and its sibling headers. Values are initializer text."""
    table: dict[str, str] = {}
    for path in [c_source, *sorted(c_source.parent.glob("*.h"))]:
        text = path.read_text(encoding="utf-8", errors="replace")
        for block in re.findall(r"\benum\b[^{;]*\{([^}]*)\}", text):
            for name, value in re.findall(r"\b([A-Za-z_]\w*)\s*=\s*(0[xX][0-9a-fA-F]+|\d+)", block):
                table.setdefault(name, value)
        for name, value in re.findall(r"^[ \t]*(?:static\s+)?const\s+[\w\s]+?\b([A-Za-z_]\w*)\s*=\s*([^;{]+);",
                                      text, re.MULTILINE):
            table.setdefault(name, value)
    return table


def _enum_constants(body: str, enums: dict[str, str]) -> list[int]:
    from .unit_harness import _mined_constants

    used = [enums[name] for name in set(re.findall(r"\b[A-Za-z_]\w*\b", body)) if name in enums]
    return _mined_constants("\n".join(used))


def _c_name(spec) -> str:
    return "sm_original_main" if spec.function.name == "main" else spec.function.name


def _run(binary: Path, index: int, total: int, work: Path, pcs: dict | None = None):
    """Per-case edge lists of one unit; cases with sanitizer aborts are dropped.
    `pcs`, if given, receives entry guard -> function entry PC."""
    cov = work / f"cov_{index}.txt"
    cov.unlink(missing_ok=True)
    env = dict(os.environ, SM_COV_FILE=str(cov),
               ASAN_OPTIONS="detect_leaks=0:abort_on_error=0:halt_on_error=1:symbolize=0",
               UBSAN_OPTIONS="halt_on_error=1:print_stacktrace=0")
    per_case: dict[int, list[int]] = {}
    entries, edges_total, start = [], 0, 0
    while start < total:
        run = run_command([str(binary), str(index), str(start)], work, timeout=120, env=env)
        last = start - 1
        if cov.exists():
            for line in cov.read_text().splitlines():
                parts = line.split()
                if parts and parts[0] == "F" and pcs is not None and len(parts) == 3:
                    pcs[int(parts[1])] = int(parts[2], 16)
                elif parts and parts[0] == "E":
                    edges_total, entries = int(parts[1]), sorted(map(int, parts[2:]))
                elif parts and parts[0].lstrip("-").isdigit():
                    per_case[int(parts[0])] = [int(p) for p in parts[1:]]
                    last = max(last, int(parts[0]))
            cov.unlink()
        if run.status == "passed" or (run.reason and "Timed out" in run.reason):
            break
        start = last + 2  # skip the aborting case
    if not entries:
        return None
    return entries, edges_total, per_case


def _run_all(binary: Path, specs, work: Path) -> list:
    """(spec, its `_run` result) for each unit of the build."""
    return list(zip(specs, run_parallel(
        lambda index, cwd: _run(binary, index, len(specs[index].values), cwd), len(specs), work)))


def _function_range(per_case, entries, total):
    """The target's guards: from its entry (first guard hit) to the next entry."""
    first = next((edges[0] for edges in per_case.values() if edges), None)
    if first is None or first not in entries:
        return None
    later = [e for e in entries if e > first]
    return first, (later[0] if later else total + 1)


def _greedy(per_case, low, high) -> list[int]:
    """A small set of random cases covering everything random cases covered."""
    covered, chosen = set(), []
    for k in sorted(per_case):
        edges = {e for e in per_case[k] if low <= e < high}
        if edges - covered:
            covered |= edges
            chosen.append(k)
    return chosen


def _text_pieces(body: str, constants: list[int]) -> list[str]:
    """Literals of the body, characters known only as integer constants
    (`#define SYMBOL_LT 0x3c`, `SYMBOL_LT = 0x3c`), and control and non-ASCII
    characters."""
    pieces = _mined_text(body)
    pieces += [chr(c) for c in constants if 32 <= c < 127 and chr(c) not in pieces]
    return pieces + EXTRA_TEXT


def _mined_text(body: str) -> list[str]:
    """Character and string literals of the C body: keywords, delimiters and
    character classes that random text almost never contains."""
    found = []
    for match in re.finditer(r'"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])+)\'', body):
        raw = match.group(1) if match.group(1) is not None else match.group(2)
        try:
            text = raw.encode("latin-1", "backslashreplace").decode("unicode_escape")
        except UnicodeDecodeError:
            continue
        text = "".join(c for c in text if 1 <= ord(c) < 127)
        if text and len(text) <= MAX_TEXT and text not in found:
            found.append(text)
    return found


# ---------------------------------------------------------------- mutation

def _candidate(spec, st) -> dict:
    from .unit_harness import _case_values, _sync_lengths

    rng = st["rng"]
    if not st["corpus"] or rng.random() < 0.15:
        values = _case_values(spec, rng)
    else:
        values = copy.deepcopy(rng.choice(st["corpus"]))
        if len(st["corpus"]) > 1 and rng.random() < 0.1:
            other = rng.choice(st["corpus"])
            for name in rng.sample(sorted(values), max(1, len(values) // 2)):
                values[name] = copy.deepcopy(other.get(name))
        slots = [s for s in spec.c_args if s.kind not in {"length", "out", "callback", "context"}]
        for _ in range(rng.choice([1, 1, 1, 2, 3])):
            if slots:
                slot = rng.choice(slots)
                values[slot.name] = _mutate_slot(spec, slot, values.get(slot.name), rng, st["text"],
                                                 st["constants"])
        if rng.random() < 0.15:
            _splice_char(spec, values, rng)
    _sync_lengths(spec, values)
    return values


def _splice_char(spec, values, rng) -> None:
    """Relate a character argument to a string argument (`c` and `"a-z"`):
    insert the character into the string, or take the character from it."""
    texts = [s for s in spec.c_args if s.kind == "str" and isinstance(values.get(s.name), str)]
    chars = [s for s in spec.c_args if s.kind == "scalar" and not s.by_ref and s.rust in {"u8", "i8"}]
    if not texts or not chars:
        return
    text, char = rng.choice(texts), rng.choice(chars)
    current = values[text.name]
    if current and rng.random() < 0.5:
        code = ord(rng.choice(current))
        if code < 128:
            values[char.name] = code
    elif isinstance(values.get(char.name), int) and 1 <= values[char.name] < 127:
        at = rng.randint(0, len(current))
        values[text.name] = current[:at] + chr(values[char.name]) + current[at:]


def _mutate_slot(spec, slot, value, rng, text, constants):
    from .unit_harness import STRING_FIELD, _case_values, _scalar_fields, struct_field_rust_type

    if value is None or (slot.nullable and rng.random() < 0.05):
        return None if value is not None else _case_values(spec, rng).get(slot.name)
    if slot.kind == "scalar":
        return _mutate_scalar(value, slot.rust, rng, constants)
    if slot.kind == "str":
        return _mutate_text(value, rng, text, constants)
    if slot.kind in {"slice", "array"}:
        if slot.rust in {"u8", "i8"} and not slot.mutable and slot.kind == "slice":
            data = _mutate_bytes([v & 0xFF for v in value], rng, text, constants)
            return [b - 256 if slot.rust == "i8" and b > 127 else b for b in data]
        items = list(value)
        if slot.kind == "slice" and (not items or rng.random() < 0.3):
            if items and rng.random() < 0.5:
                del items[rng.randrange(len(items))]
            else:
                pool = items or [0]
                items.insert(rng.randint(0, len(items)), _mutate_scalar(rng.choice(pool), slot.rust, rng, constants))
            return items if items or not slot.mutable else [0]
        if items:
            j = rng.randrange(len(items))
            items[j] = _mutate_scalar(items[j], slot.rust, rng, constants)
        return items
    if slot.kind == "grid":
        grid = copy.deepcopy(value)
        cell = grid
        while isinstance(cell, list) and cell and isinstance(cell[0], list):
            cell = rng.choice(cell)
        if isinstance(cell, list) and cell:
            j = rng.randrange(len(cell))
            cell[j] = _mutate_scalar(cell[j], slot.rust, rng, constants)
        return grid
    if slot.kind == "struct":
        fields = _scalar_fields(slot.struct)
        if not fields:
            return value
        item = rng.choice(fields)
        rust = struct_field_rust_type(item["type"])
        current = value.get(item["name"])
        new = dict(value)
        if rust == STRING_FIELD:
            new[item["name"]] = (None if current is None and rng.random() < 0.5
                                 else _mutate_text(current or "", rng, text, constants))
        elif isinstance(current, list) and current:
            element = rust.split(";")[0].strip("[ ")
            items = list(current)
            j = rng.randrange(len(items))
            items[j] = _mutate_scalar(items[j], element, rng, constants)
            new[item["name"]] = items
        elif current is not None:
            new[item["name"]] = _mutate_scalar(current, rust, rng, constants)
        return new
    return value


def _mutate_scalar(value, rust: str, rng, constants):
    from .unit_harness import _integer_range

    if rust == "bool":
        return not value
    if rust in {"f32", "f64"}:
        choice = rng.randrange(6)
        options = [value + 1, value - 1, -value, value * 2, value / 2,
                   float(rng.choice(constants)) if constants else 0.0]
        result = options[choice]
        return round(result, 6) if abs(result) < 1e12 else 0.0
    low, high = _integer_range(rust)
    choice = rng.randrange(8)
    if choice == 0:
        result = value + 1
    elif choice == 1:
        result = value - 1
    elif choice == 2:
        result = value + rng.randint(-16, 16)
    elif choice == 3:
        result = -value
    elif choice == 4 and constants:
        result = rng.choice(constants)
    elif choice == 5 and rust in {"u8", "i8"}:
        result = rng.choice([ord(c) for c in "\0\t\n\r !\"#%()*+,-./:;<=>?[\\]^_{|}~09AZaz"])
    elif choice == 6:
        # Size thresholds (`1 << 8`, `1 << 16`): powers of two and their neighbours.
        bits = max(1, (high - low).bit_length() - 1)
        result = (1 << rng.randrange(bits)) + rng.choice([-1, 0, 0, 1])
        if low < 0 and rng.random() < 0.3:
            result = -result
    else:
        result = value ^ (1 << rng.randrange(8))
    if rust in {"u8", "i8"} and result < low:
        result &= 0xFF
        result = result - 256 if rust == "i8" and result > 127 else result
    return min(max(result, low), high)


def _mined_lengths(constants) -> list[int]:
    return [c for c in constants or [] if MAX_TEXT < c <= MAX_MINED_LENGTH]


def _mutate_text(value: str, rng, text: list[str], constants=None) -> str:
    from .unit_harness import STRING_ALPHABET

    chars = list(value)
    lengths = _mined_lengths(constants)
    limit = max([MAX_TEXT, *lengths]) + 1
    if lengths and rng.random() < 0.1:
        # Exactly a mined length (`len <= 255`): pad or cut to it.
        target = rng.choice(lengths)
        filler = chars or ["a"]
        return "".join((filler * (target // len(filler) + 1))[:target])
    choice = rng.randrange(7)
    piece = rng.choice(text) if text and rng.random() < 0.6 else rng.choice(STRING_ALPHABET)
    if choice in {0, 1} or not chars:
        at = rng.randint(0, len(chars))
        chars[at:at] = list(piece)
    elif choice == 2:
        del chars[rng.randrange(len(chars))]
    elif choice == 3:
        chars[rng.randrange(len(chars))] = piece[0]
    elif choice == 4:
        at = rng.randrange(len(chars))
        chars[at:at + len(piece)] = list(piece)
    elif choice == 5:
        chars = chars[: rng.randrange(len(chars))]
    else:
        at, width = rng.randrange(len(chars)), rng.randint(1, 4)
        chars[at:at] = chars[at:at + width]
    return "".join(chars)[:limit]


def _mutate_bytes(data: list[int], rng, text: list[str], constants=None) -> list[int]:
    """Byte buffers may hold any byte, including NUL and invalid UTF-8."""
    data = list(data)
    lengths = _mined_lengths(constants)
    limit = max([MAX_TEXT, *lengths]) + 1
    special = SPECIAL_BYTES + [c for c in constants or [] if 0 <= c <= 0xFF]
    choice = rng.randrange(6)
    if choice == 0 or not data:
        at = rng.randint(0, len(data))
        data[at:at] = [rng.choice(special)]
    elif choice == 1:
        data[rng.randrange(len(data))] = rng.choice(special)
    elif choice == 2:
        at = rng.randint(0, len(data))
        data[at:at] = list(rng.choice(text).encode("utf-8")) if text else [rng.choice(special)]
    elif choice == 3:
        del data[rng.randrange(len(data))]
    elif choice == 4 and lengths:
        target = rng.choice(lengths)
        data = (data * (target // len(data) + 1))[:target]
    else:
        # A lead byte followed by continuation bytes (valid or not).
        at = rng.randint(0, len(data))
        data[at:at] = [rng.choice([0xC2, 0xE0, 0xED, 0xF0, 0xF4, 0xF5, 0x80])] + [
            rng.choice([0x80, 0xBF, 0xA0, 0x41]) for _ in range(rng.randint(1, 3))]
    return data[:limit]
