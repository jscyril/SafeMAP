from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from ..config import LLMConfig


@dataclass
class LLMResponse:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    raw: dict | None = None
    retries: int = 0


# Transient provider overload is retried with exponential backoff (about 12
# minutes in total); the retry count is recorded so cost and latency stay
# auditable. Exhausted retries raise ProviderUnavailable.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_RETRIES = 10


class ModelTimeout(RuntimeError):
    """The model did not answer in time (cached: a restart does not wait again)."""


class ProviderUnavailable(RuntimeError):
    """The provider stayed unavailable after all retries (infrastructure, not method, failure)."""


class QuotaExhausted(ProviderUnavailable):
    """A daily (not per-minute) quota is used up: retrying today cannot succeed."""


# Phrases providers use for daily limits (Gemini quota ids, Groq TPD/RPD,
# OpenRouter free-models-per-day). Per-minute limits are retried instead.
DAILY_QUOTA_MARKERS = (
    "perday", "per day", "per-day", "tokens per day", "requests per day",
    "(tpd)", "(rpd)", "free-models-per-day",
)


def _backoff(attempt: int) -> float:
    return min(120.0, 4.0 * 2 ** (attempt - 1))


class LLMClient(ABC):
    @abstractmethod
    def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        max_tokens: int | None = None,
        timeout: float | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        raise NotImplementedError


class OpenAICompatibleClient(LLMClient):
    def __init__(self, config: LLMConfig):
        self.config = config

    def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        max_tokens: int | None = None,
        timeout: float | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        key = os.getenv(self.config.api_key_env)
        if not key:
            raise MissingAPIKey(_missing_key_message(self.config))
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        payload = json.dumps({
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature if temperature is None else temperature,
            "max_tokens": max_tokens or self.config.max_tokens,
        }).encode("utf-8")
        request = urllib.request.Request(
            self.config.base_url.rstrip("/") + "/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                # Some providers' edge (Groq) rejects the default urllib agent.
                "User-Agent": "safemap/0.1",
            },
            method="POST",
        )
        retries = 0
        while True:
            try:
                with urllib.request.urlopen(
                    request, timeout=timeout or self.config.timeout_seconds
                ) as response:
                    data = json.loads(response.read())
                break
            except urllib.error.HTTPError as error:
                details = error.read().decode("utf-8", errors="replace")
                if error.code == 429 and _is_daily_quota(details):
                    raise QuotaExhausted(
                        _http_error_message(error.code, details, self.config)
                    ) from error
                if error.code in RETRYABLE_STATUS and retries < MAX_RETRIES:
                    retries += 1
                    time.sleep(_backoff(retries))
                    continue
                if error.code in RETRYABLE_STATUS:
                    raise ProviderUnavailable(
                        _http_error_message(error.code, details, self.config)
                    ) from error
                raise RuntimeError(
                    _http_error_message(error.code, details, self.config)
                ) from error
            except (urllib.error.URLError, TimeoutError) as error:
                if retries < MAX_RETRIES:
                    retries += 1
                    time.sleep(_backoff(retries))
                    continue
                raise ProviderUnavailable(
                    "LLM request failed before receiving a response. "
                    f"Provider={self.config.provider}, model={self.config.model}, "
                    f"base_url={self.config.base_url}. Underlying error: "
                    f"{getattr(error, 'reason', error)}"
                ) from error
        usage = data.get("usage", {})
        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content")
        if not text:
            raise RuntimeError(
                "Provider returned no content "
                f"(finish_reason={choice.get('finish_reason')!r}, "
                f"output_tokens={usage.get('completion_tokens')})"
            )
        return LLMResponse(
            text=text,
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
            model=data.get("model", self.config.model),
            raw=data,
            retries=retries,
        )


