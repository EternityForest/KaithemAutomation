# SPDX-License-Identifier: GPL-3.0-or-later
"""Registry of tools a conversation can be given by name.

A conversation stores a ``tools: dict[str, bool]`` selection.  The registry
here maps each known tool name to a factory that builds the pydantic-ai
object -- a ``Tool`` or a capability -- the agent actually runs.  Keeping the
selection as names keeps it serializable, so a resource editor can show
checkboxes, while ``register_capabilities`` still lets an embedding app hand
a conversation live objects directly.

Every factory is given a :class:`ToolContext`, so a tool that writes files
knows the workspace it may write into and a tool that talks to a provider
knows the API base and key.
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import structlog
from pydantic_ai import Tool
from pydantic_ai.exceptions import ModelRetry

from kaithem.api import ai

logger = structlog.get_logger(__name__)

#: Tools every conversation gets unless its selection overrides the list.
DEFAULT_TOOLS: tuple[str, ...] = ("time", "code_mode")

#: Tools the auto-created admin workspace conversations get.  This is the
#: central list of what a file-scoped admin agent is handed by default.
ADMIN_WORKSPACE_TOOLS: tuple[str, ...] = (
    "time",
    "image_gen",
    "song",
    "video",
    "speech",
    "web_search",
    "web_fetch",
    "code_mode",
)

#: How long a media generation request may take, in seconds.
_MEDIA_TIMEOUT = 180.0

#: Seconds between polls while a video generation job runs.  OpenRouter
#: asks callers to poll every 10-30 seconds.
_VIDEO_POLL_INTERVAL = 10.0

#: Longest total wait for one video job, in seconds.
_VIDEO_TIMEOUT = 600.0


@dataclass
class ToolContext:
    """What a tool factory needs that is not part of the selection."""

    api_base: str = ""
    api_key: str = ""
    #: Absolute path of the folder the conversation may write files into.
    workspace: str = ""

    @property
    def can_write_files(self) -> bool:
        return bool(self.workspace)


#: A factory turns a context into the pydantic-ai object for one tool.
ToolFactory = Callable[[ToolContext], Any]


@dataclass
class ToolSpec:
    """One named tool: how it is shown in an editor and how it is built."""

    name: str
    label: str
    description: str
    factory: ToolFactory


_registry: dict[str, ToolSpec] = {}


def register_tool(spec: ToolSpec) -> None:
    """Add or replace a tool in the global registry."""
    if not spec.name:
        raise ValueError("A tool must have a name")
    _registry[spec.name] = spec


def get_spec(name: str) -> ToolSpec | None:
    return _registry.get(name)


def all_specs() -> list[ToolSpec]:
    """Every registered tool, in registration order."""
    return list(_registry.values())


def known_tools() -> list[str]:
    return list(_registry)


def resolve_tool_names(selection: dict[str, bool] | None) -> list[str]:
    """The tool names a conversation should build.

    The default list always applies, then the selection turns individual
    tools on or off.  Unknown names are ignored, so a config that requests a
    tool this build does not know still validates and runs.
    """
    names = set(DEFAULT_TOOLS)
    for name, enabled in (selection or {}).items():
        if enabled:
            names.add(name)
        else:
            names.discard(name)
    return [name for name in _registry if name in names]


def build_tools(
    selection: dict[str, bool] | None, context: ToolContext
) -> list[Any]:
    """Build the pydantic-ai objects for a conversation's tool selection.

    A factory that fails (for example a capability whose optional dependency
    is not installed) is logged and skipped rather than failing the run.
    """
    extras: list[Any] = []
    for name in resolve_tool_names(selection):
        spec = _registry.get(name)
        if spec is None:
            continue
        try:
            extras.append(spec.factory(context))
        except Exception:
            logger.exception("Could not build tool %s", name)
    return extras


# -- shared helpers -------------------------------------------------------


def _headers(context: ToolContext) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if context.api_key:
        headers["Authorization"] = f"Bearer {context.api_key}"
    return headers


def _unique_path(directory: str, filename: str) -> str:
    """A path inside ``directory`` that does not exist yet."""
    os.makedirs(directory, exist_ok=True)
    stem, ext = os.path.splitext(filename)
    candidate = os.path.join(directory, filename)
    index = 2
    while os.path.exists(candidate):
        candidate = os.path.join(directory, f"{stem}-{index}{ext}")
        index += 1
    return candidate


def _write_bytes(directory: str, filename: str, data: bytes) -> str:
    path = _unique_path(directory, filename)
    with open(path, "wb") as handle:
        handle.write(data)
    return os.path.relpath(path, directory)


async def _post_json(
    context: ToolContext, path: str, payload: dict[str, Any]
) -> Any:
    url = context.api_base + path
    async with httpx.AsyncClient(timeout=_MEDIA_TIMEOUT) as client:
        response = await client.post(
            url, json=payload, headers=_headers(context)
        )
    if response.status_code >= 400:
        raise ModelRetry(
            f"Request to {path} failed ({response.status_code}): "
            f"{response.text[:500]}"
        )
    return response.json()


async def _post_bytes(
    context: ToolContext, path: str, payload: dict[str, Any]
) -> bytes:
    url = context.api_base + path
    async with httpx.AsyncClient(timeout=_MEDIA_TIMEOUT) as client:
        response = await client.post(
            url, json=payload, headers=_headers(context)
        )
    if response.status_code >= 400:
        raise ModelRetry(
            f"Request to {path} failed ({response.status_code}): "
            f"{response.text[:500]}"
        )
    return response.content


async def _get_json(context: ToolContext, url: str) -> Any:
    """GET an absolute URL as JSON, with the API key attached."""
    async with httpx.AsyncClient(timeout=_MEDIA_TIMEOUT) as client:
        response = await client.get(url, headers=_headers(context))
    if response.status_code >= 400:
        raise ModelRetry(
            f"Request to {url} failed ({response.status_code}): "
            f"{response.text[:500]}"
        )
    return response.json()


def _checked_download_url(context: ToolContext, url: str) -> str:
    """Validate a provider returned URL before attaching the API key.

    Polling and download URLs come back absolute from the provider.
    They must stay on the same origin as the configured API base, so a
    compromised or mistaken response cannot receive our key.
    """
    base = urlparse(context.api_base)
    target = urlparse(url)
    if (target.scheme, target.netloc) != (base.scheme, base.netloc):
        raise ModelRetry(
            "The video provider returned a URL outside the configured "
            f"API origin ({base.scheme}://{base.netloc}); refusing to "
            "send the API key there."
        )
    return url


async def _get_bytes(context: ToolContext, url: str) -> bytes:
    """GET an absolute URL as bytes, with the API key attached.

    Redirects are not followed, so the key can never be forwarded to a
    different host by a redirect from the content endpoint.
    """
    _checked_download_url(context, url)
    async with httpx.AsyncClient(timeout=_MEDIA_TIMEOUT) as client:
        response = await client.get(
            url, headers=_headers(context), follow_redirects=False
        )
    if response.status_code >= 400:
        raise ModelRetry(
            f"Request to {url} failed ({response.status_code}): "
            f"{response.text[:500]}"
        )
    return response.content


def _require_workspace(context: ToolContext) -> None:
    if not context.can_write_files:
        raise ModelRetry(
            "This conversation has no workspace folder, so it cannot save "
            "generated files.  Give the conversation a workspace to use "
            "file producing tools."
        )


# -- time -----------------------------------------------------------------


def _time_payload(tz_name: str) -> dict[str, str]:
    """The current time as the fields the time tool reports."""
    tz_name = tz_name.strip()
    if tz_name:
        try:
            zone = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ModelRetry(
                f"Unknown timezone {tz_name!r}; use an IANA name such as "
                "'America/Denver'."
            ) from exc
        now = datetime.now(zone)
        name = tz_name
    else:
        now = datetime.now().astimezone()
        name = now.tzname() or "local"
    utc = now.astimezone(UTC)
    hour12 = now.hour % 12 or 12
    ampm = "AM" if now.hour < 12 else "PM"
    human = (
        f"{now.strftime('%A, %B')} {now.day}, {now.year} at "
        f"{hour12}:{now.minute:02d} {ampm} {now.strftime('%Z')}"
    )
    return {
        "utc_iso": utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "local_iso": now.isoformat(timespec="seconds"),
        "timezone": name,
        "day_of_week": now.strftime("%A"),
        "human_readable": human,
    }


def _build_time(context: ToolContext) -> Tool:
    def get_time(timezone: str = "") -> str:
        """Return the current time.

        Args:
            timezone: An IANA timezone name such as "America/Denver", or an
                empty string for the server's own local time.
        """
        return json.dumps(_time_payload(timezone))

    return Tool(
        get_time,
        name="time",
        description="Return the current time, optionally for a named timezone.",
    )


# -- image generation -----------------------------------------------------


def _reference_part(context: ToolContext, reference: str) -> dict[str, Any]:
    """Turn a reference path or URL into an image content part."""
    reference = reference.strip()
    if reference.startswith(("http://", "https://")):
        url = reference
    else:
        path = (
            reference
            if os.path.isabs(reference)
            else os.path.join(context.workspace, reference)
        )
        with open(path, "rb") as handle:
            raw = handle.read()
        mime = mimetypes.guess_type(path)[0] or "image/png"
        encoded = base64.b64encode(raw).decode("ascii")
        url = f"data:{mime};base64,{encoded}"
    return {"type": "image_url", "image_url": {"url": url}}


async def _decode_image(context: ToolContext, data: Any) -> bytes:
    items = (data or {}).get("data") or []
    if not items:
        raise ModelRetry("The image model returned no image.")
    item = items[0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    url = item.get("url")
    if url:
        async with httpx.AsyncClient(timeout=_MEDIA_TIMEOUT) as client:
            response = await client.get(url)
        response.raise_for_status()
        return response.content
    raise ModelRetry("The image model returned an unrecognized response.")


def _build_image_gen(context: ToolContext) -> Tool:
    async def generate_image(
        prompt: str,
        reference_images: list[str] | None = None,
        output_format: str = "png",
    ) -> str:
        """Generate an image from a text prompt and save it in the workspace.

        Args:
            prompt: Text description of the image to generate.
            reference_images: Optional reference images for image-to-image
                generation, as workspace relative paths or HTTP(S) URLs.
            output_format: Encoding of the result, such as "png" or "jpeg".
        """
        _require_workspace(context)
        model = ai.resolve_model("image")
        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "output_format": output_format,
        }
        references = [
            _reference_part(context, reference)
            for reference in (reference_images or [])
        ]
        if references:
            payload["input_references"] = references
        data = await _post_json(context, "/images", payload)
        image = await _decode_image(context, data)
        extension = output_format.strip().lstrip(".") or "png"
        path = _write_bytes(context.workspace, f"image.{extension}", image)
        return json.dumps({"path": path, "model": model})

    return Tool(
        generate_image,
        name="generate_image",
        description=(
            "Generate an image from a prompt and save it into the workspace."
        ),
    )


# -- speech and sound effects ---------------------------------------------


def _build_speech(context: ToolContext) -> Tool:
    async def generate_audio(
        text: str,
        mode: Literal["speech", "sound_effects"] = "speech",
        voice: str = "",
        response_format: str = "mp3",
    ) -> str:
        """Generate spoken audio or a sound effect and save it.

        Args:
            text: The words to speak, or a description of the sound effect.
            mode: "speech" for spoken words, "sound_effects" for a described
                sound.
            voice: Optional provider specific voice identifier.
            response_format: Audio encoding, "mp3" or "pcm".
        """
        _require_workspace(context)
        model = ai.resolve_model(
            mode if mode in ("speech", "sound_effects") else "speech"
        )
        payload: dict[str, Any] = {
            "input": text,
            "model": model,
            "response_format": response_format,
        }
        if voice:
            payload["voice"] = voice
        audio = await _post_bytes(context, "/audio/speech", payload)
        extension = response_format.strip().lstrip(".") or "mp3"
        path = _write_bytes(context.workspace, f"audio.{extension}", audio)
        return json.dumps({"path": path, "model": model, "mode": mode})

    return Tool(
        generate_audio,
        name="generate_audio",
        description=(
            "Generate speech or a sound effect and save it into the workspace."
        ),
    )


# -- song generation ------------------------------------------------------
#
# Music models such as Lyria return audio through chat completions, not
# the speech endpoint: stream the reply and collect the base64 audio in
# each ``delta.audio.data`` chunk.  Decode every chunk on its own before
# joining, because joining the base64 text first corrupts the audio at
# chunk boundaries that are not multiples of four characters.


async def _stream_chat_audio(
    context: ToolContext, payload: dict[str, Any]
) -> bytes:
    """Stream a chat completion and return the decoded audio bytes."""
    url = context.api_base + "/chat/completions"
    chunks: list[bytes] = []
    async with httpx.AsyncClient(timeout=_MEDIA_TIMEOUT) as client:
        async with client.stream(
            "POST", url, json=payload, headers=_headers(context)
        ) as response:
            if response.status_code >= 400:
                body = await response.aread()
                raise ModelRetry(
                    f"Request to /chat/completions failed "
                    f"({response.status_code}): {body[:500]!r}"
                )
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if chunk.get("error"):
                    raise ModelRetry(
                        "The music model reported an error: "
                        f"{str(chunk['error'])[:500]}"
                    )
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                if choice.get("finish_reason") == "error":
                    raise ModelRetry(
                        "The music model ended with an error.  "
                        "Try a different prompt."
                    )
                audio = (choice.get("delta") or {}).get("audio") or {}
                encoded = audio.get("data")
                if isinstance(encoded, str) and encoded:
                    chunks.append(base64.b64decode(encoded))
    if not chunks:
        raise ModelRetry("The music model returned no audio.")
    return b"".join(chunks)


def _build_song(context: ToolContext) -> Tool:
    async def generate_song(prompt: str) -> str:
        """Generate a song from a text prompt and save it in the workspace.

        Args:
            prompt: Description of the song to generate.  Include style,
                tempo, instruments, vocals, and lyrics here when wanted,
                for example "An upbeat indie-pop song at 118 BPM with
                shimmering electric guitar and warm lead vocals singing
                a chorus about driving along the coast at golden hour."
        """
        _require_workspace(context)
        if not prompt.strip():
            raise ModelRetry("A song prompt is required.")
        model = ai.resolve_model("music")
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "modalities": ["audio", "text"],
            "stream": True,
        }
        audio = await _stream_chat_audio(context, payload)
        path = _write_bytes(context.workspace, "song.mp3", audio)
        return json.dumps({"path": path, "model": model})

    return Tool(
        generate_song,
        name="generate_song",
        description=(
            "Generate a song from a prompt and save it into the workspace."
        ),
    )


# -- video generation -----------------------------------------------------
#
# Video generation is asynchronous: submit a job, poll the returned
# polling URL until it completes, then download the result.  Parameters
# such as duration are only sent when the caller supplies them, so the
# same tool works with any model configured for the "video" tag; the
# provider rejects values the chosen model does not support.


async def _poll_video_job(
    context: ToolContext, job: dict[str, Any]
) -> dict[str, Any]:
    """Poll one video job until it completes and return its final state."""
    job_id = str(job.get("id") or "")
    polling_url = str(job.get("polling_url") or "")
    if not polling_url:
        raise ModelRetry("The video provider returned no polling URL.")
    _checked_download_url(context, polling_url)
    deadline = time.monotonic() + _VIDEO_TIMEOUT
    while True:
        await asyncio.sleep(_VIDEO_POLL_INTERVAL)
        state = await _get_json(context, polling_url)
        if not isinstance(state, dict):
            raise ModelRetry("The video provider returned invalid JSON.")
        status = str(state.get("status") or "")
        if status == "completed":
            return state
        if status in ("failed", "cancelled", "expired"):
            detail = str(state.get("error") or status)
            raise ModelRetry(
                f"Video job {job_id} ended with status {status}: {detail[:500]}"
            )
        if time.monotonic() >= deadline:
            raise ModelRetry(
                f"Video job {job_id} did not finish within "
                f"{_VIDEO_TIMEOUT:.0f} seconds (last status: "
                f"{status or 'unknown'}).  It may still complete at "
                "the provider."
            )


def _build_video(context: ToolContext) -> Tool:
    async def generate_video(
        prompt: str = "",
        first_frame_image: str = "",
        duration: int | None = None,
        resolution: str = "",
        aspect_ratio: str = "",
        seed: int | None = None,
    ) -> str:
        """Generate a video and save it in the workspace.

        This waits for the whole job to finish, which can take a
        minute or more.

        Args:
            prompt: Text description of the scene and motion.
            first_frame_image: Optional starting frame image, as a
                workspace relative path or HTTP(S) URL.  Some video
                models require one and animate it into a clip.
            duration: Optional clip length in seconds.  Must be a
                length the configured model supports.
            resolution: Optional resolution such as "480p" or "720p".
            aspect_ratio: Optional aspect ratio such as "16:9".
            seed: Optional seed for reproducible generation.
        """
        _require_workspace(context)
        if not prompt.strip() and not first_frame_image.strip():
            raise ModelRetry(
                "A video needs a prompt, a first frame image, or both."
            )
        model = ai.resolve_model("video")
        payload: dict[str, Any] = {"model": model}
        if prompt.strip():
            payload["prompt"] = prompt
        if first_frame_image.strip():
            frame = _reference_part(context, first_frame_image)
            frame["frame_type"] = "first_frame"
            payload["frame_images"] = [frame]
        if duration is not None:
            payload["duration"] = duration
        if resolution.strip():
            payload["resolution"] = resolution.strip()
        if aspect_ratio.strip():
            payload["aspect_ratio"] = aspect_ratio.strip()
        if seed is not None:
            payload["seed"] = seed
        job = await _post_json(context, "/videos", payload)
        if not isinstance(job, dict):
            raise ModelRetry("The video provider returned invalid JSON.")
        finished = await _poll_video_job(context, job)
        urls = finished.get("unsigned_urls") or []
        if not urls:
            raise ModelRetry("The completed video job has no download URL.")
        video = await _get_bytes(context, str(urls[0]))
        path = _write_bytes(context.workspace, "video.mp4", video)
        result: dict[str, Any] = {
            "path": path,
            "model": model,
            "job_id": str(finished.get("id") or job.get("id") or ""),
        }
        usage = finished.get("usage")
        if isinstance(usage, dict) and usage.get("cost") is not None:
            result["cost"] = usage["cost"]
        return json.dumps(result)

    return Tool(
        generate_video,
        name="generate_video",
        description=(
            "Generate a video from a prompt and save it into the "
            "workspace.  Takes a minute or more."
        ),
    )


# -- pydantic-ai provided tools -------------------------------------------


def _build_web_search(context: ToolContext) -> Any:
    from pydantic_ai.capabilities import WebSearch

    return WebSearch(local="duckduckgo")


def _build_web_fetch(context: ToolContext) -> Any:
    from pydantic_ai.capabilities import WebFetch

    return WebFetch(local=True)


def _build_code_mode(context: ToolContext) -> Any:
    from pydantic_ai_harness import CodeMode

    return CodeMode()


# -- the registry ---------------------------------------------------------

register_tool(
    ToolSpec(
        name="time",
        label="Time",
        description="Report the current time, optionally for a named timezone.",
        factory=_build_time,
    )
)
register_tool(
    ToolSpec(
        name="image_gen",
        label="Image generation",
        description="Generate images and save them in the workspace.",
        factory=_build_image_gen,
    )
)
register_tool(
    ToolSpec(
        name="song",
        label="Song generation",
        description="Generate songs and save them in the workspace.",
        factory=_build_song,
    )
)
register_tool(
    ToolSpec(
        name="video",
        label="Video generation",
        description=(
            "Generate videos and save them in the workspace.  "
            "Generation takes a minute or more."
        ),
        factory=_build_video,
    )
)
register_tool(
    ToolSpec(
        name="speech",
        label="Speech and sound effects",
        description="Generate spoken audio or sound effects as files.",
        factory=_build_speech,
    )
)
register_tool(
    ToolSpec(
        name="web_search",
        label="Web search",
        description="Search the web with DuckDuckGo.",
        factory=_build_web_search,
    )
)
register_tool(
    ToolSpec(
        name="web_fetch",
        label="Web fetch",
        description="Fetch and read the contents of a URL.",
        factory=_build_web_fetch,
    )
)
register_tool(
    ToolSpec(
        name="code_mode",
        label="Code mode",
        description="Run the agent's tools from a sandboxed Python snippet.",
        factory=_build_code_mode,
    )
)
