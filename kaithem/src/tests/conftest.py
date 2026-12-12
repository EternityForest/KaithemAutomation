# NOTICE
# This file is full of awful hacks to deal with things that should be more modular
# And testable and not need so much context.

# It starts the whole app, pointed at a ram sandbox, to run things.

import os
import sys
import threading
import time
import weakref

import pytest

print("Conftest.py", sys.argv)


# conftest.py
def pytest_collection_modifyitems(items):
    """Modifies test items in place to ensure test modules run in a given order."""
    MODULE_ORDER = ["kaithem.src.tests.test_run_last"]
    module_mapping = {item: item.module.__name__ for item in items}

    sorted_items = items.copy()
    # Iteratively move tests of each module to the end of the test queue
    for module in MODULE_ORDER:
        sorted_items = [
            it for it in sorted_items if module_mapping[it] != module
        ] + [it for it in sorted_items if module_mapping[it] == module]
    items[:] = sorted_items


@pytest.fixture(scope="session", autouse=True)
def cleanup(request):
    def remove_test_dir():
        # TODO what is keeping it running?
        # List all non daemon threads and what they are doing

        print("Test finished, listing remaining threads")
        frames = sys._current_frames()
        for thread in threading.enumerate():
            if not thread.daemon:
                print(thread, thread.is_alive(), thread.name)
                if thread.ident:
                    try:
                        print(thread.name, frames[thread.ident])
                    except KeyError:
                        pass

        from kaithem.api import lifespan

        lifespan.shutdown_now()
        time.sleep(0.5)

    request.addfinalizer(remove_test_dir)


if "--collect-only" not in sys.argv:  # pragma: no cover
    import builtins
    import os

    import kaithem
    import kaithem.src.config
    from kaithem.src.fsutil import clear_dir_keep_mounts

    # Clear the vardir but keep bind mounted caches such as the web
    # resource cache, so they persist between test runs.
    clear_dir_keep_mounts("/dev/shm/kaithem_tests")

    os.makedirs("/dev/shm/kaithem_tests/plugins/Test")

    old_open = open

    def open2(path, mode="r", *args, **kwargs):
        if not (str(path).startswith("/dev/shm/")) and not path == "/dev/null":
            if "w" in mode or "a" in mode:
                if "__pycache__" not in str(path):
                    if ".cache/" not in str(path) and not path.startswith(
                        "/run/"
                    ):
                        raise RuntimeError(
                            "Unit testing is not allowed to write outside of /dev/shm: "
                            + str(path)
                        )

        x = old_open(path, mode, *args, **kwargs)

        def f():
            if x.closed:
                return
            print(f"************Unclosed file: {path} {mode}")

        weakref.finalize(x, f)

        return x

    builtins.open = open2

    cfg = {
        "ssl_dir": "/dev/shm/kaithem_tests/ssl",
        "site_data_dir": "/dev/shm/kaithem_tests",
        # Set a fixed default location so no lookup is needed
        "location": "0.123,0.345",
        "log_format": "normal",
        "local_access_only": True,
    }

    pp = """
import os

import kaithem.api.chandler as chandlerapi


class FooCommand(chandlerapi.StatelessFunction):
    doc="test"
    args=[{"name": "x", "type": "str", "default": ""}]

    def call(self, x: str):
        "This docstring shows up in the logic editor"
        # Trigger an event in every group
        chandlerapi.trigger_event(x)

        # Jump to any cue that has the shortcut
        chandlerapi.shortcut(x)
        return True

chandlerapi.add_command("foo_command", FooCommand)
    """

    pt = """
{% extends "pagetemplate.j2.html" %}

{% block title %}Title Here{% endblock %}

{% block body %}
<main>
    <section class="window paper">
        <h2>Path</h2>

        {% for i in path %}
        <p>{{i}}</p>
        {% endfor %}

        <h2>URL Params</h2>
        <p>{{kw}}</p>

    </section>
</main>
{% endblock %}
"""

    with open("/dev/shm/kaithem_tests/plugins/Test/__init__.py", "w") as f:
        f.write(pp)

    with open("/dev/shm/kaithem_tests/plugins/Test/template.html", "w") as f:
        f.write(pt)

    kaithem.initialize_app(cfg)
    # This causes problems if imported before the app is initialized
    from kaithem.src import auth  # noqa

    auth.add_user("admin", "test-admin-password")
    auth.add_user_to_group("admin", "Administrators")

    # TODO Sound can't be imported before config init, eventually
    # A refactor should fix that
    import kaithem.src.sound  # noqa
    import kaithem.src.webapproot

    kaithem.src.sound.select_backend("test")

    def f():
        kaithem.src.webapproot.startServer(False)

    t = threading.Thread(target=f)
    t.daemon = True
    t.start()