class FallbackLLMClient(LLMClient):
    """Try providers in order; move on for good when one is out of quota.

    Only provider exhaustion or outage moves to the next provider; ordinary
    errors (bad request, empty reply) are raised as before. `switches` records
    when each provider was dropped so runs that mix models stay auditable.
    """

    def __init__(self, clients: list[LLMClient], names: list[str] | None = None):
        self.clients = clients
        self.names = names or [getattr(item, "config", None) and item.config.model or str(i)
                               for i, item in enumerate(clients)]
        self.index = 0
        self.switches: list[dict[str, str]] = []

    def generate(self, prompt, system_prompt=None, *, max_tokens=None, timeout=None,
                 temperature=None) -> LLMResponse:
        while True:
            client = self.clients[self.index]
            extra = {} if temperature is None else {"temperature": temperature}
            try:
                return client.generate(
                    prompt, system_prompt, max_tokens=max_tokens, timeout=timeout, **extra,
                )
            except (ProviderUnavailable, MissingAPIKey) as error:
                if self.index + 1 >= len(self.clients):
                    raise ProviderUnavailable(
                        f"All providers exhausted ({', '.join(self.names)}): {error}"
                    ) from error
                self.switches.append({
                    "from": self.names[self.index],
                    "to": self.names[self.index + 1],
                    "reason": str(error)[:300],
                })
                self.index += 1


def build_client(config: LLMConfig) -> LLMClient:
    """The configured provider, followed by `llm.fallbacks` in order.

    With SAFEMAP_LLM_CACHE set, responses are kept in that directory and an
    identical request is answered from it: a run restarted after a usage-limit
    stop replays what it already received (not for the agent, which edits files).
    A request repeated within a run is a new sample, stored on its own.
    """
    cache = os.environ.get("SAFEMAP_LLM_CACHE")
    client = _build_client(config)
    if cache and config.provider != "claude_code_agent":
        model = f"{config.model}@{config.effort}" if config.effort else config.model
        return CachedLLMClient(client, Path(cache), model)
    return client


class CachedLLMClient(LLMClient):
    def __init__(self, inner: LLMClient, directory: Path, model: str):
        self.inner, self.directory, self.model = inner, Path(directory), model
        self.directory.mkdir(parents=True, exist_ok=True)
        self.asked: Counter[str] = Counter()

    def generate(self, prompt, system_prompt=None, *, max_tokens=None, timeout=None,
                 temperature=None) -> LLMResponse:
        key = hashlib.sha256(json.dumps(
            [self.model, system_prompt, prompt, max_tokens, temperature]
        ).encode()).hexdigest()
        self.asked[key] += 1
        repeat = f"-{self.asked[key]}" if self.asked[key] > 1 else ""
        path = self.directory / f"{key}{repeat}.json"
        if path.exists():
            entry = json.loads(path.read_text(encoding="utf-8"))
            if "timeout" in entry:
                raise ModelTimeout(entry["timeout"])
            return LLMResponse(**entry)
        try:
            response = self.inner.generate(prompt, system_prompt, max_tokens=max_tokens,
                                           timeout=timeout, temperature=temperature)
            entry = dataclasses.asdict(response)
        except ModelTimeout as error:
            entry, response = {"timeout": str(error)}, error
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entry), encoding="utf-8")
        tmp.replace(path)  # never a half-written entry
        if isinstance(response, ModelTimeout):
            raise response
        return response


def _build_client(config: LLMConfig) -> LLMClient:
    if not config.fallbacks:
        return _single_client(config)
    configs = [config] + [
        dataclasses.replace(config, **{**item, "fallbacks": []}) for item in config.fallbacks
    ]
    return FallbackLLMClient(
        [_single_client(item) for item in configs],
        [item.model for item in configs],
    )


def _single_client(config: LLMConfig) -> LLMClient:
    if config.provider in {"claude_code", "claude_code_agent"}:
        return ClaudeCodeClient(config, agent=config.provider == "claude_code_agent")
    return OpenAICompatibleClient(config)


AGENT_INSTRUCTIONS = """

You are working in a Cargo library crate in the current directory. Do not return
the translation in your reply: write the complete file to src/lib.rs. It must compile with #![forbid(unsafe_code)].
You may run cargo build, cargo test and cargo clippy to check your work. Work
only inside this directory and do not access the network. When src/lib.rs is
final, reply DONE."""

# Words Claude Code uses when a subscription or rate limit stops a request
# ("You've hit your 5-hour limit · resets 4:20am").
USAGE_LIMIT = re.compile(
    r"usage limit|rate limit|hit your\b.*\blimit|limit reached|overloaded", re.IGNORECASE,
)


