"""think_hard: Reachy Mini conversation-app tool that asks a strong text model via OpenRouter.

Drop this file into REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY as ``think_hard.py`` and list
``think_hard`` in the profile's ``default_tools``. The app loads external tools by file
name (tools/core_tools.py ``_load_enabled_tools`` -> ``<TOOLS_DIRECTORY>/<tool_name>.py``)
and runs every tool call as an ``async`` background task (huggingface_realtime.py, the
``response.function_call_arguments.done`` branch calls ``BackgroundToolManager.start_tool``),
so a slow network call here does not block the audio loop; the result is sent back to the
model when it finishes and the model then speaks it.

Configuration (environment first, then the env file, default ``~/.config/reachy_brains/env``):
  OPENROUTER_API_KEY             required; never logged
  REACHY_BRAINS_ENV_FILE         optional path override for the env file
  THINK_HARD_MODEL               default anthropic/claude-opus-5.5 (depth "normal")
  THINK_HARD_REALLY_HARD_MODEL   default openai/gpt-6.3-astra (depth "really_hard")
  THINK_HARD_FALLBACK_MODEL      default anthropic/claude-sonnet-5.5 (empty string disables fallback)
  THINK_HARD_TIMEOUT_S           default 45 (total budget across primary + fallback)
  THINK_HARD_NOTES_DIR           default ~/.config/reachy_brains/notes
  THINK_HARD_MAX_TOKENS          default 700
  THINK_HARD_REASONING_EFFORT    optional, e.g. low / medium / high (passed as reasoning.effort)
  THINK_HARD_LOG                 default ~/reachy_brains/think_hard.jsonl (latency/usage log, no keys)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies


logger = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_ENV_FILE = "~/.config/reachy_brains/env"
DEFAULT_MODEL = "anthropic/claude-opus-5.5"
DEFAULT_REALLY_HARD_MODEL = "openai/gpt-6.3-astra"
DEPTH_NORMAL = "normal"
DEPTH_REALLY_HARD = "really_hard"
DEFAULT_FALLBACK_MODEL = "anthropic/claude-sonnet-5.5"
DEFAULT_TIMEOUT_S = 45.0
DEFAULT_NOTES_DIR = "~/.config/reachy_brains/notes"
DEFAULT_LOG = "~/reachy_brains/think_hard.jsonl"
MAX_NOTES_CHARS = 24_000
MIN_ATTEMPT_S = 5.0  # don't start a fallback attempt with less than this left

SPOKEN_ERRORS = {
    "no_key": "I can't reach my thinking model yet because its key isn't set up.",
    "timeout": "Sorry, that took too long to think through. Want to try again?",
    "network": "Sorry, I couldn't reach my thinking model. Check the connection and ask me again?",
    "bad_request": "Sorry, I couldn't work that one out. Want to ask it a different way?",
}

SYSTEM_PROMPT = """You are the "think hard" reasoning helper for Reachy Mini, the owner's voice-first desk robot.
Reachy sends you questions that need careful reasoning: multi-step build help, debugging,
planning, or anything it is not confident about. the owner is often at their workbench building robots.

Reply with ONE JSON object and nothing else, with these keys:
  "spoken": a concise answer Reachy will say out loud, 2 to 3 short sentences, plain spoken
            English. No markdown, no lists, no code, no URLs, no symbols that read badly aloud.
  "steps":  optional list of short step strings (at most 8) for Reachy's screen when the answer
            is a procedure, order of operations, or checklist. Omit it or use [] otherwise.
  "screen": optional one-line title or summary for the screen. Omit if not useful.

