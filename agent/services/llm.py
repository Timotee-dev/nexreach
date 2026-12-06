"""Talks to the AI that researches and writes.

LLM_BACKEND (in .env):
  claude_cli  Claude Code on this computer (`claude -p`), using the Claude subscription you're logged into.
  api         the Anthropic API (ANTHROPIC_API_KEY).
  openai      any OpenAI-compatible service: Gemini, Groq, OpenAI, a local Ollama... (LLM_PROVIDER, LLM_API_KEY, LLM_MODEL).
              No Claude login or Claude account needed, so it can run on a server on its own.
"""
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time

from django.conf import settings


class LLMError(Exception):
    pass


class LLMLimit(LLMError):
    """Claude usage limit reached; `resets_at` is when it comes back (or None if unknown)."""

    def __init__(self, message, resets_at=None):
        super().__init__(message)
        self.resets_at = resets_at


LIMIT_RE = re.compile(r"hit your (?:\w+ )?limit|usage limit|limit reached", re.I)
RESET_RE = re.compile(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]+)\))?", re.I)


def reset_time(text: str):
    """Turn 'resets 12am (Africa/Lagos)' into the next matching moment. Unknown -> 1 hour from now."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from django.utils import timezone

    now = timezone.now()
    m = RESET_RE.search(text or "")
    if not m:
        return now + timedelta(hours=1)
    hour, minute, ampm, tzname = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower(), m.group(4)
    if ampm == "am" and hour == 12:
        hour = 0
    elif ampm == "pm" and hour != 12:
        hour += 12
    try:
        tz = ZoneInfo(tzname) if tzname else ZoneInfo(settings.TIME_ZONE)
    except Exception:
        tz = ZoneInfo(settings.TIME_ZONE)
    local = now.astimezone(tz)
    target = local.replace(hour=hour % 24, minute=minute, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target + timedelta(minutes=2)


def _fail(text: str):
    if LIMIT_RE.search(text or ""):
        raise LLMLimit(f"Claude usage limit reached: {text[:300]}", reset_time(text))
    raise LLMError(text)


LEAN_SYSTEM = "You write and assess business outreach for a small software studio. Answer with exactly what is asked."
LEAN_FLAGS = ["--system-prompt", LEAN_SYSTEM, "--tools", "", "--strict-mcp-config", "--no-session-persistence"]
_LEAN = {"on": True}


CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean(text: str) -> str:
    """Remove invisible control characters (some websites contain them); a null character crashes the call."""
    return CONTROL_RE.sub(" ", text or "")


def _claude_cli(prompt: str, model: str = "") -> str:
    prompt = clean(prompt)
    binary = shutil.which(settings.CLAUDE_BIN) or settings.CLAUDE_BIN
    cmd = [binary, "-p", prompt, "--output-format", "json"]
    model = model or settings.LLM_MODEL
    if model:
        cmd += ["--model", model]
    lean = _LEAN["on"] and getattr(settings, "CLAUDE_LEAN", True)
    if lean:
        # Claude Code normally sends its whole coding-assistant instructions and tool list with every
        # request. NexReach needs none of that, so swap in one short line: far less of your limit per email.
        cmd += LEAN_FLAGS
    # Run from an empty temp folder so Claude Code doesn't load your project files.
    with tempfile.TemporaryDirectory() as workdir:
        try:
            proc = subprocess.run(
                cmd,
                cwd=workdir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=settings.LLM_TIMEOUT_SECONDS,
            )
        except FileNotFoundError as exc:
            raise LLMError(
                "Couldn't find the `claude` command. Install Claude Code and run `claude` once to log in, "
                "or set CLAUDE_BIN in .env to its full path."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise LLMError("Claude took too long to answer.") from exc

    out = (proc.stdout or "").strip()
    if lean and proc.returncode != 0 and re.search(r"unknown option|unrecognized|invalid option", proc.stderr or "", re.I):
        _LEAN["on"] = False  # older Claude Code: fall back to the normal mode
        return _claude_cli(prompt, model)
    if proc.returncode != 0 and not out:
        _fail(f"Claude Code exited with {proc.returncode}: {(proc.stderr or '').strip()[:500]}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return out  # plain text output
    if isinstance(data, dict):
        if data.get("is_error"):
            _fail(f"Claude Code error: {str(data.get('result'))[:500]}")
        return str(data.get("result", ""))
    return out


def _api(prompt: str) -> str:
    try:
        import anthropic
    except ImportError as exc:
        raise LLMError("LLM_BACKEND=api needs `pip install anthropic` and ANTHROPIC_API_KEY in .env.") from exc
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model=settings.LLM_MODEL or "claude-sonnet-5-5",
        max_tokens=1500,
        messages=[{"role": "user", "content": prompt}],
    )
    return "".join(block.text for block in resp.content if getattr(block, "type", "") == "text")


def _active() -> dict:
    """The AI to use. A provider chosen on the Settings page wins; otherwise .env decides."""
    cfg = {"backend": settings.LLM_BACKEND, "provider": settings.LLM_PROVIDER, "model": settings.LLM_MODEL,
           "key": settings.LLM_API_KEY, "cheap": settings.LLM_CHEAP_MODEL, "base": settings.LLM_BASE_URL}
    try:
        from ..models import AgentConfig
        row = AgentConfig.objects.filter(pk=1).first()
    except Exception:  # database not ready (first run, migrations)
        row = None
    if row and row.ai_provider:
        cfg.update(backend="openai", provider=row.ai_provider, base="",
                   model=row.ai_model or cfg["model"], key=row.ai_api_key or cfg["key"],
                   cheap=row.ai_cheap_model or cfg["cheap"])
    return cfg


_pace_lock = threading.Lock()
_last_call = {"at": 0.0}


def _pace():
    """Free AI plans allow only a few requests a minute: leave a short gap between calls (LLM_MIN_SECONDS)."""
    gap = getattr(settings, "LLM_MIN_SECONDS", 0)
    if not gap:
        return
    with _pace_lock:
        wait = _last_call["at"] + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call["at"] = time.monotonic()


def _retry_seconds(text: str) -> int:
    """Providers often say how long to wait ('retry in 34.5s' / retryDelay: '34s'). Otherwise guess 10 minutes."""
    m = re.search(r"retry in ([\d.]+)\s*s", text or "", re.I) or re.search(r'retryDelay"?\s*:\s*"(\d+)s', text or "", re.I)
    return int(float(m.group(1))) + 2 if m else 600


PROVIDER_URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "groq": "https://api.groq.com/openai/v1",
    "openai": "https://api.openai.com/v1",
    "ollama": "http://localhost:11434/v1",
}
CLAUDE_ALIASES = ("haiku", "sonnet", "opus", "claude")


def _openai(prompt: str, model: str = "") -> str:
    """Any OpenAI-compatible chat service. Same prompts; the reply is parsed by the same JSON reader."""
    import requests

    active = _active()
    base = (active["base"] or PROVIDER_URLS.get(active["provider"], "")).rstrip("/")
    if not base:
        raise LLMError("Choose an AI provider (gemini, groq, openai or ollama) on the Settings page, or set LLM_PROVIDER in .env.")
    key = active["key"]
    if not key and active["provider"] != "ollama":
        raise LLMError("Add your AI key (LLM_API_KEY) on the Settings page or in .env. It was missing or empty.")
    if not model or model.lower().startswith(CLAUDE_ALIASES):
        model = active["model"]  # a Claude model name means nothing to another provider
    if not model:
        raise LLMError("Add the AI model name (LLM_MODEL) on the Settings page or in .env.")
    body = {
        "model": model,
        "messages": [{"role": "system", "content": LEAN_SYSTEM}, {"role": "user", "content": clean(prompt)}],
        "temperature": 0.6,
        "max_tokens": 1500,
    }
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    last = ""
    _pace()
    for attempt in range(2):
        try:
            resp = requests.post(f"{base}/chat/completions", json=body, headers=headers, timeout=settings.LLM_TIMEOUT_SECONDS)
        except requests.RequestException as exc:
            last = str(exc)[:200]
            continue
        if resp.status_code == 429:
            from datetime import timedelta
            from django.utils import timezone
            wait = resp.headers.get("Retry-After", "")
            seconds = int(wait) if wait.isdigit() else _retry_seconds(resp.text)
            raise LLMLimit(f"{resp.text[:200].strip()}", timezone.now() + timedelta(seconds=max(30, min(seconds, 3600))))
        if resp.status_code >= 500:
            last = f"HTTP {resp.status_code}: {resp.text[:150]}"
            continue
        if resp.status_code in (401, 403):
            raise LLMError(f"The AI provider refused the key (HTTP {resp.status_code}). Check LLM_API_KEY in .env.")
        if resp.status_code >= 400:
            raise LLMError(f"AI provider error HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            return str(resp.json()["choices"][0]["message"]["content"] or "")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"Unexpected reply from the AI provider: {resp.text[:300]}") from exc
    raise LLMError(f"Couldn't reach the AI provider: {last}")


def ask(prompt: str, model: str = "") -> str:
    active = _active()
    if active["backend"] == "openai":
        return _openai(prompt, model)
    if active["backend"] == "api":
        return _api(prompt)
    return _claude_cli(prompt, model)


def extract_json(text: str) -> dict:
    """Pull the first JSON object out of a reply (handles ```json fences and chatter)."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidate = fenced.group(1) if fenced else None
    if candidate is None:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end <= start:
            repaired = _lenient_flat(text[start:])  # reply was cut off before the closing }
            if repaired:
                return repaired
        if start == -1 or end <= start:
            raise LLMError(f"Expected JSON from Claude, got: {text[:300]}")
        candidate = text[start : end + 1]
    try:
        return json.loads(candidate, strict=False)  # strict=False allows raw line breaks inside text
    except json.JSONDecodeError as exc:
        repaired = _lenient_flat(text[text.find("{"):])
        if repaired:
            return repaired
        raise LLMError(f"Claude returned invalid JSON: {candidate[:300]}") from exc


KEY_RE = re.compile(r'(?:^\s*\{|,)\s*"(\w+)"\s*:\s*"')


def _lenient_flat(text: str) -> dict:
    """Rescue a simple {"subject": "...", "body": "..."} reply that has unescaped quotes inside the text,
    or was cut off at the end. Only for objects whose values are all text."""
    keys = list(KEY_RE.finditer(text))
    if not keys:
        return {}
    out = {}
    for n, m in enumerate(keys):
        end = keys[n + 1].start() if n + 1 < len(keys) else len(text)
        raw = text[m.end():end].rstrip()
        raw = re.sub(r'"?\s*\}?\s*(```)?\s*$', "", raw) if n + 1 == len(keys) else re.sub(r'"\s*$', "", raw)
        raw = re.sub(r'(?<!\\)"', '\\"', raw)
        try:
            out[m.group(1)] = json.loads(f'"{raw}"', strict=False)
        except json.JSONDecodeError:
            out[m.group(1)] = raw.replace("\\n", "\n").replace('\\"', '"')
    return out


def ask_json(prompt: str, model: str = "") -> dict:
    """model='' uses LLM_MODEL (emails). Pass settings.RESEARCH_MODEL for cheap sorting work."""
    prompt = (
        prompt.strip()
        + "\n\nReply with ONE JSON object only — no markdown, no explanation. Do not use any tools."
    )
    return extract_json(ask(prompt, model))


def cheap() -> str:
    active = _active()
    if active["backend"] == "openai":
        return active["cheap"]  # '' means use the main model
    return getattr(settings, "RESEARCH_MODEL", "") or ""
