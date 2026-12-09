"""Ollama backend: serves text/coding/docs models via Ollama's local REST API."""

from __future__ import annotations

import contextlib
import json
import re
import os
import threading
import time
from collections.abc import Callable

import httpx

from localforge.backends.base import BackendResult
from localforge.locks import machine_model_lock, model_guard

# Called with each raw progress event Ollama streams back while pulling, e.g.
# {"status": "pulling manifest"} or
# {"status": "downloading", "digest": "...", "total": 123, "completed": 45}.
ProgressCallback = Callable[[dict], None]

OLLAMA_BASE_URL = "http://localhost:11434"

# Serializes every generate() call in this process against Ollama's own
# server. Reported bug: a side question asked mid-task (see
# background.TaskRunner.ask_side_question, which fires on its own thread by
# design, deliberately concurrent with the running task) sent a *second*
# concurrent request to Ollama for a local-model call. On the kind of
# memory-constrained machine this project targets (see catalog.py's balanced
# selection notes -- often just one model fits at all), Ollama can't hold two
# models' weights at once and evicts whichever is already loaded to make room
# for the new request, which yanks the model out from under the running
# task's in-flight generate() call mid-stream and surfaces as a hard failure
# ("the task stops"), not a graceful retry. A single process-wide lock around
# the actual request makes a second call wait its turn instead of racing the
# first one -- exactly what "fire-and-forget, answered whenever it's ready"
# already promises for a side question, just actually enforced. local_transport.py's
# own /api/chat calls (a local orchestrator) share this same lock for the same reason.
class ModelGate:
    """Who may run a local model right now, inside this process.

    Calls to *different* models take turns (a second model would evict the first mid-stream on a
    machine that can't hold both). Calls to the *same* model may run together, up to
    `PARALLEL_SAME_MODEL`, as long as they fit the context window it is loaded with (a bigger
    `num_ctx` makes Ollama reload it, which would cut off the call already running) -- that is what
    lets independent plan steps (stepwise.py) be built side by side on one model. The first call of
    a group also takes the machine-wide lock shared with other windows; the last one releases it.

    Used like a lock (`acquire`/`release`, `with GENERATE_LOCK:`) it is exclusive, as before."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._model: str | None = None
        self._ctx = 0
        self._count = 0
        self._ready = False
        self._release_machine = None

    def _can_share(self, model: str | None, ctx: int) -> bool:
        return (model is not None and model == self._model and self._ready and ctx <= self._ctx
                and self._count < parallel_same_model())

    def _enter(self, model: str | None, ctx: int = 0, blocking: bool = True) -> bool | None:
        """True: entered first (must take the machine lock); False: joined a running group; None: busy."""
        with self._cond:
            while self._count and not self._can_share(model, ctx):
                if not blocking:
                    return None
                self._cond.wait()
            first = self._count == 0
            if first:
                self._model, self._ctx, self._ready = model, ctx, False
            self._count += 1
            return first

    def _leave(self) -> None:
        with self._cond:
            self._count -= 1
            if self._count == 0:
                release, self._release_machine = self._release_machine, None
                self._model, self._ctx, self._ready = None, 0, False
                if release is not None:
                    release()
            self._cond.notify_all()

    def _mark_ready(self, release) -> None:
        with self._cond:
            self._release_machine, self._ready = release, True
            self._cond.notify_all()

    # lock-like, exclusive
    def acquire(self, blocking: bool = True) -> bool:
        return self._enter(None, 0, blocking) is not None

    def release(self) -> None:
        self._leave()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


PARALLEL_ENV_VAR = "LOCALFORGE_PARALLEL_CALLS"


def parallel_same_model() -> int:
    try:
        return max(1, int(os.environ.get(PARALLEL_ENV_VAR, "2")))
    except ValueError:
        return 2


GENERATE_LOCK = ModelGate()


@contextlib.contextmanager
def model_slot(model: str, num_ctx: int = 0):
    """Run one call to `model` with a `num_ctx` window: alongside other calls to the same model when
    they fit (ModelGate), otherwise after them; plus the machine-wide lock shared with other windows."""
    first = GENERATE_LOCK._enter(model, num_ctx)
    try:
        if first:
            GENERATE_LOCK._mark_ready(machine_model_lock())
        yield
    finally:
        GENERATE_LOCK._leave()


def _peek_ctx(model_name: str, prompt: str, output_tokens: int, kwargs: dict, trained: int | None) -> int:
    """The num_ctx `_with_context` will ask for, worked out without changing anything."""
    options = kwargs.get("options") or {}
    if "num_ctx" in options:
        return int(options["num_ctx"])
    limit = min(x for x in (kwargs.get("context_limit"), trained, max_context()) if x)
    wanted = context_size(estimate_tokens(prompt), min(output_tokens, options.get("num_predict", output_tokens)), limit)
    return min(max(wanted, _sticky_ctx.get(model_name, 0)), limit)


class OllamaNotRunningError(RuntimeError):
    """Raised when Ollama's local server cannot be reached."""


