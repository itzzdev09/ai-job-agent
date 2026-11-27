"""
One way to ask Claude for structured output, three ways to get there.

The project needs a model for three jobs - tailoring the resume, parsing hiring
posts, drafting outreach - and until now each one hard-coded the Anthropic SDK
and an API key. That is the wrong dependency for someone who already pays for
Claude Pro: a subscription is not an API key, and buying credits to use a model
you already have access to is a bad trade.

So the call is resolved at runtime, best available first:

1. **`cli`** - the Claude Code CLI, if it is installed. It authenticates with
   the Pro subscription, so this is fully automatic with no API key and no
   per-token cost. This is the preferred backend.
2. **`api`** - the Anthropic SDK, if ANTHROPIC_API_KEY is set. Fastest and most
   reliable, but metered.
3. **manual** - neither available: raise `LLMUnavailable` carrying the fully
   assembled prompt, so the caller can write it to a file for the user to paste
   into Claude by hand and feed the reply back.

Manual mode is not a degraded path. Every validation that runs on an API
response runs identically on a pasted one - the model call moves out of the
pipeline, the guardrails never do.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from config.logger import get_logger
from config.settings import Settings, get_settings

logger = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)

# Where the Claude CLI installs on Windows when it isn't on PATH.
CLI_CANDIDATES = (
    Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "claude" / "claude.exe",
    Path.home() / ".local" / "bin" / "claude.exe",
    Path.home() / ".claude" / "local" / "claude.exe",
)

CLI_TIMEOUT_SECONDS = 300
# Raised from 180 during a live batch run on 11 Aug 2026: ~43% of tailoring
# calls (3 of 7) timed out at 180s under normal load, each one wasting the
# 3 minutes it ran before failing. 300s trades a slower worst case for a
# much lower failure rate - apply_batch already treats a timeout as one
# job's bad luck and moves on, so this just makes that the less common path.


class LLMUnavailable(RuntimeError):
    """
    No automatic backend is available.

    Carries the assembled prompt so the caller can offer manual mode rather
    than just failing.
    """

    def __init__(self, prompt: str, message: str = "") -> None:
        super().__init__(message or "No LLM backend available (no Claude CLI, no API key).")
        self.prompt = prompt


def find_claude_cli() -> Path | None:
    """Locate the Claude CLI on PATH, then in the usual install locations."""
    found = shutil.which("claude")
    if found:
        return Path(found)
    return next((path for path in CLI_CANDIDATES if path.exists()), None)


def available_backend(settings: Settings | None = None) -> str:
    """
    Which backend a call would use right now: 'cli', 'api', or 'none'.

    Honours an explicit `llm.backend` in config; 'auto' prefers the CLI because
    it costs nothing on top of a Pro subscription.
    """
    settings = settings or get_settings()
    configured = (settings.llm.backend or "auto").lower()

    if configured == "cli":
        return "cli" if find_claude_cli() else "none"
    if configured == "api":
        return "api" if settings.anthropic_api_key else "none"
    if configured == "manual":
        return "none"

    if find_claude_cli():
        return "cli"
    if settings.anthropic_api_key:
        return "api"
    return "none"


def extract_json(raw: str) -> dict | list:
    """
    Pull a JSON value out of a model reply.

    Tolerates what a copy-paste actually produces: a bare object, a ```json
    fence, or JSON surrounded by prose. Shared by every manual path so the
    three agents cannot drift apart on what they accept.
    """
    text = raw.strip()

    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()

    if not text.startswith(("{", "[")):
        starts = [pos for pos in (text.find("{"), text.find("[")) if pos != -1]
        ends = [pos for pos in (text.rfind("}"), text.rfind("]")) if pos != -1]
        if not starts or not ends:
            raise ValueError("No JSON found in the response.")
        text = text[min(starts) : max(ends) + 1]

    try:
        # strict=False permits literal control characters inside strings, which
        # is what a model emits constantly here: an email body has real line
        # breaks in it, and it writes them as newlines rather than \n escapes.
        # Strict parsing rejects those, which failed every single outreach draft.
        return json.loads(text, strict=False)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Response is not valid JSON: {exc}") from exc


def parse_into(raw: str, model_cls: type[T]) -> T:
    """Parse a model reply into a pydantic model, with a readable error on failure."""
    data = extract_json(raw)
    try:
        return model_cls.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"Reply did not match the expected shape: {exc}") from exc


def with_schema(user: str, model_cls: type[BaseModel]) -> str:
    """Append the required output shape to the user content."""
    schema = json.dumps(model_cls.model_json_schema(), indent=2)
    return "\n".join([
        user,
        "",
        "---",
        "",
        "## Required output format",
        "",
        "Reply with JSON only - no prose, no explanation, no markdown fence - "
        "matching this schema:",
        "",
        "```json",
        schema,
        "```",
    ])


def build_prompt(system: str, user: str, model_cls: type[BaseModel]) -> str:
    """
    Assemble one self-contained prompt: rules, content, and required shape.

    This is what manual mode writes to a file, so what the user pastes into
    Claude is exactly what the automatic path would have sent.
    """
    return "\n".join([system, "", "---", "", with_schema(user, model_cls)])