Be accurate. If the project notes below answer the question, use them and prefer them over
general knowledge. If something is unknown or not in the notes, say so briefly rather than
guessing. Never suggest unsafe steps without the warning from the notes. Do not claim to
control money, payments, or purchases.
"""


# ---------------------------------------------------------------- config helpers
def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, val = line.partition("=")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        values[key.strip()] = val
    return values


def env_file_path() -> Path:
    return Path(os.environ.get("REACHY_BRAINS_ENV_FILE") or DEFAULT_ENV_FILE).expanduser()


def get_setting(name: str, default: str | None = None) -> str | None:
    """Environment variable wins; otherwise look in the brains env file."""
    val = os.environ.get(name)
    if val is not None and val.strip():
        return val.strip()
    val = _parse_env_file(env_file_path()).get(name)
    if val is not None and val.strip():
        return val.strip()
    return default


def _float_setting(name: str, default: float) -> float:
    try:
        return float(get_setting(name, str(default)) or default)
    except ValueError:
        return default


def load_notes(notes_dir: Path | None = None) -> tuple[str, list[str]]:
    """Load *.md project notes (sorted by name) into one context block."""
    directory = notes_dir or Path(
        get_setting("THINK_HARD_NOTES_DIR", DEFAULT_NOTES_DIR) or DEFAULT_NOTES_DIR
    ).expanduser()
    if not directory.is_dir():
        return "", []
    chunks: list[str] = []
    used: list[str] = []
    total = 0
    for path in sorted(directory.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not text:
            continue
        block = f"### {path.name}\n{text}"
        if total + len(block) > MAX_NOTES_CHARS:
            block = block[: max(0, MAX_NOTES_CHARS - total)]
        chunks.append(block)
        used.append(path.name)
        total += len(block)
        if total >= MAX_NOTES_CHARS:
            break
    return "\n\n".join(chunks), used


# ---------------------------------------------------------------- response parsing
_FENCE = re.compile(r"^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$", re.MULTILINE)


def parse_answer(text: str) -> dict[str, Any]:
    """Extract spoken/steps/screen from the model reply; tolerate fences or plain text."""
    cleaned = _FENCE.sub("", text or "").strip()
    data: Any = None
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                data = json.loads(cleaned[start : end + 1])
            except json.JSONDecodeError:
                data = None
    if not isinstance(data, dict) or not str(data.get("spoken", "")).strip():
        return {"spoken": cleaned or "I thought about it but couldn't put it into words.", "steps": []}
    steps = data.get("steps") or []
    if isinstance(steps, str):
        steps = [steps]
    steps = [str(s).strip() for s in steps if str(s).strip()][:8]
    out: dict[str, Any] = {"spoken": str(data["spoken"]).strip(), "steps": steps}
    if str(data.get("screen", "")).strip():
        out["screen"] = str(data["screen"]).strip()
    return out


# ---------------------------------------------------------------- OpenRouter call
class ThinkHardFailure(Exception):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail


def build_messages(question: str, context: str | None, notes: str) -> list[dict[str, str]]:
    system = SYSTEM_PROMPT
    if notes:
        system += "\n\n## Project notes\n" + notes
    user = f"Question: {question.strip()}"
    if context and context.strip():
        user += f"\n\nConversation context from Reachy: {context.strip()}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def call_openrouter(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    timeout_s: float,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": int(_float_setting("THINK_HARD_MAX_TOKENS", 700)),
        "usage": {"include": True},
    }
    effort = get_setting("THINK_HARD_REASONING_EFFORT")
    if effort:
        body["reasoning"] = {"effort": effort}
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-Title": "Reachy Mini think_hard",
    }
    try:
        resp = await client.post(OPENROUTER_URL, json=body, headers=headers, timeout=timeout_s)
    except httpx.TimeoutException as exc:
        raise ThinkHardFailure("timeout", type(exc).__name__) from exc
    except httpx.HTTPError as exc:
        raise ThinkHardFailure("network", type(exc).__name__) from exc
    if resp.status_code >= 400:
        kind = "network"
        if resp.status_code in (401, 403):
            kind = "no_key"
        elif resp.status_code in (400, 404, 422):
            kind = "bad_request"
        raise ThinkHardFailure(kind, f"HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise ThinkHardFailure("network", "invalid JSON from OpenRouter") from exc
    if isinstance(data, dict) and data.get("error"):
        raise ThinkHardFailure("network", "OpenRouter error object")
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ThinkHardFailure("network", "no choices in response") from exc
    if isinstance(content, list):  # some providers return content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return {"content": content or "", "usage": data.get("usage") or {}, "model": data.get("model") or model}


def _log_call(record: dict[str, Any]) -> None:
    path = Path(get_setting("THINK_HARD_LOG", DEFAULT_LOG) or DEFAULT_LOG).expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError:
        pass


def normalize_depth(depth: Any) -> str:
    """Map the voice model's depth argument to normal / really_hard."""
    text = str(depth or "").strip().lower().replace(" ", "_").replace("-", "_")
    if text in {DEPTH_REALLY_HARD, "reallyhard", "deep", "astra"}:
        return DEPTH_REALLY_HARD
    return DEPTH_NORMAL


