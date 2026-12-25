import json
from pathlib import Path

import pytest

from safemap.artifacts import ArtifactStore
from safemap.benchmarks.benchmark_runner import run_benchmarks
from safemap.config import load_config
from safemap.llm.client import LLMClient, LLMResponse
from safemap.translation.draft_repair import DraftScore, draft_and_repair


def _run(tmp_path, answers, scores, **options):
    prompts = []

    def ask(prompt, label):
        prompts.append(prompt)
        return answers[len(prompts) - 1]

    def parse(text):
        if text == "bad":
            raise ValueError("no Rust")
        return text

    store = ArtifactStore.create(tmp_path, "t")
    return draft_and_repair("TASK", ask, parse, lambda rust, label: scores[rust], store, **options), prompts


def test_repair_starts_from_the_best_file_and_stops_without_problems(tmp_path: Path) -> None:
    scores = {"a": DraftScore(2, ["P1"]), "worse": DraftScore(1, ["P2"]), "c": DraftScore(3, [])}
    best, prompts = _run(tmp_path, ["a", "worse", "c", "unused"], scores, calls=4, repair=True)
    assert best == "c" and len(prompts) == 3
    assert prompts[0] == "TASK"
    assert "\na\n" in prompts[2] and "P1" in prompts[2] and "worse" not in prompts[2]


def test_a_repair_that_passes_nothing_still_replaces_a_file_that_passes_nothing(tmp_path: Path) -> None:
    scores = {
        "broken": DraftScore(0, ["compile error"], compiles=False), "wrong": DraftScore(0, ["mismatch"]),
        "broken again": DraftScore(0, ["other error"], compiles=False), "right": DraftScore(4, []),
    }
    best, prompts = _run(tmp_path, ["broken", "wrong", "broken again", "right"], scores, calls=4, repair=True)
    assert best == "right"
    assert "mismatch" in prompts[2] and "compile error" not in prompts[2]
    assert "mismatch" in prompts[3]  # a file that compiles is not given up for one that does not


def test_best_of_drafts_never_shows_a_problem(tmp_path: Path) -> None:
    scores = {"a": DraftScore(2, ["P1"]), "b": DraftScore(3, ["P2"]), "tie": DraftScore(3, [])}
    best, prompts = _run(tmp_path, ["a", "b", "tie", "a"], scores, calls=4, repair=False)
    assert best == "b" and prompts == ["TASK"] * 4


def test_unusable_and_failed_answers_only_cost_their_call(tmp_path: Path) -> None:
    best, prompts = _run(tmp_path, ["bad", None, "a", "bad"], {"a": DraftScore(1, ["P"])}, calls=4, repair=True)
    assert best == "a" and prompts[:3] == ["TASK"] * 3 and "P" in prompts[3]
    with pytest.raises(ValueError, match="No usable draft"):
        _run(tmp_path, ["bad"] * 2, {}, calls=2, repair=True)


class _Client(LLMClient):
    def __init__(self, answers):
        self.answers, self.prompts = answers, []

    def generate(self, prompt, system_prompt=None, **_):
        self.prompts.append(prompt)
        return LLMResponse(text=self.answers[len(self.prompts) - 1], input_tokens=10, output_tokens=5, model="m")


WRONG = "pub fn add(a: i32, b: i32) -> i32 { a.wrapping_sub(b) }\npub fn twice(x: i32) -> i32 { x.wrapping_mul(2) }\n"
RIGHT = WRONG.replace("wrapping_sub", "wrapping_add")
BROKEN = WRONG.replace("i32 { a", "i32 { missing_name + a")


@pytest.mark.parametrize("mode, answers, accepted, calls", [
    ("llm_only", [WRONG], 1, 1),
    ("draft_repair", [WRONG, RIGHT], 2, 2),
    ("draft_repair", [BROKEN, RIGHT], 2, 2),
    ("best_of_drafts", [WRONG, RIGHT, WRONG, WRONG], 2, 4),
])
def test_modes_end_to_end(tmp_path: Path, mode, answers, accepted, calls) -> None:
    library = tmp_path / "corpus" / "calc"
    library.mkdir(parents=True)
    (library / "calc.c").write_text(
        "int add(int a, int b) { return (int)((unsigned)a + (unsigned)b); }\n"
        "int twice(int x) { return (int)((unsigned)x * 2u); }\n", encoding="utf-8")
    config = load_config("research/v3_development_sonnet55.yaml")
    config.validation.differential_test_inputs = 60
    client = _Client(answers)
    row, = run_benchmarks(tmp_path / "corpus", tmp_path / "out" / "r.csv", config, client, modes=[mode])
    assert (row["fully_safe_accepted_units"], row["llm_calls"]) == (accepted, calls)
    assert len(client.prompts) == calls
    if mode == "draft_repair":
        assert client.prompts[1].startswith(client.prompts[0])
        assert ("missing_name" if answers[0] == BROKEN else "Rust output") in client.prompts[1]
        drafts = json.loads((Path(row["run_dir"]) / "synthesis" / "drafts.json").read_text())
        assert [d["kept"] for d in drafts] == [True, True]
