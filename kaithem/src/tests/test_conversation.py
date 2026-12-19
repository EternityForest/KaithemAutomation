# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the CorePluginPydanticConversation plugin.

Two layers are covered.  The pure logic tests exercise the LDJSON storage
and the small helpers directly.  The integration tests drive a real
``Conversation`` against the loopback OpenRouter mock in
``kaithem.src.tests.ai_mock``, so the streaming client, the agentic loop,
the tool log, and the lazy client are all run for real.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime
from urllib.parse import quote, unquote

import pytest
from pydantic import BaseModel
from pydantic_ai import Tool
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from kaithem.api import ai, settings
from kaithem.api.modules import filename_for_file_resource
from kaithem.api.web import dialogs
from kaithem.src.plugins import CorePluginPydanticConversation as plugin
from kaithem.src.plugins.CorePluginPydanticConversation import (
    agent as agent_module,
)
from kaithem.src.plugins.CorePluginPydanticConversation import (
    conversation as registry,
)
from kaithem.src.plugins.CorePluginPydanticConversation import (
    resource_type as resource_module,
)
from kaithem.src.plugins.CorePluginPydanticConversation import (
    skills as skills_module,
)
from kaithem.src.plugins.CorePluginPydanticConversation import (
    tools as tools_module,
)
from kaithem.src.plugins.CorePluginPydanticConversation.models import (
    DEFAULT_USER,
    ActionEntry,
    ChatEntry,
    ChatMessage,
    ConversationConfig,
    ThreadHeader,
    ToolCall,
    dump_entry,
    parse_entry,
)
from kaithem.src.plugins.CorePluginPydanticConversation.resource_type import (
    ConversationType,
    parse_agent_id,
    parse_permissions,
    parse_stored_skills,
    parse_stored_tools,
    resolve_workspace,
)
from kaithem.src.plugins.CorePluginPydanticConversation.storage import (
    ConversationStorage,
    slugify,
)
from kaithem.src.tests.ai_mock import start_ai_mock

from .helpers import make_client

#: Where the test conversations are written.  Must be under /dev/shm so
#: the pytest sandbox in conftest.py allows it.
CONV_DIR = "/dev/shm/kaithem_tests/conversations"


@pytest.fixture
def ai_mock():
    """Point the AI settings at a fresh loopback mock for one test."""
    mock = start_ai_mock()
    overrides = {
        "core/ai/openrouter_api_base": mock.api_base,
        "core/ai/openrouter_api_key": "test-key",  # pragma: allowlist secret
        "core/ai/conversations_dir": CONV_DIR,
    }
    for key, value in overrides.items():
        settings.add_val(key, value, "<conversation test>", 100)
    try:
        yield mock
    finally:
        for key in overrides:
            settings.add_val(key, "", "<conversation test>", 100)
        mock.stop()


def _new_storage() -> ConversationStorage:
    return ConversationStorage(CONV_DIR, uuid.uuid4().hex)


