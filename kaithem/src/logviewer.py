# SPDX-License-Identifier: GPL-3.0-or-later


import io
import logging
import time
from collections import deque
from typing import override

from scullery import ratelimits, workers

from . import pages, quart_app, widgets

syslogwidget = widgets.ScrollingWindow(2500)
syslogwidget.require("view_admin_info")

buffer = deque(maxlen=1000)

ratelimiter = ratelimits.RateLimiter(1, 240)

recent: list[str] = []


def expect_log(text: str):
    """Used for unit test purposes."""
    global recent
    start = time.time()
    while time.time() - start < 5:
        for i in recent:
            if text in i:
                return

    raise RuntimeError("Expected log not found: " + text)


def _strip_ansi_colour(text: str):
    """Strip ANSI colour sequences from a string.

    Args:
        text (str): Text string to be stripped.

    Returns:
        iter[str]: A generator for each returned character. Note,
        this will include newline characters.

    """
    buff = io.StringIO(text)
    while b := buff.read(1):
        if b == "\x1b":
            while (b := buff.read(1)) != "m":
                continue
        else:
            yield b


def strip_ansi_colour(text: str) -> str:
    return "".join(_strip_ansi_colour(text))


def f():
    global recent
    record: logging.LogRecord = buffer.popleft()
    t = strip_ansi_colour(handler.format(record))
    if record.levelname in ["ERROR", "CRITICAL"]:
        syslogwidget.write('<pre class="danger">' + t + "</pre>")
    elif record.levelname in ["WARNING"]:
        syslogwidget.write('<pre class="danger">' + t + "</pre>")
    elif record.name == "system.notifications.important":
        syslogwidget.write('<pre class="highlight">' + t + "</pre>")
    else:
        syslogwidget.write("<pre>" + t + "</pre>")

    recent.append(t)
    recent = recent[-32:]


class WebHandler(logging.Handler):
    @override
    def emit(self, record: logging.LogRecord):
        if ratelimiter.limit():
            if len(buffer) > 1024:
                buffer.popleft()
            buffer.append(record)
            workers.do(f)
        else:
            print("Web log window rate limit exceeded, dropping")


handler = WebHandler()
handler.setLevel(logging.INFO)
# Share logconfig's formatter when available so web rendering matches the
# console exactly (single traceback, structlog fields rendered once).
try:
    from . import logconfig

    handler.setFormatter(logconfig.shared_formatter)
except Exception:
    pass
rootlogger = logging.getLogger()
rootlogger.addHandler(handler)


@quart_app.app.route("/syslog")
def logindex():
    try:
        pages.require("view_admin_info")
    except PermissionError:
        return pages.loginredirect(pages.geturl())
    return pages.get_template("syslog/index.html").render()
