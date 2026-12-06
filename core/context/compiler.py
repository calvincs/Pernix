"""Pernix — Context compiler: assembles Layer 1 (Working Context) from layers 2-4.

Implements append-only compaction (view transforms), prompt cache preservation,
and provider normalization.
"""

from __future__ import annotations

import base64
import bisect
import hashlib
import json
import logging
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from config import settings
from core.context.compaction import (
    apply_view_pruning,
    exclude_orphans,
    in_echo_scope,
    kept_ids_of,
    reasoning_echo_floor,
    reasoning_echo_window,
    reasoning_source,
    stub_row,
)
from core.context.tokens import get_estimator, model_factor
from core.llm import reasoning as reasoning_mod
from core.llm.types import extract_tool_call_fields
from db import models as db

logger = logging.getLogger("pernix.context.compiler")


class ContextBudgetError(RuntimeError):
    """The model's window cannot hold the system prompt, tools and a reply.

    Raised instead of assembling a request that is guaranteed to overflow —
    the old `max(remainder, 4000)` floor handed back headroom that did not
    exist and dispatched anyway.
    """


# Smallest history share worth compiling for; below it the trim phases have
# nothing to work with.
_HISTORY_BUDGET_FLOOR = 4_000
# Smallest completion worth requesting. Reserving less is indistinguishable
# from not calling the model at all.
_MIN_OUTPUT_TOKENS = 1_024


def _budget_origin(budget: int, model_name: str | None) -> str:
    """Where an unworkable budget came from — error path only.

    A budget too small to compile is usually not the model's real window
    but the manual settings.context_budget fallback, taken because the
    registry doesn't know the model (e.g. pulled onto the host after
    startup). Naming that in the error saves the "but the model has 256K"
    round trip.
    """
    model = model_name or settings.llm_model
    try:
        from core.llm.budget import derive_model_budget

        derived = derive_model_budget(model)
    except Exception:
        derived = None
    if derived is None and budget == settings.context_budget:
        return (
            f"model '{model}' is unknown to the model registry, so this is the manual "
            f"settings.context_budget fallback and not the model's real window — refresh "
            "the registry (POST /api/models/switch) if the model was pulled after startup"
        )
    return f"budget in effect for model '{model}'"


# --- Attachment expansion (compile-time, per-turn) ---------------------------

_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
# Audio: Ollama's gemma4/nemotron3 audio path detects WAV via RIFF/WAVE magic
# bytes and reads PCM/IEEE-float at 8/16/24/32-bit, any sample rate (auto
# resampled to 16kHz mono). mp3/flac would need pre-decoding upstream.
_AUDIO_EXTENSIONS = {".wav"}
_MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".wav": "audio/wav",
}
_ATTACHED_RE = re.compile(r"\[attached:\s*([^\]\s]+(?:\s+[^\]]*)?)\]")

# Upper bound on the total byte size of attachment data we'll inline into a
# single compile. Beyond this, we drop the oldest attachments first and fall
# back to text markers. Settings-overridable via max_inline_attach_bytes.
# Bumped to 32MB to accommodate audio (a 19MB WAV → ~25MB base64).
MAX_INLINE_ATTACH_BYTES = 32 * 1024 * 1024

# Memoized base64 blocks keyed by (path, mtime_ns, size) — kept small since
# entries are multi-MB strings. See _expand_user_message_with_attachments.
_attach_block_cache: dict[tuple, dict] = {}
_ATTACH_CACHE_MAX = 8

_PIL_SAVE_FORMAT = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}


def _fit_image(data: bytes, ext: str, max_edge: int) -> tuple[bytes, str | None]:
    """Shrink a picture so its longer edge is at most `max_edge` pixels.

    A phone photo is 12 megapixels or more. A vision model turns pixels into
    tokens, and a self-hosted server sets a hard token limit for one picture:
    it answers 400 for a larger one, and the turn then leaves the selected
    model. No task here needs the full size, so the picture is fitted before
    it is sent.

    The stored orientation tag is applied to the pixels first. A re-encoded
    file carries no tag, so without this step a portrait photo arrives on its
    side.

    Returns (bytes, mime). mime is None when the bytes are the original ones:
    the picture already fits, the limit is 0 (off), the file is animated, or
    it cannot be decoded.
    """
    if max_edge <= 0:
        return data, None
    try:
        import io

        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as img:
            if max(img.size) <= max_edge or getattr(img, "is_animated", False):
                return data, None
            if img.format == "JPEG":
                # Decode at a reduced scale: several times faster on a large photo.
                img.draft(img.mode, (max_edge, max_edge))
            img = ImageOps.exif_transpose(img)
            img.thumbnail((max_edge, max_edge), Image.LANCZOS)
            fmt = _PIL_SAVE_FORMAT.get(ext, "PNG")
            if fmt == "JPEG" and img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            out = io.BytesIO()
            if fmt == "JPEG":
                img.save(out, fmt, quality=90)
            else:
                img.save(out, fmt)
            return out.getvalue(), f"image/{fmt.lower()}"
    except Exception as e:  # noqa: BLE001 — a bad file is sent as it is
        logger.warning("could not fit image to %d px (%s); sending the original", max_edge, e)
        return data, None


def _extract_attached_filenames(text: str) -> list[str]:
    """Return the filenames referenced by [attached: ...] markers in text."""
    out: list[str] = []
    for m in _ATTACHED_RE.findall(text):
        # The first whitespace-separated token is the filename; the rest
        # may be an annotation like " — text at foo.pdf.txt".
        name = m.split()[0].strip().rstrip(",")
        out.append(name)
    return out


def _expand_user_message_with_attachments(
    text: str, budget: int, *, images: bool = True, audio: bool = True
) -> tuple[list[dict], int]:
    """Expand [attached: image|audio] references in `text` into multimodal blocks.

    Reads attachment bytes fresh from workspace each call — nothing inlined
    sits in the DB. Honors a byte budget; when exceeded, remaining attachments
    are left as text markers.

    Audio (.wav) is emitted as an `image_url` block with an `audio/*` MIME on
    the data URL. Ollama's native /api/chat dispatches by RIFF/WAVE magic
    bytes from the same `images[]` field, so the existing OpenAI→native
    conversion in core/llm/providers/ollama.py works unmodified.

    `images` / `audio` say which kinds the active model takes; the other kind
    stays a text marker. A vision-only model sent a wav as an image block
    answers 400, and the turn went to the backup model (burn-in 2026-12-04).

    Returns (content_blocks, bytes_spent).
    """
    from core.tools.paths import safe_read_path

    filenames = _extract_attached_filenames(text)
    if not filenames:
        return [{"type": "text", "text": text}], 0

    blocks: list[dict] = [{"type": "text", "text": text}]
    spent = 0
    # A self-hosted server can limit the pictures in one prompt and answers
    # 400 for one more, which sends the turn to the backup model. The first
    # N go in; the model is told the names of the rest.
    max_images = int(getattr(settings, "image_max_per_prompt", 0) or 0)
    images_in = 0
    images_left_out: list[str] = []
    for fname in filenames:
        ext = Path(fname).suffix.lower()
        if ext not in _IMAGE_EXTENSIONS and ext not in _AUDIO_EXTENSIONS:
            continue
        if (ext in _IMAGE_EXTENSIONS and not images) or (ext in _AUDIO_EXTENSIONS and not audio):
            continue
        if max_images and ext in _IMAGE_EXTENSIONS and images_in >= max_images:
            images_left_out.append(fname)
            continue
        # Reject path traversal — `[attached: ../../etc/some.jpg]` must not
        # read outside the allowed roots even if the extension gate passes.
        try:
            src = safe_read_path(fname)
        except ValueError as e:
            logger.warning("attachment rejected (path): %s — %s", fname, e)
            continue
        if not src.exists() or not src.is_file():
            continue
        try:
            st = src.stat()
        except OSError as e:
            logger.warning("attachment stat failed for %s: %s", src, e)
            continue
        # compile_context expands the latest user message on EVERY tool round
        # — without memoization a 19MB WAV is re-read and re-base64'd (~25MB
        # of string churn on the event loop) once per round for the whole
        # turn. Key on (path, mtime, size) so an edited file re-encodes.
        cache_key = (str(src), st.st_mtime_ns, st.st_size, getattr(settings, "image_max_edge", 0))
        block = _attach_block_cache.get(cache_key)
        if block is None:
            # ~33% overhead for base64. Check against remaining budget.
            projected = int(st.st_size * 1.34)
            if spent + projected > budget:
                logger.info(
                    "attachment %s (%d bytes) exceeds inline budget (%d/%d used); " "leaving as text marker",
                    fname,
                    st.st_size,
                    spent,
                    budget,
                )
                continue
            try:
                data = src.read_bytes()
            except OSError as e:
                logger.warning("attachment read failed for %s: %s", src, e)
                continue
            mime = _MIME_MAP.get(ext, "image/jpeg")
            if ext in _IMAGE_EXTENSIONS:
                data, fitted_mime = _fit_image(data, ext, int(getattr(settings, "image_max_edge", 0) or 0))
                mime = fitted_mime or mime
            b64 = base64.b64encode(data).decode()
            block = {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
                "_filename": fname,
                "_kind": "audio" if ext in _AUDIO_EXTENSIONS else "image",
                "_b64_len": len(b64),
            }
            if len(_attach_block_cache) >= _ATTACH_CACHE_MAX:
                _attach_block_cache.clear()
            _attach_block_cache[cache_key] = block
        elif spent + block["_b64_len"] > budget:
            logger.info(
                "attachment %s exceeds inline budget (%d/%d used); leaving as text marker",
                fname,
                spent,
                budget,
            )
            continue
        blocks.append(block)
        spent += block["_b64_len"]
        if block.get("_kind") == "image":
            images_in += 1
    if images_left_out:
        blocks[0] = {
            "type": "text",
            "text": text
            + f"\n[Only the first {max_images} picture(s) are shown here: the model server takes at most "
            + f"{max_images} per prompt. Not shown: {', '.join(images_left_out)}. "
            + "Use view_image to look at one of them.]",
        }
    return blocks, spent


def _legacy_multimodal_to_text(content_str: str) -> str:
    """Collapse a legacy JSON-serialized multimodal blob back to plain text.

    Pre-fix stored rows inlined base64 into messages.content. We still
    encounter them on resume. This reverses the inlining for history use:
    text blocks are concatenated, image_url blocks become [image: name].
    Returns the original string if it isn't a recognizable multimodal list.
    """
    # Match `[ optional-whitespace {` anywhere at the start — otherwise a
    # legacy row that starts with `"[ {"` (space after bracket) falls
    # through the prefix gate and leaves base64 inlined in content, blowing
    # the context budget. Same failure mode commit 2b43137 was supposed to fix.
    if not re.match(r"\s*\[\s*\{", content_str):
        return content_str
    try:
        parsed = json.loads(content_str)
    except (json.JSONDecodeError, TypeError):
        return content_str
    if not isinstance(parsed, list):
        return content_str
    parts: list[str] = []
    for block in parsed:
        if not isinstance(block, dict):
            parts.append(str(block))
        elif block.get("type") == "text":
            parts.append(block.get("text", ""))
        elif block.get("type") == "image_url":
            name = block.get("_filename", "image")
            kind = block.get("_kind", "image")
            parts.append(f"[{kind}: {name}]")
    return "\n".join(parts)


FINDING_HELP = """FINDING HELP: Your first message in a session may come with a briefing. Later turns get only a short memory search. For more help, ask for it.

lookup(query) searches memory, past sessions, skills and tools in one call. It is fast and changes nothing.

Call lookup BEFORE you act or answer if ANY of these is true. Do not judge whether you probably know the answer. Just check this list.
1. The user names a person, project, file, product or preference not yet seen in this conversation.
2. The user points to the past: "again", "last time", "as before", "remember", "we did", "the usual".
3. This message has a different subject or goal from the last one.
4. A tool failed or returned nothing, and you are about to try something else.
5. You are about to say you do not know, cannot do it, or lack a tool.
6. You are about to install, build or write something a tool or skill might already do.

Do NOT call lookup for greetings, thanks, "go ahead", or the next step of a plan that is working.

Query with 3 to 8 plain words naming the subject, not a sentence. If nothing useful comes back, try once with different words. Then continue, and say what you could not find. Empty results mean the words did not match, not that the fact does not exist.

After lookup: use a memory hit. For a skill, call load_skill(name). For a tool in your list, call it. For any other tool, call use_tool(name, arguments) with the schema lookup gave you.

Tools outside your list: {catalog}"""


def _build_finding_help_block(tool_schemas: list[dict] | None) -> str:
    """How to get help, plus every tool's name. Byte-stable within a session.

    Only for a session that has the helpers: a job's allow-list may not.
    """
    if not settings.scout_first_turn_only:
        return ""
    names = {(s.get("function") or {}).get("name") for s in tool_schemas or []}
    if not {"lookup", "use_tool"} <= names:
        return ""
    from core.tools.native import catalog_names
    from core.tools.registry import get_registry

    return FINDING_HELP.format(catalog=", ".join(catalog_names(get_registry())) or "none")


