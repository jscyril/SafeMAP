import sys
from pathlib import Path

from safemap.process import _Capture, run_command


def _python(code: str, tmp_path: Path, timeout: float = 20):
    return run_command([sys.executable, "-c", code], tmp_path, timeout=timeout)


def test_output_exit_code_and_newlines(tmp_path: Path) -> None:
    run = _python("import sys; sys.stdout.write('a\\r\\nb'); sys.stderr.write('é'); sys.exit(3)", tmp_path)
    assert (run.status, run.exit_code, run.stdout, run.stderr, run.reason) == ("failed", 3, "a\nb", "é", None)
    assert _python("print(1)", tmp_path).status == "passed"


def test_endless_output_is_cut_and_still_times_out(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(_Capture, "HEAD", 1000)
    monkeypatch.setattr(_Capture, "TAIL", 100)
    run = _python("import sys\nprint('first', flush=True)\nwhile True: sys.stderr.write('x' * 1000)", tmp_path, 2)
    assert (run.status, run.exit_code, run.stdout) == ("failed", None, "first\n")
    assert "Timed out" in run.reason and 1000 < len(run.stderr) < 2000


def test_the_end_of_a_long_output_is_kept(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(_Capture, "HEAD", 1000)
    monkeypatch.setattr(_Capture, "TAIL", 100)
    run = _python("import sys; sys.stderr.write('x' * 500000 + 'runtime error: last')", tmp_path)
    assert run.status == "passed" and run.stderr.startswith("xxx") and run.stderr.endswith("runtime error: last")


def test_a_silent_program_times_out(tmp_path: Path) -> None:
    run = _python("import time; time.sleep(30)", tmp_path, 1)
    assert run.status == "failed" and "Timed out" in run.reason and run.duration_seconds < 10
