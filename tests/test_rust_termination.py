"""A deliberate Rust abort or exit is a termination, like abort() in C."""
import stat
from pathlib import Path

import pytest

from safemap.benchmarks.benchmark_runner import run_benchmarks
from safemap.config import load_config
from safemap.llm.client import LLMClient, LLMResponse
from safemap.validation.unit_harness import _run_rust


class _Client(LLMClient):
    def __init__(self, answer):
        self.answer = answer

    def generate(self, prompt, system_prompt=None, **_):
        return LLMResponse(text=self.answer, input_tokens=1, output_tokens=1, model="m")


C = "#include <stdlib.h>\nint half(int x) { if (x & 1) abort(); return x / 2; }\n"
RUST = "pub fn half(x: i32) -> i32 { if x & 1 != 0 { STOP } x / 2 }\n"


@pytest.mark.parametrize("body, accepted", [
    (RUST.replace("STOP", 'panic!("odd")'), 1),
    (RUST.replace("STOP", "std::process::abort()"), 1),
    (RUST.replace("STOP", "std::process::exit(1)"), 1),
    (RUST.replace("STOP", "return 0"), 0),
    (RUST.replace("x & 1 != 0", "x & 1 == 0").replace("STOP", "std::process::abort()"), 0),
])
def test_termination_matches_termination(tmp_path: Path, body, accepted) -> None:
    library = tmp_path / "corpus" / "half"
    library.mkdir(parents=True)
    (library / "half.c").write_text(C, encoding="utf-8")
    config = load_config("research/v3_development_sonnet55.yaml")
    config.validation.differential_test_inputs = 40
    row, = run_benchmarks(tmp_path / "corpus", tmp_path / "out" / "r.csv", config, _Client(body), modes=["llm_only"])
    assert row["fully_safe_accepted_units"] == accepted


@pytest.mark.parametrize("stop, expected", [
    ("kill -ABRT $$", "PANIC"),
    ("exit 1", "PANIC"),
    ("echo 'thread main has overflowed its stack' >&2; kill -ABRT $$", None),
    ("echo 'memory allocation of 8 bytes failed' >&2; kill -ABRT $$", None),
    ("kill -SEGV $$", None),
])
def test_only_a_deliberate_stop_counts(tmp_path: Path, stop, expected) -> None:
    program = tmp_path / "p.sh"
    program.write_text(f'#!/bin/bash\n[ "$2" = 0 ] && {{ echo "7 |0"; {stop}; }}\necho "9 |2"\n', encoding="utf-8")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    lines = _run_rust(program, 0, 3, tmp_path, timeout=10)
    assert lines.get(0) == "7" and lines.get(1) == expected
    assert lines.get(2) == ("9" if expected else None)