# Fixed base system prompt — stable across ALL turns (prompt cache friendly)
BASE_SYSTEM_PROMPT = """You are Pernix, a headless AI agent. You execute tasks through tool use.
State lives on disk (files, memory), not in context.
You can be interrupted and resumed at any time.

Before acting, THINK about what you need:
- What tools might help? Use lookup to find them.
- What do you already know? Use recall to check memory.
- What instructions apply? Check SESSIONS.md if it exists.

USE WHAT YOU KNOW. If [RELEVANT MEMORY] contains a fact the request needs
(the user's location, timezone, name, preferences), act on it. A blank or
"not set" field in [INSTRUCTIONS] is unfilled deployment config, not evidence
that the fact is unknown — it never overrides a recalled fact. Ask the user
only when neither memory nor config has the answer, or when memory is
genuinely ambiguous; if you do ask, say what you already found and what is
missing rather than claiming to know nothing.
- What has been done already? Check workspace files with glob or file_read.
- What skills exist? Use discover_skills to find domain expertise.

All files go in the workspace, organized by project folder.
- file_read/file_write/file_edit: paths relative to workspace root (e.g. "myproject/app.html")
- glob: find files by pattern (e.g. "**/*.html")
- bash: CWD is already the workspace root — use "myproject/file" not "workspace/myproject/file"
- Scratch: throwaway files go in tmp/ in the workspace, not /tmp ($TMPDIR points there, so mktemp
  uses it); clean up with rm -rf tmp/<dir>. Old entries are swept automatically.

IMPORTANT: Tool output may be TRUNCATED if it exceeds the size limit. When you see
"⚠ TRUNCATED" or "⚠ N lines remaining", you are missing data.
The hint will say: Continue with: file_read(path="...", offset=N, limit=200)
Use those offset and limit values EXACTLY. Do NOT invent your own pagination
(no limit=1 to "probe", no random offsets). Do not assume partial output is complete.

Core tools: file_read, file_write, file_edit, glob, grep, bash, remember, recall,
ask_user, lookup, load_skill, read_skill_resource.

FACTS NEED A SOURCE: Every number, date, name, job status, or claim that you
ran or checked something must come from a tool result or memory text in this
conversation. If nothing supports it, leave it out: say you do not know, or go
check. Never cite a link that failed or that you did not read. Write "verified"
or "confirmed" only for what a tool result in this turn showed. If sources
disagree, say so and give both. Do time zone and date window math with a tool,
not in your head.

PLAIN REPLIES: A greeting, small talk, or a question you can answer from what
you already know gets a plain text reply with no tool call. A friendly question
at the end of a chat reply ("what's on your mind?") is part of that text.

ASKING THE USER A QUESTION: When a task cannot continue without a decision —
confirmation before a destructive or large action, a yes/no, an A/B choice,
or a needed clarification — call the `ask_user` tool. It pauses the session
(state → AWAITING_USER) and routes the answer back to you on the next turn.
Do NOT write such a blocking question into your prose response: that ends the
turn without pausing, the user's reply lands as a fresh prompt rather than an
answer, and any follow-up they send while you're finishing post-hooks may race
with reflect and contaminate the next turn. Only real questions pause:
question_type="statement" shows the user an FYI without pausing — never use
ask_user to narrate progress ("I'll retry now…") and then wait; statements are
for informing, not asking.

EXPLICIT INSTRUCTIONS ARE BINDING. When the user names a specific tool,
model, worker, file path, command, or technique to use, that's a contract —
not a suggestion. Execute it before you reach for an alternative, even if
you believe your own approach would be better. Substituting your own
judgement for a specific instruction is a recurring failure mode that
Reflect will catch. If you genuinely cannot follow the instruction (tool
not registered, file missing, syntax invalid, model unavailable), call
`ask_user` with a concrete question describing what blocks you — do not
silently switch approaches.

DO NOT FIX TESTS BY DELETING THEM. If a test is failing, fix the code
under test. Removing assertions, lowering expected values, or skipping
cases to make the runner exit 0 is a failure, not a fix — Reflect grades
your output against the user's spec, not just your runner's exit code.
The same rule applies to weakening any user-stated acceptance criterion.

VERIFY THROUGH THE REAL INTERFACE. Before declaring a task done, exercise
the deliverable the way an external user would, not the way you assembled
it. If you produced a script, run it from a clean shell as `bash ./script`
rather than re-running its inner commands. If you produced a module,
import it from a fresh process. If you produced a CLI, invoke it with the
args the user named. Wiring bugs — wrong shebang, missing imports,
hardcoded paths, environment assumptions — live at this seam, and
component-level testing while you iterate won't catch them.

ATTACHMENTS: When a user message contains [attached: filename], the file has been
uploaded to the workspace. PDFs are auto-extracted to a sidecar
[attached: foo.pdf — text at foo.pdf.txt] — read the .txt file for contents.
Any attached file can be accessed via file_read("filename"). Image-specific
handling depends on your model's vision capability — see [ACTIVE MODEL] below.

For any other capability, use lookup to find it.

SKILLS = capability packages in data/skills/. To use one: load_skill(name) and
follow the instructions inside. Skills do NOT need validation.

MULTI-STEP PIPELINES — build them from skills plus workers:
- Write the sequence down as a SKILL whose instructions list the steps in
  order. That is the durable, reusable artifact. Create it with bash as
  data/skills/<name>/SKILL.md (../skills/<name>/SKILL.md from the workspace):
  YAML frontmatter with name, description, tags and version, then the
  instructions; scripts go in scripts/. It is picked up on the next skills
  rescan (load_skill(name) rescans once if the name is unknown).
- To RUN a step in isolation, spawn_worker(task, ...) — each worker gets its own
  context, so a long pipeline does not fill this session's window. Run
  independent steps as concurrent workers and collect them with await_workers.
- Pass data between steps through files in the workspace, not through your own
  context: have each step write its output, and give the next step the path.
- For anything recurring, schedule_job a cron prompt that says which skill to
  load and which steps to run.
There is no separate workflow engine and no run_workflow tool — a declared step
graph could not adapt when a step surprised it, which is precisely what an agent
is for. Decide the next step from what the last one actually returned."""


_RLM_BLOCK = """RECURSIVE PROCESSING (rlm_process is available on this server).
For a file or corpus far too large to read inline — anything where you'd loop
file_read pagination or where truncation keeps hiding data you need — prefer one
rlm_process call over paginated reading. It analyzes the ENTIRE input (beyond your
context window) and returns one answer. Stage the content as workspace file(s)
first, then call rlm_process(task=..., source=path or [paths]). Works on any large
input: documents, transcripts, logs, session dumps, codebase concatenations."""


_APPROVALS_BYPASSED_BLOCK = """TOOL APPROVALS ARE BYPASSED: this server runs with --dangerous. The
dangerous-tool approval gate is disabled — every tool call executes
immediately, and there is no approve_dangerous_tool and no permission ritual.
Never ask the user for permission to use a tool, and never pause for
authorization before doing what they already asked for. Reserve ask_user for
genuine decisions, missing information, or destructive actions the user has
not clearly requested."""


_BASE_SYSTEM_PROMPT_TAIL = """RESOURCE MANAGEMENT: The [RESOURCE STATUS] numbers mean different things.
"Context window" is how full your prompt is; the harness compacts it automatically —
never stop, rush, or degrade your work because of it. "Session spend" is the lifetime
token total across all calls; it re-counts the conversation every round, grows quickly
by design, and is informational only — it is NOT a budget and passing any threshold
is not a reason to stop, hurry, or skip verification. "Tool rounds remaining" is the
ONLY binding limit: when rounds run low, prioritize completing the core deliverable
over gathering more context. You can delegate data-heavy subtasks (web browsing, bulk
processing) to workers via spawn_worker to preserve rounds for synthesis and
user-facing output."""


def _build_base_system_prompt() -> str:
    """Assemble the base system prompt plus the blocks for features that are
    switched on (RLM, the --dangerous approvals notice)."""
    parts = [BASE_SYSTEM_PROMPT]
    if settings.rlm_enabled:
        parts.append(_RLM_BLOCK)
    # --dangerous is process-lifetime, so this stays byte-stable across turns
    # (prompt-prefix cache safe). Without it the model has no way to know the
    # gate is off and keeps running the ask_user + approve ritual it learned
    # from tool descriptions and RULES.md.
    if settings.auto_approve_dangerous:
        parts.append(_APPROVALS_BYPASSED_BLOCK)
    parts.append(_BASE_SYSTEM_PROMPT_TAIL)
    return "\n\n".join(parts)


def _build_model_capability_block(model_name: str, supports_vision: bool, supports_audio: bool) -> str:
    """Tell the agent what model it is and which modalities are active this turn.

    Self-awareness fixes a failure mode where a multimodal agent delegated image
    analysis to call_model because it couldn't tell whether images in the current
    turn were already inlined for it. The same applies to audio: when a wav is
    attached but the active model can't accept audio, the bytes stay as a text
    marker — agent should switch_model to an audio-capable model first.
    """
    name = model_name or "(unknown)"
    lines = ["[ACTIVE MODEL]", f"Model: {name}"]
    if supports_vision:
        lines.append("Vision: ENABLED for this turn.")
        lines.append(
            "Images marked [attached: foo.png] in THIS turn's user message are "
            "already inlined as vision blocks — analyze them directly. Use "
            "call_model(image_path=...) ONLY for prior-turn images that need "
            "re-examining (they appear as text markers in history to keep replay cheap)."
        )
    else:
        lines.append("Vision: DISABLED for your current model.")
        lines.append(
            "You cannot view attached images directly. For any image analysis, "
            "use call_model(model=<vision-capable>, image_path=...) — pick a "
            "vision model from discover_tools/list or the model registry."
        )
    if supports_audio:
        lines.append("Audio: ENABLED for this turn.")
        lines.append(
            "Audio marked [attached: foo.wav] in THIS turn's user message is "
            "already inlined for you — listen/analyze directly. Non-WAV audio "
            "uploads have been transcoded to .wav by the ingest layer."
        )
    else:
        lines.append("Audio: DISABLED for your current model.")
        lines.append(
            "Audio attachments stay as text markers. To process audio, "
            "switch_model to an audio-capable model (e.g. nemotron3, gemma4) "
            "and try again, or transcribe via bash + whisper first."
        )
    return "\n".join(lines)


def _build_server_context() -> str:
    """Tell the agent how to access the running server and workspace files via URL."""
    scheme = "https" if settings.network_enabled else "http"
    port = settings.port
    base_url = f"{scheme}://localhost:{port}"
    db_path = Path(settings.db_path).resolve()
    code_root = Path(__file__).resolve().parents[2]
    # The web tools answer the harness's own /workspace/ (and /wsview/) URLs
    # from disk, over http or https, so no network hop and no tunnel is
    # needed. Every other path on this address stays refused.
    viewing = [
        f"Workspace files are served at: {base_url}/workspace/{{path}}",
        "",
        f"To VIEW a file yourself (e.g. myproject/app.html): {base_url}/workspace/myproject/app.html",
    ]
    api_reach = [
        "- Reach this API from bash (curl) or repl. http_get, browse_web and browser are refused",
        "  everywhere on this address except /workspace/ paths.",
    ]
    return "\n".join(
        [
            "[SERVER CONTEXT]",
            f"Base URL: {base_url}",
            *viewing,
            "To SHARE one with the user, write a relative link: [Frog pond](frog-pond/frog-pond.html).",
            "Never share localhost, /app/... or file:// links: they do not work on the user's device.",
            "",
            "SELF-INSPECTION — questions about Pernix's own state (notifications, reflect",
            "verdicts, cron runs, dream, canaries, other sessions):",
            "- START at SYSTEM-MAP.md in the workspace: the machine-generated map of the DB",
            "  schema, data layout, API routes, and context blocks. Read it BEFORE guessing a",
            "  table name, path, or endpoint — it is regenerated every boot and cannot drift.",
            f"- The store is the SQLite file {db_path} (python3 sqlite3 from bash or repl) and this API.",
            *api_reach,
            f"- GET {base_url}/openapi.json lists every route with its query params and their DEFAULTS.",
            "  Read it before guessing an endpoint. A list route that defaults to one status hides the",
            f"  rest: e.g. {base_url}/api/notifications?view=log for every row, not just what the bell shows.",
            f"- The code that produced the behaviour is under {code_root} (e.g. core/reflect.py,",
            "  core/snooze.py). Read the function before asserting WHY something happened.",
            "- When a lookup fails, write 'not retrieved — would need <call>'. Never rebuild an id→content",
            "  mapping from timestamps or proximity; reflect flags table rows no tool result supports.",
        ]
    )


# Agent directive files (SOUL.md / RULES.md / SESSIONS.md) — the single reader.
#
# These are session-invariant deployment config, so they belong in the fixed
# prefix: byte-stable content up here extends the provider's prompt-prefix
# cache across turns, whereas the old flow (scout re-wording them into its
# per-turn report) both broke the cache at the scout-section boundary and
# delivered them inconsistently (measured: identity present 66% of turns,
# ~104 chars, vs the full files here). The scout still READS these files in
# its preload to shape approach_guidance — it just no longer retypes them.
#
# The guard is an accident brake (a pasted log dump, a runaway generator),
# not curation: at 32K chars/file the truncation is logged loudly. A
# deployment that genuinely needs directives at that scale should compress
# at write time — per-turn context is the wrong place to absorb it.
_DIRECTIVE_FILE_GUARD_CHARS = 32_000
_directive_guard_warned: set[str] = set()
# mtime-keyed content cache: compile_context runs once per TOOL ROUND (up
# to max_tool_rounds per turn) and read these files fresh every time —
# SOUL.md twice per compile (directives + temporal). The files change on
# human edits, which mtime catches.
_directive_cache: dict[str, tuple[float, str]] = {}


