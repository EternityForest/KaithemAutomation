# kaithem.api.ai

Public API for the server level AI provider settings.

Plugins read the configured API key, base URL, storage folder, and model
tags through here rather than poking at internals:

```default
from kaithem.api import ai

ai.get_api_key()
ai.resolve_model("chat")  # -> "google/gemini-3.1-flash-lite"
```

The same module also exposes one shot agent queries.  [`agent_query()`](#kaithem.api.ai.agent_query)
asks a configured `conversation` resource one question on a throwaway
agent, with none of the chat history:

```default
from kaithem.api import ai

answer = ai.agent_query("reviewer", "Summarize the changelog")
ai.agent_query("reviewer", "Draft a reply", callback=on_reply)
```

`agent_query` is provided by the `CorePluginPydanticConversation`
plugin and imported lazily, so this module still imports when the plugin
is absent.

[`agent_session()`](#kaithem.api.ai.agent_session) is the multi-turn sibling: it returns an ephemeral
session whose context persists across `ask` calls until `reset`:

```default
session = ai.agent_session("assistant")
session.ask("Remember the number 7")
session.ask("What number?")
```

## Attributes

| [`DEFAULTS`](#kaithem.api.ai.DEFAULTS)           |    |
|--------------------------------------------------|----|
| [`DESCRIPTIONS`](#kaithem.api.ai.DESCRIPTIONS)   |    |
| [`LABELS`](#kaithem.api.ai.LABELS)               |    |
| [`MODEL_TAGS`](#kaithem.api.ai.MODEL_TAGS)       |    |
| [`SERVICE_TIERS`](#kaithem.api.ai.SERVICE_TIERS) |    |

## Functions

| [`get_api_base`](#kaithem.api.ai.get_api_base)(→ str)                   | OpenRouter base URL without a trailing slash.                        |
|-------------------------------------------------------------------------|----------------------------------------------------------------------|
| [`get_api_key`](#kaithem.api.ai.get_api_key)(→ str)                     |                                                                      |
| [`get_conversations_dir`](#kaithem.api.ai.get_conversations_dir)(→ str) |                                                                      |
| [`get_service_tier`](#kaithem.api.ai.get_service_tier)(→ str)           | The configured OpenRouter service tier, falling back to the default. |
| [`get_value`](#kaithem.api.ai.get_value)(→ str)                         | Return the effective value of an AI setting.                         |
| [`resolve_model`](#kaithem.api.ai.resolve_model)(→ str)                 | Turn a model tag into a concrete model id.                           |
| [`set_value`](#kaithem.api.ai.set_value)(→ None)                        | Persist an AI setting and publish it immediately.                    |
| [`unload_when_idle`](#kaithem.api.ai.unload_when_idle)(→ bool)          |                                                                      |
| [`agent_query`](#kaithem.api.ai.agent_query)(→ Any)                     | Ask a configured agent one question, with no persisted history.      |
| [`agent_session`](#kaithem.api.ai.agent_session)(→ Any)                 | Open an ephemeral, multi-turn session against a configured agent.    |

## Module Contents

### kaithem.api.ai.DEFAULTS *: dict[str, str]*

### kaithem.api.ai.DESCRIPTIONS *: dict[str, str]*

### kaithem.api.ai.LABELS *: dict[str, str]*

### kaithem.api.ai.MODEL_TAGS *: dict[str, str]*

### kaithem.api.ai.SERVICE_TIERS *: tuple[str, Ellipsis]* *= ('auto', 'default', 'flex', 'priority')*

### kaithem.api.ai.get_api_base() → str

OpenRouter base URL without a trailing slash.

### kaithem.api.ai.get_api_key() → str

### kaithem.api.ai.get_conversations_dir() → str

### kaithem.api.ai.get_service_tier() → str

The configured OpenRouter service tier, falling back to the default.

An invalid or empty value falls back to the default rather than being
sent to the provider, which would reject the request.

### kaithem.api.ai.get_value(key: str) → str

Return the effective value of an AI setting.

### kaithem.api.ai.resolve_model(name: str) → str

Turn a model tag into a concrete model id.

A name that matches a tag (“code”, “chat”) resolves through the matching
setting.  Anything else is treated as a literal model id.  An empty name
falls back to the chat model.

### kaithem.api.ai.set_value(key: str, value: str) → None

Persist an AI setting and publish it immediately.

### kaithem.api.ai.unload_when_idle() → bool

### kaithem.api.ai.agent_query(agent_id: str, prompt: str, output_type: Any = None, callback: collections.abc.Callable[[Any, [kaithem.src.plugins.CorePluginPydanticConversation.agent_api.AgentRunInfo](../../src/plugins/CorePluginPydanticConversation/agent_api/index.md#kaithem.src.plugins.CorePluginPydanticConversation.agent_api.AgentRunInfo)], None] | None = None) → Any

Ask a configured agent one question, with no persisted history.

`agent_id` names a `conversation` resource.  The query runs on an
ephemeral agent built from that resource’s settings and writes
nothing to disk.  `output_type` accepts anything pydantic-ai does.
With no `callback` it runs synchronously and returns the output;
with one it runs in the background and calls
`callback(output, AgentRunInfo)`.

### kaithem.api.ai.agent_session(agent_id: str, output_type: Any = None, output_tokens: int = 240) → Any

Open an ephemeral, multi-turn session against a configured agent.

`agent_id` names a `conversation` resource.  The returned session
keeps its conversation context between `ask` calls, unlike
[`agent_query()`](#kaithem.api.ai.agent_query), and writes nothing to disk.  `output_tokens`
caps the tokens generated per turn.
