# kaithem.api.api_keys

Public API for ephemeral, in-memory API keys.

An ephemeral API key is a random secret that authenticates a caller as a
user for as long as the key’s [`EphemeralApiKey`](#kaithem.api.api_keys.EphemeralApiKey) object stays alive.
Unlike a login token it is never written to disk, so it disappears when the
process restarts or the object is dropped.

They are meant for container apps and other internal services that must
talk to Kaithem without holding a real user’s token:

```default
from kaithem.api import api_keys

credentials = api_keys.add_ephemeral_api_key("myapp")
# Callers present credentials.key in the x-kaithem-api-key header.
...
credentials.remove()
```

Recognizing that header is the job of the `CorePluginApiKeys` auth hook;
this module only owns the key registry and the stable public functions.

## Attributes

| [`logger`](#kaithem.api.api_keys.logger)                 |    |
|----------------------------------------------------------|----|
| [`API_KEY_HEADER`](#kaithem.api.api_keys.API_KEY_HEADER) |    |

## Classes

| [`EphemeralApiKey`](#kaithem.api.api_keys.EphemeralApiKey)   | A random, in-memory API key that authenticates as a user.   |
|--------------------------------------------------------------|-------------------------------------------------------------|

## Functions

| [`add_ephemeral_api_key`](#kaithem.api.api_keys.add_ephemeral_api_key)(→ EphemeralApiKey)   | Create a new random ephemeral API key authenticating as `username`.   |
|---------------------------------------------------------------------------------------------|-----------------------------------------------------------------------|
| [`resolve_api_key`](#kaithem.api.api_keys.resolve_api_key)(→ str | None)                    | Return the username that `key` authenticates as, or `None`.           |
| [`username_from_headers`](#kaithem.api.api_keys.username_from_headers)(→ str | None)        | Return the username authenticated by an ephemeral key in `headers`.   |

## Module Contents

### kaithem.api.api_keys.logger

### kaithem.api.api_keys.API_KEY_HEADER *= 'x-kaithem-api-key'*

### *class* kaithem.api.api_keys.EphemeralApiKey(username: str)

A random, in-memory API key that authenticates as a user.

The key stays valid until [`remove()`](#kaithem.api.api_keys.EphemeralApiKey.remove) is called or the object is
garbage collected.  Keep a reference to the object for as long as the
key should work.

#### username *: str*

#### key *: str*

#### \_\_del_\_() → None

#### remove() → None

Invalidate the key.  Safe to call more than once.

### kaithem.api.api_keys.add_ephemeral_api_key(username: str) → [EphemeralApiKey](#kaithem.api.api_keys.EphemeralApiKey)

Create a new random ephemeral API key authenticating as `username`.

Callers must keep a reference to the returned object for as long as the
key should remain valid, and call [`EphemeralApiKey.remove()`](#kaithem.api.api_keys.EphemeralApiKey.remove) when
they are done with it.

### kaithem.api.api_keys.resolve_api_key(key: str) → str | None

Return the username that `key` authenticates as, or `None`.

Low level helper used by the authentication hook; most callers should
not need it.

### kaithem.api.api_keys.username_from_headers(headers: collections.abc.Mapping[str, str]) → str | None

Return the username authenticated by an ephemeral key in `headers`.

Header name matching is case insensitive.  Returns `None` if there is
no key, or if the key is unknown or has expired.