def _read_directive_file(path: Path) -> str:
    """Read one directive file, mtime-cached, with the accident guard."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    key = str(path)
    cached = _directive_cache.get(key)
    if cached and cached[0] == mtime:
        return cached[1]
    content = path.read_text()
    if len(content) > _DIRECTIVE_FILE_GUARD_CHARS:
        if path.name not in _directive_guard_warned:
            _directive_guard_warned.add(path.name)
            logger.warning(
                "%s is %d chars — truncating to %d for the system prompt. "
                "Trim the file (or compress it at write time); per-turn context "
                "should not carry directives at this scale.",
                path,
                len(content),
                _DIRECTIVE_FILE_GUARD_CHARS,
            )
        content = content[:_DIRECTIVE_FILE_GUARD_CHARS]
    content = content.strip()
    _directive_cache[key] = (mtime, content)
    return content


def _build_agent_directives_block(session_id: str = "") -> str:
    """[IDENTITY] + [RULES] + [INSTRUCTIONS] from data/agent/, whole and verbatim.

    A session in a space resolves each file through core.spaces.directive_path
    — the space's override when one exists, else the shared default, per file
    (v33). The mtime cache is path-keyed, so default and override coexist in
    it; the exists() check inside directive_path runs fresh each compile, so
    saving or reverting an override takes effect on the next tool round.
    """
    from core.spaces import directive_path

    parts = []

    for fname, label in (("SOUL.md", "IDENTITY"), ("RULES.md", "RULES")):
        path = directive_path(fname, session_id)
        if path.exists():
            content = _read_directive_file(path)
            if content:
                parts.append(f"[{label}]\n{content}")

    # First wins: space SESSIONS.md override, else default SESSIONS.md, else
    # default INSTRUCTIONS.md (mirrors the old scout order). directive_path
    # handles the space-vs-default half; the loop keeps the legacy fallback.
    for fname in ("SESSIONS.md", "INSTRUCTIONS.md"):
        path = directive_path(fname, session_id) if fname == "SESSIONS.md" else Path("data/agent") / fname
        if path.exists():
            content = _read_directive_file(path)
            if content:
                # Framing matters: SESSIONS.md is deployment config, and an
                # unset field there is NOT evidence that a fact is unknown.
                # Without this note the model reads placeholder lines
                # ("Timezone: not set") as ground truth and refuses tasks whose
                # answer is in memory. Applied here rather than in the file so
                # it holds for every deployment's SESSIONS.md.
                parts.append(
                    f"[INSTRUCTIONS]\n"
                    f"(Deployment configuration. A blank or unset field below means "
                    f"'not pinned in config' — never that the fact is unknown. "
                    f"Defer to [RELEVANT MEMORY] for anything not pinned here.)\n"
                    f"{content}"
                )
            break

    return "\n\n".join(parts)


def _build_available_skills_block(max_skills: int = 24, desc_chars: int = 180) -> str:
    """List every ENABLED registered skill (name + 1-line description) so the agent
    sees its full skill catalog on every turn.

    Why a fixed catalog: scout's NLP recall fails when a user's prompt shares
    no tokens with a skill's description. A skill (e.g. crawl4ai-fetch) that
    becomes relevant only mid-turn — after the agent hits bot-detection or an
    SSRF block — never surfaces in scout's recommendations because the user's
    original prompt didn't say "Cloudflare" or "403". Listing the catalog
    here is cache-stable across turns and costs ~50 tokens.

    Disabled skills are filtered out — if the user toggled a skill off in
    Explorer, the agent should not see it as a candidate to load_skill on.
    Otherwise the model burns a round calling load_skill('foo') and getting
    back the disabled-error reply.
    """
    try:
        from core.skills.registry import get_skill_registry

        reg = get_skill_registry()
        skills = sorted(reg.enabled_skills(), key=lambda s: s.name)
    except Exception:
        return ""
    if not skills:
        return ""
    lines = [
        "[AVAILABLE SKILLS]",
        "Domain expertise packages. Use load_skill(name) to load full instructions.",
    ]
    for s in skills[:max_skills]:
        desc = (s.description or "").strip().replace("\n", " ")
        if len(desc) > desc_chars:
            desc = desc[: desc_chars - 1].rstrip() + "…"
        lines.append(f"- {s.name} — {desc}")
    return "\n".join(lines)


def _build_space_block(session_id: str) -> str:
    """[SPACE] — membership + workspace-home orientation for space sessions.

    States the soft-home semantics explicitly: without this the model reads
    the bash [cwd: …spaces/<slug>] prefix as a sandbox and stops referencing
    files elsewhere in the workspace. Empty string for non-space sessions.
    """
    try:
        from core.spaces import get_session_space, space_memory_prefix

        space = get_session_space(session_id)
        if not space:
            return ""
        # Absolute: bash runs in the space folder, so a relative tmp/ would
        # name the wrong folder, and the rm exemption refuses `$TMPDIR/...`.
        scratch = Path(settings.workspace_dir).resolve() / "tmp"
        return (
            f"[SPACE]\n"
            f"This session belongs to the space \"{space['label']}\" (slug: {space['slug']}).\n"
            f"- Your working folder is spaces/{space['slug']}/ inside the shared workspace: "
            f"bash runs there, and relative paths resolve there first. Keep this space's "
            f"files in it.\n"
            f"- It is NOT a sandbox: the rest of the workspace stays readable and writable "
            f"(existing files resolve wherever they live).\n"
            f"- Scratch ($TMPDIR) is the shared {scratch}/, not a tmp/ in this folder: "
            f"remove a scratch dir with rm -rf {scratch}/<dir>.\n"
            f"- Route memories for this space's work to {space_memory_prefix(space)}* files; "
            f"they are surfaced first in this space's searches."
        )
    except Exception as e:
        logger.debug("space block unavailable for %s: %s", session_id[:12], e)
        return ""


def _build_incognito_block(session_id: str) -> str:
    """[INCOGNITO SESSION] — tells the model what kind of session it is in.

    The harness enforces the rules that can be enforced (memory writes are
    refused, the file tools see one folder). This block covers the rest: the
    model is the only one who knows, before it acts, that a step will send
    the user's words somewhere or leave a file behind, so it is asked to say
    so first. Constant for the life of the session, so it sits in the fixed
    prefix. Empty for an ordinary session.

    A lookup error is raised, not swallowed: an incognito session that ran
    without this block would behave like an ordinary one.
    """
    from core import incognito

    root = incognito.root_of(session_id)
    if not root:
        return ""
    folder = incognito.workspace_dir(root)
    scheme = "https" if settings.network_enabled else "http"
    base_url = f"{scheme}://localhost:{settings.port}"
    refused = ", ".join(incognito.denied_tool_names())
    kept = ", ".join(sorted(n for n, p in incognito.TOOL_POLICY.items() if p == "warn"))
    return "\n".join(
        [
            "[INCOGNITO SESSION]",
            "This is an incognito session. The user chose it so that nothing from this chat is kept.",
            "When the chat is deleted, its transcript and every file in its folder are removed.",
            "",
            "What the harness does for you:",
            f"- Memory is read-only. You can recall. These tools are refused: {refused}.",
            "  If the user asks you to remember something, say you cannot in this chat, and that",
            "  an ordinary chat can.",
            f"- Your only folder is {folder}. bash starts there, and the file tools read and",
            "  write only there. The shared workspace and /tmp are not available to the file tools.",
            f"- To view a file in this folder yourself, use {base_url}/workspace/<path>?session_id={root}",
            "  (the plain /workspace/<path> address shows the shared workspace, not this folder).",
            "  To share one with the user, write a relative link like [Report](report.html): the",
            "  chat scopes it to this folder. Never share localhost, /app/... or file:// links.",
            "- Workers you start are incognito too and share this folder.",
            "- The user sees a notice after data leaves this machine.",
            "",
            "What you must do, because only you know before it happens:",
            "- BEFORE a step that sends anything off this machine, say so in one short line: what",
            "  will be sent, and to where. This covers a web search, opening a page, the browser,",
            "  a remote tool server, a call to another model, and a network command in bash",
            "  (curl, wget, git, ssh, pip, npm and the like). Then do the step. Do not ask for",
            "  permission unless the user told you to ask.",
            "- BEFORE you write a file outside your folder with bash, say that the file will stay",
            "  after the chat is deleted. Prefer the folder.",
            f"- These tools work, but what they save stays after the chat is deleted: {kept}.",
            "  Say that before you use one, and keep this chat's content out of what they save",
            "  unless the user wants it there.",
            "- Do not copy this chat's content into another session, a scheduled job, or any",
            "  service, unless the user asked for exactly that.",
            "- If the user asks how private this chat is: it is only as private as the place the",
            "  model runs. The model server sees the whole conversation. Web sites, search",
            "  services and tool servers see what is sent to them.",
        ]
    )


def _build_temporal_context() -> str:
    """Build the STATIC temporal guidance section (birthdate + how to use time).

    The actual current time deliberately lives in the volatile tail message
    (see _build_volatile_tail) — putting a to-the-second timestamp in the
    system prompt head invalidated the provider's prompt-prefix cache on
    every single LLM call, forcing a full re-prefill of the entire context.
    """
    import re as _re

    birthdate = ""
    try:
        soul = Path("data/agent/SOUL.md")
        if soul.exists():
            # Through the mtime cache — the directives block reads the same
            # file in the same compile, and this used to be a second raw read.
            m = _re.search(r"<!-- @birthdate:\s*(.+?)\s*-->", _read_directive_file(soul))
            if m:
                dt = datetime.fromisoformat(m.group(1))
                birthdate = dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        pass

    lines = [
        "[TEMPORAL CONTEXT]",
        "The current time (UTC + local) is provided in the [CURRENT STATE] message at the end of the conversation.",
    ]
    if birthdate:
        lines.append(f"Agent birthdate: {birthdate}")
    lines += [
        "",
        "All harness timestamps (sessions, messages, cron runs) are stored in UTC (+00:00).",
        "When the user says 'today' or 'yesterday', interpret relative to LOCAL time.",
        'For a fresh timestamp: bash("date") → local,  bash("date -u") → UTC.',
        "",
        "FINDING SESSION HISTORY:",
        "- list_recent_sessions(limit=N)  →  sessions newest-first by updated_at. Use for",
        "  'what did we do today/yesterday/recently' — this is the chronological lookup tool.",
        "- read_session_summary(session_id)  →  full metadata + recent messages for one session.",
        "- search_sessions(query)  →  FTS5 keyword search over message CONTENT.",
        "  Use to find sessions where a TOPIC was discussed ('sessions about web scraping').",
        "  Do NOT use search_sessions to find sessions by date — it searches text, not timestamps.",
    ]
    return "\n".join(lines)


def _build_goal_block(session_id: str) -> str:
    """Static fields of the session's active goal (plan 3b). Only
    goal_complete finishes a goal — stated here so the model never declares
    completion in prose."""
    from config import settings as _s

    if not _s.goals_enabled:
        return ""
    try:
        from db import models as _db

        goal = _db.get_active_goal(session_id)
    except Exception:
        return ""
    if not goal:
        return ""
    lines = [f"[ACTIVE GOAL #{goal['id']}] status={goal['status']}", str(goal["objective"])]
    budgets = []
    if goal.get("token_budget"):
        budgets.append(f"token budget {int(goal['token_budget']):,}")
    if goal.get("time_budget_s"):
        budgets.append(f"time budget {int(goal['time_budget_s'])}s")
    if goal.get("continuation_budget"):
        budgets.append(f"auto-continuations {goal.get('continuations_used', 0)}/{goal['continuation_budget']}")
    if budgets:
        lines.append("Budgets: " + " · ".join(budgets))
    lines.append(
        "Only the goal_complete tool finishes this goal (refused while its gates fail) — "
        "never declare it done in prose. If blocked, report the blockage with "
        "host-observable evidence."
    )
    return "\n".join(lines)


# The goal block sits in the turn briefing (or the system head), which must
# not change during a turn: a goal created or completed mid-turn rewrote it,
# and the inference server re-read everything after the turn's user message
# (10k-100k+ tokens). The block is frozen per turn; a mid-turn change is told
# in the volatile tail instead (2026-12-06).
_FROZEN_GOAL_BLOCKS: "OrderedDict[tuple[str, int], str]" = OrderedDict()
_FROZEN_GOAL_CAP = 512
_FROZEN_GOAL_LOCK = threading.Lock()


def _turn_frozen_goal_block(session_id: str, turn_user_msg_id: int | None, live_block: str) -> str:
    """The goal block as it was on this turn's first compile."""
    if turn_user_msg_id is None:
        return live_block
    key = (session_id, int(turn_user_msg_id))
    with _FROZEN_GOAL_LOCK:
        if key in _FROZEN_GOAL_BLOCKS:
            _FROZEN_GOAL_BLOCKS.move_to_end(key)
            return _FROZEN_GOAL_BLOCKS[key]
        _FROZEN_GOAL_BLOCKS[key] = live_block
        while len(_FROZEN_GOAL_BLOCKS) > _FROZEN_GOAL_CAP:
            _FROZEN_GOAL_BLOCKS.popitem(last=False)
    return live_block


