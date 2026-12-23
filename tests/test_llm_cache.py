from safemap.config import LLMConfig
from safemap.llm.client import CachedLLMClient, LLMResponse, StaticLLMClient, build_client


def test_restart_replays_identical_prompts_without_calling_the_model(tmp_path):
    first = CachedLLMClient(StaticLLMClient(["one", "two"]), tmp_path, "m")
    assert first.generate("p", "s").text == "one"
    assert first.generate("p", "other system").text == "two"
    # A restarted run: the inner client would fail if called at all.
    again = CachedLLMClient(StaticLLMClient([]), tmp_path, "m")
    assert again.generate("p", "s").text == "one"
    assert again.generate("p", "other system").text == "two"


def test_a_repeated_request_is_a_new_sample_and_a_restart_replays_both(tmp_path):
    """bundle_run2-4: best-of-3 samples 2 and 3 send the same request, and the
    cache answered sample 3 with sample 2's text."""
    first = CachedLLMClient(StaticLLMClient(["one", "two"]), tmp_path, "m")
    assert [first.generate("p", temperature=0.7).text for _ in range(2)] == ["one", "two"]
    again = CachedLLMClient(StaticLLMClient(["three"]), tmp_path, "m")
    assert [again.generate("p", temperature=0.7).text for _ in range(3)] == ["one", "two", "three"]


def test_cache_is_keyed_by_model(tmp_path):
    CachedLLMClient(StaticLLMClient(["a"]), tmp_path, "m1").generate("p")
    assert CachedLLMClient(StaticLLMClient(["b"]), tmp_path, "m2").generate("p").text == "b"


def test_cache_only_when_the_environment_names_a_directory(tmp_path, monkeypatch):
    config = LLMConfig(provider="claude_code", model="m")
    monkeypatch.delenv("SAFEMAP_LLM_CACHE", raising=False)
    assert not isinstance(build_client(config), CachedLLMClient)
    monkeypatch.setenv("SAFEMAP_LLM_CACHE", str(tmp_path))
    assert isinstance(build_client(config), CachedLLMClient)
    agent = LLMConfig(provider="claude_code_agent", model="m", transcript_dir=str(tmp_path / "t"))
    assert not isinstance(build_client(agent), CachedLLMClient)  # an agent edits files


def test_translation_units_do_not_depend_on_the_hash_seed():
    """A restarted run must send the same prompts in the same order, or the
    response cache misses (Python randomizes str hashing per process)."""
    import os, subprocess, sys
    script = (
        "from safemap.analysis.dependency_graph import strongly_connected_components as s;"
        "g={n:{f'f{i}' for i in range(30)} - {n} for n in [f'f{i}' for i in range(30)]};"
        "g.update({f'g{i}':{f'h{j}' for j in range(20)} for i in range(5)});"
        "print(s(g))"
    )
    outputs = {
        subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True,
                       env={**os.environ, "PYTHONHASHSEED": str(seed)}).stdout
        for seed in range(1, 6)
    }
    assert len(outputs) == 1


def test_a_timed_out_request_is_not_asked_again(tmp_path):
    """bundle_run3: a 20-minute call that timed out was repeated on every restart."""
    import pytest
    from safemap.llm.client import CachedLLMClient, LLMClient, ModelTimeout

    class Slow(LLMClient):
        calls = 0

        def generate(self, prompt, system_prompt=None, **kwargs):
            Slow.calls += 1
            raise ModelTimeout("Claude Code did not finish in 1200s")

    for _ in range(2):  # the run and its restart
        with pytest.raises(ModelTimeout, match="1200s"):
            CachedLLMClient(Slow(), tmp_path, "m").generate("p")
    assert Slow.calls == 1


def test_effort_reaches_the_cli_and_has_its_own_cache_entries(tmp_path, monkeypatch):
    import json
    import subprocess
    from safemap.llm import client as module

    commands = []

    def run(command, **kwargs):
        commands.append(command)
        reply = {"type": "result", "result": f"answer {len(commands)}", "usage": {}, "modelUsage": {}}
        return subprocess.CompletedProcess(command, 0, json.dumps(reply), "")

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setenv("SAFEMAP_LLM_CACHE", str(tmp_path))
    default = LLMConfig(provider="claude_code", model="m")
    high = LLMConfig(provider="claude_code", model="m", effort="high")
    assert build_client(default).generate("p").text == "answer 1"
    assert build_client(high).generate("p").text == "answer 2"  # not the default's answer
    assert "--effort" not in commands[0]
    assert commands[1][commands[1].index("--effort") + 1] == "high"
