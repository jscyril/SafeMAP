"""SAFEMAP_VALIDATION_CACHE: a restart reuses behaviour verdicts it already has."""
from pathlib import Path

from safemap.validation import unit_harness
from safemap.validation.unit_harness import UnitBehavior, validate_units


def _setup(tmp_path: Path, monkeypatch):
    c_source = tmp_path / "lib.c"
    c_source.write_text("int f(int x) { return x; }\n")
    crate = tmp_path / "crate"
    (crate / "src").mkdir(parents=True)
    (crate / "src" / "lib.rs").write_text("pub fn f(x: i32) -> i32 { x }\n")
    calls = []

    def fake(*args, **kwargs):
        calls.append(1)
        return {"u1": UnitBehavior("u1", "f", "passed", "ok", defined_cases=3, matched=3)}

    monkeypatch.setattr(unit_harness, "_validate_units", fake)
    monkeypatch.setenv("SAFEMAP_VALIDATION_CACHE", str(tmp_path / "cache"))
    return c_source, crate, calls


def _run(c_source, crate, tmp_path, seed=1):
    return validate_units(c_source, crate, tmp_path / "work", [], [], [], ["u1"], cases=10, seed=seed)


def test_second_identical_validation_is_served_from_the_cache(tmp_path, monkeypatch):
    c_source, crate, calls = _setup(tmp_path, monkeypatch)
    first = _run(c_source, crate, tmp_path)
    second = _run(c_source, crate, tmp_path)
    assert len(calls) == 1
    assert second == first and second["u1"].matched == 3


def test_changed_rust_code_or_seed_is_validated_again(tmp_path, monkeypatch):
    c_source, crate, calls = _setup(tmp_path, monkeypatch)
    _run(c_source, crate, tmp_path)
    (crate / "src" / "lib.rs").write_text("pub fn f(x: i32) -> i32 { x + 0 }\n")
    _run(c_source, crate, tmp_path)
    _run(c_source, crate, tmp_path, seed=2)
    assert len(calls) == 3


def test_no_cache_without_the_variable(tmp_path, monkeypatch):
    c_source, crate, calls = _setup(tmp_path, monkeypatch)
    monkeypatch.delenv("SAFEMAP_VALIDATION_CACHE")
    _run(c_source, crate, tmp_path)
    _run(c_source, crate, tmp_path)
    assert len(calls) == 2
