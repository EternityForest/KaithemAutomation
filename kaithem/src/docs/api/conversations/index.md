# kaithem.api.conversations

Public API for Pydantic agentic conversations.

Conversations are provided by the `CorePluginPydanticConversation`
plugin.  This module is a thin, stable facade so other plugins and user
code can create conversations, attach tools, and reach an existing
conversation without importing plugin internals:

```default
from kaithem.api import conversations

config = conversations.ConversationConfig(
    id="reviewer", model="chat", workspace="/srv/site"
)
conversations.register_config(config)
conversations.register_capabilities("reviewer", [my_toolset])
conversation = conversations.get_conversation("reviewer")
```

A conversation with a `workspace` gets the file system harness pointed
at that folder, so the model can read and edit files there.  Extra tools
and capabilities are attached with [`register_capabilities()`](#kaithem.api.conversations.register_capabilities).  They
are live objects, so they are kept out of the config, which is written to
disk.

Imports of the plugin happen lazily inside the functions so that this
module can be imported even if the plugin is not present.

Conversation threads are namespaced per user.  Every listing and sending
method takes an optional `user` argument that defaults to
`DEFAULT_USER` (`__system__`), so programmatic callers keep a
private namespace while the web UI passes the authenticated user.

## Functions

| [`register_capabilities`](#kaithem.api.conversations.register_capabilities)(→ None)   | Attach live pydantic-ai tools/capabilities to a conversation.   |
|---------------------------------------------------------------------------------------|-----------------------------------------------------------------|
| [`get_capabilities`](#kaithem.api.conversations.get_capabilities)(→ list[Any])        | The capabilities currently attached to a conversation.          |
| [`clear_capabilities`](#kaithem.api.conversations.clear_capabilities)(→ None)         | Forget any capabilities attached to a conversation.             |
| [`register_config`](#kaithem.api.conversations.register_config)(→ None)               | Register a conversation config, making it reachable by id.      |
| [`unregister_config`](#kaithem.api.conversations.unregister_config)(→ None)           |                                                                 |
| [`get_config`](#kaithem.api.conversations.get_config)(...)                            |                                                                 |
| [`get_conversation`](#kaithem.api.conversations.get_conversation)(...)                |                                                                 |
| [`peek_conversation`](#kaithem.api.conversations.peek_conversation)(...)              |                                                                 |
| [`unload`](#kaithem.api.conversations.unload)(→ None)                                 |                                                                 |
| [`delete_conversation`](#kaithem.api.conversations.delete_conversation)(→ None)       |                                                                 |
| [`list_configs`](#kaithem.api.conversations.list_configs)(...)                        |                                                                 |

## Module Contents

### kaithem.api.conversations.register_capabilities(conversation_id: str, capabilities: collections.abc.Sequence[Any]) → None

Attach live pydantic-ai tools/capabilities to a conversation.

They are used by every later run of the conversation until replaced.
Pass an empty sequence to clear them.

### kaithem.api.conversations.get_capabilities(conversation_id: str) → list[Any]

The capabilities currently attached to a conversation.

### kaithem.api.conversations.clear_capabilities(conversation_id: str) → None

Forget any capabilities attached to a conversation.

### kaithem.api.conversations.register_config(config: [kaithem.src.plugins.CorePluginPydanticConversation.models.ConversationConfig](../../src/plugins/CorePluginPydanticConversation/models/index.md#kaithem.src.plugins.CorePluginPydanticConversation.models.ConversationConfig)) → None

Register a conversation config, making it reachable by id.

### kaithem.api.conversations.unregister_config(conversation_id: str) → None

### kaithem.api.conversations.get_config(conversation_id: str) → [kaithem.src.plugins.CorePluginPydanticConversation.models.ConversationConfig](../../src/plugins/CorePluginPydanticConversation/models/index.md#kaithem.src.plugins.CorePluginPydanticConversation.models.ConversationConfig) | None

### kaithem.api.conversations.get_conversation(conversation_id: str) → [kaithem.src.plugins.CorePluginPydanticConversation.conversation.Conversation](../../src/plugins/CorePluginPydanticConversation/conversation/index.md#kaithem.src.plugins.CorePluginPydanticConversation.conversation.Conversation)

### kaithem.api.conversations.peek_conversation(conversation_id: str) → [kaithem.src.plugins.CorePluginPydanticConversation.conversation.Conversation](../../src/plugins/CorePluginPydanticConversation/conversation/index.md#kaithem.src.plugins.CorePluginPydanticConversation.conversation.Conversation) | None

### kaithem.api.conversations.unload(conversation_id: str) → None

### kaithem.api.conversations.delete_conversation(conversation_id: str) → None

### kaithem.api.conversations.list_configs() → list[[kaithem.src.plugins.CorePluginPydanticConversation.models.ConversationConfig](../../src/plugins/CorePluginPydanticConversation/models/index.md#kaithem.src.plugins.CorePluginPydanticConversation.models.ConversationConfig)]