class LocalModelStuck(RuntimeError):
    """A generation was stopped: it looped, or ran far too long."""


class LocalModelOutOfMemory(RuntimeError):
    """Ollama couldn't load the model with the context window asked for."""


class LocalPromptTooLarge(RuntimeError):
    """The prompt is bigger than the window the model can read here. Raised
    instead of sending it: Ollama would cut it without a word."""


_MEMORY_MARKERS = (
    "requires more system memory", "out of memory", "insufficient memory", "not enough memory",
    "failed to allocate", "unable to allocate", "cudamalloc", "memory layout cannot be allocated",
)


def error_from(resp: httpx.Response, model_name: str) -> Exception | None:
    """Ollama's own reason for a failed request (it's in the body; a bare
    raise_for_status() threw it away and said only "500 Server Error")."""
    if resp.status_code < 400:
        return None
    try:
        resp.read()
        detail = resp.json().get("error") or resp.text
    except Exception:  # noqa: BLE001 - not JSON: the raw text will do
        detail = getattr(resp, "text", "") or ""
    detail = str(detail or f"HTTP {resp.status_code}").strip()[:400]
    if any(marker in detail.lower() for marker in _MEMORY_MARKERS):
        return LocalModelOutOfMemory(f"{model_name} couldn't be loaded: {detail}")
    return RuntimeError(f"{model_name}: Ollama returned an error ({resp.status_code}): {detail}")


# Guards for a streamed generation (see _generate_streaming).
MAX_OUTPUT_TOKENS = 8192  # a whole source file fits; an endless ramble doesn't
MAX_GENERATION_SECONDS = 900
# A non-streamed call (memory, the project brief) wants a short reply.
MAX_QUIET_OUTPUT_TOKENS = 4096

# Context window. Ollama's default is only a few thousand tokens, and it
# silently drops whatever doesn't fit: a delegated task with a file attached
# lost its own instructions that way, and the model answered the tail of the
# file instead. So every call asks for a window sized to its prompt plus the
# reply, rounded up to a few fixed sizes -- Ollama reloads the model whenever
# num_ctx changes, and a reload per call would cost more than the room.
MIN_NUM_CTX = 8192
MAX_NUM_CTX_ENV_VAR = "LOCALFORGE_LOCAL_CONTEXT"
DEFAULT_MAX_NUM_CTX = 32768
CHARS_PER_TOKEN = 3  # code packs tighter than prose; erring small keeps us inside the window


def max_context() -> int:
    try:
        return max(MIN_NUM_CTX, int(os.environ.get(MAX_NUM_CTX_ENV_VAR, DEFAULT_MAX_NUM_CTX)))
    except ValueError:
        return DEFAULT_MAX_NUM_CTX


