"""Wrapper around `claude -p` for headless droplet generation."""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from typing import Any

from . import config

FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.MULTILINE)


@dataclass
class ClaudeResult:
    ok: bool
    data: Any = None            # parsed JSON payload from the model
    raw: str = ""               # raw result text
    error: str | None = None
    duration_ms: float | None = None
    cost_usd: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    thinking_tokens: int | None = None   # part of output_tokens, when the CLI says
    model: str | None = None
    num_turns: int | None = None
    repaired: bool = False


SAFEGUARD_RE = re.compile(r"safeguards flagged|violate our usage policy", re.IGNORECASE)


def refused_by_safeguards(res: ClaudeResult) -> bool:
    """The model's safety classifiers refused the prompt itself.

    Not a transient error: the same prompt to the same model is refused again. The
    classifiers judge the whole prompt, so one document in it is enough.
    """
    return not res.ok and bool(SAFEGUARD_RE.search(res.error or res.raw or ""))


TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


def _loads(text: str) -> Any:
    """json.loads, tolerant of the ways models break long multi-line strings.

    strict=False is the important one: excerpts are markdown, so the model routinely
    puts real newlines and tabs inside JSON strings, which strict JSON forbids.
    """
    try:
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        return json.loads(TRAILING_COMMA_RE.sub(r"\1", text), strict=False)


def extract_json(text: str) -> Any:
    """Pull a JSON object out of a model response that may carry fences or prose."""
    if not text:
        raise ValueError("empty response")
    cleaned = FENCE_RE.sub("", text).strip()
    try:
        return _loads(cleaned)
    except json.JSONDecodeError:
        pass
    # Fall back to the outermost {...} span.
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            return _loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ValueError(f"could not parse JSON: {exc}") from exc
    raise ValueError("no JSON object found in response")


REPAIR_PROMPT = """The text below was supposed to be a single valid JSON object but it
does not parse. Repair it and return ONLY the corrected JSON - no prose, no markdown
fences, no commentary.

Keep every field and all of the original wording. Fix only the JSON syntax: escape any
quotes, backslashes, newlines and control characters that appear inside string values,
close any unterminated string or bracket, and remove trailing commas. If the text was cut
off mid-way, drop the incomplete trailing element so that what remains is valid.

<broken>
{{broken}}
</broken>
"""


EFFORTS = ("low", "medium", "high", "xhigh", "max")
MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".gif": "image/gif", ".webp": "image/webp"}


def _media_type(path: str, data: bytes) -> str:
    # Trust the bytes over the extension: pbs.twimg.com serves PNG and JPEG alike.
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"GIF":
        return "image/gif"
    return MEDIA_TYPES.get(os.path.splitext(path)[1].lower(), "image/jpeg")


def _image_message(prompt: str, images: list[str]) -> str:
    content: list[dict] = [{"type": "text", "text": prompt}]
    for n, path in enumerate(images, start=1):
        try:
            data = open(path, "rb").read()
        except OSError:
            continue
        content.append({"type": "text", "text": f"[image {n}]"})
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": _media_type(path, data),
            "data": base64.b64encode(data).decode("ascii")}})
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


class LockdownError(RuntimeError):
    """The CLI would hand the model tools it must not have."""


def lockdown_flags(allowed_tools: list[str] | None) -> list[str]:
    """Flags that leave the model exactly `allowed_tools`, and nothing else.

    Every prompt carries text from the web, so what the model can do with it has to be
    fixed here rather than hoped for. `--tools` is what removes a tool: `--allowedTools`
    only pre-approves, and a tool that needs no approval (reading a file, say) would
    still run. MCP servers, skills and commands are switched off, and `dontAsk` denies
    whatever is not pre-approved instead of waiting on a prompt nobody will answer.
    """
    tools = ",".join(allowed_tools or [])
    flags = ["--tools", tools, "--disallowedTools", "mcp__*", "--strict-mcp-config",
             "--setting-sources", "", "--disable-slash-commands",
             "--no-session-persistence",
             "--permission-mode", "dontAsk"]
    if tools:
        flags += ["--allowedTools", tools]
    return flags


def reported_tools(allowed_tools: list[str] | None) -> tuple[set[str], set[str]]:
    """The (tools, MCP servers) the CLI says a session with these flags would have.

    It prints them in its first stream event, before any request, so this needs neither
    a login nor a model call.
    """
    cmd = [config.CLAUDE_BIN, "-p", "--model", "sonnet", *lockdown_flags(allowed_tools),
           "--output-format", "stream-json", "--verbose"]
    config.WORK_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(config.WORK_DIR)) as workdir:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, cwd=workdir,
                                env=_child_env())
        timer = threading.Timer(120, proc.kill)
        timer.start()
        try:
            proc.stdin.write("Reply OK.")
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict) and event.get("type") == "system" \
                        and event.get("subtype") == "init":
                    servers = {str(s.get("name") if isinstance(s, dict) else s)
                               for s in event.get("mcp_servers") or []}
                    return set(event.get("tools") or []), servers
        finally:
            # The init event is all that is wanted: stop before the model answers.
            timer.cancel()
            proc.kill()
            proc.wait()
    raise LockdownError("claude printed no init event")


TOOL_SETS = ([], ["WebSearch"], ["WebSearch", "WebFetch"])    # every set rain asks for

_lockdown: str | None = None     # None = not checked yet, "" = verified, else the problem


