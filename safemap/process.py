from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .models import CommandResult


def run_command(
    command: list[str],
    cwd: Path,
    timeout: float = 120.0,
    env: dict[str, str] | None = None,
) -> CommandResult:
    start = time.monotonic()
    executable = command[0]
    if shutil.which(executable) is None:
        return CommandResult(
            command=command,
            cwd=str(cwd),
            exit_code=None,
            duration_seconds=time.monotonic() - start,
            status="unsupported",
            reason=f"Executable not found: {executable}",
        )
    with subprocess.Popen(
        command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        streams = [_Capture(process.stdout), _Capture(process.stderr)]
        try:
            for stream in streams:
                stream.join(max(0.0, start + timeout - time.monotonic()))
            process.wait(max(0.0, start + timeout - time.monotonic()))
            timed_out = any(stream.is_alive() for stream in streams)
        except subprocess.TimeoutExpired:
            timed_out = True
        except BaseException:
            process.kill()
            raise
        if timed_out:
            process.kill()
            for stream in streams:
                stream.join()
    return CommandResult(
        command=command,
        cwd=str(cwd),
        exit_code=None if timed_out else process.returncode,
        stdout=streams[0].text(),
        stderr=streams[1].text(),
        duration_seconds=time.monotonic() - start,
        status="passed" if not timed_out and process.returncode == 0 else "failed",
        reason=f"Timed out after {timeout} seconds" if timed_out else None,
    )


class _Capture(threading.Thread):
    """Reads a stream to its end, keeping its first 64 MB and last 1 MB: a
    program that prints without end must not fill the memory."""
    HEAD, TAIL = 64 * 2**20, 2**20

    def __init__(self, stream):
        super().__init__(daemon=True)
        self.stream, self.head, self.tail, self.dropped = stream, bytearray(), bytearray(), False
        self.start()

    def run(self) -> None:
        while chunk := os.read(self.stream.fileno(), 2**16):
            room = self.HEAD - len(self.head)
            self.head += chunk[:room]
            self.tail += chunk[room:]
            if len(self.tail) > 2 * self.TAIL:
                del self.tail[:-self.TAIL]
                self.dropped = True

    def text(self) -> str:
        cut = b"\n[output cut]\n" if self.dropped else b""
        text = (self.head + cut + self.tail).decode("utf-8", errors="replace")
        return text.replace("\r\n", "\n").replace("\r", "\n")


def run_parallel(task, count: int, work: Path) -> list:
    """[task(0, dir), task(1, dir), ...], four at a time, each in a directory of
    its own so that programs writing files cannot meet."""
    def one(index: int):
        cwd = work / f"run_{index}"
        cwd.mkdir(parents=True, exist_ok=True)
        return task(index, cwd)
    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(one, range(count)))