class ClaudeCodeClient(LLMClient):
    """Claude Code (`claude -p`) in a bubblewrap sandbox.

    The sandbox holds a fresh, empty working folder, the Claude Code binary
    and, for the agent, the Rust toolchain (read-only). It does not hold the
    SafeMAP repository, the user's ~/.claude (memory, transcripts, settings,
    CLAUDE.md) or MCP servers; only the login file is bound in, so token
    refreshes persist. The network is shared because the API needs it.

    agent=False: no tools at all; the reply is the response (SafeMAP lanes).
    agent=True: file and shell tools on a Cargo crate; the response is the
    crate's src/lib.rs (the one-shot direct lane, as an agent baseline). The
    full agent transcript is written to `llm.transcript_dir`.

    Temperature and max_tokens cannot be set through the CLI and are ignored.
    """

    def __init__(self, config: LLMConfig, *, agent: bool = False):
        self.config = config
        self.agent = agent
        if agent and not config.transcript_dir:
            raise ValueError("llm.transcript_dir is required for claude_code_agent (audit trail)")
        if shutil.which("bwrap") is None or shutil.which("claude") is None:
            raise RuntimeError("claude_code providers need `bwrap` and `claude` on PATH")

    def generate(self, prompt, system_prompt=None, *, max_tokens=None, timeout=None,
                 temperature=None) -> LLMResponse:
        with tempfile.TemporaryDirectory(prefix="safemap-claude-") as temp:
            root = Path(temp)
            work, home, cfg = root / "work", root / "home", root / "cfg"
            for item in (work, home, cfg):
                item.mkdir()
            (cfg / ".credentials.json").touch()
            if self.agent:
                (work / "src").mkdir()
                (work / "src" / "lib.rs").write_text("", encoding="utf-8")
                (work / "Cargo.toml").write_text(
                    '[package]\nname = "translation"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\n',
                    encoding="utf-8",
                )
                prompt = prompt + AGENT_INSTRUCTIONS
            command = sandbox_command(root, agent=self.agent) + [
                "claude", "-p", "--model", self.config.model,
                "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence",
                "--system-prompt", system_prompt or "You translate C code into safe Rust.",
                *(["--effort", self.config.effort] if self.config.effort else []),
            ] + ([
                "--tools", "Read,Write,Edit,Bash,Glob,Grep", "--permission-mode", "bypassPermissions",
                "--output-format", "stream-json", "--verbose",
            ] if self.agent else ["--tools", "", "--output-format", "json"])
            try:
                run = subprocess.run(command, input=prompt, capture_output=True, text=True,
                                     timeout=timeout or self.config.timeout_seconds)
            except subprocess.TimeoutExpired as error:
                raise ModelTimeout(f"Claude Code did not finish in {error.timeout:.0f}s") from error
            if self.agent:
                self._save_transcript(prompt, run.stdout)
            result = _last_result(run.stdout)
            if result is None:
                # No result at all: the CLI or the service failed, not the method.
                raise ProviderUnavailable(f"Claude Code failed (exit {run.returncode}): "
                                          f"{(run.stderr or run.stdout)[-800:]}")
            text = result.get("result") or ""
            if result.get("is_error"):
                if USAGE_LIMIT.search(text):
                    raise ProviderUnavailable(f"Claude Code limit: {text[:300]}")
                raise RuntimeError(f"Claude Code error: {text[:800]}")
            if self.agent:
                reply = text
                text = (work / "src" / "lib.rs").read_text(encoding="utf-8", errors="replace")
                if not text.strip() and "fn " in reply and "{" in reply:
                    text = reply  # the file was returned instead of written
                if not text.strip():
                    raise RuntimeError("The agent left src/lib.rs empty")
        usage = result.get("usage") or {}
        models = list(result.get("modelUsage") or {})
        return LLMResponse(
            text=text,
            input_tokens=sum(usage.get(k, 0) for k in (
                "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
            output_tokens=usage.get("output_tokens", 0),
            model=",".join(models) or self.config.model,
            raw=result,
        )

    def _save_transcript(self, prompt: str, stream: str) -> None:
        folder = Path(self.config.transcript_dir)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
        (folder / f"{stamp}-{digest}.jsonl").write_text(stream, encoding="utf-8")


def sandbox_command(root: Path, *, agent: bool) -> list[str]:
    """bwrap arguments exposing only `root` (work, home, cfg), the system
    directories, Claude Code and, for the agent, the Rust toolchain."""
    home = Path.home()
    claude = Path(shutil.which("claude"))
    binds = ["--ro-bind", str(claude.parent), str(claude.parent),
             "--ro-bind", str(claude.resolve().parent.parent), str(claude.resolve().parent.parent)]
    path = [str(claude.parent), "/usr/bin"]
    env = []
    if agent:
        for name, var in ((".cargo", "CARGO_HOME"), (".rustup", "RUSTUP_HOME")):
            folder = Path(os.environ.get(var, home / name))
            binds += ["--ro-bind", str(folder), str(folder)]
            env += ["--setenv", var, str(folder)]
        path.insert(0, str(Path(os.environ.get("CARGO_HOME", home / ".cargo")) / "bin"))
    credentials = home / ".claude" / ".credentials.json"
    return [
        "bwrap", "--unshare-all", "--share-net", "--die-with-parent", "--new-session", "--clearenv",
        "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/sbin",
        "--ro-bind", "/etc", "/etc", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        *binds,
        "--bind", str(root), str(root),
        "--bind", str(credentials), str(root / "cfg" / ".credentials.json"),
        "--chdir", str(root / "work"),
        "--setenv", "HOME", str(root / "home"), "--setenv", "PATH", ":".join(path),
        "--setenv", "CLAUDE_CONFIG_DIR", str(root / "cfg"), "--setenv", "DISABLE_AUTOUPDATER", "1",
        "--setenv", "LANG", "C.UTF-8", *env,
    ]


def _last_result(stdout: str) -> dict | None:
    """The final result object of `--output-format json` or `stream-json`."""
    for line in reversed(stdout.strip().splitlines()):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("type") == "result":
            return item
    return None


def _is_daily_quota(details: str) -> bool:
    normalized = details.lower()
    return any(marker in normalized for marker in DAILY_QUOTA_MARKERS)


class MissingAPIKey(RuntimeError):
    """The configured key variable is unset."""


class StaticLLMClient(LLMClient):
    """Deterministic client for tests and offline experiments."""

    def __init__(self, responses: dict[str, str] | list[str]):
        self.responses = responses
        self.index = 0

    def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        *,
        max_tokens: int | None = None,
        timeout: float | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        if isinstance(self.responses, dict):
            for marker, response in self.responses.items():
                if marker in prompt:
                    return LLMResponse(response, model="static")
            raise KeyError("No static LLM response matched the prompt")
        if self.index >= len(self.responses):
            raise IndexError("Static LLM responses exhausted")
        response = self.responses[self.index]
        self.index += 1
        return LLMResponse(response, model="static")


def _missing_key_message(config: LLMConfig) -> str:
    return (
        f"Missing API key environment variable `{config.api_key_env}` for "
        f"provider `{config.provider}` model `{config.model}` at `{config.base_url}`. "
        "Add the key to your environment or .env file before running LLM modes. "
        "For local OpenAI-compatible endpoints such as Ollama, set the configured "
        "API key variable to a placeholder value such as `dummy` if the server does "
        "not enforce authentication."
    )


def _http_error_message(code: int, details: str, config: LLMConfig) -> str:
    context = (
        f"LLM request failed with HTTP {code}. Provider={config.provider}, "
        f"model={config.model}, base_url={config.base_url}. "
    )
    normalized = details.lower()
    if code == 401 or "invalid api key" in normalized or "unauthorized" in normalized:
        return context + (
            f"Authentication failed. Check `{config.api_key_env}` and make sure "
            "the key belongs to the configured provider. Response: "
            f"{_compact(details)}"
        )
    if code == 429 or "quota" in normalized or "rate limit" in normalized:
        return context + (
            "Rate limit or quota was reached. Wait for the provider quota window "
            "to reset, reduce benchmark modes, or switch to a local/provider model "
            "with available capacity. Response: "
            f"{_compact(details)}"
        )
    if code == 404 and "model" in normalized:
        return context + (
            "The configured model was not found. Check the model name and provider "
            f"base URL. Response: {_compact(details)}"
        )
    return context + f"Response: {_compact(details)}"


def _compact(text: str, limit: int = 800) -> str:
    compacted = " ".join(text.split())
    return compacted if len(compacted) <= limit else compacted[: limit - 3] + "..."