def _complete_with_cli(system: str, user: str, cli: Path, model_cls: type[BaseModel]) -> str:
    """
    Run a prompt through the Claude CLI and return its text reply.

    Three things here are load-bearing:

    - **The content goes on stdin, not argv.** Windows caps a command line at
      about 32k characters and raises WinError 206 past it. The prompts this
      project builds - a batch of outreach messages, or the whole master resume
      - go well beyond that, so passing them as an argument fails on exactly
      the calls that matter. The system prompt stays on argv because it is a
      few KB and needs its own flag.
    - **`--system-prompt` replaces Claude Code's default.** Without it every
      call drags in the coding-agent system prompt: tens of thousands of tokens
      of irrelevant context per parse, charged against the subscription, plus a
      model primed to write code rather than follow these instructions.
    - **Tools are disabled.** These calls are pure text transformation. A model
      that can read files or run commands during a resume-tailoring call is a
      surprise waiting to happen, not a feature.
    """
    command = [
        str(cli),
        "-p",
        "--output-format", "json",
        "--system-prompt", system,
        "--allowed-tools", "",
    ]
    logger.info("Calling Claude via the CLI (%d chars in)", len(user))

    try:
        process = subprocess.run(
            command, input=user.encode("utf-8"), capture_output=True,
            timeout=CLI_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Claude CLI timed out after {CLI_TIMEOUT_SECONDS}s. Long prompts on a "
            "busy connection can exceed this - raise CLI_TIMEOUT_SECONDS if it recurs."
        ) from exc

    stdout = _decode_cli_bytes(process.stdout)
    stderr = _decode_cli_bytes(process.stderr)

    if process.returncode != 0:
        # A nonzero exit with empty stderr was observed live on 11 Aug 2026 -
        # the CLI's actual complaint may land on stdout (its normal channel,
        # since --output-format json writes there) rather than stderr, and
        # the old message threw that away, making a real failure look like a
        # silent one. Both streams are included now so it doesn't happen again.
        detail = stderr.strip() or stdout.strip()
        raise RuntimeError(
            f"Claude CLI failed (exit {process.returncode}): {detail[:400]}"
        )

    return _unwrap_cli_output(stdout)


def _decode_cli_bytes(data: bytes) -> str:
    """
    Decode the CLI subprocess's stdout/stderr bytes.

    On Windows, the CLI (a Node process) occasionally writes a handful of
    punctuation characters - an em dash, a curly quote - as a single
    Windows-1252 byte in the middle of otherwise-valid UTF-8 output. Decoding
    the whole payload as strict UTF-8 raises on that byte; decoding with
    errors="replace" silently swaps it for U+FFFD, which was then found baked
    into a real cold-email subject line ("background <?> interested") on 26
    Aug 2026 - a corrupted character mailed to a real recruiter. surrogateescape
    preserves the exact offending byte instead of discarding it, so it can be
    recovered as cp1252 while every properly-encoded UTF-8 character around it
    decodes normally.
    """
    text = data.decode("utf-8", errors="surrogateescape")
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in text):
        return text
    return "".join(
        bytes([ord(ch) - 0xDC00]).decode("cp1252", errors="replace")
        if 0xDC80 <= ord(ch) <= 0xDCFF else ch
        for ch in text
    )


def _unwrap_cli_output(stdout: str) -> str:
    """Pull the reply text out of the CLI's JSON envelope."""
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        return stdout  # already plain text

    if not isinstance(envelope, dict):
        return stdout

    if envelope.get("is_error"):
        raise RuntimeError(
            f"Claude CLI reported an error: {str(envelope.get('result'))[:300]}"
        )

    cost = envelope.get("total_cost_usd")
    if cost:
        logger.debug("CLI call cost %.4f USD equivalent of subscription usage", cost)

    return envelope.get("result", stdout)


def _complete_with_api(system: str, user: str, model_cls: type[T], settings: Settings) -> T:
    """Structured call through the Anthropic SDK."""
    import anthropic

    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    response = client.messages.parse(
        model=settings.llm.model,
        max_tokens=settings.llm.max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=model_cls,
    )
    return response.parsed_output


def complete(
    system: str, user: str, model_cls: type[T], settings: Settings | None = None
) -> T:
    """
    Get structured output from Claude, however this machine can reach it.

    Raises LLMUnavailable (carrying the prompt) when there is no automatic
    backend, which is the signal for a caller to offer manual mode.
    """
    settings = settings or get_settings()
    backend = available_backend(settings)

    if backend == "cli":
        # The schema instruction rides with the user content, not the system
        # prompt, so both backends are told the required shape the same way.
        raw = _complete_with_cli(
            system, with_schema(user, model_cls), find_claude_cli(), model_cls
        )
        return parse_into(raw, model_cls)

    if backend == "api":
        return _complete_with_api(system, user, model_cls, settings)

    raise LLMUnavailable(build_prompt(system, user, model_cls))


def describe_backend(settings: Settings | None = None) -> str:
    """One line on how model calls will be made, for CLI output and setup checks."""
    settings = settings or get_settings()
    backend = available_backend(settings)
    if backend == "cli":
        return f"Claude CLI at {find_claude_cli()} (uses your subscription, no API key)"
    if backend == "api":
        return f"Anthropic API, model {settings.llm.model} (metered)"
    return (
        "No automatic backend - manual mode only.\n"
        "  Either install the Claude CLI (npm install -g @anthropic-ai/claude-code), "
        "which uses your Claude Pro subscription,\n"
        "  or set ANTHROPIC_API_KEY in .env,\n"
        "  or keep using --manual and paste prompts into Claude yourself."
    )
