from typing import ParamSpec, TypeVar

from quart import Quart, ResponseReturnValue

P = ParamSpec("P")
R = TypeVar("R", bound=ResponseReturnValue)

app = Quart(__name__)


def _get_base_domain(hostname: str) -> str:
    """Extract the base domain (e.g. 'sub.example.com' -> 'example.com')."""
    if not hostname:
        return ""
    host = hostname.split(":")[0].lower()
    parts = host.split(".")
    # Use `tldextract` instead for multi-part TLDs like .co.uk.
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host