async def _wait_for(predicate, timeout: float = 10.0) -> None:
    """Poll a predicate on the event loop until it is true."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Condition was not met before the timeout")


def _assistant_messages(storage: ConversationStorage, slug: str):
    return [
        entry
        for entry in storage.read(slug)
        if isinstance(entry, ChatEntry) and entry.message.role == "assistant"
    ]


def _wire_messages(request: dict) -> list[dict]:
    """The messages of one provider request, without any system prompt."""
    return [
        message
        for message in request["messages"]
        if message.get("role") != "system"
    ]


def _register_tool(conversation_id: str, function, name: str) -> None:
    """Attach one callable tool to a conversation for its next run."""
    registry.register_capabilities(
        conversation_id,
        [
            Tool(
                function,
                name=name,
                description="Echo a value back for the test",
            )
        ],
    )


# -- models and storage ---------------------------------------------------


def test_entry_roundtrip_and_malformed_lines():
    message = ChatEntry(
        id="a",
        timestamp=1.0,
        thread="chat",
        message=ChatMessage(role="user", content="hi"),
    )
    assert parse_entry(dump_entry(message)) == message

    header = ThreadHeader(id="b", timestamp=2.0, slug="chat", title="Chat")
    assert parse_entry(dump_entry(header)) == header

    action = ActionEntry(id="c", timestamp=3.0, thread="chat", name="do_thing")
    assert parse_entry(dump_entry(action)) == action


def test_parse_entry_rejects_junk():
    assert parse_entry("") is None
    assert parse_entry("   \n") is None
    assert parse_entry("not json at all") is None
    assert parse_entry("{") is None
    assert parse_entry('{"type": "unknown"}') is None
    assert parse_entry('{"type": "message"}') is None


def test_slugify():
    assert slugify("Hello World") == "hello-world"
    assert slugify("  spaced  out  ") == "spaced-out"
    assert slugify("///") == "thread"
    assert slugify("") == "thread"
    assert len(slugify("x" * 200)) <= 60


def test_read_ignores_malformed_lines():
    storage = _new_storage()
    thread = storage.create_thread("Chat")
    path = os.path.join(storage.directory, thread.slug + ".ldjson")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("this is not json\n")
        handle.write("\n")
        handle.write('{"type": "nope"}\n')
    storage.append(
        thread.slug,
        ChatEntry(
            id="1",
            timestamp=time.time(),
            thread=thread.slug,
            message=ChatMessage(role="user", content="hello"),
        ),
    )
    entries = storage.read(thread.slug)
    assert len(entries) == 2
    assert isinstance(entries[0], ThreadHeader)
    assert isinstance(entries[1], ChatEntry)


def test_create_thread_makes_unique_slugs():
    storage = _new_storage()
    first = storage.create_thread("Chat")
    second = storage.create_thread("Chat")
    assert first.slug == "chat"
    assert second.slug == "chat-2"
    assert {info.slug for info in storage.list_threads()} == {
        "chat",
        "chat-2",
    }


def test_list_threads_counts_and_orders():
    storage = _new_storage()
    thread = storage.create_thread("Alpha")
    storage.append(
        thread.slug,
        ChatEntry(
            id="1",
            timestamp=time.time(),
            thread=thread.slug,
            message=ChatMessage(role="user", content="one"),
        ),
    )
    later = storage.create_thread("Beta")
    infos = {info.slug: info for info in storage.list_threads()}
    assert infos["alpha"].message_count == 1
    assert infos["beta"].message_count == 0
    # Oldest first.
    assert storage.list_threads()[0].slug == "alpha"
    assert later.slug == "beta"


def test_delete_thread_and_conversation():
    storage = _new_storage()
    thread = storage.create_thread("Chat")
    assert storage.has_thread(thread.slug)
    storage.delete_thread(thread.slug)
    assert not storage.has_thread(thread.slug)
    with pytest.raises(KeyError):
        storage.read(thread.slug)
    storage.create_thread("Again")
    storage.delete()
    assert not os.path.exists(storage.directory)


def test_non_persistent_storage_stays_in_memory():
    storage = ConversationStorage(None, uuid.uuid4().hex)
    assert storage.persistent is False
    assert storage.directory is None
    thread = storage.create_thread("Chat")
    storage.append(
        thread.slug,
        ChatEntry(
            id="1",
            timestamp=time.time(),
            thread=thread.slug,
            message=ChatMessage(role="user", content="hi"),
        ),
    )
    assert len(storage.read(thread.slug)) == 2
    assert storage.list_threads()[0].message_count == 1
    storage.delete()
    assert storage.list_threads() == []


def test_safe_slug_rejects_traversal():
    storage = _new_storage()
    with pytest.raises(ValueError):
        storage.read("../evil")
    with pytest.raises(ValueError):
        storage.append("..", ThreadHeader(id="x", timestamp=0.0, slug=".."))


def test_safe_user_rejects_traversal():
    for bad in ("", ".", "..", "a/b", "a\\b", "a\x00b"):
        with pytest.raises(ValueError):
            ConversationStorage(CONV_DIR, uuid.uuid4().hex, bad)


def test_storage_defaults_to_the_system_user():
    storage = ConversationStorage(CONV_DIR, uuid.uuid4().hex)
    assert storage.user == DEFAULT_USER


def test_storage_isolates_users():
    conversation_id = uuid.uuid4().hex
    alice = ConversationStorage(CONV_DIR, conversation_id, "alice")
    thread = alice.create_thread("Chat")
    assert alice.user == "alice"

    bob = ConversationStorage(CONV_DIR, conversation_id, "bob")
    assert bob.list_threads() == []
    assert not bob.has_thread(thread.slug)

    # Each user gets a directory of their own under the conversation.
    assert alice.directory != bob.directory
    assert alice.directory == os.path.join(CONV_DIR, conversation_id, "alice")
    assert os.path.isfile(
        os.path.join(alice.directory, thread.slug + ".ldjson")
    )
    assert os.path.isdir(bob.directory) is False


def test_deleting_one_user_leaves_the_other():
    conversation_id = uuid.uuid4().hex
    alice = ConversationStorage(CONV_DIR, conversation_id, "alice")
    alice.create_thread("Chat")
    bob = ConversationStorage(CONV_DIR, conversation_id, "bob")
    bob.create_thread("Chat")

    alice.delete()
    assert not os.path.exists(alice.directory)
    assert os.path.isdir(bob.directory)
    assert [t.slug for t in bob.list_threads()] == ["chat"]


# -- helpers --------------------------------------------------------------


def test_parse_permissions():
    assert parse_permissions(None) == ["system_admin"]
    assert parse_permissions("") == ["system_admin"]
    assert parse_permissions("a, b") == ["a", "b"]
    assert parse_permissions(["a", "b c"]) == ["a", "b", "c"]
    assert parse_permissions("a  a") == ["a"]


def test_resolve_model_tags():
    assert ai.resolve_model("code") == "meta/muse-ember-1.1"
    assert ai.resolve_model("chat") == "google/gemini-3.1-flash-lite"
    assert ai.resolve_model("") == "google/gemini-3.1-flash-lite"
    assert ai.resolve_model("vendor/model") == "vendor/model"


def test_media_model_tags_resolve():
    assert ai.resolve_model("image") == "openai/gpt-image-2.6-flare"
    assert ai.resolve_model("speech") == "bytedance-seed/seed-audio-1-0"
    assert ai.resolve_model("sound_effects") == "bytedance-seed/seed-audio-1-0"


def test_song_and_video_model_tags_resolve(monkeypatch):
    # Pin the settings so the assertions do not depend on whatever a
    # local config file happens to override the shipped defaults with.
    monkeypatch.setattr(
        tools_module.ai,
        "resolve_model",
        lambda tag: {
            "music": "google/lyria-4",
            "video": "tbc/mischief-1",
        }.get(tag, tag),
    )
    assert ai.resolve_model("music") == "google/lyria-4"
    assert ai.resolve_model("video") == "tbc/mischief-1"
    from kaithem.src import ai_settings

    assert ai_settings.DEFAULTS["core/ai/model_music"] == "google/lyria-4"
    assert ai_settings.DEFAULTS["core/ai/model_video"] == "tbc/mischief-1"


# -- tool registry --------------------------------------------------------


def test_default_and_admin_tool_lists_are_registered():
    known = set(tools_module.known_tools())
    assert set(tools_module.DEFAULT_TOOLS) <= known
    assert set(tools_module.ADMIN_WORKSPACE_TOOLS) <= known
    # The admin workspace set is a strict superset of the defaults.
    assert set(tools_module.DEFAULT_TOOLS) < set(
        tools_module.ADMIN_WORKSPACE_TOOLS
    )
    assert {"image_gen", "speech", "web_search", "web_fetch"} <= set(
        tools_module.ADMIN_WORKSPACE_TOOLS
    )
    assert {"song", "video"} <= set(tools_module.ADMIN_WORKSPACE_TOOLS)
    # Paid media tools are admin workspace defaults, not every
    # conversation's defaults.
    assert "song" not in tools_module.DEFAULT_TOOLS
    assert "video" not in tools_module.DEFAULT_TOOLS


def test_resolve_tool_names_defaults_and_overrides():
    # With no selection the default list applies.
    assert tools_module.resolve_tool_names({}) == list(
        tools_module.DEFAULT_TOOLS
    )
    assert tools_module.resolve_tool_names(None) == list(
        tools_module.DEFAULT_TOOLS
    )
    # A True adds a tool that is not on by default.
    names = tools_module.resolve_tool_names({"image_gen": True})
    assert "image_gen" in names
    assert "time" in names
    # A False turns a default tool off.
    names = tools_module.resolve_tool_names({"time": False})
    assert "time" not in names
    assert "code_mode" in names
    # Unknown names are ignored and leave the defaults alone.
    names = tools_module.resolve_tool_names({"no_such_tool": True})
    assert "no_such_tool" not in names
    assert set(names) == set(tools_module.DEFAULT_TOOLS)
    # The order follows the registry, not the selection dict.
    names = tools_module.resolve_tool_names({"code_mode": True, "time": True})
    assert names == [
        name for name in tools_module.known_tools() if name in set(names)
    ]


def test_build_tools_builds_only_selected():
    extras = tools_module.build_tools(
        {"time": True, "code_mode": False}, tools_module.ToolContext()
    )
    assert [extra.name for extra in extras] == ["time"]


def test_build_tools_skips_a_failing_factory(monkeypatch):
    def boom(_context):
        raise RuntimeError("no dependency")

    monkeypatch.setitem(
        tools_module._registry,
        "boom",
        tools_module.ToolSpec(
            name="boom", label="Boom", description="", factory=boom
        ),
    )
    extras = tools_module.build_tools(
        {"time": True, "code_mode": False, "boom": True},
        tools_module.ToolContext(),
    )
    # The broken tool is skipped, the good one still builds.
    assert [extra.name for extra in extras] == ["time"]


# -- the time tool --------------------------------------------------------


def test_time_payload_for_named_timezone():
    payload = tools_module._time_payload("America/Denver")
    assert set(payload) == {
        "utc_iso",
        "local_iso",
        "timezone",
        "day_of_week",
        "human_readable",
    }
    assert payload["timezone"] == "America/Denver"
    local = datetime.fromisoformat(payload["local_iso"])
    utc = datetime.strptime(payload["utc_iso"], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    # The two fields describe the same instant.
    assert abs((local.astimezone(UTC) - utc).total_seconds()) < 1
    assert payload["day_of_week"] == local.strftime("%A")
    assert payload["day_of_week"] in payload["human_readable"]


def test_time_payload_uses_server_time_by_default():
    payload = tools_module._time_payload("")
    assert payload["timezone"]
    assert payload["utc_iso"].endswith("Z")


def test_time_payload_rejects_unknown_timezone():
    with pytest.raises(ModelRetry):
        tools_module._time_payload("Not/AZone")


# -- file producing tools need a workspace --------------------------------


async def test_image_tool_needs_a_workspace():
    tool = tools_module._build_image_gen(tools_module.ToolContext())
    with pytest.raises(ModelRetry):
        await tool.function(prompt="a cat")


async def test_audio_tool_needs_a_workspace():
    tool = tools_module._build_speech(tools_module.ToolContext())
    with pytest.raises(ModelRetry):
        await tool.function(text="hello")


async def test_song_tool_needs_a_workspace():
    tool = tools_module._build_song(tools_module.ToolContext())
    with pytest.raises(ModelRetry):
        await tool.function(prompt="a happy song")


async def test_video_tool_needs_a_workspace():
    tool = tools_module._build_video(tools_module.ToolContext())
    with pytest.raises(ModelRetry):
        await tool.function(prompt="a cat wave")


# -- song and video tools ---------------------------------------------------
#
# These fake the provider at the helper boundary, so no paid request is
# made and no timing is involved.


def _media_context(workspace) -> tools_module.ToolContext:
    return tools_module.ToolContext(
        api_base="https://openrouter.ai/api/v1",
        api_key="test-key",  # pragma: allowlist secret
        workspace=str(workspace),
    )


async def test_generate_song_streams_and_saves(workspace, monkeypatch):
    import base64
    import json as json_module

    seen: dict = {}

    async def fake_stream(context, payload):
        seen["payload"] = payload
        # Deliberately split at a non-multiple-of-four boundary: only
        # per-chunk decoding reassembles the original bytes.
        return base64.b64decode("aGVs") + base64.b64decode("bG8=")

    monkeypatch.setattr(tools_module, "_stream_chat_audio", fake_stream)
    tool = tools_module._build_song(_media_context(workspace))
    result = json_module.loads(await tool.function(prompt="a happy song"))
    assert result["path"] == "song.mp3"
    assert result["model"] == ai.resolve_model("music")
    with open(os.path.join(workspace, "song.mp3"), "rb") as file:
        assert file.read() == b"hello"
    assert seen["payload"]["modalities"] == ["audio", "text"]
    assert seen["payload"]["stream"] is True
    assert seen["payload"]["messages"] == [
        {"role": "user", "content": "a happy song"}
    ]


async def test_generate_song_rejects_empty_prompt(workspace):
    tool = tools_module._build_song(_media_context(workspace))
    with pytest.raises(ModelRetry):
        await tool.function(prompt="  ")


async def test_generate_video_submits_polls_and_downloads(
    workspace, monkeypatch
):
    import json as json_module

    calls: dict = {"polls": 0}

    async def fake_post_json(context, path, payload):
        calls["path"] = path
        calls["payload"] = payload
        return {
            "id": "job-1",
            "polling_url": "https://openrouter.ai/api/v1/videos/job-1",
        }

    states = [
        {"status": "in_progress"},
        {
            "status": "completed",
            "id": "job-1",
            "unsigned_urls": [
                "https://openrouter.ai/api/v1/videos/job-1/content"
            ],
            "usage": {"cost": 0.05},
        },
    ]

    async def fake_get_json(context, url):
        calls["poll_url"] = url
        calls["polls"] += 1
        return states.pop(0)

    async def fake_get_bytes(context, url):
        calls["download_url"] = url
        return b"fake-video-bytes"

    gate = os.path.join(workspace, "frame.png")
    with open(gate, "wb") as file:
        file.write(b"png-bytes")
    monkeypatch.setattr(tools_module, "_post_json", fake_post_json)
    monkeypatch.setattr(tools_module, "_get_json", fake_get_json)
    monkeypatch.setattr(tools_module, "_get_bytes", fake_get_bytes)
    monkeypatch.setattr(tools_module, "_VIDEO_POLL_INTERVAL", 0.0)
    tool = tools_module._build_video(_media_context(workspace))
    result = json_module.loads(
        await tool.function(
            prompt="waves",
            first_frame_image="frame.png",
            duration=5,
            resolution="720p",
        )
    )
    assert result["path"] == "video.mp4"
    assert result["job_id"] == "job-1"
    assert result["cost"] == 0.05
    with open(os.path.join(workspace, "video.mp4"), "rb") as file:
        assert file.read() == b"fake-video-bytes"
    assert calls["path"] == "/videos"
    assert calls["polls"] == 2
    payload = calls["payload"]
    assert payload["prompt"] == "waves"
    assert payload["duration"] == 5
    assert payload["resolution"] == "720p"
    assert payload["frame_images"][0]["frame_type"] == "first_frame"
    assert payload["frame_images"][0]["type"] == "image_url"


async def test_generate_video_rejects_empty_request(workspace):
    tool = tools_module._build_video(_media_context(workspace))
    with pytest.raises(ModelRetry):
        await tool.function()


def test_checked_download_url_rejects_other_origins():
    context = _media_context_for_check()
    with pytest.raises(ModelRetry):
        tools_module._checked_download_url(
            context, "https://evil.example.com/videos/job-1/content"
        )
    ok = "https://openrouter.ai/api/v1/videos/job-1/content"
    assert tools_module._checked_download_url(context, ok) == ok


def _media_context_for_check() -> tools_module.ToolContext:
    return tools_module.ToolContext(
        api_base="https://openrouter.ai/api/v1",
        api_key="test-key",  # pragma: allowlist secret
    )


# -- stored tool selection ------------------------------------------------


def test_parse_stored_tools():
    assert parse_stored_tools(None) == {}
    assert parse_stored_tools("nope") == {}
    assert parse_stored_tools({"time": 1, "image_gen": 0}) == {
        "time": True,
        "image_gen": False,
    }


def test_parse_stored_skills():
    # No stored selection means every discovered skill is still offered.
    assert parse_stored_skills(None) is None
    assert parse_stored_skills({"nope": True}) is None
    assert parse_stored_skills(
        [" code-review ", "code-review", "", "docs"]
    ) == ["code-review", "docs"]
    assert parse_stored_skills("code-review, docs") == [
        "code-review",
        "docs",
    ]


def test_conversation_config_keeps_skill_selection():
    assert ConversationConfig(id="x").skills is None
    config = ConversationConfig(id="x", skills=["code-review", "gone"])
    assert config.skills == ["code-review", "gone"]
    assert config.skills is not None
    assert "gone" in config.skills


def test_request_data_stores_skill_checkboxes():
    raw = ConversationType()._request_data(
        {"data": {"id": "x", "skills": ["gone"]}},
        {"skills__code-review": "on", "skills__gone": "on"},
    )
    assert raw["skills"] == ["code-review", "gone"]
    # Unchecking every skill stores an explicit empty selection.
    assert ConversationType()._request_data({}, {})["skills"] == []


def test_conversation_config_tolerates_unknown_tools():
    config = ConversationConfig(
        id="x", tools={"time": False, "some_future_tool": True}
    )
    assert config.tools == {"time": False, "some_future_tool": True}


def test_request_data_merges_tool_checkboxes():
    raw = ConversationType()._request_data(
        {"data": {"id": "x", "tools": {"some_future_tool": True}}},
        {"tools__time": "on"},
    )
    assert raw["tools"]["time"] is True
    # A known tool that was not checked is stored as explicitly off.
    assert raw["tools"]["code_mode"] is False
    # An unknown name already stored is preserved.
    assert raw["tools"]["some_future_tool"] is True


# -- agent id and workspace resolution ------------------------------------


def test_parse_agent_id_accepts_safe_ids():
    assert parse_agent_id(None) == ""
    assert parse_agent_id("") == ""
    assert parse_agent_id("   ") == ""
    # Surrounding whitespace is trimmed, the rest is kept verbatim.
    assert parse_agent_id(" my-agent_1.2 ") == "my-agent_1.2"


@pytest.mark.parametrize(
    "value",
    ["bad id", "a/b", "a\\b", "a:b", ".", "..", "...", "x" * 129],
)
def test_parse_agent_id_rejects_bad_ids(value):
    with pytest.raises(ValueError):
        parse_agent_id(value)


def test_resolve_workspace_empty_disables_it():
    assert resolve_workspace("folder", "aiAgent", "") == ""
    assert resolve_workspace("folder", "aiAgent", None) == ""
    assert resolve_workspace("folder", "aiAgent", "   ") == ""


def test_resolve_workspace_absolute_is_used_as_given():
    expected = os.path.realpath("/srv/data")
    assert resolve_workspace("folder", "aiAgent", "/srv/data") == expected


def test_resolve_workspace_relative_lands_in_the_resource_folder():
    base = filename_for_file_resource("folder", "aiAgent")
    expected = os.path.realpath(os.path.join(base, "notes"))
    assert resolve_workspace("folder", "aiAgent", "notes") == expected
    # The default "." is the resource's own file data folder.
    assert resolve_workspace("folder", "aiAgent", ".") == os.path.realpath(base)


def test_config_resolves_the_workspace_against_the_resource_folder():
    data = {"data": {"id": "x", "workspace": "notes"}}
    config = ConversationType()._config("folder", "aiAgent", data)
    base = filename_for_file_resource("folder", "aiAgent")
    assert config.workspace == os.path.realpath(os.path.join(base, "notes"))


def test_request_data_honours_a_free_agent_id():
    raw = ConversationType()._request_data(
        {}, {"id": "reviewer", "name": "Reviewer"}
    )
    assert raw["id"] == "reviewer"


def test_request_data_generates_an_id_when_invalid():
    raw = ConversationType()._request_data({}, {"id": "not a valid id"})
    assert raw["id"] != "not a valid id"
    # A generated id is a bare uuid4 hex string.
    assert len(raw["id"]) == 32


def test_request_data_keeps_the_existing_id_on_update():
    existing = {"data": {"id": "keep-me"}}
    raw = ConversationType()._request_data(existing, {"id": "different"})
    assert raw["id"] == "keep-me"


# -- message replay -------------------------------------------------------


def _unit_conversation(**kwargs) -> registry.Conversation:
    config = ConversationConfig(id="unit", model="chat", **kwargs)
    return registry.Conversation(config, None)


def test_to_model_messages_maps_roles():
    history = [
        ChatEntry(
            id="1",
            timestamp=1.0,
            thread="t",
            message=ChatMessage(role="user", content="hi"),
        ),
        ChatEntry(
            id="2",
            timestamp=2.0,
            thread="t",
            message=ChatMessage(
                role="assistant", content="hello", reasoning="why"
            ),
        ),
    ]
    messages = agent_module.to_model_messages(history)
    assert isinstance(messages[0], ModelRequest)
    assert isinstance(messages[0].parts[0], UserPromptPart)
    assert messages[0].parts[0].content == "hi"
    assert isinstance(messages[1], ModelResponse)
    # Reasoning is kept on disk but is never replayed to the provider.
    assert [type(part) for part in messages[1].parts] == [TextPart]
    assert messages[1].parts[0].content == "hello"


def test_to_model_messages_replays_tool_results():
    call = ToolCall(id="call_1", name="lookup", arguments='{"key": "a"}')
    history = [
        ChatEntry(
            id="1",
            timestamp=1.0,
            thread="t",
            message=ChatMessage(role="user", content="look it up"),
        ),
        ChatEntry(
            id="2",
            timestamp=2.0,
            thread="t",
            message=ChatMessage(
                role="assistant", content="", tool_calls=[call]
            ),
        ),
        ActionEntry(
            id="3",
            timestamp=3.0,
            thread="t",
            name="lookup",
            tool_call_id="call_1",
            status="ok",
            result="42",
        ),
    ]
    messages = agent_module.to_model_messages(history)
    assert [type(message) for message in messages] == [
        ModelRequest,
        ModelResponse,
        ModelRequest,
    ]
    call_part = messages[1].parts[0]
    assert isinstance(call_part, ToolCallPart)
    assert call_part.tool_name == "lookup"
    assert call_part.args == '{"key": "a"}'
    result_part = messages[2].parts[0]
    assert isinstance(result_part, ToolReturnPart)
    assert result_part.tool_name == "lookup"
    assert result_part.tool_call_id == "call_1"
    assert result_part.content == "42"
    assert result_part.outcome == "success"


def test_to_model_messages_marks_failed_tools():
    call = ToolCall(id="call_2", name="lookup", arguments="{}")
    history = [
        ChatEntry(
            id="1",
            timestamp=1.0,
            thread="t",
            message=ChatMessage(
                role="assistant", content="", tool_calls=[call]
            ),
        ),
        ActionEntry(
            id="2",
            timestamp=2.0,
            thread="t",
            name="lookup",
            tool_call_id="call_2",
            status="error",
            result="boom",
        ),
    ]
    messages = agent_module.to_model_messages(history)
    result_part = messages[1].parts[0]
    assert isinstance(result_part, ToolReturnPart)
    assert result_part.outcome == "failed"


def test_build_agent_without_api_key_raises():
    with pytest.raises(agent_module.MissingApiKeyError):
        agent_module.build_agent(
            model_id="chat",
            api_base="http://x/v1",
            api_key="",  # pragma: allowlist secret
        )


def test_workspace_context_capabilities_include_skills_and_agents_md():
    capabilities = agent_module.workspace_context_capabilities()
    names = {type(capability).__name__ for capability in capabilities}
    assert names == {"Skills", "RepoContext"}
    skills_capability = next(
        capability
        for capability in capabilities
        if type(capability).__name__ == "Skills"
    )
    # No stored selection still means every discovered skill is offered.
    assert skills_capability.include is None


def test_workspace_context_capabilities_select_named_skills():
    capabilities = agent_module.workspace_context_capabilities(
        ["code-review", "gone"]
    )
    skills_capability = next(
        capability
        for capability in capabilities
        if type(capability).__name__ == "Skills"
    )
    assert skills_capability.include == frozenset({"code-review", "gone"})
    # A name with no matching skill must not fail the run.
    assert skills_capability.unknown_names == "skip"


async def test_load_skills_discovers_names_and_descriptions(workspace):
    for name, description in (
        ("alpha", "Alpha does things"),
        ("beta", "Beta does other things"),
    ):
        directory = os.path.join(workspace, ".agents", "skills", name)
        os.makedirs(directory)
        with open(os.path.join(directory, "SKILL.md"), "w") as handle:
            handle.write(
                f"---\nname: {name}\ndescription: {description}\n---\nBody\n"
            )
    found = await skills_module.load_skills(workspace)
    assert [(skill.name, skill.description) for skill in found] == [
        ("alpha", "Alpha does things"),
        ("beta", "Beta does other things"),
    ]


def test_discover_skills_ignores_a_missing_workspace():
    assert skills_module.discover_skills("") == []
    assert skills_module.discover_skills("/no/such/workspace") == []


def _skill_dialog(monkeypatch, found, current):
    """A dialog holding the skill checkboxes for one stored selection."""
    monkeypatch.setattr(
        resource_module, "discover_skills", lambda _workspace: found
    )
    monkeypatch.setattr(
        dialogs.SimpleDialog, "is_disabled_by_default", lambda self: False
    )
    d = dialogs.SimpleDialog("Skills")
    ConversationType()._add_skill_checkboxes(d, "/workspace", current)
    return d


def test_skill_checkboxes_show_names_and_descriptions(monkeypatch):
    found = [
        skills_module.SkillInfo("alpha", "Alpha does things"),
        skills_module.SkillInfo("beta", "Beta does other things"),
    ]
    # With no stored selection every discovered skill is checked.
    d = _skill_dialog(monkeypatch, found, None)
    titles = [title for title, _markup in d.items]
    assert "alpha — Alpha does things" in titles
    assert "beta — Beta does other things" in titles
    assert set(d.default_return_value) == {"skills__alpha", "skills__beta"}


def test_skill_checkboxes_show_missing_names(monkeypatch):
    found = [skills_module.SkillInfo("alpha", "Alpha does things")]
    d = _skill_dialog(monkeypatch, found, ["alpha", "gone"])
    titles = [title for title, _markup in d.items]
    assert "gone — missing (not found in the workspace)" in titles
    # The found skill stays checked, the missing one is still offered so
    # unchecking it removes the stale name.
    assert set(d.default_return_value) == {
        "skills__alpha",
        "skills__gone",
    }
    # A discovered skill outside the stored selection is left unchecked.
    d = _skill_dialog(monkeypatch, found, ["gone"])
    assert d.default_return_value == {"skills__gone": ""}


def test_build_agent_creates_a_missing_workspace_folder(workspace):
    target = os.path.join(workspace, "nested", "deep")
    assert not os.path.exists(target)
    agent_module.build_agent(
        model_id="openai/gpt-4o",
        api_base="http://x/v1",
        api_key="test-key",  # pragma: allowlist secret
        workspace=target,
    )
    assert os.path.isdir(target)


def _capability_names(agent) -> set[str]:
    return {type(cap).__name__ for cap in agent.root_capability.capabilities}


def test_build_agent_with_a_workspace_gets_file_tools(workspace):
    agent = agent_module.build_agent(
        model_id="openai/gpt-4o",
        api_base="http://x/v1",
        api_key="test-key",  # pragma: allowlist secret
        workspace=workspace,
    )
    names = _capability_names(agent)
    # The file tools plus the workspace's own context sources.
    assert {"FileSystem", "Skills", "RepoContext"} <= names


def test_build_agent_without_a_workspace_has_no_file_tools():
    agent = agent_module.build_agent(
        model_id="openai/gpt-4o",
        api_base="http://x/v1",
        api_key="test-key",  # pragma: allowlist secret
        workspace="",
    )
    names = _capability_names(agent)
    assert "FileSystem" not in names
    assert "Skills" not in names
    assert "RepoContext" not in names


async def test_build_agent_loads_only_the_root_agents_md(ai_mock, workspace):
    with open(os.path.join(workspace, "AGENTS.md"), "w") as handle:
        handle.write("ROOT-AGENTS-MARKER")
    nested = os.path.join(workspace, "sub")
    os.makedirs(nested)
    with open(os.path.join(nested, "AGENTS.md"), "w") as handle:
        handle.write("NESTED-AGENTS-MARKER")

    agent = agent_module.build_agent(
        model_id=ai.resolve_model("chat"),
        api_base=ai.get_api_base(),
        api_key=ai.get_api_key(),
        workspace=workspace,
    )

    async def handler(ctx, events):
        async for _event in events:
            pass

    await agent.run("hello", event_stream_handler=handler)

    system = " ".join(
        str(message.get("content") or "")
        for message in ai_mock.last_request["messages"]
        if message.get("role") == "system"
    )
    assert "ROOT-AGENTS-MARKER" in system
    # Only the workspace root is read, never a nested file.
    assert "NESTED-AGENTS-MARKER" not in system


# -- registry -------------------------------------------------------------


def test_registry_load_unload_delete(ai_mock):
    conversation_id = uuid.uuid4().hex
    config = ConversationConfig(
        id=conversation_id, title="Unit", model="chat", persistent=True
    )
    registry.register_config(config)
    assert registry.get_config(conversation_id) is not None

    conversation = registry.get_conversation(conversation_id)
    assert conversation.id == conversation_id
    assert conversation.status == "idle"
    # Nothing should have touched the API just by loading.
    assert ai_mock.request_count == 0

    assert registry.peek_conversation(conversation_id) is conversation
    registry.unload(conversation_id)
    assert registry.peek_conversation(conversation_id) is None

    registry.delete_conversation(conversation_id)
    assert registry.get_config(conversation_id) is None
    assert not os.path.exists(os.path.join(CONV_DIR, conversation_id))


def test_config_reloads_from_disk(ai_mock):
    """A config written to disk can be reloaded after being forgotten."""
    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(id=conversation_id, title="Persisted", model="code")
    )
    registry.unregister_config(conversation_id)
    # The config is dropped from memory but reloads from its disk file.
    reloaded = registry.get_config(conversation_id)
    assert reloaded is not None
    assert reloaded.model == "code"
    assert reloaded.title == "Persisted"
    registry.delete_conversation(conversation_id)
    assert registry.get_config(conversation_id) is None


# -- the agentic loop -----------------------------------------------------


async def test_send_echoes_and_records_usage(ai_mock):
    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(id=conversation_id, model="chat")
    )
    conversation = registry.get_conversation(conversation_id)
    thread = conversation.create_thread("Chat")
    # Loading a conversation and creating a thread touches nothing.
    assert ai_mock.request_count == 0

    await conversation.send(thread.slug, "hello world")
    await _wait_for(
        lambda: _assistant_messages(conversation.storage(), thread.slug)
    )

    assert ai_mock.request_count >= 1
    assistant = _assistant_messages(conversation.storage(), thread.slug)[0]
    assert assistant.message.content == "Echo: hello world"
    assert assistant.usage is not None
    assert assistant.usage.total_tokens > 0
    assert conversation.status == "idle"

    registry.delete_conversation(conversation_id)


async def test_tool_call_is_logged(ai_mock):
    def echo(value: str) -> str:
        return "got:" + value

    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(
            id=conversation_id, model="chat", tools={"code_mode": False}
        )
    )
    _register_tool(conversation_id, echo, "test_echo")
    conversation = registry.get_conversation(conversation_id)
    thread = conversation.create_thread("Chat")

    await conversation.send(thread.slug, '[[tool:test_echo {"value": "hi"}]]')

    def actions_ready():
        return any(
            isinstance(entry, ActionEntry)
            for entry in conversation.storage().read(thread.slug)
        )

    def replies_ready():
        return (
            len(_assistant_messages(conversation.storage(), thread.slug)) >= 2
        )

    await _wait_for(actions_ready)
    await _wait_for(replies_ready)

    actions = [
        entry
        for entry in conversation.storage().read(thread.slug)
        if isinstance(entry, ActionEntry)
    ]
    assert len(actions) == 1
    assert actions[0].name == "test_echo"
    assert actions[0].arguments == {"value": "hi"}
    assert actions[0].status == "ok"
    assert actions[0].result == "got:hi"

    assistant = _assistant_messages(conversation.storage(), thread.slug)
    assert assistant[-1].message.content == "Echo: got:hi"

    registry.delete_conversation(conversation_id)


async def test_two_threads_are_both_processed(ai_mock):
    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(id=conversation_id, model="chat")
    )
    conversation = registry.get_conversation(conversation_id)
    first = conversation.create_thread("First")
    second = conversation.create_thread("Second")

    await conversation.send(first.slug, "alpha")
    await conversation.send(second.slug, "beta")

    await _wait_for(
        lambda: _assistant_messages(conversation.storage(), first.slug)
        and _assistant_messages(conversation.storage(), second.slug)
    )
    first_reply = _assistant_messages(conversation.storage(), first.slug)
    second_reply = _assistant_messages(conversation.storage(), second.slug)
    assert first_reply[0].message.content == "Echo: alpha"
    assert second_reply[0].message.content == "Echo: beta"
    registry.delete_conversation(conversation_id)


async def test_empty_and_unknown_threads_are_rejected(ai_mock):
    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(id=conversation_id, model="chat")
    )
    conversation = registry.get_conversation(conversation_id)
    thread = conversation.create_thread("Chat")

    with pytest.raises(ValueError):
        await conversation.send(thread.slug, "   ")
    with pytest.raises(KeyError):
        await conversation.send("does-not-exist", "hi")
    registry.delete_conversation(conversation_id)


async def test_maybe_unload_drops_idle_conversation(ai_mock):
    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(id=conversation_id, model="chat")
    )
    conversation = registry.get_conversation(conversation_id)
    assert registry.peek_conversation(conversation_id) is conversation
    conversation.maybe_unload()
    if ai.unload_when_idle():
        assert registry.peek_conversation(conversation_id) is None
    registry.delete_conversation(conversation_id)


# -- per user behaviour ---------------------------------------------------


async def test_users_do_not_share_threads(ai_mock):
    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(id=conversation_id, model="chat")
    )
    conversation = registry.get_conversation(conversation_id)

    alice = conversation.create_thread("Alice Chat", user="alice")
    bob = conversation.create_thread("Bob Chat", user="bob")
    assert alice.slug == "alice-chat"
    assert bob.slug == "bob-chat"

    assert [t.slug for t in conversation.list_threads("alice")] == [
        "alice-chat"
    ]
    assert [t.slug for t in conversation.list_threads("bob")] == ["bob-chat"]
    # Web users never see, or write to, the internal namespace.
    assert conversation.list_threads() == []
    with pytest.raises(KeyError):
        conversation.get_entries(alice.slug, user="bob")
    with pytest.raises(KeyError):
        await conversation.send(alice.slug, "sneaky", user="bob")

    await conversation.send(
        alice.slug, "hello alice", author="alice", user="alice"
    )
    await _wait_for(
        lambda: _assistant_messages(conversation.storage("alice"), alice.slug)
    )
    assert conversation.storage("alice").list_threads()[0].message_count == 2
    assert conversation.storage("bob").list_threads()[0].message_count == 0

    # The talking user is recorded on their own message.
    entries = conversation.get_entries(alice.slug, user="alice")
    user_messages = [
        e
        for e in entries
        if e["type"] == "message" and e["message"]["role"] == "user"
    ]
    assert user_messages[0]["author"] == "alice"

    registry.delete_conversation(conversation_id)


def test_listeners_are_scoped_to_users():
    conversation = _unit_conversation()
    events: dict[str, list[dict]] = {"alice": [], "bob": []}

    def alice_event(event: dict) -> None:
        events["alice"].append(event)

    def bob_event(event: dict) -> None:
        events["bob"].append(event)

    conversation.add_listener("alice", alice_event)
    conversation.add_listener("bob", bob_event)

    conversation.create_thread("Chat", user="alice")
    assert len(events["alice"]) == 1
    assert events["bob"] == []

    # Status changes are broadcasts, they reach every user.
    conversation._set_status("thinking")
    assert len(events["bob"]) == 1
    assert len(events["alice"]) == 2

    # Removing a listener stops further deliveries to that user.
    conversation.remove_listener("alice", alice_event)
    conversation.create_thread("Second", user="alice")
    assert len(events["alice"]) == 2


async def test_multi_turn_replays_history(ai_mock):
    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(id=conversation_id, model="chat")
    )
    conversation = registry.get_conversation(conversation_id)
    thread = conversation.create_thread("Chat")

    await conversation.send(thread.slug, "first")
    await _wait_for(
        lambda: len(_assistant_messages(conversation.storage(), thread.slug))
        == 1
    )

    await conversation.send(thread.slug, "second")
    await _wait_for(
        lambda: len(_assistant_messages(conversation.storage(), thread.slug))
        == 2
    )

    request = ai_mock.last_request
    assert request is not None
    replay = _wire_messages(request)
    assert [m["role"] for m in replay] == ["user", "assistant", "user"]
    assert replay[0]["content"] == "first"
    assert replay[1]["content"] == "Echo: first"
    assert replay[2]["content"] == "second"

    registry.delete_conversation(conversation_id)


async def test_tool_result_is_replayed_to_provider(ai_mock):
    def echo(value: str) -> str:
        return "got:" + value

    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(
            id=conversation_id, model="chat", tools={"code_mode": False}
        )
    )
    _register_tool(conversation_id, echo, "replay_echo")
    conversation = registry.get_conversation(conversation_id)
    thread = conversation.create_thread("Chat")

    await conversation.send(thread.slug, '[[tool:replay_echo {"value": "hi"}]]')
    await _wait_for(
        lambda: len(_assistant_messages(conversation.storage(), thread.slug))
        >= 2
    )

    # The second request of the run has to carry the assistant tool call
    # and its matching tool result, otherwise the provider would reject a
    # later turn.
    request = ai_mock.last_request
    assert request is not None
    replay = _wire_messages(request)
    assert [m["role"] for m in replay] == ["user", "assistant", "tool"]
    call = replay[1]["tool_calls"][0]
    assert call["function"]["name"] == "replay_echo"
    assert replay[2]["tool_call_id"] == call["id"]
    assert replay[2]["content"] == "got:hi"

    registry.delete_conversation(conversation_id)


def test_delete_conversation_removes_every_users_history(ai_mock):
    conversation_id = uuid.uuid4().hex
    registry.register_config(
        ConversationConfig(id=conversation_id, model="chat")
    )
    conversation = registry.get_conversation(conversation_id)
    conversation.create_thread("Chat", user="alice")
    conversation.create_thread("Chat", user="bob")
    directory = os.path.join(CONV_DIR, conversation_id)
    assert os.path.isdir(os.path.join(directory, "alice"))
    assert os.path.isdir(os.path.join(directory, "bob"))

    registry.delete_conversation(conversation_id)
    assert not os.path.exists(directory)
    assert registry.get_config(conversation_id) is None


# -- workspace conversations ----------------------------------------------


def test_workspace_conversation_id_encodes_the_whole_path():
    conversation_id = plugin.workspace_conversation_id("/srv/site")
    assert conversation_id == "admin.%2Fsrv%2Fsite"
    assert conversation_id.startswith(plugin.WORKSPACE_ID_PREFIX)
    assert "/" not in conversation_id
    # The same folder always maps to the same id.
    assert conversation_id == plugin.workspace_conversation_id("/srv/site")
    # The id travels in URLs as an opaque token, so quoting it once more
    # and unquoting must land back on the very same id.
    assert unquote(quote(conversation_id, safe="")) == conversation_id


@pytest.fixture
def workspace():
    """A throwaway server folder under the /dev/shm test sandbox."""
    path = tempfile.mkdtemp(dir="/dev/shm/kaithem_tests")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


async def test_workspace_route_rejects_guests(workspace):
    from kaithem.src import quart_app

    client = quart_app.app.test_client(use_cookies=True)
    response = await client.get(
        "/conversations", query_string={"workspace": workspace}
    )
    assert response.status_code == 403


async def test_workspace_route_requires_a_folder(ai_mock):
    client = await make_client()
    missing = "/dev/shm/kaithem_tests/this-folder-does-not-exist"
    response = await client.get(
        "/conversations", query_string={"workspace": missing}
    )
    assert response.status_code == 400


async def test_workspace_route_creates_the_conversation(ai_mock, workspace):
    client = await make_client()
    response = await client.get(
        "/conversations", query_string={"workspace": workspace}
    )
    assert response.status_code == 302
    path = os.path.realpath(workspace)
    conversation_id = plugin.workspace_conversation_id(path)
    try:
        config = registry.get_config(conversation_id)
        assert config is not None
        assert config.workspace == path
        assert config.permissions == ["system_admin"]
        # The auto-created admin conversation gets the central tool set.
        assert set(config.tools) == set(tools_module.ADMIN_WORKSPACE_TOOLS)
        assert all(config.tools.values())
        # The redirect points the chat page at the auto-created id.
        assert quote(conversation_id, safe="") in response.headers["location"]
        # Asking again reuses the same conversation.
        again = await client.get(
            "/conversations", query_string={"workspace": workspace}
        )
        assert again.status_code == 302
        assert registry.get_config(conversation_id) is config
    finally:
        registry.delete_conversation(conversation_id)


# -- ephemeral agent queries ----------------------------------------------


def _register_agent(conversation_id: str, **kwargs) -> None:
    registry.register_config(
        ConversationConfig(id=conversation_id, model="chat", **kwargs)
    )


def test_agent_query_runs_synchronously_and_persists_nothing(ai_mock):
    conversation_id = uuid.uuid4().hex
    _register_agent(conversation_id)
    try:
        output = ai.agent_query(conversation_id, "hello world")
        assert output == "Echo: hello world"
        # The ephemeral call builds no live conversation and writes no
        # history, even though the resource is persistent.
        assert registry.peek_conversation(conversation_id) is None
        storage = ConversationStorage(CONV_DIR, conversation_id)
        assert storage.list_threads() == []
        assert not os.path.isdir(storage.directory)
    finally:
        registry.delete_conversation(conversation_id)


def test_agent_query_supports_structured_output(ai_mock):
    class Answer(BaseModel):
        answer: str

    conversation_id = uuid.uuid4().hex
    _register_agent(conversation_id)
    try:
        output = ai.agent_query(
            conversation_id,
            '[[tool:final_result {"answer": "42"}]]',
            output_type=Answer,
        )
        assert isinstance(output, Answer)
        assert output.answer == "42"
    finally:
        registry.delete_conversation(conversation_id)


def test_agent_query_reports_through_the_callback(ai_mock):
    conversation_id = uuid.uuid4().hex
    _register_agent(conversation_id)
    done = threading.Event()
    box: dict = {}

    def callback(output, info):
        box["output"] = output
        box["info"] = info
        done.set()

    try:
        assert ai.agent_query(conversation_id, "hi", callback=callback) is None
        assert done.wait(10)
        assert box["output"] == "Echo: hi"
        info = box["info"]
        assert info.agent_id == conversation_id
        assert info.error is None
        assert info.usage is not None
        assert info.usage.total_tokens > 0
    finally:
        registry.delete_conversation(conversation_id)


def test_agent_query_reports_errors_through_the_callback(ai_mock):
    done = threading.Event()
    box: dict = {}

    def callback(output, info):
        box["output"] = output
        box["info"] = info
        done.set()

    ai.agent_query("no-such-agent", "hi", callback=callback)
    assert done.wait(10)
    assert box["output"] is None
    assert box["info"].error is not None


def test_agent_query_unknown_agent_raises(ai_mock):
    with pytest.raises(KeyError):
        ai.agent_query("no-such-agent", "hi")


def test_agent_query_is_exposed_on_the_public_api():
    from kaithem.api import ai as public_ai
    from kaithem.src.plugins.CorePluginPydanticConversation import agent_api

    # The facade lives in the public module and defers to the plugin.
    assert public_ai.agent_query.__module__ == public_ai.__name__
    assert public_ai.AgentRunInfo is agent_api.AgentRunInfo