def estimate_tokens(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN + 1


def _cap(limit: int | None) -> int:
    return min(limit, max_context()) if limit else max_context()


def context_size(prompt_tokens: int, output_tokens: int, limit: int | None = None) -> int:
    """num_ctx for a call: the smallest of 8k, 16k, 32k, ... that holds the
    prompt and the reply, capped at `limit` (what this model can run with
    on this machine, catalog.context_limit) and max_context()."""
    cap = _cap(limit)
    needed, size = prompt_tokens + output_tokens, MIN_NUM_CTX
    while size < needed and size < cap:
        size *= 2
    return min(size, cap)


def reply_room(limit: int | None = None, output_tokens: int = MAX_OUTPUT_TOKENS) -> int:
    """Tokens kept for the reply in a window of `limit`: at most half of it,
    so a small window still has room for the prompt."""
    return min(output_tokens, _cap(limit) // 2)


def prompt_budget(limit: int | None = None, output_tokens: int = MAX_OUTPUT_TOKENS) -> int:
    """Characters of prompt that fit in a `limit` window beside the reply."""
    cap = _cap(limit)
    return max(0, cap - reply_room(limit, output_tokens)) * CHARS_PER_TOKEN


# Speed on a machine with plenty of memory comes from never reloading a
# model: a 17 GB model takes tens of seconds to load, far longer than most
# steps take to run. Ollama reloads when num_ctx changes and unloads a model
# after 5 idle minutes by default, so (1) each model keeps the largest window
# it has been loaded with this session (a planner turn at 16k followed by a
# writer call at 8k on the same model no longer reloads it), and (2) every
# call asks Ollama to keep the model loaded for KEEP_ALIVE.
KEEP_ALIVE_ENV_VAR = "LOCALFORGE_KEEP_ALIVE"
DEFAULT_KEEP_ALIVE = "30m"
_sticky_ctx: dict[str, int] = {}


def keep_alive() -> str:
    return os.environ.get(KEEP_ALIVE_ENV_VAR, "").strip() or DEFAULT_KEEP_ALIVE


def sticky_num_ctx(model_name: str, wanted: int, cap: int) -> int:
    """`wanted`, or the larger window this model is already loaded with
    (within `cap`), so switching between roles on one model never reloads it."""
    size = min(max(wanted, _sticky_ctx.get(model_name, 0)), cap) if model_name else wanted
    if model_name:
        _sticky_ctx[model_name] = max(size, _sticky_ctx.get(model_name, 0))
    return size


IDLE_KEEP_ENV_VAR = "LOCALFORGE_IDLE_UNLOAD"
DEFAULT_IDLE_KEEP = "3m"


def idle_keep() -> str:
    return os.environ.get(IDLE_KEEP_ENV_VAR, "").strip() or DEFAULT_IDLE_KEEP


def release_models(keep: str | None = None) -> list[str]:
    """Nothing is running: let the models this process used go back to sleep after `keep`
    ("0" = now) instead of the long KEEP_ALIVE used during a task. Only models this
    process loaded and Ollama still has in memory; another app's models are left alone.
    Never raises. Returns the models it released."""
    used = set(_sticky_ctx)
    resident = resident_models()
    if not used or not resident:
        return []
    released = []
    try:
        with httpx.Client(base_url=OLLAMA_BASE_URL, timeout=5.0) as client:
            for name in sorted(used & resident):
                # A request with no prompt only updates how long the model stays loaded.
                client.post("/api/generate", json={"model": name, "keep_alive": keep or idle_keep()})
                released.append(name)
    except Exception:  # noqa: BLE001, S110 - freeing memory is best-effort
        pass
    return released


def resident_models() -> set[str] | None:
    """Models Ollama has loaded in memory right now (/api/ps), or None if it can't be asked."""
    try:
        with httpx.Client(base_url=OLLAMA_BASE_URL, timeout=2.0) as client:
            resp = client.get("/api/ps")
            resp.raise_for_status()
            return {m.get("name") or m.get("model") for m in resp.json().get("models", [])} - {None}
    except Exception:  # noqa: BLE001 - unknown is fine; callers treat it as "don't restrict"
        return None


def _with_context(prompt: str, output_tokens: int, kwargs: dict, trained: int | None = None, model_name: str = "") -> dict:
    limit = kwargs.pop("context_limit", None)
    # Ollama silently caps num_ctx at what the model was trained for (asked
    # for 262k, it loaded 32k -- verified live), so that's a limit too.
    limit = min(x for x in (limit, trained, max_context()) if x)
    options = {"num_predict": output_tokens, **kwargs.pop("options", {})}
    prompt_tokens = estimate_tokens(prompt)
    if prompt_tokens + 256 > limit:
        raise LocalPromptTooLarge(
            f"{model_name or 'the local model'} can read about {limit:,} tokens here and this prompt is about "
            f"{prompt_tokens:,}. Nothing was sent (Ollama would have cut it silently). Send fewer or shorter "
            "context_files, or split the task."
        )
    if "num_ctx" not in options:
        options["num_ctx"] = sticky_num_ctx(model_name, context_size(prompt_tokens, options["num_predict"], limit), limit)
    # The reply must fit in what's left of the window.
    options["num_predict"] = max(256, min(options["num_predict"], options["num_ctx"] - prompt_tokens))
    return options


# Loading a big model on a laptop can take minutes before the first token,
# so reads get more patience than the quick /api/tags calls.
GENERATE_TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)


def _is_repeating(text: str, window: int = 120, times: int = 4) -> bool:
    """True when the output's tail is one chunk of text repeated over and
    over -- small models sometimes fall into this and never stop."""
    if len(text) < window * times:
        return False
    tail = text[-window:]
    if len(set(tail)) < 12:
        return False  # blank space or a divider line like "=====", not a loop
    return text[-window * times * 2 :].count(tail) >= times


_trained_context: dict[str, int | None] = {}

_THINKING = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>\s*", re.S | re.I)


def strip_thinking(text: str) -> str:
    """Reasoning models (DeepSeek-R1, Qwen3, Phi-4 reasoning...) put their thinking in <think>...</think>
    before the answer. That must never end up in a written file or in the planner's JSON, so it's taken
    off every reply. A reply cut off inside its thinking leaves nothing, which is handled like any
    empty reply."""
    if "<think" not in text[:200].lower():
        return text
    stripped = _THINKING.sub("", text, count=1)
    if re.match(r"\s*<think", stripped, re.I):  # never closed: everything was thinking
        return ""
    return stripped.lstrip()


class OllamaBackend:
    def __init__(self, base_url: str | None = None, timeout: float = 300.0):
        self.base_url = base_url or OLLAMA_BASE_URL
        self.timeout = timeout

    def _client(self, timeout: float | httpx.Timeout | None = None) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, timeout=timeout if timeout is not None else self.timeout)

    def is_running(self) -> bool:
        try:
            with self._client() as client:
                client.get("/api/version").raise_for_status()
            return True
        except httpx.HTTPError:
            return False

    def _installed_models(self, client: httpx.Client) -> set[str]:
        resp = client.get("/api/tags")
        resp.raise_for_status()
        return {m["name"] for m in resp.json().get("models", [])}

    def list_installed(self) -> list[dict]:
        """Models actually pulled and present on disk, per Ollama -- not the
        static catalog. Each entry has at least "name", "size" (bytes), and
        "modified_at".
        """
        with self._client() as client:
            resp = client.get("/api/tags")
            resp.raise_for_status()
            return resp.json().get("models", [])

    def delete(self, model_name: str) -> None:
        """Remove a pulled model from disk, freeing its space. A model that is already gone counts as
        removed; any other refusal raises with Ollama's own reason (not just the status code)."""
        with self._client() as client:
            resp = client.request("DELETE", "/api/delete", json={"model": model_name})  # `name` is Ollama's old field
            if resp.status_code == 404:
                return
            if resp.status_code >= 400:
                raise error_from(resp, model_name)

    def trained_context(self, model_name: str) -> int | None:
        """The context length `model_name` was trained for, from Ollama (asked
        once per model). None if Ollama can't say."""
        if model_name not in _trained_context:
            try:
                with self._client() as client:
                    resp = client.post("/api/show", json={"model": model_name})
                    resp.raise_for_status()
                    info = resp.json().get("model_info") or {}
            except (httpx.HTTPError, ValueError):
                return None  # not cached: Ollama may just be starting
            found = next((v for k, v in info.items() if k.endswith(".context_length") and isinstance(v, int)), None)
            _trained_context[model_name] = found
        return _trained_context[model_name]

    def ensure_available(self, model_name: str, on_progress: ProgressCallback | None = None) -> None:
        if not self.is_running():
            raise OllamaNotRunningError(
                "Ollama is not running. Install it from https://ollama.com and start it, "
                "then retry."
            )
        with self._client() as client:
            if model_name in self._installed_models(client):
                return
            with client.stream("POST", "/api/pull", json={"name": model_name}) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line or on_progress is None:
                        continue
                    try:
                        on_progress(json.loads(line))
                    except json.JSONDecodeError:
                        continue

    def generate(
        self, model_name: str, prompt: str, on_token: Callable[[str], None] | None = None, **kwargs
    ) -> BackendResult:
        """Run the model. With `on_token`, the reply is streamed and each chunk
        is handed over as Ollama produces it, so the user watches the local
        model work instead of staring at a spinner until it's done.

        Serialized process-wide via GENERATE_LOCK (see its comment above):
        two concurrent calls can otherwise make Ollama evict one model's
        weights to load the other, which fails whichever call was already
        mid-stream.
        """
        output = MAX_OUTPUT_TOKENS if on_token is not None else MAX_QUIET_OUTPUT_TOKENS
        with model_slot(model_name, _peek_ctx(model_name, prompt, output, kwargs, self.trained_context(model_name))):
            if on_token is not None:
                return self._generate_streaming(model_name, prompt, on_token, **kwargs)
            options = _with_context(prompt, MAX_QUIET_OUTPUT_TOKENS, kwargs, self.trained_context(model_name), model_name)
            with self._client(GENERATE_TIMEOUT) as client:
                resp = client.post(
                    "/api/generate",
                    json={"model": model_name, "prompt": prompt, "stream": False, "options": options, "keep_alive": keep_alive(), **kwargs},
                )
                if (error := error_from(resp, model_name)) is not None:
                    raise error
                data = resp.json()
                # "eval_count" is Ollama's count of tokens it generated for this
                # response -- used for usage metrics, not for the API call itself.
                return {
                    "type": "text",
                    "content": strip_thinking(data["response"]),
                    "tokens": data.get("eval_count", 0),
                    "truncated": data.get("done_reason") == "length",
                }

    def _generate_streaming(self, model_name: str, prompt: str, on_token: Callable[[str], None], **kwargs) -> BackendResult:
        """Stream a generation, with guards so a stuck model can't hang the
        task: a cap on output length, detection of the model repeating
        itself, and an overall time limit. Each raises LocalModelStuck, which
        the dispatcher recovers from (another model, or a retry)."""
        parts: list[str] = []
        tokens, truncated = 0, False
        started = time.monotonic()
        options = _with_context(prompt, MAX_OUTPUT_TOKENS, kwargs, self.trained_context(model_name), model_name)
        with self._client(GENERATE_TIMEOUT) as client:
            with client.stream(
                "POST", "/api/generate", json={"model": model_name, "prompt": prompt, "stream": True, "options": options, "keep_alive": keep_alive(), **kwargs}
            ) as resp:
                if (error := error_from(resp, model_name)) is not None:
                    raise error
                for line in resp.iter_lines():
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("error"):
                        detail = str(event["error"])
                        if any(marker in detail.lower() for marker in _MEMORY_MARKERS):
                            raise LocalModelOutOfMemory(f"{model_name} ran out of memory: {detail}")
                        raise RuntimeError(f"{model_name}: {detail}")
                    chunk = event.get("response", "")
                    if chunk:
                        parts.append(chunk)
                        on_token(chunk)
                        if len(parts) % 50 == 0:  # cheap enough to check every 50 chunks
                            if _is_repeating("".join(parts)):
                                raise LocalModelStuck(
                                    f"{model_name} got stuck repeating the same text after ~{len(parts)} tokens; stopped it"
                                )
                            if time.monotonic() - started > MAX_GENERATION_SECONDS:
                                raise LocalModelStuck(
                                    f"{model_name} was still writing after {MAX_GENERATION_SECONDS // 60} minutes; stopped it"
                                )
                    if event.get("done"):
                        # only the final event carries the token count
                        tokens = event.get("eval_count", 0)
                        # "length": it hit num_predict and stopped mid-output
                        truncated = event.get("done_reason") == "length"
        return {"type": "text", "content": strip_thinking("".join(parts)), "tokens": tokens, "truncated": truncated}
