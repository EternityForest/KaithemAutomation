# SPDX-License-Identifier: GPL-3.0-or-later

import importlib
import importlib.machinery
import importlib.util
import logging
import os
import sys
import threading
import time
import traceback

import structlog

from kaithem.src.print_thread_tracebacks import watchdog

from . import directories, messagebus, pathsetup

logger = structlog.get_logger(__name__)
logger.setLevel(logging.INFO)

plugins = {}
evs: list[threading.Event] = []

# Plugins that import each other (TextEditor -> LanguageServers ->
# PydanticConversation -> openai/pydantic_ai). Importing them in parallel
# threads serializes on the import lock anyway, but under coverage the
# queue blows the watchdog. Load this chain first, sequentially, then fan
# out the rest (already-imported modules return instantly).
PRIORITY_PLUGINS = (
    "kaithem.src.plugins.CorePluginPydanticConversation",
    "kaithem.src.plugins.CorePluginLanguageServers",
    "kaithem.src.plugins.CorePluginTextEditor",
)


def import_one(m: str):
    """Import a single plugin in the calling thread (with watchdog)."""
    wdt_evt = threading.Event()
    watchdog(wdt_evt, f"Timed out importing {m}", timeout=90)
    try:
        t = time.monotonic()
        plugins[m] = importlib.import_module(m)
        logger.info(
            f"Loaded {m} in {round((time.monotonic() - t) * 1000, 2)}ms"
        )
        wdt_evt.set()
    except Exception:
        logger.exception(f"Error loading plugin {m}")
        messagebus.post_message(
            "/system/notifications/errors",
            f"Error loading plugin {m}\n" + traceback.format_exc(),
        )


def import_in_thread(m: str | importlib.machinery.ModuleSpec):
    e = threading.Event()
    e.set()
    evs.append(e)

    def f():
        wdt_evt = threading.Event()
        # Parallel imports serialize on the import lock when plugins import
        # each other; allow well past the default so slow/cold-cache loads
        # under coverage don't trip the warning (or the hard exit).
        watchdog(wdt_evt, f"Timed out importing {m}", timeout=90)

        try:
            t = time.monotonic()

            if isinstance(m, str):
                plugins[m] = importlib.import_module(m)
                foo = plugins[m]

            else:
                # creates a new module based on spec
                foo = importlib.util.module_from_spec(m)

                # executes the module in its own namespace
                # when a module is imported or reloaded.
                assert m.loader
                m.loader.exec_module(foo)
                plugins[m.name] = foo

            evs.remove(e)

            logger.info(
                f"Loaded {m} in {round((time.monotonic() - t) * 1000, 2)}ms"
            )
            wdt_evt.set()

        except Exception:
            logger.exception("Error loading plugin {m}")
            messagebus.post_message(
                "/system/notifications/errors",
                "Error loading plugin {m}\n" + traceback.format_exc(),
            )
        e.clear()

    threading.Thread(
        target=f, daemon=True, name=f"nostartstoplog.importer.{m}"
    ).start()


def load_plugins():
    try:
        available = []
        for i in os.listdir(pathsetup.startupPluginsPath):
            if ("." not in i or i.endswith(".py")) and "__" not in i:
                # Very important to use the full name, not just add it to path,
                # or it would not know that it was the same module we might
                # import elsewhere
                available.append("kaithem.src.plugins." + i)

        # Heavy cross-importing chain first, in this thread: parallel
        # importer threads would just queue on its import lock.
        for name in PRIORITY_PLUGINS:
            if name in available:
                available.remove(name)
                import_one(name)

        for name in available:
            import_in_thread(name)

        # Search every module on the import path
        for i in sys.path:
            if not os.path.isdir(i):
                continue

            for j in os.listdir(i):
                if j.startswith("kaithem_plugin_"):
                    try:
                        # Might just be dist info stuff
                        import_in_thread(j.split("-")[0].split(".")[0])
                    except Exception:
                        messagebus.post_message(
                            "/system/notifications/errors",
                            f"Error loading plugin: {j}",
                        )
                        logger.exception("Error loading plugin " + j)

        # core before user plugins
        for i in range(240000):
            time.sleep(0.001)
            all_true = True
            try:
                for i in evs:
                    if i.is_set():
                        all_true = False
            except Exception:
                pass

            if all_true:
                break

    except Exception:
        messagebus.post_message(
            "/system/notifications/errors", "Error loading plugins"
        )
        logger.exception("Error loading plugins")


def load_user_plugins():
    try:
        usr = os.path.join(directories.vardir, "plugins")
        try:
            os.makedirs(usr, exist_ok=True)
        except Exception:  # pragma: no-cover - vardir not writable yet
            pass

        if os.path.isdir(usr):
            for i in os.listdir(usr):
                if "." not in i and "__" not in i:
                    p = os.path.join(usr, i)
                    try:
                        spec = importlib.util.spec_from_file_location(
                            f"kaithem_usr_plugins.{i}",
                            os.path.join(p, "__init__.py"),
                            submodule_search_locations=[p],
                        )
                        assert spec
                        import_in_thread(spec)
                    except Exception:
                        logger.exception("Error in user plugin")

        for i in range(240000):
            time.sleep(0.001)
            all_true = True
            try:
                for i in evs:
                    if i.is_set():
                        all_true = False
            except Exception:
                pass

            if all_true:
                return

    except Exception:
        messagebus.post_message(
            "/system/notifications/errors", "Error loading plugins"
        )
        logger.exception("Error loading plugins")
