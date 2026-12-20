# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import sys

import structlog
import structlog.dev
import structlog.processors
import structlog.stdlib

from . import journald_logging

# --- structlog -> stdlib bridge (Option A) ---------------------------------
# structlog renders nothing itself; every record (structlog or plain
# stdlib) flows through stdlib handlers. Each handler shares one
# ProcessorFormatter, whose final processor is the dev console renderer.
# Tracebacks are rendered exactly once by the renderer; the formatter
# strips exc_info from its internal record copy so stdlib never appends
# a second copy. The console handler below is the *only* stdout handler;
# nothing else may call logging.basicConfig().

_console_renderer = structlog.dev.ConsoleRenderer(
    exception_formatter=structlog.dev.plain_traceback
)

# Prepares foreign (plain stdlib) records for the renderer.
_foreign_pre_chain = [
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.TimeStamper(fmt="iso", utc=False),
]

shared_formatter = structlog.stdlib.ProcessorFormatter(
    processor=_console_renderer,
    foreign_pre_chain=_foreign_pre_chain,
)

# Journald MESSAGE fields must be plain text: same rendering, no colour.
_plain_renderer = structlog.dev.ConsoleRenderer(
    colors=False, exception_formatter=structlog.dev.plain_traceback
)
journald_formatter = structlog.stdlib.ProcessorFormatter(
    processor=_plain_renderer,
    foreign_pre_chain=_foreign_pre_chain,
)

structlog.configure(
    processors=[
        structlog.stdlib.filter_by_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso", utc=False),
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.format_exc_info,
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ],
    wrapper_class=structlog.stdlib.BoundLogger,
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=False,
)

root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)

# The single console handler. Replaces any handler a library may have
# installed before this module ran (basicConfig and friends).
for _existing in list(root_logger.handlers):
    root_logger.removeHandler(_existing)

console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(shared_formatter)
root_logger.addHandler(console_handler)

# Optional structured journald sink (KAITHEM_LOG_JOURNALD_SOCKET). Additive:
# console and web handlers stay active alongside it.
_journald_handler = journald_logging.make_journald_handler(journald_formatter)
if _journald_handler is not None:
    root_logger.addHandler(_journald_handler)

# --- Per-logger level tweaks -------------------------------------------------
# Make this not spew debug logs, I'm pretty sure that lib is well tested and
# Reliable and we don't need to know about every request.
logging.getLogger("urllib3.connectionpool").setLevel(logging.INFO)
logging.getLogger("transitions.core").setLevel(logging.WARNING)
logging.getLogger("PIL.Image").setLevel(logging.WARNING)
logging.getLogger("system").setLevel(logging.INFO)
logging.getLogger("aioesphomeapi.connection").setLevel(logging.WARNING)
logging.getLogger("aioesphomeapi._frame_helper").setLevel(logging.WARNING)
logging.getLogger("aioesphomeapi.reconnect_logic").setLevel(logging.WARNING)
logging.getLogger("PIL.PngImagePlugin").setLevel(logging.WARNING)
logging.getLogger("peewee").setLevel(logging.WARNING)
logging.getLogger("vignette").setLevel(logging.ERROR)
logging.getLogger("aioesphomeapi.host_resolver").setLevel(logging.WARNING)
logging.getLogger("apprise").setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# Suppress low level from these outrageously chatty things
excludeDebug = {
    "zeep.xsd.schema": 1,
    "zeep.wsdl.wsdl": 1,
    "zeep.xsd.visitor": 1,
    "zeep.transports": 1,
    "mpv-jsonipc": 1,
}

for i in excludeDebug:
    logging.getLogger(i).setLevel(logging.INFO)