async def think_hard(
    question: str,
    context: str | None = None,
    *,
    depth: str = DEPTH_NORMAL,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Run one think_hard request. Always returns a dict safe to hand back to the voice model.

    Failures are reported as ``status: "unavailable"`` with a speakable ``spoken`` line and
    deliberately WITHOUT an ``error`` key: the app marks any result containing ``error`` as a
    failed tool (background_tool_manager.py ``_run_tool``).
    """
    started = time.monotonic()
    api_key = get_setting("OPENROUTER_API_KEY")
    if not api_key:
        return {"status": "unavailable", "reason": "no_key", "spoken": SPOKEN_ERRORS["no_key"], "steps": []}

    budget = _float_setting("THINK_HARD_TIMEOUT_S", DEFAULT_TIMEOUT_S)
    depth = normalize_depth(depth)
    if depth == DEPTH_REALLY_HARD:
        primary = get_setting("THINK_HARD_REALLY_HARD_MODEL", DEFAULT_REALLY_HARD_MODEL) or DEFAULT_REALLY_HARD_MODEL
    else:
        primary = get_setting("THINK_HARD_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL
    fallback = get_setting("THINK_HARD_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL)
    models = [primary] + ([fallback] if fallback and fallback != primary else [])

    notes, note_files = load_notes()
    messages = build_messages(question, context, notes)

    own_client = client is None
    client = client or httpx.AsyncClient()
    failures: list[str] = []
    last_kind = "network"
    try:
        for model in models:
            remaining = budget - (time.monotonic() - started)
            if remaining < MIN_ATTEMPT_S:
                failures.append(f"{model}: no time left")
                last_kind = "timeout"
                break
            try:
                res = await asyncio.wait_for(
                    call_openrouter(client, api_key=api_key, model=model, messages=messages, timeout_s=remaining),
                    timeout=remaining,
                )
            except (ThinkHardFailure, asyncio.TimeoutError) as exc:
                last_kind = exc.kind if isinstance(exc, ThinkHardFailure) else "timeout"
                detail = exc.detail if isinstance(exc, ThinkHardFailure) else "budget exhausted"
                failures.append(f"{model}: {last_kind} {detail}")
                logger.warning("think_hard %s failed: %s %s", model, last_kind, detail)
                continue
            answer = parse_answer(res["content"])
            elapsed = round(time.monotonic() - started, 2)
            usage = res["usage"]
            _log_call(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "model": res["model"],
                    "latency_s": elapsed,
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                    "cost_usd": usage.get("cost"),
                    "notes": note_files,
                    "depth": depth,
                    "fallback_used": model != primary,
                }
            )
            logger.info("think_hard ok model=%s latency=%.2fs", res["model"], elapsed)
            return {
                "status": "ok",
                **answer,
                "model": res["model"],
                "depth": depth,
                "latency_s": elapsed,
                "instruction": (
                    "Say the 'spoken' text briefly in your own voice. If 'steps' is present and the "
                    "screen is available, show the steps."
                ),
            }
    finally:
        if own_client:
            await client.aclose()

    _log_call(
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "failed": failures,
            "latency_s": round(time.monotonic() - started, 2),
        }
    )
    return {
        "status": "unavailable",
        "reason": last_kind,
        "spoken": SPOKEN_ERRORS.get(last_kind, SPOKEN_ERRORS["network"]),
        "steps": [],
    }


class ThinkHard(Tool):
    """Ask a stronger reasoning model for help with hard or multi-step questions."""

    name = "think_hard"
    description = (
        "Ask a stronger reasoning model for help. Use it for hard, multi-step, or uncertain questions: "
        "build coaching and troubleshooting (for example a robotics or electronics build), planning, debugging, "
        "explaining how something works in depth, or anything you are not confident answering. "
        "Before calling, say a short line like 'Let me think on that.' "
        "Returns 'spoken' (say it briefly) and optional 'steps' for the screen. "
        "Depth follows the owner's exact words in their current request: 'think hard' (or no phrase) means depth='normal'; "
        "only the words 'think really hard' in that same request mean depth='really_hard'. "
        "Never pick really_hard on your own or because they said it earlier."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The question to reason about, written out fully and self-contained.",
            },
            "context": {
                "type": "string",
                "description": "Optional: relevant details from the conversation so far (what the owner is doing, earlier answers).",
            },
            "depth": {
                "type": "string",
                "enum": ["normal", "really_hard"],
                "description": (
                    "'really_hard' ONLY if the owner's current request contains the words 'think really hard'; "
                    "it uses a stronger, slower model. 'think hard' or anything else means 'normal'."
                ),
            },
        },
        "required": ["question"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        question = str(kwargs.get("question") or "").strip()
        context = kwargs.get("context")
        if not question:
            return {
                "status": "unavailable",
                "reason": "bad_request",
                "spoken": "What would you like me to think about?",
                "steps": [],
            }
        logger.info("Tool call: think_hard question_chars=%d", len(question))
        return await think_hard(
            question, str(context) if context else None, depth=normalize_depth(kwargs.get("depth"))
        )
