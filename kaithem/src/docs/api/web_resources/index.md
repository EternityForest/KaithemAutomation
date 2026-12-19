# kaithem.api.web_resources

API for fetching and caching
immutable web resources (AI models, fonts, etc.).

Resources are downloaded once and shared across modules via hard links,
with automatic fallback to copies on cross-device boundaries.

Usage:

```default
from kaithem.api import web_resources

# By URL
path = await web_resources.get_web_resource(
    "https://example.com/font.ttf", cache_refresh=86400
)

# Named resource for a specific module
path = await web_resources.get_web_resource(
    "https://example.com/model.bin",
    name="models/my-model.bin",
    module="my-module"
)

# Unpack an archive (zip or tar.bz2)
path = await web_resources.get_web_resource(
    "https://example.com/model.tar.bz2",
    name="sherpa-onnx-models/model",
    unzip=True,
    module="stt"
)
```

## Attributes

| [`logger`](#kaithem.api.web_resources.logger)                                     |    |
|-----------------------------------------------------------------------------------|----|
| [`COMPLETE_MARKER`](#kaithem.api.web_resources.COMPLETE_MARKER)                   |    |
| [`MANIFEST_VERSION`](#kaithem.api.web_resources.MANIFEST_VERSION)                 |    |
| [`MAX_CONCURRENT_DOWNLOADS`](#kaithem.api.web_resources.MAX_CONCURRENT_DOWNLOADS) |    |

## Classes

| [`FetchedResource`](#kaithem.api.web_resources.FetchedResource)       | Result of a URL-type fetch, ready to install.       |
|-----------------------------------------------------------------------|-----------------------------------------------------|
| [`WebResourceUrlType`](#kaithem.api.web_resources.WebResourceUrlType) | Backend for one family of web resource URL schemes. |

## Functions

| [`register_url_type`](#kaithem.api.web_resources.register_url_type)(→ None)   | Register a URL-type backend for all of its schemes.   |
|-------------------------------------------------------------------------------|-------------------------------------------------------|
| [`get_web_resource`](#kaithem.api.web_resources.get_web_resource)(→ str)      | Fetch and cache an immutable web resource.            |

## Module Contents

### kaithem.api.web_resources.logger

### kaithem.api.web_resources.COMPLETE_MARKER *= '.web_resource_complete'*

### kaithem.api.web_resources.MANIFEST_VERSION *= 1*

### kaithem.api.web_resources.MAX_CONCURRENT_DOWNLOADS *= 3*

### *class* kaithem.api.web_resources.FetchedResource

Result of a URL-type fetch, ready to install.

#### path *: str*

#### is_tree *: bool*

#### archive_type *: str | None* *= None*

#### content_root *: str | None* *= None*

### *class* kaithem.api.web_resources.WebResourceUrlType

Backend for one family of web resource URL schemes.

#### schemes *: tuple[str, Ellipsis]* *= ()*

#### *abstractmethod* global_cache_root(url: str) → str

Absolute root directory of the per-scheme global cache.

#### *abstractmethod* global_relative_path(url: str) → str

Path of the resource relative to the global cache root.

#### *abstractmethod* module_relative_path(url: str) → str

Path of the resource relative to a module’s file data root.

#### cache_folder_name(url: str) → str

Name of the staging cache folder used for fetches.

#### is_tree_resource(url: str, unzip: bool) → bool

Whether this URL yields a directory tree rather than a file.

#### result_path(installed_root: str, url: str) → str

Map the installed tree root to the path returned to the caller.

#### *abstractmethod* fetch(url: str, cache_folder_name: str, staging_dir: str, unzip: bool = False) → [FetchedResource](#kaithem.api.web_resources.FetchedResource)

* **Async:**

Fetch into `staging_dir/cache_folder_name`.

#### *async* needs_refresh(path: str, url: str, cache_refresh: float | None) → bool

Return True when an existing cached copy should be replaced.

### kaithem.api.web_resources.register_url_type(url_type: [WebResourceUrlType](#kaithem.api.web_resources.WebResourceUrlType)) → None

Register a URL-type backend for all of its schemes.

### *async* kaithem.api.web_resources.get_web_resource(web_url: str | None = None, name: str | None = None, module: str | None = None, global_name: str | None = None, absolute_path: str | None = None, cache_refresh: float | None = None, unzip: bool = False, ensure_also_at_global: bool = False) → str

Fetch and cache an immutable web resource.

Returns the resolved local path. Files are downloaded once and
installed into all requested targets via hard links with copy
fallback. Trees get a completion marker so partial extractions are
never reused. URL scheme backends derive global and module cache
locations and fetch into a staging tree. When
`ensure_also_at_global` is true, the scheme’s global cache target is
installed in addition to the primary in-module target.