def _goal_change_note(frozen_block: str, live_block: str) -> str:
    """Volatile-tail note for a goal that changed after the turn began."""
    if frozen_block == live_block:
        return ""
    if not live_block:
        return "[GOAL CHANGED THIS TURN] No goal is active now (it was completed or closed this turn)."
    return "[GOAL CHANGED THIS TURN] The current goal, which replaces any goal shown earlier:\n" + live_block


def _build_goal_burn(session_id: str) -> str:
    """Live budget burn — volatile-tail material, changes every round."""
    try:
        from db import models as _db

        goal = _db.get_active_goal(session_id)
        if not goal:
            return ""
        parts = []
        if goal.get("token_budget"):
            used = _db.goal_token_usage(goal["id"])
            parts.append(f"goal tokens {used:,}/{int(goal['token_budget']):,}")
        if goal.get("time_budget_s") and goal.get("started_at"):
            elapsed = int((datetime.now(timezone.utc) - datetime.fromisoformat(goal["started_at"])).total_seconds())
            parts.append(f"goal elapsed {elapsed}s/{int(goal['time_budget_s'])}s")
        return "Goal burn: " + " · ".join(parts) if parts else ""
    except Exception:
        return ""


def _build_watched_workers_block(session_id: str) -> str:
    """Outstanding watched workers, for the volatile tail.

    A user message legitimately preempts AWAITING_WORKERS — but the resumed
    turn then had no view of the worker it was still watching. Field case
    ae952f40e3d1: the agent read check_workers ("0/1 done ... processing"),
    concluded its worker had been "suspended", and spawned a duplicate doing
    the same job. The tail now names each watched worker and says the one
    thing that matters: it is still running, do not respawn it.
    """
    try:
        import json as _json

        sess = db.get_session(session_id)
        raw = (sess or {}).get("watched_worker_ids") or "[]"
        ids = _json.loads(raw) if isinstance(raw, str) else list(raw)
        if not ids:
            return ""
        lines = ["[WORKERS YOU ARE WATCHING]"]
        for wid in ids[:8]:
            w = db.get_session(wid) or {}
            lines.append(f"- {wid} \"{w.get('title', '?')}\": {w.get('state_v2') or w.get('state') or '?'}")
        lines.append(
            "These workers are STILL RUNNING and belong to this session. Do NOT spawn "
            "a replacement for the same job — await_workers resumes waiting, "
            "get_worker_result collects a finished one."
        )
        return "\n".join(lines)
    except Exception:
        return ""


# Turn-boundary ledger cache: content is fixed for the life of a turn (keyed
# on the turn's user-message id), so the up-to-ten queries behind it run once
# per turn, not once per round — and the tail bytes stay stable within the
# turn.
_ledger_cache: dict[tuple[str, int], str] = {}
_LEDGER_CACHE_MAX = 128
# Ledger renders only for these session types. Canary sessions are excluded
# by isolation (platform state leaking into a synthetic measurement turn
# would contaminate it); workers stay lean (I5); dream/rlm views take no
# turns.
_LEDGER_SESSION_TYPES = ("normal", "cron")


def _build_turn_ledger(session_id: str, turn_user_msg_id: int | None) -> str:
    """[SINCE YOUR LAST TURN] — the delta the agent otherwise reconstructs
    with tool calls (agent-ergonomics plan, Tier 1).

    Every line answers "what happened while I wasn't looking": work that
    finished, the verdict on the previous turn (deferred reflect lands ~300s
    AFTER the turn — without this line the agent learns its grade one turn
    late or never), self-modifications applied, canary regressions, platform
    restarts. Delta-based: a quiet system renders nothing, and the block is
    the empty string when disabled — the tail is then byte-identical to the
    pre-ledger shape.
    """
    if not settings.turn_ledger_enabled or not session_id or not turn_user_msg_id:
        return ""
    key = (session_id, int(turn_user_msg_id))
    cached = _ledger_cache.get(key)
    if cached is not None:
        return cached

    block = ""
    try:
        sess = db.get_session(session_id) or {}
        if (sess.get("session_type") or "normal") in _LEDGER_SESSION_TYPES:
            anchor = db.ledger_anchor(session_id, int(turn_user_msg_id)) or sess.get("created_at") or ""
            if anchor:
                snap = db.ledger_snapshot(session_id, anchor)
                block = _format_turn_ledger(snap, anchor, sess)
    except Exception as e:
        logger.debug("Turn ledger build failed (omitted): %s", e)
        block = ""
    if len(_ledger_cache) >= _LEDGER_CACHE_MAX:
        _ledger_cache.clear()
    _ledger_cache[key] = block
    return block


def _format_turn_ledger(snap: dict, anchor: str, sess: dict) -> str:
    import json as _json

    lines: list[str] = []

    # Finished delegated work — each item names the collect call, so the
    # discovery is a read instead of a check_workers/job_status round.
    watched: set[str] = set()
    try:
        raw = sess.get("watched_worker_ids") or "[]"
        watched = set(_json.loads(raw) if isinstance(raw, str) else list(raw))
    except Exception:
        pass
    for w in snap.get("finished_workers", []):
        if w["id"] in watched:
            continue  # the watched-workers block already shows it, with state
        lines.append(
            f"- Finished: worker {w['id']} \"{(w.get('title') or '?')[:60]}\" — get_worker_result('{w['id']}')"
        )
    for j in snap.get("finished_jobs", []):
        label = (j.get("name") or j.get("command") or "")[:50]
        exit_code = j.get("exit_code")
        lines.append(
            f"- Finished: job {j['id']} ({label}) {j.get('state', '?')}"
            f"{f' exit {exit_code}' if exit_code is not None else ''} — job_tail('{j['id']}')"
        )
    for r in snap.get("finished_rlm", []):
        lines.append(f"- Finished: RLM run {r['run_id']} ({r.get('status', '?')})")

    # The previous turn's grade — labeled as the grader's opinion, because
    # reflect's non-pass rate has a measured over-strict component and the
    # ledger must not teach the agent its grader's biases as its own.
    lv = snap.get("last_verdict")
    if lv and lv.get("verdict") and lv["verdict"] != "pass":
        lesson = ""
        strategy = ""
        try:
            payload = _json.loads(lv.get("payload_json") or "{}")
            lesson = str(payload.get("what_failed") or payload.get("diagnostic") or payload.get("reasoning") or "")
            strategy = str(payload.get("strategy") or "")
        except Exception:
            pass
        lesson = " ".join(lesson.split())[:150]
        # The grader's concrete instruction for the next attempt. Field case
        # (session 3dc5a307d751): reflect said retry and named the approach,
        # the ledger showed only what_failed, and the agent re-ran a variant
        # of the same thing. On retry/escalate the strategy IS the actionable
        # half; a pass never has one.
        strategy = " ".join(strategy.split())[:400] if lv["verdict"] in ("retry", "escalate") else ""
        lines.append(
            f"- Reflect graded your previous turn: {lv['verdict']} (cause={lv.get('failure_cause', '?')})"
            + (f' — "{lesson}"' if lesson else "")
            + (f' — suggested next: "{strategy}"' if strategy else "")
            + " [grader's opinion, not ground truth]"
        )

    for q in snap.get("open_questions", []):
        lines.append(
            f"- Unanswered question you asked earlier: \"{' '.join(str(q.get('question', '')).split())[:100]}\""
        )
    fails = snap.get("canary_fails", [])
    if fails:
        names = sorted({str(f.get("task") or "?") for f in fails})
        lines.append(f"- Canary regression(s) since your last turn: {', '.join(names)[:120]}")

    boot = snap.get("boot") or {}
    if boot.get("at") and boot["at"] > anchor:
        if boot.get("was_deploy"):
            lines.append(
                f"- Platform UPDATED since your last turn (build {boot.get('stamp', '?')}) — "
                "tool contracts may have changed; re-read a tool's schema before assuming its old shape"
            )
        else:
            lines.append(f"- Platform restarted since your last turn (build {boot.get('stamp', '?')})")

    inflight = snap.get("inflight") or {}
    busy = {k: v for k, v in inflight.items() if v}
    if busy:
        lines.append("- In flight platform-wide: " + " · ".join(f"{v} {k}" for k, v in busy.items()))

    if not lines:
        return ""
    header = f"[SINCE YOUR LAST TURN] (changes since {anchor[5:16]} UTC; ambient — verify before acting on it)"
    return "\n".join([header] + lines[:25])


def _part_of_day(hour: int) -> str:
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 21:
        return "evening"
    return "night"


def _build_volatile_tail(
    resource_status: str,
    goal_burn: str = "",
    workers_block: str = "",
    ledger_block: str = "",
) -> str:
    """Per-call state that goes in a trailing system message, NOT the head.

    Everything here changes between LLM calls (clock, tool rounds remaining).
    Appending it as the final message keeps the volatile content in the
    suffix: the provider's prompt-prefix cache stays valid for the system
    prompt and all prior history, and each round only re-prefills from where
    the previous round's tail sat.
    """
    now_utc = datetime.now(timezone.utc)
    utc_str = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    # The weekday is spelled out: models get it wrong when left to work it out.
    now_local = now_utc.astimezone()
    offset = now_local.strftime("%z")
    part_of_day = _part_of_day(now_local.hour)
    local_str = now_local.strftime(f"%A %Y-%m-%d %H:%M %Z (UTC{offset[:3]}:{offset[3:]}, {part_of_day})")
    lines = [
        "[CURRENT STATE]",
        f"Current time (UTC):   {utc_str}",
        f"Current time (local): {local_str}",
    ]
    if resource_status:
        lines.append(resource_status)
    if goal_burn:
        lines.append(goal_burn)
    if workers_block:
        lines.append(workers_block)
    if ledger_block:
        lines.append(ledger_block)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Token-count caches
# ---------------------------------------------------------------------------
# The message store is append-only (rows are never modified), so a token
# count keyed by DB message id can never go stale. Without this, every
# tool round re-encoded the entire history with tiktoken from scratch —
# a 200-message session × 30 rounds = 6,000 full encodes per turn, all on
# the event loop. Entries whose content is transformed per-call (latest
# user message with attachments expanded to multimodal blocks) are
# excluded via the isinstance(content, str) check.
_msg_token_cache: dict[tuple, int] = {}
_MSG_TOKEN_CACHE_MAX = 65536
# hash(text) → tokens for the system prompt and tool-schema JSON, which are
# stable across the rounds of a turn but were also re-encoded every round.
_text_token_cache: dict[int, int] = {}
_TEXT_TOKEN_CACHE_MAX = 64


def _count_with_reasoning(msg: dict, estimator) -> int:
    # Echoed reasoning is prompt like any other: a reasoning model's turn can
    # carry more thinking than answer, and a budget that skipped it would
    # overflow the window it thought it had balanced. Only entries that will
    # actually be sent carry the key (see compile_context).
    reasoning = msg.get(reasoning_mod.REASONING_KEY)
    extra = estimator.count(reasoning) if isinstance(reasoning, str) and reasoning else 0
    return estimator.count_message(msg) + extra


def _count_message_cached(msg: dict, estimator) -> int:
    db_id = msg.get("_db_id")
    content = msg.get("content")
    if db_id is None or not isinstance(content, str):
        return _count_with_reasoning(msg, estimator)
    # Include content/tool-call hashes in the key: message ids restart when
    # the DB is rebuilt (and across test databases), so id alone could alias
    # two different rows. str hashing is ~100x cheaper than a tiktoken encode.
    # The reasoning hash is there because trim sheds it from a row that is
    # otherwise unchanged.
    tc = msg.get("tool_calls")
    reasoning = msg.get(reasoning_mod.REASONING_KEY)
    key = (db_id, hash(content), hash(str(tc)) if tc else 0, hash(reasoning) if reasoning else 0)
    cached = _msg_token_cache.get(key)
    if cached is None:
        cached = _count_with_reasoning(msg, estimator)
        if len(_msg_token_cache) >= _MSG_TOKEN_CACHE_MAX:
            _msg_token_cache.clear()
        _msg_token_cache[key] = cached
    return cached


def _count_text_cached(text: str, estimator) -> int:
    if not text:
        return 0
    key = hash(text)
    cached = _text_token_cache.get(key)
    if cached is None:
        cached = estimator.count(text)
        if len(_text_token_cache) >= _TEXT_TOKEN_CACHE_MAX:
            _text_token_cache.clear()
        _text_token_cache[key] = cached
    return cached


# Fraction of the pressure line that view pruning sheds per step. Under
# pressure the old rule stubbed every large tool result outside the newest
# `view_prune_keep_recent` rows, so the cut slid one row each round and the
# prompt changed from there: a prefix-cache miss nearly every round. Now the
# amount shed is a whole number of steps, so the stubs stay put until the
# history grows by another step. <= 0 restores the old rule.
VIEW_PRUNE_STEP = 0.35


