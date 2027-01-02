"""SessionRunner: the per-session agent loop.

One instance per session. Owns:
  - the message list (system + user + assistant + tool_result blocks)
  - the in-process ToolDispatcher (and, for the "e2b" backend, the per-session
    media sandbox handed to it)
  - a fan-out registry of live SSE subscribers
  - the asyncio.Task that drives the current run

Each user.message triggers a run. A run = one or more turns through the LLM, with
tool calls dispatched in-process between turns.

Events are persisted to the SQLite store *and* fanned out to subscribers in real time.
"""
from __future__ import annotations

import asyncio
import aiohttp
import dataclasses
import json
import time
import uuid
import os
from datetime import datetime, timezone
from typing import Any, Optional

from ambient.config import settings
from ambient.llm import normalize_usage
from ambient.prompt import get_system_prompt
from ambient.server.broker import Broker
from ambient.server.llm_client import assemble_assistant_message, stream_chat_completion
from ambient.server.pricing import estimate_cost
from ambient import untrusted
from ambient.server import concurrency, run_caps, spend, usage_log
from ambient.server.sandbox import SandboxLimits, ToolDispatcher
from ambient.server.store import Store
from ambient.tools import tools_for
from ambient.server import relay as relays
from ambient.server.ingest import ensure_description
from ambient.config import get_model_modalities, self_video_analysis_enabled
from ambient import media_budget as mb
import logging

log = logging.getLogger(__name__)

# How often a running session looks for a stop request, and how long one waits.
STOP_POLL_SECONDS = 1.0
STOP_KEY_SECONDS = 3600


def _stop_key(session_id: str) -> str:
    return f"session:{session_id}:stop"


async def request_session_stop(broker: Any, session_id: str) -> bool:
    """Ask a session's run to end, from any worker. The run notices within
    STOP_POLL_SECONDS. A call already sent to a provider still finishes there
    (and is billed); nothing after it is made. False without Redis."""
    r = getattr(broker, "redis", None)
    if r is None:
        return False
    await r.set(_stop_key(session_id), "1", ex=STOP_KEY_SECONDS)
    return True


def _error_code(exc: BaseException) -> str:
    """The code of the error event for a failed model call."""
    if isinstance(exc, relays.NeedsRelay):
        return "needs_relay"
    if isinstance(exc, relays.RelayRefused):
        return "relay_refused"
    return "llm_error"

# Cap the number of video clips carried into a single completion. Providers hard-
# limit videos per prompt (observed: "At most 20 video(s) may be provided in one
# prompt"), so without this a long, clip-heavy session eventually 400s and dies.
MAX_CLIPS = settings.max_clips_per_prompt

_TOOL_LIMIT_NUDGE = (
    "You have reached the tool-use limit for this run, so no more tools "
    "are available. Do not attempt to call any tool. Using everything you "
    "have already gathered, write your complete final answer now."
)
# Waits before re-requesting a turn whose stream the provider dropped mid-response
# (see SessionRunner._stream_turn). Gateway restarts take a few seconds.
_STREAM_DROP_DELAYS = (3.0, 10.0)
_BUDGET_NUDGE = (
    "You have used this run's budget, so no more tools are available. Do not "
    "attempt to call any tool. Using everything you have already gathered, write "
    "your complete final answer now, in the format the task asks for."
)
# After this many media-budget reductions in one run, tell the agent (once) that its
# older frames keep being removed. On tight providers (Fireworks: 95 images) some
# models otherwise keep collecting frames for 100+ turns.
_CHURN_REDUCTIONS = 8
_CHURN_NUDGE = (
    "Note: you have inspected a lot of media in this run, and older frames keep being "
    "removed to fit this provider's request limits. Unless one specific detail is still "
    "unverified, stop collecting frames and write your final answer from your notes."
)
_CLIP_DEFERRED = (
    "Not run: this provider accepts only {limit} video clip(s) per request, so this turn "
    "shows the earlier clip(s). Review them, then request {start:g}-{end:g} s in a later turn."
)
_NO_VIDEO_SLOT = (
    "Not run: this provider accepts only one video per request and the whole video already "
    "fills it, so clips can't be shown. Use grab_frames for a close look at a short span."
)
_LENGTH_NUDGE = (
    "Your previous reply used up its output length before you wrote an answer. "
    "Do not deliberate further and do not call tools. Using everything gathered so "
    "far, write your complete final answer now."
)

_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "total_tokens",
)


def _empty_usage() -> dict:
    """Zeroed session usage aggregate (ATIF-style token fields + cost + rollups)."""
    return {
        **{f: 0 for f in _TOKEN_FIELDS},
        "cost": 0.0,
        "turns": 0,
        "runs": 0,
        "requests": 0,
        "by_source": {},   # "agent" / "tool:<name>" -> {tokens..., cost, requests}
        "by_model": {},    # model id -> {tokens..., cost, requests}
    }


def _add_usage_bucket(bucket: dict, usage_norm: dict, cost: float) -> None:
    for f in _TOKEN_FIELDS:
        bucket[f] = int(bucket.get(f, 0)) + int(usage_norm.get(f, 0))
    bucket["cost"] = round(float(bucket.get("cost", 0.0)) + cost, 6)
    bucket["requests"] = int(bucket.get("requests", 0)) + 1


class SandboxNotReady(Exception):
    """A rehydrating worker found no sandbox id yet (creator boot in progress)."""


def _local_video_path(video_id: str, rec: Optional[dict]) -> Optional[str]:
    """The session video on this host's disk (upload copy or VIDEO_FOLDER), if any."""
    candidates = [(rec or {}).get("local_path")]
    candidates += [os.path.join(settings.video_folder, f"{video_id}{ext}")
                   for ext in (".mp4", ".mov", ".mkv", ".webm", ".m4v")]
    return next((p for p in candidates if p and os.path.exists(p)), None)


def _retain_last_n_by_type(messages: list[dict], content_type: str, n: int) -> list[dict]:
    new_messages: list[dict] = []
    seen = 0
    for message in messages[::-1]:
        if message.get("role") == "user" and isinstance(message.get("content"), list):
            kept = []
            for content in message["content"]:
                if isinstance(content, dict) and content.get("type") == content_type:
                    seen += 1
                    if seen > n:
                        continue
                kept.append(content)
            new_msg = dict(message)
            new_msg["content"] = kept
            if kept:
                new_messages.append(new_msg)
        else:
            new_messages.append(message)
    return new_messages[::-1]


def _normalize_for_openai(messages: list[dict]) -> list[dict]:
    """Anthropic-style assistant/tool blocks -> OpenAI chat-completions shape."""
    out: list[dict] = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")

        if role == "assistant" and isinstance(content, list):
            text_parts: list[str] = []
            tool_calls: list[dict] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    text_parts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    tool_calls.append({
                        "id": block.get("id"),
                        "type": "function",
                        "function": {
                            "name": block.get("name"),
                            "arguments": json.dumps(block.get("input", {})),
                        },
                    })
            am: dict[str, Any] = {"role": "assistant", "content": "\n".join(p for p in text_parts if p).strip()}
            if tool_calls:
                am["tool_calls"] = tool_calls
            out.append(am)
            continue

        if role == "user" and isinstance(content, list):
            tool_results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
            if tool_results and len(tool_results) == len(content):
                for tr in tool_results:
                    tc = tr.get("content", "")
                    if isinstance(tc, (dict, list)):
                        tc = json.dumps(tc)
                    out.append({"role": "tool", "tool_call_id": tr.get("tool_use_id"), "content": str(tc)})
                continue
            only_text = all(isinstance(b, dict) and b.get("type") == "text" for b in content)
            if only_text:
                merged = "\n".join(b.get("text", "") for b in content).strip()
                out.append({"role": "user", "content": merged})
                continue

        # Fields starting with "_" are engine bookkeeping (media_budget.FRAMES_KEY).
        out.append({k: v for k, v in message.items() if not k.startswith("_")})
    return out


_MULTI_VIDEO_PROMPT = """## Working across many videos
This session covers a collection of videos, not one. Every video tool call must name
its `video_id`.
- search_moments finds candidate moments (ids look like `<video_id>@<start>-<end>`)
  from an index of captions and frames. Captions can be wrong or miss things.
- list_videos lists the videos with their metadata (use it for counts and ids);
  get_segments gives one video's indexed timeline.
- Inspect candidates with focus_clip / grab_frames before relying on them, and cite
  the moment ids your answer rests on, written exactly as `<video_id>@<start>-<end>`
  with no spaces and a plain hyphen, e.g. vid_8bf84e3e37292949@711.7-732.4 (not
  "vid_8bf84e3e37292949 @ 711–732 s"). Readers click these to play the moment.
- Some collections record one event from several cameras (videos sharing metadata
  such as an episode, with different `camera` values). Treat them as views of the
  same event: close or wrist views show hand-object detail that overhead views often
  miss. Evidence seen clearly in any view counts; do not reject one view's evidence
  only because another view does not show it. When views disagree, inspect the view
  closest to the action. search_moments(group_by=...) folds views into one result.
"""