def verify_lockdown() -> None:
    """Refuse to go on unless the CLI honours the lockdown flags.

    The claude binary updates itself, so what a flag does today is checked once per
    process rather than trusted from the day this was written.
    """
    global _lockdown
    if _lockdown is None:
        # Anything going wrong while checking counts as not locked down.
        try:
            for wanted in TOOL_SETS:
                tools, servers = reported_tools(wanted)
                if tools != set(wanted) or servers:
                    raise LockdownError(
                        f"claude would start with tools {sorted(tools)} and MCP servers "
                        f"{sorted(servers)}, expected exactly {sorted(wanted)} and none")
            _lockdown = ""
        except Exception as exc:
            _lockdown = f"{type(exc).__name__}: {exc}" if not isinstance(exc, LockdownError) \
                else str(exc)
    if _lockdown:
        raise LockdownError(_lockdown)


def _child_env() -> dict[str, str]:
    """rain's environment without rain's own secrets, which claude has no use for."""
    return {k: v for k, v in os.environ.items()
            if k not in ("READECK_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")}


def run_json(prompt: str, **kwargs: Any) -> ClaudeResult:
    """Run expecting JSON, with one repair pass if the model's JSON does not parse.

    Long excerpts full of quotes and newlines are the common failure, and a repair pass
    is far cheaper than refetching the document and regenerating from scratch.
    """
    res = run(prompt, **kwargs)
    if res.ok or not res.raw or "JSON" not in (res.error or ""):
        return res

    repair = run(
        REPAIR_PROMPT.replace("{{broken}}", res.raw[:400_000]),
        model=kwargs.get("model", "sonnet"),
        timeout=600,
    )
    if not repair.ok:
        # Report the original failure; the repair attempt is an implementation detail.
        res.error = f"{res.error} (repair also failed: {repair.error})"
        res.cost_usd = (res.cost_usd or 0) + (repair.cost_usd or 0)
        return res

    repair.cost_usd = (res.cost_usd or 0) + (repair.cost_usd or 0)
    repair.repaired = True
    return repair


def run(
    prompt: str,
    *,
    model: str = "sonnet",
    allowed_tools: list[str] | None = None,
    timeout: int = 900,
    expect_json: bool = True,
    images: list[str] | None = None,
    effort: str | None = None,
) -> ClaudeResult:
    """Run claude headlessly with the prompt on stdin.

    stdin is used rather than argv so that very large documents are not limited by
    the OS argument size. With `images`, the prompt goes in as a stream-json message
    whose content carries each image as a block, labelled "[image N]" in order, so
    the prompt can cite them.
    """
    try:
        verify_lockdown()
        if list(allowed_tools or []) not in list(TOOL_SETS):
            raise LockdownError(f"tool set {allowed_tools} was never checked")
    except LockdownError as exc:
        return ClaudeResult(ok=False, error=f"not run: {exc}")
    cmd = [config.CLAUDE_BIN, "-p", "--model", model, *lockdown_flags(allowed_tools)]
    if effort:
        if effort not in EFFORTS:
            return ClaudeResult(ok=False, error=f"not run: unknown effort {effort!r}")
        cmd += ["--effort", effort]
    payload = prompt
    if images:
        cmd += ["--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose"]
        payload = _image_message(prompt, images)
    else:
        cmd += ["--output-format", "json"]

    env = _child_env()

    config.WORK_DIR.mkdir(parents=True, exist_ok=True)
    # Run in an empty scratch dir so no project CLAUDE.md or files leak into context.
    with tempfile.TemporaryDirectory(dir=str(config.WORK_DIR)) as workdir:
        try:
            proc = subprocess.run(
                cmd,
                input=payload,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=workdir,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return ClaudeResult(ok=False, error=f"claude timed out after {timeout}s")
        except FileNotFoundError:
            return ClaudeResult(ok=False, error=f"claude binary not found at {config.CLAUDE_BIN}")

    if images:
        # stream-json prints one event per line; the last `result` event is the same
        # envelope that --output-format json would have printed on its own.
        proc.stdout = next((line for line in reversed((proc.stdout or "").splitlines())
                            if '"type":"result"' in line.replace(" ", "")), proc.stdout)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        # A failing CLI still prints its JSON envelope; the message is in `result`, well
        # past the usage block that would otherwise fill the whole truncated error.
        try:
            envelope = json.loads(proc.stdout)
            if envelope.get("result"):
                return ClaudeResult(ok=False, raw=envelope["result"],
                                    error=envelope["result"][:800])
        except (json.JSONDecodeError, AttributeError):
            pass
        return ClaudeResult(ok=False, error=err[:800] or f"exit {proc.returncode}")

    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return ClaudeResult(
            ok=False, error=f"unparseable CLI envelope: {(proc.stdout or '')[:400]}"
        )

    usage = envelope.get("usage") or {}
    meta = dict(
        duration_ms=envelope.get("duration_api_ms"),
        cost_usd=envelope.get("total_cost_usd"),
        input_tokens=(usage.get("input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0),
        output_tokens=usage.get("output_tokens"),
        thinking_tokens=(usage.get("output_tokens_details") or {}).get("thinking_tokens"),
        num_turns=envelope.get("num_turns"),
        model=next(iter((envelope.get("modelUsage") or {}).keys()), model),
    )
    raw = envelope.get("result") or ""

    if envelope.get("is_error"):
        return ClaudeResult(ok=False, raw=raw, error=(raw or "claude reported an error")[:800], **meta)

    if not expect_json:
        return ClaudeResult(ok=True, data=raw, raw=raw, **meta)

    try:
        data = extract_json(raw)
    except ValueError as exc:
        return ClaudeResult(ok=False, raw=raw, error=str(exc)[:800], **meta)

    return ClaudeResult(ok=True, data=data, raw=raw, **meta)