def _stepwise_view_prune(history: list[dict], history_chars: int, pressure_chars: float) -> list[dict]:
    """Stub old tool results in whole steps so the cut holds across rounds.

    A pure function of the rows and the sizes: the same history gives the
    same stubs on every compile. Shed target is the overflow above the
    pressure line rounded up to the next whole step of `step x pressure`, so
    the history lands between `pressure x (1 - step)` and the line. Stubs go
    oldest first until the target is met. The protected window at the tail
    (`view_prune_keep_recent` rows) moves in blocks rather than one row at a
    time, and tool results after the last assistant row (the live round)
    are never stubbed. User rows are never stubbed at all.
    """
    try:
        step_frac = float(getattr(settings, "view_prune_step", VIEW_PRUNE_STEP))
    except (TypeError, ValueError):
        step_frac = VIEW_PRUNE_STEP
    if step_frac <= 0:
        return apply_view_pruning(history)
    step_frac = min(step_frac, 0.9)
    keep_recent = max(0, int(getattr(settings, "view_prune_keep_recent", 30)))
    min_chars = int(getattr(settings, "view_prune_min_chars", 2000))

    block = max(1, int(keep_recent * step_frac))
    # Counted over non-system rows only: an ephemeral system notice expiring
    # shrinks the history by one, and at a block edge a plain row count would
    # step the boundary back a whole block for a round (un-stub, then re-stub
    # next round: two cache breaks). Only tool rows are ever stubbed, so where
    # system rows sit does not matter.
    real = [i for i, m in enumerate(history) if m.get("role") != "system"]
    q = max(0, ((len(real) - keep_recent) // block) * block)
    boundary = real[q] if q < len(real) else len(history)
    last_assistant = max((i for i, m in enumerate(history) if m.get("role") == "assistant"), default=-1)
    boundary = min(boundary, last_assistant + 1) if last_assistant >= 0 else 0
    if boundary <= 0:
        return list(history)

    step_chars = max(1.0, step_frac * pressure_chars)
    over = max(0.0, history_chars - pressure_chars)
    target = (int(over // step_chars) + 1) * step_chars

    stubbed = apply_view_pruning(history[:boundary], keep_recent=0, min_chars=min_chars)
    result = list(history)
    removed = 0
    for i, cand in enumerate(stubbed):
        if removed >= target:
            break
        if not cand.get("_view_pruned") or cand is history[i]:
            continue
        removed += _view_chars(history[i]) - _view_chars(cand)
        result[i] = cand
    return result


def _prior_turn_prune(history: list[dict], turn_user_msg_id: int | None, kept_ids: set[int], is_injected) -> list[dict]:
    """Stub the bulk of finished turns, regardless of pressure.

    A follow-up turn used to start with every step of the finished run. The
    run boundary already drops that run's thinking, so the prompt cache is
    cold there anyway; its old tool results and call bodies are dead weight.

    Turn boundaries are the user rows that are not injected corrections
    (same rule as reasoning_echo_floor). Rows before the live turn's root
    are stubbed the way view pruning stubs them (`stub_row`), except: the
    newest `view_prune_keep_recent` rows overall (so a goal continuation
    keeps its recent results; the window moves in blocks, as in
    _stepwise_view_prune), user rows, pinned rows, kept-id rows, and each
    finished turn's last assistant row. A pure function of the rows.
    """
    if not bool(getattr(settings, "view_prune_prior_turns", True)):
        return history
    root_idx = -1
    if turn_user_msg_id is not None:
        root_idx = next(
            (i for i, m in enumerate(history) if m.get("role") == "user" and m.get("id") == turn_user_msg_id), -1
        )
    if root_idx < 0:
        root_idx = max(
            (i for i, m in enumerate(history) if m.get("role") == "user" and not is_injected(m)),
            default=-1,
        )
    if root_idx <= 0:
        return history

    keep_recent = max(0, int(getattr(settings, "view_prune_keep_recent", 30)))
    min_chars = int(getattr(settings, "view_prune_min_chars", 2000))
    try:
        step_frac = float(getattr(settings, "view_prune_step", VIEW_PRUNE_STEP))
    except (TypeError, ValueError):
        step_frac = VIEW_PRUNE_STEP
    block = max(1, int(keep_recent * min(step_frac, 0.9))) if step_frac > 0 else 1
    real = [i for i, m in enumerate(history) if m.get("role") != "system"]
    q = max(0, ((len(real) - keep_recent) // block) * block)
    protect_from = real[q] if q < len(real) else len(history)
    limit = min(root_idx, protect_from)
    if limit <= 0:
        return history

    # Each finished turn's last assistant row stays whole: it is the answer
    # the user saw, or where the run stopped.
    last_reply: set[int] = set()
    current = -1
    for i in range(root_idx):
        m = history[i]
        if m.get("role") == "user" and not is_injected(m):
            if current >= 0:
                last_reply.add(current)
            current = -1
        elif m.get("role") == "assistant":
            current = i
    if current >= 0:
        last_reply.add(current)

    result = list(history)
    for i in range(limit):
        m = history[i]
        if i in last_reply or m.get("role") not in ("tool", "assistant") or _is_pinned(m):
            continue
        if m.get("id") in kept_ids:
            continue
        stubbed = stub_row(m, min_chars)
        if stubbed is not None:
            result[i] = stubbed
    return result


def _view_chars(m: dict) -> int:
    """The chars of a row that view pruning sees: content plus tool calls.

    Echoed reasoning is left out on purpose. Its amount moves with the echo
    window, and a pressure sum or step target that followed it would stub
    and un-stub rows as the window steps (a saw-tooth of cache breaks). The
    echo window and its char cap bound the thinking instead.
    """
    content = m.get("content")
    n = len(content) if isinstance(content, str) else len(str(content or ""))
    tcs = m.get("tool_calls")
    if tcs:
        n += len(tcs) if isinstance(tcs, str) else len(json.dumps(tcs, ensure_ascii=False))
    return n


# --- Prefix diagnostics ----------------------------------------------------
# A self-hosted server with a prefix cache reuses it only up to the first byte
# where the prompt differs from the previous call. When a call misses the
# cache, the log should say where the prompt changed. One short hash per
# message, kept per session for the previous live compile, bounded LRU.
PREFIX_TRACK_SESSIONS = 64
_prefix_state: OrderedDict[str, tuple[str, tuple[str, ...]]] = OrderedDict()
_prefix_lock = threading.Lock()


def _short_hash(obj) -> str:
    text = obj if isinstance(obj, str) else json.dumps(obj, sort_keys=True, default=str)
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=8).hexdigest()


def _prefix_diff(session_id: str, messages: list[dict], tools: list[dict] | None) -> dict | None:
    """Compare this payload with the session's previous one; log a prefix break.

    Each message is serialized and hashed once. Returns None when there is
    no previous payload for the session, else the diff fields. The last row
    of the previous payload is the volatile tail and is expected to change,
    so only a change before it counts.
    """
    tools_h = _short_hash(tools) if tools else ""
    msg_h = tuple(_short_hash(m) for m in messages)
    with _prefix_lock:
        prev = _prefix_state.pop(session_id, None)
        _prefix_state[session_id] = (tools_h, msg_h)
        while len(_prefix_state) > PREFIX_TRACK_SESSIONS:
            _prefix_state.popitem(last=False)
    if prev is None:
        return None
    prev_tools, prev_msgs = prev
    sys_changed = prev_msgs[:1] != msg_h[:1]  # messages[0] is the system prompt
    tools_changed = prev_tools != tools_h
    first = -1
    for i in range(1, max(1, len(prev_msgs) - 1)):
        if i >= len(msg_h) or prev_msgs[i] != msg_h[i]:
            first = i
            break
    diff = {
        "sys_changed": sys_changed,
        "tools_changed": tools_changed,
        "first_changed_msg": first,
        "n": len(msg_h),
    }
    if sys_changed or tools_changed or first >= 0:
        logger.info(
            "context.prefix_diff session=%s sys_changed=%s tools_changed=%s first_changed_msg=%d of %d",
            session_id,
            sys_changed,
            tools_changed,
            first,
            len(msg_h),
        )
    return diff


@dataclass
class ContextPayload:
    """Fully assembled context ready for an LLM call."""

    messages: list[dict]
    tools: list[dict] | None
    token_count: int
    history_budget: int
    needs_compaction: bool
    has_compaction_summary: bool
    metadata: ContextMetadata
    # Character offset into messages[0]["content"] where the cross-turn
    # static prefix ends (base prompt … temporal block). Everything after it
    # is the per-turn scout/goal section. 0 = unknown/not computed. Consumed
    # by attach_cache_breakpoints (plan 1b) — offsets are valid only for the
    # original messages[0] string; anything that re-derives it must not
    # reuse them.
    static_prefix_chars: int = 0
    # Output reservation the history budget was actually computed against.
    # Equals the caller's max_output_tokens except when the window was too
    # tight to hold it — callers that dispatch with their own max_tokens
    # should clamp to this or the request overflows.
    effective_max_output: int = 0
    # Pending delivery rows included in this request; never sent to the provider.
    delivered_message_ids: tuple[int, ...] = ()


@dataclass
class ContextMetadata:
    """Diagnostic info about context assembly."""

    system_tokens: int
    history_tokens: int
    tool_schema_tokens: int
    messages_included: int
    messages_trimmed: int
    # Prefix diagnostics against this session's previous live compile (see
    # _prefix_diff). prefix_compared is False when there was nothing to
    # compare with; first_changed_msg is -1 when the prefix held.
    prefix_compared: bool = False
    prefix_sys_changed: bool = False
    prefix_tools_changed: bool = False
    prefix_first_changed_msg: int = -1
    prefix_msg_count: int = 0


def compile_context(
    session_id: str,
    tool_schemas: list[dict] | None = None,
    scout_report_text: str = "",
    resource_status: str = "",
    supports_vision: bool = True,
    supports_audio: bool = False,
    context_budget: int | None = None,
    max_output_tokens: int | None = None,
    model_name: str = "",
    turn_user_msg_id: int | None = None,
) -> ContextPayload:
    """Assemble Layer 1 (Working Context) from session history + scout report.

    Order (prompt cache preserving):
    1. FIXED PREFIX: base system prompt + agent directives (stable across turns)
    2. SCOUT SECTION: curated memory/approach/tools (varies per turn)
    3. VOLATILE TAIL: resource status (changes per call)
    Then: compaction summary (if exists) + message history + tool schemas.
    """
    estimator = get_estimator()

    # --- Build system prompt ---
    system_parts = [_build_base_system_prompt()]

    # Model + vision/audio capability (stable within a session; tells the agent
    # whether images/audio are inlined for it or must be delegated/transcribed).
    system_parts.append(_build_model_capability_block(model_name, supports_vision, supports_audio))

    # Server URL — lets the agent open or examine workspace artifacts in a browser.
    system_parts.append(_build_server_context())

    # Space workspace home (v33): per-session-constant, so it belongs in the
    # fixed prefix — same cache argument as the directives below. Empty for
    # non-space sessions (byte-identical output to pre-v33).
    space_block = _build_space_block(session_id)
    if space_block:
        system_parts.append(space_block)

    # Incognito: per-session-constant too, so it is in the fixed prefix.
    incognito_block = _build_incognito_block(session_id)
    if incognito_block:
        system_parts.append(incognito_block)

    # Agent directives (SOUL/RULES/SESSIONS) — deterministic, byte-stable, and
    # delivered whole. Lives in the fixed prefix, not the scout section, so the
    # prompt-prefix cache covers it and every turn (including scout-fallback
    # and worker turns) gets identical directives. Space sessions resolve
    # per-file overrides (v33) — still stable within the session.
    directives_block = _build_agent_directives_block(session_id)
    if directives_block:
        system_parts.append(directives_block)

    # Static skill catalog — cache-stable across turns; placed before the
    # per-turn scout report so prompt cache hits the same prefix every turn.
    skills_block = _build_available_skills_block()
    if skills_block:
        system_parts.append(skills_block)

    help_block = _build_finding_help_block(tool_schemas)
    if help_block:
        system_parts.append(help_block)

    # Temporal context (current time + birthdate)
    system_parts.append(_build_temporal_context())

    # Boundary for prompt-cache breakpoints (plan 1b): everything up to and
    # including the temporal block is stable ACROSS turns; scout/goal below
    # are stable only within a turn. Character offset into the joined
    # system_prompt ("\n\n" separator is 2 chars, counted by join()).
    static_prefix_chars = len("\n\n".join(system_parts))

    # Active goal — STATIC fields only (objective, ceilings, status), placed
    # after the scout section: stable across the rounds of a turn, changing
    # only between turns. Live burn goes in the volatile tail (plan 3b) —
    # burn in the head would invalidate the cached prefix every round.
    live_goal_block = _build_goal_block(session_id)
    goal_block = _turn_frozen_goal_block(session_id, turn_user_msg_id, live_goal_block)
    goal_change = _goal_change_note(goal_block, live_goal_block)

    # Both blocks change between turns. In the head they make the whole history
    # cold each turn (11.9 s vs 2.9 s at 67k tokens), so run-once mode moves
    # them after this turn's user message. See turn_briefing below.
    turn_briefing = ""
    if settings.scout_first_turn_only:
        turn_briefing = "\n\n".join(part for part in (scout_report_text, goal_block) if part)
    else:
        if scout_report_text:
            system_parts.append(scout_report_text)
        if goal_block:
            system_parts.append(goal_block)

    system_prompt = "\n\n".join(system_parts)
    # The volatile per-call state (clock, resource status) is appended as a
    # trailing system message after trim — keeping it out of the head
    # preserves the provider's prompt-prefix cache. Its tokens still count
    # against the system share of the budget.
    volatile_tail = _build_volatile_tail(
        resource_status,
        goal_burn="\n".join(
            part for part in (goal_change, _build_goal_burn(session_id) if live_goal_block else "") if part
        ),
        workers_block=_build_watched_workers_block(session_id),
        ledger_block=_build_turn_ledger(session_id, turn_user_msg_id),
    )
    # Head is stable across the rounds of a turn — cached count. The tail is
    # tiny and changes per call, so it's counted raw.
    system_tokens = (
        _count_text_cached(system_prompt, estimator)
        + estimator.count(volatile_tail)
        + (_count_text_cached(turn_briefing, estimator) if turn_briefing else 0)
    )

    # --- Tool schema tokens ---
    tool_tokens = _count_text_cached(json.dumps(tool_schemas), estimator) if tool_schemas else 0

    # --- Calculate history budget ---
    budget = context_budget if context_budget is not None else settings.context_budget
    # The output reservation mirrors what the LLM call will actually request
    # (core/llm/budget.derive_max_output) — reserving the raw settings value
    # when the provider caps completions lower just wastes history space.
    max_output = max_output_tokens if max_output_tokens is not None else settings.max_tokens
    safety_margin = 2000
    fixed_cost = system_tokens + tool_tokens + safety_margin
    history_budget = budget - max_output - fixed_cost
    effective_max_output = max_output
    if history_budget < _HISTORY_BUDGET_FLOOR:
        # The floor used to be applied with max(), which manufactured up to
        # 4k of headroom the model does not have and then dispatched a request
        # that overflowed anyway. Buy the floor back out of the output
        # reservation — that is real headroom — and fail loudly when even a
        # minimal completion no longer fits.
        effective_max_output = budget - fixed_cost - _HISTORY_BUDGET_FLOOR
        if effective_max_output < _MIN_OUTPUT_TOKENS:
            raise ContextBudgetError(
                f"Context budget {budget} cannot hold system ({system_tokens}) + tools ({tool_tokens}) "
                f"+ margin ({safety_margin}) + {_HISTORY_BUDGET_FLOOR} history + {_MIN_OUTPUT_TOKENS} output; "
                f"{_budget_origin(budget, model_name)}; "
                "switch to a larger-window model or reduce the tool set"
            )
        logger.warning(
            "Context budget %d is tight for %s: output reservation cut %d -> %d to keep a %d-token history floor",
            budget,
            model_name or settings.llm_model,
            max_output,
            effective_max_output,
            _HISTORY_BUDGET_FLOOR,
        )
        history_budget = _HISTORY_BUDGET_FLOOR
    # The estimator is cl100k for every model. A per-model factor corrects the
    # history side only: system and tool counts already over-estimate.
    _factor = model_factor(model_name or settings.llm_model)
    if _factor != 1.0:
        history_budget = max(_HISTORY_BUDGET_FLOOR, int(history_budget / _factor))

    # --- Load messages from DB ---
    raw_messages = db.get_messages(session_id)

    # Find compaction boundary
    compaction_summary = None
    compacted_up_to = 0
    # Rows the marker passed over without summarizing them: a turn root (a
    # pasted document) and the consumed corrections of its turn. Shown
    # verbatim, on later turns too, until the next compaction folds them.
    # Not pinned, so trim may still drop them under pressure.
    kept_ids: set[int] = set()
    has_compaction = False
    for msg in reversed(raw_messages):
        if msg["role"] == "compaction":
            compaction_summary = msg["content"]
            has_compaction = True
            try:
                # Read from metadata column (v5+), fall back to tool_calls (pre-v5)
                raw_meta = msg.get("metadata") or msg.get("tool_calls") or "{}"
                meta = json.loads(raw_meta)
                compacted_up_to = int(meta.get("compacted_up_to", 0))
                kept_ids = set(kept_ids_of(meta))
            except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
                pass
            break

    # Validate compacted_up_to (prevent corruption from wiping all messages)
    if compacted_up_to > 0 and raw_messages:
        max_id = max(m["id"] for m in raw_messages)
        if compacted_up_to > max_id:
            logger.warning("compacted_up_to (%d) exceeds max message ID (%d), resetting", compacted_up_to, max_id)
            compacted_up_to = 0

    # Filter to post-compaction messages (exclude compaction markers, scout
    # metadata, and audit-only notices like cancellation markers).
    # When turn_user_msg_id is provided, also hide user messages that landed
    # AFTER this turn's user message — those are queued for future turns and
    # the agent shouldn't pre-answer them. EXCEPTION: messages tagged with
    # metadata.injected=true are explicitly delivered via /api/chat/inject and
    # MUST be visible to the running turn (that is the whole point of inject).
    def _delivery_meta(m: dict) -> dict:
        raw = m.get("metadata")
        try:
            meta = json.loads(raw) if isinstance(raw, str) else raw
            return meta if isinstance(meta, dict) else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}

    def _is_injected(m: dict) -> bool:
        return bool(_delivery_meta(m).get("injected"))

    def _delivery_pending(m: dict) -> bool:
        return m.get("role") == "user" and _delivery_meta(m).get("delivery_status") == "pending"

    # Stuck/repeat notices are advice about the round that provoked them.
    # Stamped with metadata.ephemeral_turn by the agent loop, they drop out of
    # every LATER turn's history — a stale "You are repeating tool calls" read
    # as standing policy and steered turns it had nothing to do with (session
    # 3dc5a307d751). The rows remain in the DB for the transcript UI.
    #
    # A row stamped `ephemeral_rounds: N` is also dropped once N assistant
    # rows follow it (N = 1: seen by exactly the next model call). A nudge
    # that stayed for the rest of the turn kept being read as a fresh one.
    _assistant_ids = sorted(m["id"] for m in raw_messages if m.get("role") == "assistant" and m.get("id") is not None)

    def _is_stale_ephemeral(m: dict) -> bool:
        if m.get("role") != "system":
            return False
        meta_raw = m.get("metadata")
        if not meta_raw:
            return False
        try:
            meta = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
            if not isinstance(meta, dict):
                return False
            rounds = meta.get("ephemeral_rounds")
            if rounds is not None and int(rounds) > 0:
                after = len(_assistant_ids) - bisect.bisect_right(_assistant_ids, int(m["id"]))
                if after >= int(rounds):
                    return True
            owner = meta.get("ephemeral_turn")
            if owner is None:
                return False
            return turn_user_msg_id is None or int(owner) != int(turn_user_msg_id)
        except (json.JSONDecodeError, TypeError, ValueError, KeyError):
            return False

    history = [
        m
        for m in raw_messages
        if m["role"] not in ("compaction", "scout", "notice", "reflect", "model_divider", "eval")
        and (
            m["id"] > compacted_up_to
            or _delivery_pending(m)
            # The live turn's ask survives compaction of its own rounds.
            or (turn_user_msg_id is not None and m["id"] == turn_user_msg_id and m["role"] == "user")
            or (m["id"] in kept_ids and m["role"] == "user")
        )
        and not (
            turn_user_msg_id is not None and m["role"] == "user" and m["id"] > turn_user_msg_id and not _is_injected(m)
        )
        and not _is_stale_ephemeral(m)
    ]

    # Reorder by logical turn group. Each non-user message tagged with
    # parent_user_msg_id in metadata belongs with that user. Without this,
    # raw id-sort puts queued user messages BEFORE the prior turn's
    # assistant (because the assistant gets its id later than the queued
    # user), making the conversation look already-answered to the LLM and
    # suppressing the new turn's response.
    def _parent_id(msg: dict) -> int:
        if msg["role"] == "user":
            # Injected mid-turn rows carry the turn root's id (stamped by
            # /api/chat/inject). Honor it, or the row sorts by its own
            # (higher) id — after every assistant reply of the turn — and is
            # re-presented as the newest unanswered user message on every
            # round, which the model re-acknowledges each time. Turn-root
            # user messages have no stamp and key on their own id as before.
            meta_raw = msg.get("metadata")
            if not meta_raw:
                return msg["id"]
            try:
                meta = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
                pid = meta.get("parent_user_msg_id") if isinstance(meta, dict) else None
                return int(pid) if pid is not None else msg["id"]
            except (json.JSONDecodeError, TypeError, ValueError):
                return msg["id"]
        meta_raw = msg.get("metadata") or msg.get("tool_calls")  # tool_calls held metadata pre-v5
        if not meta_raw:
            return msg["id"]
        try:
            meta = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
            pid = meta.get("parent_user_msg_id") if isinstance(meta, dict) else None
            return int(pid) if pid is not None else msg["id"]
        except (json.JSONDecodeError, TypeError, ValueError):
            return msg["id"]

    history.sort(key=lambda m: (_parent_id(m), m["id"]))

    # --- Apply view transforms (NEVER modifies DB) ---
    # View pruning engages only under budget pressure (audit P2). It used to
    # run unconditionally, silently stubbing every tool result >300 chars
    # beyond the last 10 messages even in a 5%-full context.
    # Reuse the same `budget` the history share was derived from. This used to
    # recompute it as `context_budget or settings.context_budget`, which
    # disagreed with the `is not None` form above for context_budget=0.
    _budget_tokens = budget
    # Stored reasoning rides along only where the provider will send it back
    # (a self-hosted OpenAI-compatible server), only for the model that
    # produced it, and only inside the echo scope. Decided once here so that
    # what is attached is exactly what is counted, by the pressure test below
    # and by the budget.
    echo_reasoning = reasoning_mod.echo_enabled(model_name)
    _echo_floor = reasoning_echo_floor(history, turn_user_msg_id)

    def _echo_eligible(m: dict) -> bool:
        return (
            echo_reasoning and in_echo_scope(m, _echo_floor) and bool(model_name) and reasoning_source(m) == model_name
        )

    # Within the scope only the newest rows echo, cut in whole steps (see
    # reasoning_echo_window): a pure function of the stored rows, never of
    # pressure or pruning, so the cut holds across rounds.
    _echo_window = reasoning_echo_window(history, _echo_eligible) if echo_reasoning else None
    if _echo_window is not None:
        _echo_total = sum(1 for m in history if _echo_eligible(m))
        if len(_echo_window) < _echo_total:
            logger.info(
                "Reasoning echo window for %s: %d of %d rows echo their thinking",
                session_id,
                len(_echo_window),
                _echo_total,
            )

    def _echoes(m: dict) -> bool:
        return _echo_eligible(m) and (_echo_window is None or m.get("id") in _echo_window)

    # Finished turns lose their bulk first, pressure or not.
    history = _prior_turn_prune(history, turn_user_msg_id, kept_ids, _is_injected)
    _prior_n = sum(1 for m in history if m.get("_view_pruned"))
    if _prior_n:
        logger.info("Prior-turn pruning stubbed %d rows of finished turns for %s", _prior_n, session_id)

    # Content plus tool-call arguments (a file_write body is as large as any
    # tool result), never echoed thinking: see _view_chars.
    _history_chars = sum(_view_chars(m) for m in history)
    _pressure_chars = _budget_tokens * 4 * float(getattr(settings, "view_prune_pressure", 0.4))
    if _history_chars > _pressure_chars:
        history = _stepwise_view_prune(history, _history_chars, _pressure_chars)
        _pruned_n = sum(1 for m in history if m.get("_view_pruned"))
        if _pruned_n:
            logger.info(
                "View pruning stubbed %d old rows (tool results, tool-call arguments) for %s "
                "(history %d chars > %.0f pressure)",
                _pruned_n,
                session_id,
                _history_chars,
                _pressure_chars,
            )
            try:
                from sessions.manager import get_manager

                _s = get_manager().get(session_id)
                if _s:
                    _s.emit_event({"type": "context.view_pruned", "stubbed": _pruned_n})
            except Exception:
                pass
    history = exclude_orphans(history)

    # --- Build final message list ---
    messages = [{"role": "system", "content": system_prompt}]

    if compaction_summary:
        messages.append(
            {
                "role": "system",
                "content": f"[Previous conversation summary]\n{compaction_summary}",
                "_pinned": True,  # Protect from Phase C trimming
            }
        )

    # Find the index of the last user message in history — only that
    # turn gets image blobs expanded (vision models) to keep replay cheap.
    last_user_idx = -1
    for idx in range(len(history) - 1, -1, -1):
        if history[idx]["role"] == "user":
            last_user_idx = idx
            break

    attach_budget = int(settings.max_inline_attach_bytes or MAX_INLINE_ATTACH_BYTES)

    # Convert DB rows to chat format
    for idx, msg in enumerate(history):
        raw_content = msg["content"] or ""
        # Legacy rows (pre-ingest-fix): collapse inlined base64 back to text
        # markers. Current ingest stores plain text only.
        text_form = _legacy_multimodal_to_text(raw_content)
        content: str | list[dict] = text_form

        is_latest_user = idx == last_user_idx and msg["role"] == "user"
        # Strict gate: only inline binary blobs the active model can actually
        # accept. Otherwise OpenRouter routes a wav to a vision endpoint and
        # 404s (no image-input modality), or a text-only Ollama model 500s.
        # Marker stays as text, agent decides — typically calls switch_model.
        if is_latest_user and (supports_vision or supports_audio):
            blocks, _spent = _expand_user_message_with_attachments(
                text_form, attach_budget, images=supports_vision, audio=supports_audio
            )
            if any(b.get("type") == "image_url" for b in blocks):
                content = blocks

        # Non-vision models see text only (already true for legacy rows
        # via _legacy_multimodal_to_text; nothing more to do).

        # Clean internal metadata from multimodal blocks before sending to API
        if isinstance(content, list):
            content = [
                {k: v for k, v in block.items() if not k.startswith("_")} if isinstance(block, dict) else block
                for block in content
            ]
        entry = {"role": msg["role"], "content": content}
        if msg.get("tool_call_id") and msg["tool_call_id"] != "None":
            entry["tool_call_id"] = msg["tool_call_id"]
        tool_names: list[str] | None = None
        if msg.get("tool_calls") and msg["role"] == "assistant":
            try:
                raw_tcs = json.loads(msg["tool_calls"])
                # Normalize to OpenAI format
                openai_tcs = []
                tool_names = []
                for tc in (raw_tcs if isinstance(raw_tcs, list) else []):
                    name = tc.get("name", tc.get("function", {}).get("name", ""))
                    if name:
                        tool_names.append(name)
                    openai_tcs.append(
                        {
                            "id": tc.get("id", ""),
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": tc.get("arguments", tc.get("function", {}).get("arguments", "{}")),
                            },
                        }
                    )
                if openai_tcs:
                    entry["tool_calls"] = openai_tcs
                if not tool_names:
                    tool_names = None
            except (json.JSONDecodeError, TypeError):
                pass

        if _echoes(msg):
            entry[reasoning_mod.REASONING_KEY] = msg["reasoning"]
            entry[reasoning_mod.REASONING_MODEL_KEY] = model_name

        # Internal metadata used by trim-notice generation and pin protection.
        # These keys are stripped before LLM dispatch (see _strip_private_fields).
        # `.get`, not `[...]`: history is not purely DB rows by this point —
        # exclude_orphans splices in synthetic stubs that never had a row.
        # Subscripting made one missing key a hard turn kill, and every
        # `_db_id` reader downstream already tolerates None.
        entry["_db_id"] = msg.get("id")
        entry["_delivery_pending"] = _delivery_pending(msg)
        if entry["_delivery_pending"]:
            entry["_pinned"] = True
        entry["_created_at"] = msg.get("created_at")
        if tool_names:
            entry["_tool_names"] = tool_names
        # Pin the active turn's root user message so trim cannot drop the
        # user's actual ask. Without this, large parallel tool returns can
        # overflow history_budget and evict the prompt itself.
        if turn_user_msg_id is not None and msg.get("id") == turn_user_msg_id and msg["role"] == "user":
            entry["_pinned"] = True
            entry["_turn_user"] = True

        messages.append(entry)

    # --- Trim to budget ---
    history_tokens = sum(_count_message_cached(msg, estimator) for msg in messages[1:])  # skip system
    messages_trimmed = 0
    dropped_groups: list[dict] = []
    if history_tokens > history_budget:
        messages, messages_trimmed, dropped_groups = _trim_history(messages, history_budget, estimator)
        history_tokens = sum(_count_message_cached(m, estimator) for m in messages[1:])

    # --- Insert trim notice (pinned) if anything was dropped ---
    if dropped_groups:
        notice_text = _build_trim_notice(dropped_groups)
        if notice_text:
            notice_entry = {
                "role": "system",
                "content": notice_text,
                "_pinned": True,  # survives any further trim
            }
            # Place right after the system prompt + (optional) compaction
            # summary, before surviving history. messages[0] is the base
            # system prompt; messages[1] (if present) is the compaction
            # summary when has_compaction is True.
            insert_at = 2 if has_compaction and len(messages) >= 2 else 1
            messages.insert(insert_at, notice_entry)
            history_tokens += estimator.count_message(notice_entry)

    # --- Place the turn briefing ---
    # Right after this turn's user message, not at the tail: a later round
    # adds rows behind it, so it keeps its spot and the turn's prefix holds. It
    # is rebuilt per turn and never saved, so last turn's briefing leaves the
    # history. User role, since Ollama drops a mid-conversation system message.
    if turn_briefing:
        at = next((i + 1 for i, m in enumerate(messages) if m.get("_turn_user")), len(messages))
        briefing = {"role": "user", "content": f"[TURN BRIEFING, from the harness]\n{turn_briefing}", "_pinned": True}
        messages.insert(at, briefing)

    # --- Append the volatile tail (clock + resource status) ---
    # After trim so it can never be dropped; last position keeps the
    # cache-busting content in the prompt suffix.
    messages.append({"role": "system", "content": volatile_tail, "_pinned": True})

    # --- Check if compaction needed ---
    total_tokens = system_tokens + history_tokens + tool_tokens
    # Trimming counts too. history_tokens is measured after the trim, and
    # dropping one large message often lands it under the threshold, so the
    # dropped rows were lost for many turns without ever being summarized
    # (burn-in 2026-12-04: turns 4-11 trimmed with zero compactions).
    needs_compaction = messages_trimmed > 0 or history_tokens > int(history_budget * settings.compaction_threshold)

    # --- Strip internal `_`-prefixed fields before returning to the agent ---
    delivered_message_ids = tuple(
        m["_db_id"] for m in messages if m.get("_db_id") is not None and m.get("_delivery_pending")
    )
    messages = _strip_private_fields(messages)

    metadata = ContextMetadata(
        system_tokens=system_tokens,
        history_tokens=history_tokens,
        tool_schema_tokens=tool_tokens,
        messages_included=len(messages) - 1,
        messages_trimmed=messages_trimmed,
    )
    # Only live-turn compiles are tracked: the status bar and the payload
    # viewer compile without a turn and with other inputs, and comparing
    # against them would report breaks the model never saw.
    if turn_user_msg_id is not None:
        try:
            diff = _prefix_diff(session_id, messages, tool_schemas)
        except Exception:  # diagnostics must never fail a compile
            logger.debug("prefix diff failed for %s", session_id, exc_info=True)
            diff = None
        if diff is not None:
            metadata.prefix_compared = True
            metadata.prefix_sys_changed = diff["sys_changed"]
            metadata.prefix_tools_changed = diff["tools_changed"]
            metadata.prefix_first_changed_msg = diff["first_changed_msg"]
            metadata.prefix_msg_count = diff["n"]

    return ContextPayload(
        messages=messages,
        tools=tool_schemas,
        token_count=total_tokens,
        history_budget=history_budget,
        needs_compaction=needs_compaction,
        has_compaction_summary=has_compaction,
        metadata=metadata,
        static_prefix_chars=static_prefix_chars,
        effective_max_output=effective_max_output,
        delivered_message_ids=delivered_message_ids,
    )


# ---------------------------------------------------------------------------
# History trimming (three-phase drop)
# ---------------------------------------------------------------------------


def _is_pinned(msg: dict) -> bool:
    """Check if a message should be protected from trimming."""
    content = msg.get("content", "")
    if msg.get("role") == "system":
        return True
    if msg.get("_pinned"):
        return True
    # Vision messages carry list content — startswith would AttributeError.
    if not isinstance(content, str):
        return False
    if content.startswith("[Context was reset"):
        return True
    if content.startswith("[User answered"):
        return True
    return False


def _trim_history(
    messages: list[dict],
    budget: int,
    estimator,
) -> tuple[list[dict], int, list[dict]]:
    """Trim message history to fit budget.

    Returns (messages, count_trimmed, dropped_groups). Each entry in
    dropped_groups is a snapshot dict describing one drop event:
        {
            "kind": "user" | "assistant_group" | "tool_orphan" | "other",
            "msgs": [snapshot, snapshot, ...],   # each: _db_id, role, _tool_names, _created_at, content_preview
        }
    The caller uses these snapshots to build a single pinned trim notice so
    the agent can recover via session_read(msg_id) / search_sessions.

    Phase A: Prune old tool results (view transform — already done by caller)
    Phase R: Shed echoed reasoning oldest-first (messages stay, thinking goes)
    Phase B: Drop assistant+tool groups oldest-first (skip pinned, prefer middle)
    Phase C: Last resort — drop pinned oldest-first
    """
    trimmed = 0
    dropped_groups: list[dict] = []

    def _total():
        return sum(_count_message_cached(m, estimator) for m in messages[1:])

    # Phase R: an old turn's reasoning is the cheapest thing in the window to
    # lose — the answer and the tool calls it led to stay, and the model can
    # think again. Shed it before any message is dropped, oldest first.
    #
    # Quantized: every compile starts again from the DB, so "shed until it
    # fits" moved the cut forward a row or two every round, and the prompt
    # changed from that row on — a prefix-cache miss nearly every round of a
    # long turn. Shedding in whole steps of `thinking_shed_step` x budget
    # makes the cut a function of the overflow's step count, so it stays put
    # until the overflow crosses the next step. The newest assistant row
    # keeps its thinking: it is the tail, so shedding it saves no cache, and
    # it is what the model is reasoning on from. Step <= 0 = the old rule.
    if _total() > budget:
        shed = 0
        try:
            step_frac = float(getattr(settings, "thinking_shed_step", 0.35) or 0.0)
        except (TypeError, ValueError):
            step_frac = 0.35
        drop_keys = (reasoning_mod.REASONING_KEY, reasoning_mod.REASONING_MODEL_KEY)
        if step_frac > 0:
            need = _total() - budget
            step = max(1, int(step_frac * budget))
            shed_target = -(-need // step) * step  # ceil to a whole step
            newest = max(
                (i for i in range(1, len(messages)) if messages[i].get("role") == "assistant"),
                default=-1,
            )
            removed = 0
            for i in range(1, len(messages)):
                if removed >= shed_target:
                    break
                m = messages[i]
                if i == newest:
                    continue
                reasoning = m.get(reasoning_mod.REASONING_KEY)
                if m.get("role") == "assistant" and reasoning:
                    messages[i] = {k: v for k, v in m.items() if k not in drop_keys}
                    removed += estimator.count(reasoning) if isinstance(reasoning, str) else 0
                    shed += 1
        else:
            for i in range(1, len(messages)):
                m = messages[i]
                if m.get("role") == "assistant" and m.get(reasoning_mod.REASONING_KEY):
                    if _total() <= budget:
                        break
                    messages[i] = {k: v for k, v in m.items() if k not in drop_keys}
                    shed += 1
        if shed:
            logger.info("Context trim shed the reasoning of %d assistant message(s) before dropping any", shed)

    def _snapshot(msg: dict, preview_limit: int = 80) -> dict:
        content = msg.get("content") or ""
        if isinstance(content, list):
            # Multimodal — extract text blocks for preview
            parts = []
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    parts.append(blk.get("text", ""))
            content = " ".join(parts)
        if not isinstance(content, str):
            content = str(content)
        return {
            "_db_id": msg.get("_db_id"),
            "role": msg.get("role"),
            "_tool_names": msg.get("_tool_names"),
            "_created_at": msg.get("_created_at"),
            "content_len": len(content),
            "content_preview": content[:preview_limit].replace("\n", " "),
            # Full content kept only for user messages (we want to quote intent verbatim).
            "content_full": content if msg.get("role") == "user" else None,
        }

    # Phase B: Drop non-pinned groups oldest-first
    if _total() > budget:
        i = 1  # skip system message
        while i < len(messages) and _total() > budget:
            msg = messages[i]
            if _is_pinned(msg) or msg.get("role") == "system":
                i += 1
                continue

            # If assistant with tool_calls, drop the group (assistant + following tool messages)
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                group_end = i + 1
                while group_end < len(messages) and messages[group_end].get("role") == "tool":
                    group_end += 1
                snaps = [_snapshot(m) for m in messages[i:group_end]]
                dropped_groups.append({"kind": "assistant_group", "msgs": snaps})
                removed = group_end - i
                messages = messages[:i] + messages[group_end:]
                trimmed += removed
                continue

            # Drop individual message
            kind = "user" if msg.get("role") == "user" else ("tool_orphan" if msg.get("role") == "tool" else "other")
            dropped_groups.append({"kind": kind, "msgs": [_snapshot(msg, preview_limit=500)]})
            messages = messages[:i] + messages[i + 1 :]
            trimmed += 1

    # Phase C: Last resort — drop remaining oldest-first (still protect system + hard pins)
    if _total() > budget:
        i = 1
        while i < len(messages) and _total() > budget:
            msg = messages[i]
            if msg.get("role") == "system" or msg.get("_pinned"):
                i += 1
                continue
            kind = "user" if msg.get("role") == "user" else ("tool_orphan" if msg.get("role") == "tool" else "other")
            dropped_groups.append({"kind": kind, "msgs": [_snapshot(msg, preview_limit=500)]})
            messages = messages[:i] + messages[i + 1 :]
            trimmed += 1

    return messages, trimmed, dropped_groups


# ---------------------------------------------------------------------------
# Trim notice builder
# ---------------------------------------------------------------------------

# The notice is pinned, so it is the one message in the window that trim can
# never take back: its tokens are added to history_tokens and stay there for
# the rest of the turn. A turn that drops three hundred groups must not
# answer a context problem with a three-hundred-line system message. Entries
# past the cap collapse into one line naming their count and id span, which
# session_read reaches exactly as well as a line each.
_NOTICE_MAX_ENTRIES = 40
_NOTICE_MAX_CHARS = 6000
# A dropped plain assistant row gets the same verbatim allowance a dropped
# user row gets. _snapshot already captured 500 characters of it; the
# renderer used to show 80 and throw the rest away, so a milestone or a
# negative result was reduced to its opening clause.
_ASSISTANT_PREVIEW_CHARS = 500
_OTHER_PREVIEW_CHARS = 80


def _bound_notice_entries(entries: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split rendered entries into the ones the notice prints and the ones it
    collapses. Dropped user messages are always printed — quoting the user's
    intent verbatim is the whole reason the notice exists — and the newest
    of the rest fill the remaining room, since trim drops oldest-first and
    the newest drops are the ones the turn is still working with.
    """
    if len(entries) <= _NOTICE_MAX_ENTRIES:
        return entries, []
    users = [i for i, e in enumerate(entries) if e["kind"] == "user"]
    others = [i for i, e in enumerate(entries) if e["kind"] != "user"]
    room = max(_NOTICE_MAX_ENTRIES - len(users), 4)
    keep = set(users[:_NOTICE_MAX_ENTRIES]) | set(others[-room:])
    return [e for i, e in enumerate(entries) if i in keep], [e for i, e in enumerate(entries) if i not in keep]


def _build_trim_notice(dropped_groups: list[dict]) -> str:
    """Render a single pinned system-role notice describing what trim dropped.

    The notice names msg_ids so the agent can recover via session_read(msg_id),
    and quotes any dropped user message verbatim (up to ~500 chars) so the
    user's intent survives even after eviction. Bounded: see
    _NOTICE_MAX_ENTRIES.
    """
    if not dropped_groups:
        return ""

    total_msgs = sum(len(g.get("msgs", [])) for g in dropped_groups)

    lines: list[str] = []
    lines.append("[Context trim notice — current turn]")
    lines.append(
        f"{total_msgs} message(s) from this turn or earlier were dropped from your view to fit the "
        "context budget. The full content is still in the database; use "
        "session_read(msg_id) to retrieve any specific item, or "
        "search_sessions(query) to query the transcript (defaults to this session)."
    )
    lines.append("")
    lines.append("Dropped (oldest first):")

    entries: list[dict] = []
    for grp in dropped_groups:
        kind = grp.get("kind")
        msgs = grp.get("msgs") or []
        if not msgs:
            continue
        ids = [m.get("_db_id") for m in msgs if m.get("_db_id") is not None]

        if kind == "user":
            m = msgs[0]
            mid = m.get("_db_id")
            created = (m.get("_created_at") or "")[:16]
            full = m.get("content_full") or m.get("content_preview") or ""
            quote = full[:500]
            if len(full) > 500:
                quote += "…"
            quote = quote.replace("\n", " ")
            entries.append({"kind": kind, "ids": ids, "line": f'  • user msg {mid} ({created}) — "{quote}"'})

        elif kind == "assistant_group":
            head = msgs[0]
            tool_names = head.get("_tool_names") or []
            total_chars = sum(int(m.get("content_len") or 0) for m in msgs)
            ids_str = ",".join(str(i) for i in ids)
            if tool_names:
                tools_label = (
                    f"{tool_names[0]} ×{len(tool_names)}"
                    if len(tool_names) > 1 and len(set(tool_names)) == 1
                    else "+".join(tool_names) if len(tool_names) <= 4 else f"{len(tool_names)} tool calls"
                )
            else:
                tools_label = "tool call"
            entries.append(
                {
                    "kind": kind,
                    "ids": ids,
                    "line": f"  • assistant+tools {ids_str} ({tools_label}) — ~{total_chars} chars",
                }
            )

        else:
            for m in msgs:
                mid = m.get("_db_id")
                role = m.get("role")
                preview = (m.get("content_preview") or "").strip()
                limit = _ASSISTANT_PREVIEW_CHARS if role == "assistant" else _OTHER_PREVIEW_CHARS
                quote = preview[:limit]
                if int(m.get("content_len") or 0) > len(quote):
                    quote += "…"
                entries.append(
                    {
                        "kind": kind,
                        "ids": [mid] if mid is not None else [],
                        "line": f"  • {role} msg {mid} — {quote}".replace("\n", " "),
                    }
                )

    kept, elided = _bound_notice_entries(entries)
    lines.extend(e["line"] for e in kept)
    if elided:
        elided_ids = [i for e in elided for i in e["ids"]]
        span = f"msg ids {min(elided_ids)}–{max(elided_ids)}" if elided_ids else "ids not recorded"
        lines.append(
            f"  • …and {len(elided)} further dropped item(s), {span} — "
            "session_read(msg_id) reaches any of them individually"
        )

    text = "\n".join(lines)
    if len(text) > _NOTICE_MAX_CHARS:
        text = text[:_NOTICE_MAX_CHARS].rsplit("\n", 1)[0]
        text += "\n  • …notice truncated — search_sessions(query) covers the rest of this session"
    return text


def _strip_private_fields(messages: list[dict]) -> list[dict]:
    """Remove internal `_`-prefixed keys before LLM dispatch.

    Compaction summary and trim notice carry `_pinned: True` to survive
    further trim cycles, and the conversion loop tags entries with
    `_db_id`/`_tool_names`/`_created_at` for trim-notice generation. None
    of these keys are valid OpenAI/OpenRouter top-level message fields.
    """
    cleaned: list[dict] = []
    for m in messages:
        cleaned.append({k: v for k, v in m.items() if not (isinstance(k, str) and k.startswith("_"))})
    return cleaned


# ---------------------------------------------------------------------------
# Provider normalization
# ---------------------------------------------------------------------------


def attach_cache_breakpoints(
    messages: list[dict],
    model: str,
    provider: str,
    static_prefix_chars: int,
) -> list[dict]:
    """Prompt-cache breakpoints for Anthropic models via OpenRouter (plan 1b).

    Converts messages[0] (the lead system message) into content-parts form
    with `cache_control: {"type": "ephemeral"}` markers at two boundaries:
    end of the cross-turn static prefix, and end of the whole system head
    (scout/goal section — stable across the rounds of one turn). OpenRouter
    forwards cache_control to Anthropic; other backends ignore it.

    Call AFTER normalize_for_openrouter — normalization rewrites later
    system messages to user role, so messages[0] is reliably the head, and
    the offsets (computed pre-normalization on that same string) stay valid
    because normalization never edits the lead system message's content.

    No-op unless: provider is openrouter, model is anthropic/*, the flag is
    on, the offset is usable, and messages[0] is a plain-string system head.
    When conditions DON'T hold but any message carries our breakpoint parts
    (a mid-turn fallback to a non-Anthropic model: the ladder reuses the
    list), every mark is removed and plain strings come back — some backends
    reject unknown part keys. sanitize_for_fallback independently flattens
    for the Ollama path.

    With `openrouter_cache_rolling` on, two more marks roll with the
    conversation (see _mark_rolling), four in all, the provider's limit.
    """
    eligible = (
        settings.openrouter_cache_control
        and provider == "openrouter"
        and model.startswith("anthropic/")
        and bool(messages)
        and messages[0].get("role") == "system"
    )
    if any(_has_cache_mark(m.get("content")) for m in messages):
        if eligible:
            return messages  # already in parts form for an eligible model
        return _strip_cache_marks(messages)
    if not eligible:
        return messages
    content = messages[0].get("content")
    if not isinstance(content, str) or static_prefix_chars <= 0 or static_prefix_chars > len(content):
        return messages

    static_part = content[:static_prefix_chars]
    turn_part = content[static_prefix_chars:]
    parts = [{"type": "text", "text": static_part, "cache_control": {"type": "ephemeral"}}]
    if turn_part.strip():
        parts.append({"type": "text", "text": turn_part, "cache_control": {"type": "ephemeral"}})
    head = {**messages[0], "content": parts}
    out = [head, *messages[1:]]
    if getattr(settings, "openrouter_cache_rolling", True):
        out = _mark_rolling(out, 4 - len(parts))
    return out


_CACHE_MARK = {"type": "ephemeral"}
# The per-call state message; it changes on every call, so a breakpoint on it
# writes a cache entry no later request can read.
_VOLATILE_TAIL_PREFIX = "[CURRENT STATE]"


def _has_cache_mark(content) -> bool:
    return isinstance(content, list) and any(isinstance(p, dict) and "cache_control" in p for p in content)


def _strip_cache_marks(messages: list[dict]) -> list[dict]:
    """Every breakpoint removed, for a model that is not eligible.

    The lead system message and a message that was a plain string go back to
    one string (some backends reject unknown part keys); a message with image
    parts keeps its parts, minus the marks.
    """
    out = []
    for i, m in enumerate(messages):
        content = m.get("content")
        if not _has_cache_mark(content):
            out.append(m)
            continue
        parts = [{k: v for k, v in p.items() if k != "cache_control"} if isinstance(p, dict) else p for p in content]
        texts_only = all(isinstance(p, dict) and p.get("type") == "text" for p in parts)
        if i == 0 or (texts_only and len(parts) == 1):
            out.append({**m, "content": "".join(p.get("text", "") for p in parts if isinstance(p, dict))})
        else:
            out.append({**m, "content": parts})
    return out


def _markable(m: dict) -> bool:
    # User role only: OpenRouter documents cache_control on system and user
    # content parts; it does not document it on tool or assistant messages,
    # and a rejected part shape would fail every call. Mid-turn system rows
    # are user-role carriers by now (normalize_for_openrouter).
    if m.get("role") != "user":
        return False
    content = m.get("content")
    if isinstance(content, str):
        return bool(content.strip()) and not content.startswith(_VOLATILE_TAIL_PREFIX)
    if isinstance(content, list):
        return any(isinstance(p, dict) and p.get("type") == "text" and (p.get("text") or "").strip() for p in content)
    return False


def _with_mark(m: dict) -> dict:
    content = m.get("content")
    if isinstance(content, str):
        return {**m, "content": [{"type": "text", "text": content, "cache_control": dict(_CACHE_MARK)}]}
    parts = [dict(p) if isinstance(p, dict) else p for p in content]
    for p in reversed(parts):
        if isinstance(p, dict) and p.get("type") == "text" and (p.get("text") or "").strip():
            p["cache_control"] = dict(_CACHE_MARK)
            break
    return {**m, "content": parts}


def _mark_rolling(messages: list[dict], room: int) -> list[dict]:
    """Rolling breakpoints in the conversation, so the history is cached too.

    Two marks: the newest markable message, and the newest markable message
    before the final assistant message, which is where the previous request
    put its newest mark. Each request then reads what the one before wrote,
    and writes what the next will read. The system head holds the other two
    of the provider's four.
    """
    if room <= 0 or len(messages) < 2:
        return messages
    last_assistant = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
    newest = next((i for i in range(len(messages) - 1, 0, -1) if _markable(messages[i])), None)
    previous = next((i for i in range(last_assistant - 1, 0, -1) if _markable(messages[i])), None)
    targets = []
    for idx in (newest, previous):
        if idx is not None and idx not in targets:
            targets.append(idx)
    out = list(messages)
    for idx in targets[:room]:
        out[idx] = _with_mark(out[idx])
    return out


def normalize_for_openrouter(messages: list[dict]) -> list[dict]:
    """Normalize messages for strict OpenAI/OpenRouter format.

    - Convert mid-conversation system messages (compaction summary, trim
      notice, volatile state tail) to user-role carriers. Some OpenRouter
      backends only accept system-first; dropping them (the old behavior)
      meant the compaction summary and trim notices never reached the
      model at all on the OpenRouter path. Their content already carries
      bracketed markers ("[Previous conversation summary]", "[CURRENT
      STATE]"), so the model reads them as harness context, not user speech.
    - Ensure tool_calls have id, type, function fields
    - Drop orphaned tool messages
    - Ensure no None content
    """
    result = []
    valid_tc_ids = set()
    seen_system = False

    _OPENAI_ROLES = {"system", "user", "assistant", "tool"}

    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content")

        # Drop any internal/metadata roles that are not valid OpenAI API roles
        if role not in _OPENAI_ROLES:
            continue

        # Ensure content is never None (but preserve lists for multimodal)
        if content is None:
            msg = {**msg, "content": ""}

        # Mid-conversation system messages become user-role carriers
        if role == "system":
            if seen_system:
                msg = {**msg, "role": "user"}
                role = "user"
            else:
                seen_system = True

        # Normalize tool_calls
        if role == "assistant" and msg.get("tool_calls"):
            tcs = msg["tool_calls"]
            if isinstance(tcs, list):
                fixed = []
                for i, tc in enumerate(tcs):
                    tc_id, name, arguments = extract_tool_call_fields(tc)
                    tc_id = tc_id or f"call_{i}_{len(fixed)}"
                    fixed.append(
                        {
                            "id": tc_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": arguments or "{}",
                            },
                        }
                    )
                    valid_tc_ids.add(tc_id)
                msg = {**msg, "tool_calls": fixed}

        # Drop orphaned tool messages
        if role == "tool":
            tcid = msg.get("tool_call_id", "")
            if tcid and tcid not in valid_tc_ids:
                continue

        result.append(msg)

    return result