class SessionRunner:
    def __init__(
        self,
        *,
        session_id: str,
        video_id: str,
        model: str,
        max_turns_per_run: int,
        backend: str,
        limits: SandboxLimits,
        store: Store,
        broker: Broker,
        messages: Optional[list[dict]] = None,
        mode: str = "agent",
        system: Optional[str] = None,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        run_budget: Optional[dict] = None,
        collection_id: Optional[str] = None,
        video_ids: Optional[list[str]] = None,
        relay_id: Optional[str] = None,
        stoppable: bool = False,
        relay_charge: Optional[dict] = None,
    ):
        self.session_id = session_id
        # A session on a user's relay: every model call goes there, on the user's
        # key (ambient/server/relay.py), and none is made with the server's key.
        self.relay_id = relay_id
        # Watches for request_session_stop while a run is in flight (job steps only).
        self.stoppable = stoppable
        # relay_charge: the job run item a job step's calls are for (late answers' cost).
        self.relay = relays.Channel(broker, relay_id, charge=relay_charge) if relay_id else None
        self._relay_base: Optional[str] = None   # the provider the relay calls, as it reported
        # Multi-video sessions (a collection, or several files) search the index
        # and name the video on each tool call; single-video sessions are unchanged.
        self.collection_id = collection_id
        self.scope_video_ids = list(video_ids or [])
        self.multi = bool(collection_id) or len(self.scope_video_ids) > 1
        # Per-run spend caps (0 = none); see settings.max_tool_calls_per_run.
        budget = run_budget or {}
        self.max_tool_calls_per_run = int(budget.get("max_tool_calls_per_run",
                                                     settings.max_tool_calls_per_run) or 0)
        self.max_input_tokens_per_run = int(budget.get("max_input_tokens_per_run",
                                                       settings.max_input_tokens_per_run) or 0)
        self.max_seconds_per_run = int(budget.get("max_seconds_per_run",
                                                  settings.max_seconds_per_run) or 0)
        # Ceiling for the current run (run_caps.public_ceiling() for a public-scope
        # caller, else None), and the caps that run ends up with.
        self._run_ceiling: Optional[dict] = None
        # Cost not yet added to the server's daily total (flushed with the usage).
        self._spend_pending = 0.0
        self._run_caps: dict = {}
        self._run_started = time.monotonic()
        self._run_tool_call_count = 0
        self._run_input_tokens = 0
        self._budget_warned = False
        self.video_id = None if self.multi else video_id
        self.video_description = None
        # "agent" -> multi-step tool loop; "fast" -> single dense-frame vision call.
        self.mode = mode
        # Optional per-agent task prompt appended to the mode's base system prompt.
        self.agent_system = system
        # Optional per-agent LLM endpoint override. None -> fall back to the
        # engine's global settings (agent_base_url / llm_base_url) in the LLM
        # client. Lets a Studio agent definition point at its own provider.
        self.base_url = base_url
        self.api_key = api_key
        # Response schema for the current run (set by submit_user_message).
        self.output_structure: Optional[dict] = None
        self._fast_frames_loaded = False
        self.model = model
        self.max_turns_per_run = max_turns_per_run
        self.backend = backend
        self.limits = limits
        self.store = store
        self.broker = broker

        # Tools always run in-process; only VideoFrameTools' media ops vary by
        # backend. For "e2b" the runner owns a per-session media sandbox and
        # hands it to the dispatcher. The dispatcher forces this session's video_id
        # onto every tool call (the model can't be trusted to echo the opaque id).
        # The tools follow this session's model (the prompt below says the same), so
        # a session on another model than AGENT_MODEL gets that model's set. A
        # model the engine knows nothing about keeps AGENT_MODEL's set.
        self._tool_model = model if get_model_modalities(model) else settings.agent_model
        own_tools, registry = tools_for(self._tool_model)
        self._dispatcher = ToolDispatcher(video_id=self.video_id, collection_id=collection_id,
                                          allowed_video_ids=self.scope_video_ids or None, registry=registry)
        if self.multi:
            from ambient.tools.index_tools import INDEX_TOOLS
            self.tools = INDEX_TOOLS + own_tools
        else:
            # One video: its layers (the index's segments, a dataset's labels, a
            # job's results) through read_layer, scoped to that video.
            from ambient.tools.index_tools import READ_LAYER_TOOL
            self.tools = [READ_LAYER_TOOL] + own_tools
        self._media_box: Optional[object] = None
        self.sandbox_id: Optional[str] = None
        # Signals the per-session media box has finished booting. For "e2b" the box
        # is booted by start_sandbox() in a *separate* task (create_session._boot),
        # so a run that starts before the boot completes would use a half-created box
        # ("Sandbox not created or killed"). A run awaits this before touching the box
        # (attach / tool calls). Inprocess has no box -> ready at construction;
        # attach_sandbox (rehydration) sets it after reconnecting.
        # When this runner last started or finished a run (for the reaper).
        self.last_active = time.monotonic()
        self._sandbox_ready: asyncio.Event = asyncio.Event()
        if self.backend != "e2b":
            self._sandbox_ready.set()
        model_modalities = [m.value for m in get_model_modalities(self.model)]

        # On a fresh session `messages` is None -> empty list; seed is built in
        # start_sandbox() after the description is ready. On rehydration the
        # caller passes the persisted list (already includes the seeded turns).
        self.messages: list[dict] = messages or self._get_seed_messages(model_modalities)
        self._run_task: Optional[asyncio.Task] = None
        # Serializes _emit: see there.
        self._emit_lock = asyncio.Lock()
        self._run_lock = asyncio.Lock()
        self._run_finished = True   # no run in progress
        self._run_reductions = 0    # media-budget reductions in the current run
        self._run_model = model     # the model the current run talks to
        self._status = "created"
        self._cancel_requested = False
        # Background task that resolves the video description off the critical
        # path (Phase 1: session readiness never blocks on the ingest pipeline).
        self._description_task: Optional[asyncio.Task] = None
        # Set once the youtube source MP4 is confirmed on S3, so media tools don't
        # fetch a not-yet-uploaded clip. Non-youtube sources are ready immediately.
        self._source_ready = False
        # Running token/cost totals for the session. Seeded from the persisted
        # session record on the first run (survives rehydration), then kept in
        # memory and written back after each turn.
        self.usage: dict = _empty_usage()
        # Who is asking (user id, source) and what, for the usage log.
        self.run_caller: tuple = (None, "api")
        self._run_question: Optional[str] = None
        self._run_mark: Optional[usage_log.RunMark] = None
        self._usage_seeded = False

    # --- lifecycle --------------------------------------------------------



    def _get_seed_messages(self, model_modalities: list[str]) -> list[dict]:
        if self.mode == "fast":
            from ambient.prompt import get_fast_system_prompt
            system = get_fast_system_prompt()
        else:
            system = get_system_prompt(model_modalities, model=self._tool_model)
        # A per-agent system prompt (agents.create system=...) is appended as the
        # task, keeping the mode's base (tools / frame instructions + answering).
        if self.multi:
            system = f"{system}\n\n{_MULTI_VIDEO_PROMPT}"
        if self.agent_system:
            system = f"{system}\n\n## Task\n{self.agent_system}"
        return [{"role": "system", "content": system}]
    
    def _video_source_hint(self, rec: dict | None) -> Optional[str]:
        """Seed blurb telling the model where the video lives and how to get a
        local copy if it needs one for shell/ffmpeg (the bash tool).

        The video *tools* resolve by video_id and never need this, so it's only
        emitted when the bash tool is enabled. For e2b the source may be streamed
        (not on disk), so we share the cache folder + the S3 location + the exact
        command to materialize it on demand — rather than advertising a path that
        may not exist. For the host backend the file is always local, so we hand
        over the path directly."""
        if not settings.enable_bash_tool:
            return None
        ext = os.path.splitext((rec or {}).get("local_path") or (rec or {}).get("r2_key") or "")[1] or ".mp4"
        if self.backend == "e2b":
            folder = f"{settings.box_video_folder}/{self.video_id}"
            lines = [
                "Video source (E2B sandbox):",
                f"- Local cache folder: {folder}/ — check here first for {self.video_id}{ext}.",
                f"- If it is not there, the source is being streamed from S3. To get a local "
                f"file for ffmpeg/shell, run: `python /app/main.py ensure-source --video-id "
                f"{self.video_id}` — it downloads the source and prints the local path. Only "
                f"do this if you actually need the file on disk.",
            ]
            if settings.s3_bucket:
                lines.append(
                    f"- S3 source: s3://{settings.s3_bucket}/{settings.s3_video_base_key}/{self.video_id}{ext}"
                )
            return "\n".join(lines)
        # Host backend: the file is always on disk (store_video writes it, or the
        # range proxy convention). Hand over the path + folder; no download needed.
        lp = (rec or {}).get("local_path") or os.path.join(settings.video_folder, f"{self.video_id}{ext}")
        if os.path.exists(lp):
            return (
                f"Video source (host): {lp} — already on disk, use it directly; do NOT "
                f"search the filesystem for it.\n- Video folder: {settings.video_folder}"
            )
        return None
        

    async def start_sandbox(self) -> None:
        await self._set_status("starting")
        t0 = time.monotonic()
        try:
            if self.backend == "e2b":
                # Create the per-session media sandbox (blocking boot offloaded).
                from ambient.sandboxes.e2b.media_sandbox import E2BMediaSandbox
                self._media_box = E2BMediaSandbox()
                await asyncio.to_thread(
                    self._media_box.create,template=settings.e2b_template, limits=self.limits
                )
                self._dispatcher.media_box = self._media_box
                self.sandbox_id = self._media_box.id
            else:
                self.sandbox_id = f"ip_{uuid.uuid4().hex[:12]}"
        except Exception as exc:  # noqa: BLE001
            await self._emit("error", {"code": "sandbox_boot_failed", "message": str(exc), "fatal": True})
            await self._set_status("failed")
            raise

        # The per-session media box is up; unblock any run waiting on it.
        self._sandbox_ready.set()

        # Resolve the video description in the background: the session is ready to
        # take input as soon as the sandbox boots. `_run_until_done` injects the
        # description into the conversation once it lands.
        if not self_video_analysis_enabled(self.model) and not self.multi:
            self._maybe_start_description()

        boot_ms = int((time.monotonic() - t0) * 1000)
        await self._emit("session.status_changed", {
            "status": "ready",
            "previous_status": "starting",
            "sandbox": {"status": "ready", "id": self.sandbox_id, "boot_ms": boot_ms, "region": None},
        })
        self._status = "ready"

    async def _ensure_media_box(self) -> None:
        """Boot the per-session e2b media box on demand.

        Fast mode skips the eager boot (create_session._boot), so a vision provider
        that accepts the whole video as a URL needs no sandbox at all. Only when the
        media plan falls back to frame extraction must that work run in a box — so
        create one here, once. No-op on inprocess (host range proxy) and when a box
        already exists (agent mode booted it in start_sandbox, or a prior fast turn).
        """
        if self.backend != "e2b" or self._media_box is not None:
            return
        await self._boot_media_box()
        log.info("[fast] lazily booted media box %s for frame extraction (session %s)",
                 self.sandbox_id, self.session_id)

    async def _boot_media_box(self) -> None:
        """Create this session's e2b media box and record its id, so another
        worker can reconnect to it and the reaper can stop it."""
        from ambient.sandboxes.e2b.media_sandbox import E2BMediaSandbox
        box = E2BMediaSandbox()
        await asyncio.to_thread(box.create, template=settings.e2b_template, limits=self.limits)
        self._media_box = box
        self._dispatcher.media_box = box
        self.sandbox_id = box.id
        self._sandbox_ready.set()
        # The reaper's hard lifetime counts from here, not from the session's creation.
        started_at = (datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                      .replace("+00:00", "Z"))
        try:
            await self.store.update_session(self.session_id, lambda r: {
                **r, "sandbox": {**(r.get("sandbox") or {}), "id": box.id, "status": "ready",
                                 "started_at": started_at}})
        except KeyError:
            pass

    async def _ensure_live_box(self) -> None:
        """Before a run: if this session's box is gone (the reaper stopped it, or
        e2b's idle timeout ended it), boot a fresh one. The box holds no state the
        conversation needs; media is fetched again on demand."""
        if self.backend != "e2b" or self._media_box is None:
            return
        if await asyncio.to_thread(self._media_box.is_running):
            return
        log.info("session %s: media box %s is gone; booting a new one", self.session_id, self.sandbox_id)
        self._media_box = None
        self._dispatcher.media_box = None
        await self._boot_media_box()

    async def release_local(self) -> None:
        """Drop this worker's in-memory runner without ending the session: the
        conversation is in the store and the sandbox (if any) is left as it is."""
        if self._description_task and not self._description_task.done():
            self._description_task.cancel()
        self._media_box = None
        self._dispatcher.media_box = None

    _DESC_INJECT_MARKER = "[system update] Video description"

    def _maybe_start_description(self) -> None:
        """Start the background description resolver unless it's already running,
        already resolved, or already present in the (rehydrated) conversation."""
        if self._description_task is not None:
            return
        if self.video_description is not None or self._description_injected():
            return
        if self.relay is not None:
            # Making a description is a model call on the server's key.
            return
        self._description_task = asyncio.create_task(
            self._resolve_description(), name=f"desc-{self.session_id}"
        )

    async def _resolve_description(self) -> None:
        """Resolve the video description off the critical path.

        Never flips the session to `failed`: the agent's tools work without a
        description, so a failure here is a non-fatal error event and the session
        stays usable. On success the description is also published to the tool
        dispatcher's cache so clip tools receive it.
        """
        try:
            description = await ensure_description(self.store, self.video_id, box=self._media_box)
            self.video_description = description
            if description:
                self._dispatcher._video_description[self.video_id] = description
            log.info(f"Description ready for video {self.video_id}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.error(f"Error ensuring description for video {self.video_id}: {str(exc)}")
            await self._emit("error", {
                "code": "video_description_failed", "message": str(exc), "fatal": False,
            })

    async def attach_sandbox(self, sandbox_rec: dict) -> None:
        """Reattach a rehydrated runner to its session's sandbox.

        Called when a worker picks up a session it didn't create. For `e2b` we
        reconnect to the live media sandbox by id. If no id is recorded yet the
        creating worker's boot hasn't finished, so we raise `SandboxNotReady`
        (a retryable condition) rather than booting a duplicate sandbox and
        leaking the first. For `inprocess` there is no real sandbox to reattach.
        """
        if self._media_box is not None:
            return
        sid = (sandbox_rec or {}).get("id")
        if self.backend != "e2b":
            self.sandbox_id = sid or f"ip_{uuid.uuid4().hex[:12]}"
            self._sandbox_ready.set()
            if not self_video_analysis_enabled(self.model):
                self._maybe_start_description()
            return
        stopped = (sandbox_rec or {}).get("status") == "stopped"
        if not sid and not stopped:
            raise SandboxNotReady(self.session_id)
        from ambient.sandboxes.e2b.media_sandbox import E2BMediaSandbox
        box = None
        if sid:
            box = E2BMediaSandbox()
            try:
                await asyncio.to_thread(box.connect, sid)
                if not await asyncio.to_thread(box.is_running):
                    box = None
            except Exception as exc:  # noqa: BLE001
                log.info("session %s: could not reconnect to media box %s (%s)", self.session_id, sid, exc)
                box = None
        if box is not None:
            self._media_box = box
            self._dispatcher.media_box = box
            self.sandbox_id = box.id
            self._sandbox_ready.set()
        elif self.mode == "fast":
            # Fast mode boots a box only if a turn needs one (_ensure_media_box).
            self._sandbox_ready.set()
        else:
            # The box was stopped while the session was idle: start a new one.
            await self._boot_media_box()
        self._status = "ready"
        # A rehydrated worker may pick up a session whose description never landed
        # (creator died mid-boot); resolve it here unless it's already in the
        # persisted conversation.
        if not self_video_analysis_enabled(self.model):
            self._maybe_start_description()

    async def terminate(self) -> None:
        if self._description_task and not self._description_task.done():
            self._description_task.cancel()
            try:
                await self._description_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._run_task and not self._run_task.done():
            self._run_task.cancel()
            try:
                await self._run_task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            if self._media_box is not None:
                await asyncio.to_thread(self._media_box.kill)
        finally:
            self._media_box = None
            self._dispatcher.media_box = None
            await self._set_status("terminated")
            # Tell any live SSE subscribers (possibly on other workers) to close.
            await self.broker.publish(self.session_id, {"__close__": True, "seq": 0})

    # --- user input -------------------------------------------------------

    async def submit_user_message(
        self,
        content: str,
        model_override: Optional[str] = None,
        output_structure: Optional[dict] = None,
        caps_ceiling: Optional[dict] = None,
    ) -> None:
        """Start a new run from a user message. Caller has already verified no run is in flight.

        ``caps_ceiling`` holds this run's caps to a ceiling (see run_caps)."""
        self.output_structure = output_structure
        self._run_ceiling = caps_ceiling
        self._run_question = content
        self.last_active = time.monotonic()
        self._cancel_requested = False
        model = model_override or self.model
        if self.relay is not None:
            # Requests are shaped, and media fitted, for the provider the relay calls.
            details = await self.relay.info()
            if details is None:
                raise relays.NeedsRelay(f"no relay is connected for {self.relay_id}")
            self._relay_base = details.get("provider_base_url") or None

        # FAST mode: one vision pass over a densely-sampled, timestamp-labeled frame
        # set (loaded once, reused across follow-ups). No tools, no schema injected
        # into the text — response_format enforces the schema natively.
        if self.mode == "fast":
            # Frame sampling happens inside the run (streamed) so the /events POST
            # returns immediately instead of blocking on extraction.
            self.messages.append({"role": "user", "content": [{"type": "text", "text": content}]})
            await self.store.save_messages(self.session_id, self.messages)
            self._run_task = asyncio.create_task(self._run_fast(model), name=f"fast-{self.session_id}")
            self._keep_slots_alive(self._run_task)
            return

        text = content

        if output_structure:
            # Mirror ambient.agent.run_agent: steer the final answer to the schema.
            text = (
                f"{content}\n\nYour final answer must strictly follow this JSON schema:\n"
                f"{json.dumps(output_structure)}"
            )

        if len(self.messages) == 1:
            attach_video_description = not self_video_analysis_enabled(self.model)
            seed = (await self._build_multi_seed_text() if self.multi
                    else await self._build_seed_text(attach_video_description))
            self.messages.append({"role": "user", "content": [{"type": "text", "text": seed}]})
        self.messages.append({"role": "user", "content": [{"type": "text", "text": text}]})
        # Persist the user turn up front so a rehydrating worker sees it even if
        # this run is interrupted before producing an assistant turn.
        await self.store.save_messages(self.session_id, self.messages)
        self._run_task = asyncio.create_task(self._run_until_done(model), name=f"run-{self.session_id}")
        self._keep_slots_alive(self._run_task)

    def _keep_slots_alive(self, run_task: asyncio.Task) -> None:
        """Renew this run's concurrency slots on a timer for as long as it runs,
        and, for a stoppable session, end the run when someone asks it to stop
        (request_session_stop)."""
        keeper = asyncio.create_task(concurrency.keep_alive(self.broker, self.session_id),
                                     name=f"slots-{self.session_id}")
        watcher = (asyncio.create_task(self._watch_for_stop(run_task), name=f"stop-{self.session_id}")
                   if self.stoppable else None)
        run_task.add_done_callback(lambda _t: (keeper.cancel(), watcher and watcher.cancel()))

    async def _watch_for_stop(self, run_task: asyncio.Task) -> None:
        """A stop can be asked for on any worker; the run is on this one. The run
        ends as if cancelled (session.status_idle, stop_reason "cancelled"), its
        usage so far saved."""
        r = getattr(self.broker, "redis", None)
        if r is None:
            return
        key = _stop_key(self.session_id)
        while not run_task.done():
            await asyncio.sleep(STOP_POLL_SECONDS)
            try:
                if await r.getdel(key) is not None:
                    log.info("stopping session %s: a stop was asked for", self.session_id)
                    self._cancel_requested = True
                    run_task.cancel()
                    return
            except Exception:  # noqa: BLE001 - a missed check is retried
                log.debug("stop check failed (session=%s)", self.session_id, exc_info=True)

    def is_running(self) -> bool:
        return self._run_task is not None and not self._run_task.done()

    async def cancel_run(self) -> bool:
        if not self.is_running():
            return False
        self._cancel_requested = True
        assert self._run_task is not None
        self._run_task.cancel()
        try:
            await self._run_task
        except (asyncio.CancelledError, Exception):
            pass
        return True

    # --- agent loop -------------------------------------------------------

    async def _run_until_done(self, model: str) -> None:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        self._run_finished = False
        self._run_reductions = 0
        self._run_tool_call_count = 0
        self._run_input_tokens = 0
        self._budget_warned = False
        self._run_started = time.monotonic()
        caps = self._run_caps = run_caps.clamp({
            "max_turns_per_run": self.max_turns_per_run,
            "max_tool_calls_per_run": self.max_tool_calls_per_run,
            "max_input_tokens_per_run": self.max_input_tokens_per_run,
            "max_seconds_per_run": self.max_seconds_per_run,
        }, self._run_ceiling)
        # Always at least one turn: 0 turns would end the run with no answer.
        max_turns = caps["max_turns_per_run"] or self.max_turns_per_run or 1
        # Tools that add media to this conversation size it for this endpoint.
        self._dispatcher.agent_endpoint = (model, self._agent_base_url())
        self._run_model = model
        await self._set_status("running")
        await self._emit("run.started", {"run_id": run_id, "model": model})
        stop_reason = "end_turn"
        final_answer = ""
        last_assistant_text = ""

        await self._seed_usage_once()
        self._run_mark = usage_log.RunMark(self.usage, self._run_question)
        self.usage["runs"] = int(self.usage.get("runs", 0)) + 1

        # Ground the first answer in the description: wait (bounded) for it before
        # the first LLM call. Session readiness is unaffected; only this run waits,
        # and only until the description lands or the timeout elapses.
        if settings.first_turn_wait_for_description and not self.multi and not self._description_injected():
            await self._emit("tool.progress", {
                "run_id": run_id,
                "turn": 1,
                "progress": {"message": "preparing video description"},
            })
            await self._await_description(settings.first_turn_description_timeout_seconds)

        try:
            # The per-session e2b media box is booted by start_sandbox() in a separate
            # task (create_session._boot). A run that starts before the boot finishes
            # would use a half-created box ("Sandbox not created or killed"), so wait
            # (bounded) for it here. Inprocess has no box and returns immediately.
            await self._await_sandbox_ready()
            await self._ensure_live_box()

            # Self-video-analysis: attach the whole video as a cacheable prefix on the
            # first run (streamed here, so submit_user_message stays instant). media_plan
            # decides video_url vs sampled frames per the AGENT endpoint's capability
            # (openrouter_providers.json). Skipped on follow-ups/rehydration — the context
            # is already in the persisted messages.
            if self_video_analysis_enabled(self.model) and not self.multi and not self._has_video_context():
                await self._emit("tool.progress", {
                    "run_id": run_id,
                    "turn": 1,
                    "progress": {"message": "attaching video"},
                })
                await self._await_source_ready()
                await self._attach_video_context_or_continue(run_id, model)

            for turn in range(1, max_turns + 1):
                # Keep the ownership lease alive for the duration of the run.
                await self.broker.renew(self.session_id)
                await concurrency.renew(self.broker, self.session_id)
                await self._emit("turn.start", {"run_id": run_id, "turn": turn})

                # Fold in the background-resolved description as soon as it lands.
                if self.video_description and not self._description_injected():
                    self.messages.append({"role": "user", "content": [{
                        "type": "text",
                        "text": f"{self._DESC_INJECT_MARKER} now available:\n"
                                f"{untrusted.wrap(self.video_description, 'description')}",
                    }]})

                prepared = await self._prepare_messages(run_id, turn, model)

                try:
                    chunks = await self._stream_turn(run_id, turn, model, prepared)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.exception(
                        "agent completion failed (session=%s turn=%s): %s",
                        self.session_id, turn, exc,
                    )
                    await self._emit("error", {"code": _error_code(exc), "message": str(exc), "fatal": False})
                    stop_reason = "error"
                    break

                assistant_msg, finish_reason, tool_uses, reasoning, agent_usage = (
                    assemble_assistant_message(chunks)
                )
                self.messages.append(assistant_msg)

                self.usage["turns"] = int(self.usage.get("turns", 0)) + 1
                await self._record_usage(run_id, turn, model, agent_usage, "agent")
                if agent_usage:
                    self._run_input_tokens += int(normalize_usage(agent_usage).get("input_tokens") or 0)

                # Surface the agent's extended thinking as its own event (a text
                # carrier via the SDK-visible agent.thinking event) so clients can
                # display it. Emitted before tool dispatch, mirroring turn order.
                if settings.expose_thinking and reasoning:
                    await self._emit("agent.reasoning", {
                        "run_id": run_id,
                        "turn": turn,
                        "reasoning": reasoning,
                    })

                text = self._extract_answer_text(assistant_msg)
                if text:
                    last_assistant_text = text

                await self._emit("turn.end", {
                    "run_id": run_id,
                    "turn": turn,
                    "finish_reason": finish_reason or "stop",
                })

                if finish_reason == "length" and not text and not tool_uses:
                    # The output budget went to reasoning before any answer was
                    # written. Ask once more for the answer alone, so the run doesn't
                    # end empty.
                    log.warning("[agent] session %s turn %s: hit max output tokens with "
                                "no answer; forcing an answer turn", self.session_id, turn)
                    final_answer = await self._synthesize_final_answer(
                        run_id, model, turn + 1, nudge=_LENGTH_NUDGE, reasoning_enabled=False)
                    stop_reason = "end_turn"
                    break

                if finish_reason in (None, "stop", "length"):
                    final_answer = text
                    stop_reason = "end_turn"
                    break

                if finish_reason == "tool_calls" and tool_uses:
                    await self._run_tool_calls(run_id, turn, tool_uses)
                    self._run_tool_call_count += len(tool_uses)
                    exhausted = self._run_budget_exhausted()
                    if not exhausted:
                        self._maybe_warn_budget()
                    # Persist the grown context so another worker can rehydrate it
                    # mid-conversation.
                    await self.store.save_messages(self.session_id, self.messages)
                    await self._persist_usage()
                    if exhausted:
                        log.warning("[agent] session %s: run budget reached (%s: %d tool calls, "
                                    "%d input tokens, %d s); forcing the final answer",
                                    self.session_id, exhausted, self._run_tool_call_count,
                                    self._run_input_tokens, int(self._run_elapsed()))
                        stop_reason = exhausted
                        forced = await self._synthesize_final_answer(
                            run_id, model, turn + 1, nudge=_BUDGET_NUDGE)
                        final_answer = forced or last_assistant_text
                        break
                else:
                    final_answer = text
                    stop_reason = "end_turn"
                    break
            else:
                stop_reason = "max_turns"
                # The loop hit the turn cap mid tool-use. Force one tool-free
                # completion so the client still gets a real, synthesized answer
                # (from everything gathered) instead of trailing off mid-investigation.
                # Fall back to the last non-empty assistant text only if that fails.
                forced = await self._synthesize_final_answer(
                    run_id, model, max_turns + 1)
                final_answer = forced or final_answer or last_assistant_text

            await self._finish_run({
                "run_id": run_id,
                "stop_reason": stop_reason,
                "answer": final_answer,
                "usage": self.usage,
            })
        except asyncio.CancelledError:
            await self._finish_run({
                "run_id": run_id,
                "stop_reason": "cancelled",
                "answer": "",
            })
        except Exception as exc:  # noqa: BLE001
            # Anything unexpected (a DB/Redis timeout under load, a bug) must still end
            # the run visibly: otherwise the task dies silently and the client waits on
            # session.status_running forever.
            await self._fail_run(run_id, exc, final_answer or last_assistant_text)
        finally:
            await self._finish_run(None)

    async def _stream_turn(self, run_id: str, turn: int, model: str, prepared: list[dict]) -> list[dict]:
        """Stream one agent completion, re-requesting it when the provider drops the
        stream mid-response (connection reset, truncated chunked body).

        llm_client retries failures before the first chunk; this covers drops after
        it. Some gateways restart and cut every open stream at once (Jarvislabs:
        "Response payload is not completed"); without this one dropped turn ended
        the whole run. The retry resends the same messages; only the final
        attempt's chunks are returned. Clients already received the dropped
        attempt's deltas, so they get a progress note that the step restarts."""
        for attempt in range(len(_STREAM_DROP_DELAYS) + 1):
            chunks: list[dict] = []
            try:
                async for chunk in stream_chat_completion(
                    model=model,
                    messages=prepared,
                    tools=self.tools,
                    base_url=self.base_url,
                    api_key=self.api_key,
                    relay=self.relay,
                ):
                    chunks.append(chunk)
                    await self._emit("chat.completion.chunk", chunk)
                return chunks
            except (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError, ConnectionResetError) as exc:
                if attempt == len(_STREAM_DROP_DELAYS):
                    raise
                delay = _STREAM_DROP_DELAYS[attempt]
                log.warning("[agent] session %s turn %s: provider stream dropped after %d chunks (%s); "
                            "retrying the turn in %.0fs (%d/%d)", self.session_id, turn, len(chunks),
                            type(exc).__name__, delay, attempt + 1, len(_STREAM_DROP_DELAYS))
                await self._emit("tool.progress", {
                    "run_id": run_id,
                    "turn": turn,
                    "progress": {"message": "model connection dropped; retrying this step",
                                 "stream_retry": attempt + 1},
                })
                await asyncio.sleep(delay)
        return []  # unreachable: the last attempt returns or raises

    def _run_elapsed(self) -> float:
        return time.monotonic() - self._run_started

    def _run_budget_exhausted(self) -> Optional[str]:
        """The stop reason if this run has used up a per-run cap, else None."""
        caps = self._run_caps
        cap = caps.get("max_tool_calls_per_run")
        if cap and self._run_tool_call_count >= cap:
            return "max_tool_calls"
        cap = caps.get("max_input_tokens_per_run")
        if cap and self._run_input_tokens >= cap:
            return "max_input_tokens"
        cap = caps.get("max_seconds_per_run")
        if cap and self._run_elapsed() >= cap:
            return "max_seconds"
        return None

    def _maybe_warn_budget(self) -> None:
        """Once per run, when about a quarter of a cap is left, tell the agent so it
        can spend the rest on what decides the answer instead of being cut off."""
        if self._budget_warned:
            return
        caps = self._run_caps
        parts = []
        cap = caps.get("max_tool_calls_per_run")
        if cap and cap - self._run_tool_call_count <= max(3, cap // 4):
            parts.append(f"{self._run_tool_call_count} of {cap} tool calls used")
        cap = caps.get("max_input_tokens_per_run")
        if cap and self._run_input_tokens >= 0.75 * cap:
            parts.append(f"{self._run_input_tokens:,} of {cap:,} input tokens used")
        cap = caps.get("max_seconds_per_run")
        if cap and self._run_elapsed() >= 0.75 * cap:
            parts.append(f"{int(self._run_elapsed())} of {cap} seconds used")
        if not parts:
            return
        self._budget_warned = True
        self.messages.append({"role": "user", "content": [{
            "type": "text",
            "text": (f"Run budget: {'; '.join(parts)}. Stop exploring. Use what is left only "
                     "for the checks that decide your answer, then write the final answer."),
        }]})

    async def _finish_run(self, completion: Optional[dict]) -> None:
        """End the current run once: persist, mark ready, release the run lease, and
        only then emit `run.completed` (None = no event, e.g. an unexpected error).

        Clients read run.completed (SDK: session.status_idle) as "ready for the next
        message" and send it straight away; emitting it before the lease is released
        made that send race the cleanup and fail with 409 "a run is already in
        flight"."""
        if self._run_finished:
            return
        self._run_finished = True
        self.last_active = time.monotonic()
        await self._log_run(completion)
        try:
            await self.store.save_messages(self.session_id, self.messages)
            await self._persist_usage()
            await self._set_status("ready")
            # Release the run-ownership lease so any worker can serve the next turn,
            # and this run's concurrency slots.
            await concurrency.release(self.broker, self.session_id)
            await self.broker.release(self.session_id)
        except Exception:  # noqa: BLE001 - logged; the client still gets run.completed
            log.exception("run cleanup failed (session=%s)", self.session_id)
        finally:
            # Even if persistence failed, the client must not hang on "running".
            if completion is not None:
                await self._emit("run.completed", completion)

    async def _log_run(self, completion: Optional[dict]) -> None:
        """Write this run's row in the usage log (its own tokens and cost, not the session's)."""
        mark, self._run_mark = self._run_mark, None
        if mark is None:
            return
        await usage_log.record(
            self.store, mode=usage_log.run_mode(self.mode, self.multi), query=mark.question,
            caller=self.run_caller, collection_id=self.collection_id, session_id=self.session_id,
            status=(completion or {}).get("stop_reason") or "error", **mark.delta(self.usage))

    async def _fail_run(self, run_id: str, exc: BaseException, answer: str) -> None:
        """End a run that raised unexpectedly: log it, tell the client, finish."""
        log.exception("run failed (session=%s run=%s): %s", self.session_id, run_id, exc)
        try:
            await self._emit("error", {"code": "run_failed", "message": f"{type(exc).__name__}: {exc}"[:500],
                                       "fatal": False})
        except Exception:  # noqa: BLE001 - the emit path may be what failed
            log.exception("could not emit run failure (session=%s)", self.session_id)
        await self._finish_run({"run_id": run_id, "stop_reason": "error", "answer": answer,
                                "usage": self.usage})

    def _agent_base_url(self) -> Optional[str]:
        """The endpoint agent completions go to (same fallback as the LLM client).
        On a relay: the provider the relay reported."""
        if self.relay is not None:
            return self._relay_base
        return self.base_url or settings.agent_base_url or settings.llm_base_url

    async def _prepare_messages(self, run_id: str, turn: int, model: str) -> list[dict]:
        """The conversation in OpenAI shape, fitted to the provider's request limits."""
        if settings.media_budget_enabled:
            await self._fit_media_budget(run_id, turn, model)
        prepared = _normalize_for_openai(self.messages)
        prepared = _retain_last_n_by_type(prepared, "video_url", MAX_CLIPS)
        if not settings.media_budget_enabled:
            prepared = _retain_last_n_by_type(prepared, "image_url", settings.max_frames_per_prompt)
        return prepared

    async def _fit_media_budget(self, run_id: str, turn: int, model: str) -> None:
        """Reduce older tool media so the next request fits the provider's limits
        (ambient.media_budget). Usually a no-op; when it acts, the reduction is
        persisted with the messages and recorded in the session usage, and clients
        get a progress note, because older frames are no longer visible to the
        agent."""
        budget = mb.budget_for(self._agent_base_url(), model)
        sizes = None
        if budget.url_bytes is not None:   # provider limits downloaded bytes: measure URLs
            sizes = await mb.url_sizes(mb.hosted_urls(self.messages))
        red = mb.fit_media_budget(self.messages, budget, sizes)
        if red is None:
            return
        log.info("[media_budget] session %s turn %s: %s", self.session_id, turn, red.summary())
        stats = self.usage.setdefault("media_budget", {"reductions": 0, "thumbnailed": 0, "removed": 0})
        stats["reductions"] += 1
        stats["thumbnailed"] += red.thumbnailed
        stats["removed"] += red.removed
        stats["last"] = {"turn": turn, **red.as_dict()}
        self._run_reductions += 1
        if self._run_reductions == _CHURN_REDUCTIONS:
            log.info("[media_budget] session %s turn %s: %d reductions this run; nudging the "
                     "agent to answer", self.session_id, turn, self._run_reductions)
            self.messages.append({"role": "user", "content": [{"type": "text", "text": _CHURN_NUDGE}]})
        await self._emit("tool.progress", {
            "run_id": run_id,
            "turn": turn,
            "progress": {"message": red.summary(), "media_budget": red.as_dict()},
        })

    async def _synthesize_final_answer(self, run_id: str, model: str, turn: int,
                                       nudge: Optional[str] = None,
                                       reasoning_enabled: bool = True) -> str:
        """Force one tool-free completion so a run that hit the turn cap (or ran out
        of output tokens before answering, `nudge=_LENGTH_NUDGE`) still ends with a
        real answer instead of trailing off.

        The agent has spent its whole turn budget calling tools; those tool results
        are already in ``self.messages``. We nudge it to stop calling tools and
        synthesize everything gathered into a final answer, stream that answer to the
        client exactly like a normal turn (via ``chat.completion.chunk``), and return
        its text. On failure we surface a non-fatal ``llm_error`` and return "" so the
        caller falls back to the last assistant text.
        """
        self.messages.append({"role": "user", "content": [{
            "type": "text",
            "text": nudge or _TOOL_LIMIT_NUDGE,
        }]})

        prepared = await self._prepare_messages(run_id, turn, model)

        chunks: list[dict] = []
        try:
            async for chunk in stream_chat_completion(
                model=model,
                messages=prepared,
                tools=[],  # no tools -> the model must answer with text
                reasoning_enabled=reasoning_enabled,
                base_url=self.base_url,
                api_key=self.api_key,
                relay=self.relay,
            ):
                chunks.append(chunk)
                await self._emit("chat.completion.chunk", chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception(
                "final-answer synthesis failed (session=%s): %s", self.session_id, exc,
            )
            await self._emit("error", {"code": _error_code(exc), "message": str(exc), "fatal": False})
            return ""

        assistant_msg, _finish, _tools, reasoning, agent_usage = (
            assemble_assistant_message(chunks)
        )
        self.messages.append(assistant_msg)
        self.usage["turns"] = int(self.usage.get("turns", 0)) + 1
        await self._record_usage(run_id, turn, model, agent_usage, "agent")
        if settings.expose_thinking and reasoning:
            await self._emit("agent.reasoning", {
                "run_id": run_id,
                "turn": turn,
                "reasoning": reasoning,
            })
        return self._extract_answer_text(assistant_msg)

    # --- fast mode --------------------------------------------------------

    def _has_video_context(self) -> bool:
        """True if the whole-video context (a `video_url` or sampled-frame message) is
        already attached near the top of the conversation. Used as a rehydration-safe
        'attach once' guard: the persisted messages are the source of truth, so a
        rehydrated or follow-up run won't attach a second copy. Only the attached
        context carries media blocks this early — tool-result media come later, after
        an assistant turn."""
        for msg in self.messages[:3]:
            if msg.get("role") != "user":
                continue
            content = msg.get("content")
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") in ("video_url", "image_url")
                for b in content
            ):
                return True
        return False

    async def _attach_video_context_or_continue(self, run_id: str, model: str) -> None:
        """Agent mode: attach the whole-video context, but never let it end the run.

        The context is a head start; the agent can still inspect the video with
        its tools. Before this, any media failure here (e.g. the sandbox failing to
        decode the source) failed the run before the first LLM call, and because
        the context was never attached, every later message retried and failed the
        same way, so the session could not answer at all. Nothing is inserted on
        failure, so the next run tries again (the failure may be transient)."""
        try:
            await self._attach_video_context(self._agent_base_url(), model)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - degrade to tools-only
            log.exception("video context attach failed; continuing without it "
                          "(session=%s run=%s): %s", self.session_id, run_id, exc)
            await self._emit("tool.progress", {
                "run_id": run_id,
                "turn": 1,
                "progress": {"message": "video preview unavailable; using tools"},
            })

    async def _attach_video_context(self, base_url: Optional[str], model: str) -> None:
        """Attach the whole video once as a cacheable prefix (right after the system
        prompt): a single `video_url` when the endpoint samples video densely
        (self-hosted vLLM, or a pinned dense OpenRouter provider), else uniformly-
        sampled `image_url` frames.

        The choice is `plan_media("context", base_url, model, ...)` against the
        endpoint that will READ this context — so the openrouter_providers.json
        lookup drives it. Shared by fast mode (vision endpoint) and agent
        self-video-analysis (agent orchestrator endpoint); the caller owns the
        'attach once' guard, this only decides + inserts."""
        from ambient import fast_mode as fm
        from ambient.media_plan import plan_media

        # Duration drives the per-step sampling budget (frames = fps x duration,
        # capped). Youtube imports carry it under "youtube"; uploads carry a top-level
        # "duration" probed at ingest (store_video). 0 -> tools probe for it.
        duration, size_bytes, rec = 0.0, None, None
        try:
            rec = await self.store.get_file(self.video_id)
            if rec:
                duration = float(
                    (rec.get("youtube") or {}).get("duration")
                    or rec.get("duration") or 0
                ) or 0.0
                size_bytes = rec.get("size_bytes")
        except Exception:  # noqa: BLE001
            pass

        # size_bytes lets the plan skip a video_url the provider would reject as too large.
        plan = plan_media("context", base_url, model, duration, video_bytes=size_bytes)
        # Agent mode keeps half the request budget for tool media; fast mode is one
        # request, so the context may use all of it.
        budget = mb.budget_for(base_url, model)
        share = mb.CONTEXT_SHARE if self.mode == "agent" else 1.0
        sized = settings.media_budget_enabled

        # Dense-video path (endpoint samples internally): send the source URL — no
        # sandbox, no frame upload (~3-4x faster than the e2b frame pipeline).
        if plan.method == "video":
            print(f"[plan_media] attaching video context for session {self.session_id}, video_id: {self.video_id} , duration: {duration}")
            url = await fm.source_video_url(self.video_id, self.store)
            if url:
                video_message = fm.build_fast_video_message(url, video_id=self.video_id)
                if sized:
                    video_message[mb.FRAMES_KEY] = mb.video_context_frames(base_url, model, plan, duration, budget)
                self.messages.insert(1, video_message)
                log.info(f"[video_context] session {self.session_id}: video_url "
                         f"(fps~{plan.fps:.2f}, <={plan.max_frames}f)")
                return
            # No S3 URL to host the video -> force the frames path instead.
            plan = plan_media("context", base_url, model, duration, force_frames=True)
        if sized and plan.max_frames > mb.context_frame_cap(budget, share):
            plan = dataclasses.replace(plan, max_frames=mb.context_frame_cap(budget, share))

        # Frames path (endpoints that can't control video sampling / image-only
        # models): uniformly sample and attach as timestamp-labeled image blocks.
        # MediaPlan is duck-compatible with sample_fast_frames (.max_frames+.max_dim).
        # On e2b this is the one place fast mode needs a sandbox, so boot it now
        # (no-op if already up, e.g. agent self-video-analysis, or on inprocess).
        await self._ensure_media_box()
        frames, _dur = await fm.sample_fast_frames(self.video_id, self._media_box, plan,
                                                   duration=duration or None)
        # The byte budget needs the frames' real encoded size, known only now.
        sampled = len(frames)
        if sized:
            sizes = None
            if budget.url_bytes is not None:
                sizes = await mb.url_sizes([f.frame_url for f in frames if f.frame_url])
            frames = mb.fit_context_frames(frames, budget, share, sizes)
        if len(frames) < sampled:
            log.info("[video_context] session %s: thinned %d -> %d frames to fit the request budget",
                     self.session_id, sampled, len(frames))
        print(f"[plan_media] attaching frames context for session {self.session_id}, Number of frames: {len(frames)}")

        source = await asyncio.to_thread(fm.probe_source_video, _local_video_path(self.video_id, rec))
        note = fm.frames_context_note(len(frames), duration or _dur or 0.0, source, plan.max_dim)
        self.messages.insert(1, fm.build_fast_frames_message(frames, note=note))
        log.info(f"[video_context] session {self.session_id}: sampled {len(frames)} frames "
                 f"(cap {plan.max_frames})")

    async def _ensure_fast_frames(self) -> None:
        """Fast mode: attach the whole-video context once, reused across follow-up
        turns. Fast mode is a direct vision call, so it classifies the LLM (vision)
        endpoint — not the agent orchestrator."""
        if self._fast_frames_loaded:
            return
        # Media tools / the video URL read the source from S3 for youtube imports.
        # (No sandbox wait here: fast mode boots the e2b box lazily, and only if the
        # media plan actually needs frame extraction — see _attach_video_context /
        # _ensure_media_box. A video-URL-capable provider needs no box at all.)
        await self._await_source_ready()
        await self._attach_video_context(
            self._relay_base if self.relay is not None else (self.base_url or settings.llm_base_url), self.model
        )
        self._fast_frames_loaded = True

    async def _run_fast(self, model: str) -> None:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        self._run_finished = False
        self._run_reductions = 0
        await self._set_status("running")
        await self._emit("run.started", {"run_id": run_id, "model": model})
        await self._seed_usage_once()
        self._run_mark = usage_log.RunMark(self.usage, self._run_question)
        self.usage["runs"] = int(self.usage.get("runs", 0)) + 1

        final_answer = ""
        stop_reason = "end_turn"
        try:
            # Sample + insert the frame set on the first run (streamed, so the UI
            # shows activity); reused across follow-up turns. A failure here (e.g.
            # media box / source unavailable) must end the run with an error event
            # rather than crash the task silently — the outer try only catches
            # CancelledError, so without this the run leaves no run.completed and
            # the session hangs on session.status_running.
            if not self._fast_frames_loaded:
                await self._emit("tool.progress", {"run_id": run_id, "turn": 1,
                                                   "progress": {"message": "sampling frames"}})
                try:
                    await self._ensure_fast_frames()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.exception("fast frame sampling failed (session=%s): %s",
                                  self.session_id, exc)
                    await self._emit("error", {"code": "fast_frames_failed",
                                               "message": str(exc), "fatal": False})
                    await self._finish_run({"run_id": run_id, "stop_reason": "error",
                                            "answer": "", "usage": self.usage})
                    return

            response_format = None
            if self.output_structure:
                from ambient.fast_mode import build_response_format
                response_format = build_response_format("answer", self.output_structure)

            await self.broker.renew(self.session_id)
            prepared = _normalize_for_openai(self.messages)
            # Disable thinking so the model emits the answer directly rather than
            # burning the budget on a reasoning trace (covers OpenRouter via
            # reasoning_enabled=False and vLLM via chat_template_kwargs).
            reasoning_enabled = not settings.fast_disable_thinking
            extra_body = ({"chat_template_kwargs": {"enable_thinking": False}}
                          if settings.fast_disable_thinking else None)
            chunks: list[dict] = []
            try:
                async for chunk in stream_chat_completion(
                    model=model, messages=prepared, tools=[], response_format=response_format,
                    reasoning_enabled=reasoning_enabled, max_tokens=settings.fast_max_tokens,
                    extra_body=extra_body,
                    # Fast mode is a direct vision call -> use the LLM (vision)
                    # endpoint, not the agent-orchestrator endpoint. A per-agent
                    # override (Studio agent definition) wins when set.
                    base_url=self.base_url or settings.llm_base_url,
                    api_key=self.api_key or settings.llm_api_key,
                    relay=self.relay,
                ):
                    chunks.append(chunk)
                    await self._emit("chat.completion.chunk", chunk)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception(
                    "fast completion failed (session=%s): %s", self.session_id, exc,
                )
                await self._emit("error", {"code": _error_code(exc), "message": str(exc), "fatal": False})
                stop_reason = "error"
                chunks = []

            if chunks:
                assistant_msg, _finish, _tools, reasoning, agent_usage = assemble_assistant_message(chunks)
                self.messages.append(assistant_msg)
                self.usage["turns"] = int(self.usage.get("turns", 0)) + 1
                await self._record_usage(run_id, 1, model, agent_usage, "agent")
                if settings.expose_thinking and reasoning:
                    await self._emit("agent.reasoning", {"run_id": run_id, "turn": 1, "reasoning": reasoning})
                final_answer = self._extract_answer_text(assistant_msg)

            await self._finish_run({
                "run_id": run_id, "stop_reason": stop_reason,
                "answer": final_answer, "usage": self.usage,
            })
        except asyncio.CancelledError:
            await self._finish_run({"run_id": run_id, "stop_reason": "cancelled", "answer": ""})
        except Exception as exc:  # noqa: BLE001 - see _run_until_done
            await self._fail_run(run_id, exc, "")
        finally:
            await self._finish_run(None)

    def _deferred_clips(self, tool_uses: list[dict]) -> dict[str, str]:
        """tool_use_id -> why it won't run, for clips over the provider's video-count
        limit (a request with too many videos is rejected outright)."""
        clips = [b for b in tool_uses if b["name"] == "focus_clip"]
        if not clips or not settings.media_budget_enabled or not self_video_analysis_enabled(self._run_model):
            return {}
        from ambient.media_plan import plan_media

        base_url = self._agent_base_url()
        slots = mb.free_video_slots(self.messages, mb.budget_for(base_url, self._run_model))
        if slots is None or plan_media("self_focus_clip", base_url, self._run_model, 60).method != "video":
            return {}
        if slots == 0:
            return {b["id"]: _NO_VIDEO_SLOT for b in clips}
        deferred = {}
        for b in clips[slots:]:
            tool_input = b.get("input") or {}
            start = float(tool_input.get("start_time") or 0)
            deferred[b["id"]] = _CLIP_DEFERRED.format(limit=slots, start=start,
                                                      end=start + (mb.tool_span(tool_input) or 0))
        return deferred

    async def _run_tool_calls(self, run_id: str, turn: int, tool_uses: list[dict]) -> None:
        # Media tools read the source from S3; for a fresh youtube import that
        # upload may still be in flight (the description no longer gates readiness).
        # Wait for it once, telling the client why (only if we actually block).
        async def _on_wait() -> None:
            await self._emit("tool.progress", {
                "run_id": run_id,
                "turn": turn,
                "progress": {"message": "waiting for video import to finish"},
            })

        await self._await_source_ready(on_wait=_on_wait)

        tool_uses_by_id = {b["id"]: b["name"] for b in tool_uses}
        deferred_clips = self._deferred_clips(tool_uses)

        async def _run_one(block: dict) -> tuple[str, dict | None, dict | None]:
            tool_use_id = block["id"]
            name = block["name"]
            tool_input = block.get("input") or {}
            await self._emit("tool.scheduled", {
                "run_id": run_id,
                "turn": turn,
                "tool_use_id": tool_use_id,
                "name": name,
                "input": tool_input,
            })
            if tool_use_id in deferred_clips:
                return tool_use_id, {"analysis": deferred_clips[tool_use_id]}, None
            result_data: dict | None = None
            failure: dict | None = None
            async for ev in self._dispatcher.call_tool(tool_use_id, name, tool_input):
                if ev.type == "started":
                    await self._emit("tool.started", {
                        "run_id": run_id,
                        "turn": turn,
                        "tool_use_id": tool_use_id,
                    })
                elif ev.type == "progress":
                    await self._emit("tool.progress", {
                        "run_id": run_id,
                        "turn": turn,
                        "tool_use_id": tool_use_id,
                        "progress": ev.data,
                    })
                elif ev.type == "result":
                    result_data = ev.data
                elif ev.type == "failed":
                    failure = ev.data
            return tool_use_id, result_data, failure

        results = await asyncio.gather(*(_run_one(b) for b in tool_uses))

        # Tool media (clip frames etc.) goes after *all* tool results: the OpenAI
        # shape requires every tool message of a parallel group to directly follow
        # the assistant's tool_calls, and strict providers (Together) reject a user
        # message interleaved between them.
        media_messages: list[dict] = []
        for tool_use_id, result_data, failure in results:
            if failure is not None:
                await self._emit("tool.failed", {
                    "run_id": run_id,
                    "turn": turn,
                    "tool_use_id": tool_use_id,
                    "error": failure,
                })
                self.messages.append({
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": f"Tool failed: {failure.get('message', 'unknown error')}",
                    }],
                })
                continue

            data = result_data or {}
            analysis = data.get("analysis", "")
            # Event attachments are previews for clients. Inline frames (data URLs) are
            # left out: a clip's can be tens of MB, which bloats the event log and
            # pushes live subscribers past Redis' pub/sub output limit (32 MB), which
            # drops their stream. The model still gets them via user_message_contents.
            attachments = [a for a in (data.get("attachments") or [])
                           if not str(a.get("url") or "").startswith("data:")]
            user_message_contents = data.get("user_message_contents") or []

            # Attribute any LLM usage this tool incurred (e.g. clip/frame analysis)
            # to the session totals, keyed by tool name.
            for rec in data.get("usage") or []:
                await self._record_usage(
                    run_id, turn, rec.get("model"), rec.get("usage"),
                    f"tool:{tool_uses_by_id.get(tool_use_id, 'tool')}",
                )

            await self._emit("tool.result", {
                "run_id": run_id,
                "turn": turn,
                "tool_use_id": tool_use_id,
                "analysis": analysis,
                "attachments": attachments,
            })

            self.messages.append({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    # What a tool reports is drawn from the video (speech,
                    # on-screen text, captions): mark it as data for the model.
                    # A deferred clip's note is this server speaking, so it is not.
                    "content": analysis if tool_use_id in deferred_clips else
                    untrusted.wrap(analysis, f"tool:{tool_uses_by_id.get(tool_use_id, 'tool')}"),
                }],
            })
            if user_message_contents:
                # Name the window up front so the media budget can say which range
                # it reduced (and how to re-open it) if this media is trimmed later.
                block = next((b for b in tool_uses if b["id"] == tool_use_id), {})
                label = mb.media_label(block.get("name", "tool"), block.get("input") or {})
                if label and (user_message_contents[0] or {}).get("type") != "text":
                    user_message_contents = [{"type": "text", "text": label}, *user_message_contents]
                media_messages.append({"role": "user", "content": user_message_contents})
        self.messages.extend(media_messages)

    # --- helpers ----------------------------------------------------------

    async def _build_multi_seed_text(self) -> str:
        """First-turn context for a collection / multi-video session: what is in
        scope and how to work across it (no per-video description)."""
        lines = []
        if self.collection_id:
            lines.append(f"Collection: {self.collection_id}")
        n = len(self.scope_video_ids)
        lines.append(f"Videos in scope: {n}" if n else "Videos in scope: every indexed video in the collection")
        try:
            from ambient.index.runtime import get_index
            videos = await get_index().list_videos(self.collection_id)
            if self.scope_video_ids:
                allowed = set(self.scope_video_ids)
                videos = [v for v in videos if v["video_id"] in allowed]
            keys = sorted({k for v in videos for k in (v.get("metadata") or {}) if k != "path"})
            total = sum(v.get("duration_s") or 0 for v in videos)
            lines.append(f"Indexed videos: {len(videos)}, total {total / 60:.1f} min. Metadata keys: "
                         f"{', '.join(keys) or 'none'}.")
        except Exception as exc:  # noqa: BLE001 - the tools still work without this summary
            log.warning("multi-video seed summary failed: %s", exc)
        return "\n".join(lines)

    async def _build_seed_text(self, attach_video_description: bool = False) -> str:
        """First-turn context. Uses the full description if it's already resolved,
        otherwise a metadata-only seed so the turn never blocks on ingestion."""
        
        title = duration = None
        try:
            rec = await self.store.get_file(self.video_id)
        except Exception:  # noqa: BLE001 - direct video id / store hiccup
            rec = None
        if rec:
            yt = rec.get("youtube") or {}
            title = yt.get("title") or rec.get("filename")
            duration = yt.get("duration") or rec.get("duration")

        if duration is None and self.backend != "e2b":
            from ambient.tools.rangeproxy_video_tools import RangeProxyVideoFrameTools
            duration = await asyncio.to_thread(
                lambda: RangeProxyVideoFrameTools(self.video_id).probe_duration()
            )

            if duration is not None and rec is not None:
                try:
                    await self.store.update_file(self.video_id, lambda r: {**r, "duration": duration})
                except Exception:  # noqa: BLE001 - caching is best-effort
                    pass
        
        seed_text = (
            f"Video id: {self.video_id}\n"
            f"Title: {untrusted.wrap(title, 'title').replace(chr(10), ' ') if title else 'unknown'}\n"
            f"Duration: {duration if duration is not None else 'unknown'} seconds\n"   
        )
        # The video's metadata (from its dataset, an import mapping or a sheet
        # uploaded with it), as data: it says what the video is, e.g. its task.
        meta = {k: v for k, v in ((rec or {}).get("metadata") or {}).items()
                if k != "path" and isinstance(v, (str, int, float, bool)) and v != ""}
        if meta:
            lines = "\n".join(f"{k}: {v}" for k, v in meta.items())
            seed_text += f"Metadata:\n{untrusted.wrap(lines, 'metadata')}\n"

        if self.video_description:
            seed_text += f"\nDescription: {untrusted.wrap(self.video_description, 'description')}\n\n"

        if attach_video_description:
            seed_text += "Note: a detailed video description is being generated in the background and will be provided in a later message. You can use your video tools immediately." + "\n"
        
        source_hint = self._video_source_hint(await self.store.get_file(self.video_id))
        if source_hint:
            seed_text += f"\n{source_hint}\n"

        return seed_text


    def _description_injected(self) -> bool:
        """True if the full description is already in the conversation — either as
        the first-turn seed (`Video id: ..., Description: ...`) or a later
        `[system update]` injection. Scans `self.messages` so it survives
        rehydration (a rebuilt runner has `video_description=None`)."""
        for message in self.messages:
            if message.get("role") != "user":
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                text = block.get("text", "")
                if text.startswith("Video id:") and "Description:" in text:
                    return True
                if self._DESC_INJECT_MARKER in text:
                    return True
        return False

    async def _await_sandbox_ready(self, timeout: float = 120.0) -> None:
        """Block until the per-session media box has finished booting.

        For `e2b` the box is booted by `start_sandbox()` in a separate task
        (`create_session._boot`), so a run that starts first must wait or it would
        touch a half-created box. Inprocess (and rehydrated) runners set the event
        up front, so this returns immediately. Bounded: on timeout we proceed and
        let the first box operation surface a real error rather than hang — which,
        with the run loop inside the try/finally, closes the run cleanly."""
        if self._sandbox_ready.is_set():
            return
        try:
            await asyncio.wait_for(self._sandbox_ready.wait(), timeout)
        except asyncio.TimeoutError:
            log.warning(
                "sandbox not ready after %ss for session %s; proceeding",
                timeout, self.session_id,
            )

    async def _await_description(self, timeout: float) -> None:
        """Wait (bounded) for the background description task to finish.

        Used on the first run so the first answer is grounded in the description.
        Returns immediately if it's already resolved, never started, or already
        done (including failed). On timeout the description task keeps running
        (shielded) and is injected on a later turn instead."""
        task = self._description_task
        if self.video_description is not None or task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout)
        except asyncio.TimeoutError:
            pass
        except Exception:  # noqa: BLE001 - resolver reports its own failure
            pass

    async def _await_source_ready(self, on_wait=None) -> None:
        """Block until a youtube source MP4 is on S3 (uploaded by the ingest job).

        With the description off the critical path a session can start before its
        source is uploaded; media tools would then fetch a missing S3 object. This
        waits cleanly instead. Non-youtube sources (direct uploads) are ready
        immediately. `on_wait` (if given) is awaited once, only when we actually
        have to block. Cached after the first success."""
        if self._source_ready or self.multi:
            return
        try:
            rec = await self.store.get_file(self.video_id)
        except Exception:  # noqa: BLE001
            rec = None
        if not rec or rec.get("source_type") != "youtube" or rec.get("source_status") == "ready":
            if rec:
                # Not on this host (another replica, a redeploy)? Fetch it, unless the
                # media tools can read it from object storage. If it cannot be fetched
                # the run goes on: the first tool that needs the video says why.
                from ambient.server import sources
                try:
                    await sources.ensure_local(self.store, self.video_id, whole=False)
                except (sources.SourceMissing, sources.FetchFailed) as exc:
                    log.warning("session %s: %s", self.session_id, exc)
            self._source_ready = True
            return
        if on_wait is not None:
            await on_wait()
        while rec.get("source_status") != "ready":
            if rec.get("source_status") == "failed":
                raise RuntimeError(f"video source failed: {rec.get('source_error')}")
            await asyncio.sleep(2)
            rec = await self.store.get_file(self.video_id)
        self._source_ready = True

    def _extract_answer_text(self, assistant_msg: dict) -> str:
        parts: list[str] = []
        for block in assistant_msg.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text", "")
                if t and not t.startswith("<think>"):
                    parts.append(t)
        return "\n".join(parts).strip()

    async def _seed_usage_once(self) -> None:
        """Load the persisted usage aggregate on the first run so accumulation
        survives rehydration on another worker."""
        if self._usage_seeded:
            return
        self._usage_seeded = True
        try:
            record = await self.store.get_session(self.session_id)
        except Exception:  # noqa: BLE001
            record = None
        persisted = (record or {}).get("usage")
        if isinstance(persisted, dict) and persisted.get("requests") is not None:
            # Merge onto the empty template so any newly added fields exist.
            merged = _empty_usage()
            merged.update(persisted)
            self.usage = merged

    async def _record_usage(
        self, run_id: str, turn: int, model: str, raw_usage: Optional[dict], source: str
    ) -> None:
        """Attribute one LLM request's usage to the session totals and emit a
        `span.model_request_end` event carrying its per-request token usage."""
        if not raw_usage:
            return
        norm = normalize_usage(raw_usage)
        # Prefer the provider-reported cost (OpenRouter returns actual USD in the
        # usage block); fall back to the catalog estimate when it's absent.
        cost = norm.pop("cost", None)
        if cost is None:
            cost = estimate_cost(model, norm)
        # The daily spend cap counts every request, whether or not usage is tracked.
        self._spend_pending += float(cost or 0)
        if not settings.track_usage:
            return
        # Totals.
        _add_usage_bucket(self.usage, norm, cost)
        # Rollups by source (agent / tool:<name>) and by model.
        by_source = self.usage.setdefault("by_source", {})
        _add_usage_bucket(by_source.setdefault(source, {}), norm, cost)
        by_model = self.usage.setdefault("by_model", {})
        _add_usage_bucket(by_model.setdefault(model or "unknown", {}), norm, cost)

        await self._emit("span.model_request_end", {
            "run_id": run_id,
            "turn": turn,
            "source": source,
            "model": model,
            "usage": norm,
            "cost": cost,
        })

    async def _persist_usage(self) -> None:
        if self._spend_pending:
            pending, self._spend_pending = self._spend_pending, 0.0
            # A relayed session spends the user's money, not the server's.
            if self.relay is None:
                await spend.add(self.broker, pending)
        if not settings.track_usage:
            return
        snapshot = dict(self.usage)
        try:
            await self.store.update_session(
                self.session_id, lambda r: {**r, "usage": snapshot}
            )
        except KeyError:
            pass

    async def _set_status(self, status: str) -> None:
        prev = self._status
        if prev == status:
            return
        self._status = status
        try:
            await self.store.update_session(self.session_id, lambda r: {**r, "status": status})
        except KeyError:
            return
        if status != "running":  # already emitted run.started/turn.* for running
            await self._emit("session.status_changed", {
                "status": status,
                "previous_status": prev,
            })

    async def _emit(self, type: str, payload: dict[str, Any]) -> None:
        # The store assigns `seq`, then the event is published. Parallel tool
        # calls emit concurrently, so without the lock an event could be
        # published after one with a higher seq; live SSE tails skip events at
        # or below the highest seq they've sent, so that event (e.g. a tool's
        # agent.tool_use) never reached live clients. Studio then saw a tool
        # result with no tool call, failed the stream, and replayed the turn.
        async with self._emit_lock:
            ev = await self.store.append_event(self.session_id, type, payload)
            # Fan out to SSE subscribers on any worker via Redis pub/sub. The
            # store write above is the durable record; this is the live push.
            await self.broker.publish(self.session_id, ev)
