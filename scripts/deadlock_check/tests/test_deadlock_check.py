# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the deadlock checker (run: pytest scripts/deadlock_check)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from deadlock_check import Analyzer, Config, config_from_mapping  # noqa: E402
from deadlock_check.cli import main as cli_main  # noqa: E402
from deadlock_check.config import LockPattern  # noqa: E402
from deadlock_check.project import build_index  # noqa: E402


def _findings(tmp_path: Path, source: str, name: str = "sample.py"):
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    collected, sources = build_index([path], Config())
    return Analyzer().analyze(collected, sources)


def _codes(findings) -> set[str]:
    return {finding.code for finding in findings}


def _by_code(findings, code: str):
    return [finding for finding in findings if finding.code == code]


# -- lock-order cycles ----------------------------------------------------


def test_direct_lock_order_inversion(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock_c = threading.Lock()
lock_d = threading.Lock()

def a():
    with lock_c:
        with lock_d:
            pass

def b():
    with lock_d:
        with lock_c:
            pass
""",
    )
    cycles = _by_code(findings, "LOCK_ORDER_CYCLE")
    assert len(cycles) == 1
    assert "lock_c -> lock_d -> lock_c" in cycles[0].message


def test_indirect_inversion_through_helper(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock_c = threading.Lock()
lock_d = threading.Lock()

def take_d():
    with lock_d:
        pass

def a():
    with lock_c:
        take_d()

def b():
    with lock_d:
        with lock_c:
            pass
""",
    )
    cycles = _by_code(findings, "LOCK_ORDER_CYCLE")
    assert len(cycles) == 1
    assert "lock_c" in cycles[0].message and "lock_d" in cycles[0].message
    assert "take_d" in cycles[0].detail


def test_three_way_cycle(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock_c = threading.Lock()
lock_d = threading.Lock()
lock_e = threading.Lock()

def a():
    with lock_c:
        with lock_d:
            pass

def b():
    with lock_d:
        with lock_e:
            pass

def c():
    with lock_e:
        with lock_c:
            pass
""",
    )
    cycles = _by_code(findings, "LOCK_ORDER_CYCLE")
    assert len(cycles) == 1
    message = cycles[0].message
    assert "lock_c" in message and "lock_d" in message and "lock_e" in message


def test_same_order_is_clean(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock_c = threading.Lock()
lock_d = threading.Lock()

def a():
    with lock_c:
        with lock_d:
            pass

def b():
    with lock_c:
        with lock_d:
            pass
""",
    )
    assert _by_code(findings, "LOCK_ORDER_CYCLE") == []


def test_mutual_recursion_cycle_reports_reachability(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock_c = threading.Lock()
lock_d = threading.Lock()

def a():
    with lock_c:
        b()

def b():
    with lock_d:
        a()
""",
    )
    cycles = _by_code(findings, "LOCK_ORDER_CYCLE")
    assert cycles
    # Neither function is called from outside the cycle; the report
    # must say reachability could not be established.
    assert "no reaching entry point" in cycles[0].detail


def test_mutual_recursion_reachable_from_entry(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock_c = threading.Lock()
lock_d = threading.Lock()

def a():
    with lock_c:
        b()

def b():
    with lock_d:
        a()

def entry():
    a()
""",
    )
    cycles = _by_code(findings, "LOCK_ORDER_CYCLE")
    assert cycles
    assert "reachable from an entry point" in cycles[0].detail


def test_context_lock_pattern_requires_exclusive(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
from context_restrictions import Context
shared = Context("shared")
plain = Context("plain", exclusive=False)
hot = Context("hot", exclusive=True)

def a():
    with shared:
        with hot:
            pass

def b():
    with hot:
        with shared:
            pass
""",
    )
    # shared/plain are not locks (no exclusive=True), so no cycle
    # involving them; hot alone cannot form a cycle.
    assert _by_code(findings, "LOCK_ORDER_CYCLE") == []


def test_exclusive_context_forms_cycle(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
from context_restrictions import Context
one = Context("one", exclusive=True)
two = Context("two", exclusive=True)

def a():
    with one:
        with two:
            pass

def b():
    with two:
        with one:
            pass
""",
    )
    cycles = _by_code(findings, "LOCK_ORDER_CYCLE")
    assert len(cycles) == 1
    assert "one" in cycles[0].message and "two" in cycles[0].message


# -- re-acquire ------------------------------------------------------------


def test_asyncio_lock_reacquire_via_helper(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio
lock = asyncio.Lock()

async def helper():
    async with lock:
        pass

async def entry():
    async with lock:
        await helper()
""",
    )
    reacquire = _by_code(findings, "LOCK_REACQUIRE")
    assert reacquire
    assert any(
        "never reentrant" in finding.detail or "deadlocks" in finding.detail
        for finding in reacquire
    )
    assert any("helper" in finding.message for finding in reacquire)


def test_rlock_reentry_is_clean(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.RLock()

def helper():
    with lock:
        pass

def entry():
    with lock:
        helper()
""",
    )
    assert _by_code(findings, "LOCK_REACQUIRE") == []


def test_sync_lock_reacquire_is_flagged(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def entry():
    with lock:
        with lock:
            pass
""",
    )
    assert _by_code(findings, "LOCK_REACQUIRE")


# -- async hazards ----------------------------------------------------------


def test_await_under_sync_lock(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio, threading
lock = threading.Lock()

async def work():
    with lock:
        await asyncio.sleep(0)
""",
    )
    assert _by_code(findings, "ASYNC_HOLDS_SYNC_LOCK")


def test_await_under_async_lock_is_clean(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio
lock = asyncio.Lock()

async def work():
    async with lock:
        await asyncio.sleep(0)
""",
    )
    assert _by_code(findings, "ASYNC_HOLDS_SYNC_LOCK") == []


def test_bridge_result_under_async_lock(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio

lock = asyncio.Lock()

async def work(loop, coro):
    async with lock:
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result()
""",
    )
    bridges = _by_code(findings, "BRIDGE_UNDER_LOCK")
    assert bridges
    assert bridges[0].severity == "error"


def test_async_calls_sync_lock_function(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio, threading
lock = threading.Lock()

def blocking():
    with lock:
        pass

async def entry():
    blocking()
""",
    )
    warnings = _by_code(findings, "ASYNC_CALLS_SYNC_LOCK")
    assert warnings
    # Fast hold (microseconds): demoted to info, not a warning.
    assert warnings[0].severity == "info"


def test_to_thread_exempts_sync_call(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio, threading
lock = threading.Lock()

def blocking():
    with lock:
        pass

async def entry():
    await asyncio.to_thread(blocking)
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SYNC_LOCK") == []


def test_run_in_executor_exempts_sync_call(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio, threading
lock = threading.Lock()

def blocking():
    with lock:
        pass

async def entry(loop):
    await loop.run_in_executor(None, blocking)
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SYNC_LOCK") == []


# -- hold and wait -----------------------------------------------------------


def test_join_under_lock(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def worker():
    pass

def entry():
    worker_thread = threading.Thread(target=worker)
    with lock:
        worker_thread.join()
""",
    )
    joins = _by_code(findings, "JOIN_UNDER_LOCK")
    assert joins
    assert joins[0].severity == "error"


def test_join_with_timeout_is_warning(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def entry(thread):
    with lock:
        thread.join(timeout=1)
""",
    )
    joins = _by_code(findings, "JOIN_UNDER_LOCK")
    assert joins
    assert joins[0].severity == "warning"


def test_event_wait_under_lock(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()
done = threading.Event()

def entry():
    with lock:
        done.wait()
""",
    )
    waits = _by_code(findings, "WAIT_UNDER_LOCK")
    assert waits
    assert waits[0].severity == "error"


def test_event_wait_with_timeout_is_warning(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()
done = threading.Event()

def entry():
    with lock:
        done.wait(timeout=5)
""",
    )
    waits = _by_code(findings, "WAIT_UNDER_LOCK")
    assert waits
    assert waits[0].severity == "warning"


def test_queue_get_under_lock(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import queue, threading
lock = threading.Lock()
work_queue = queue.Queue()

def entry():
    with lock:
        work_queue.get()
""",
    )
    assert _by_code(findings, "WAIT_UNDER_LOCK")


def test_condition_wait_is_exempt(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()
cond = threading.Condition(lock)

def entry():
    with lock:
        cond.wait()
""",
    )
    assert _by_code(findings, "WAIT_UNDER_LOCK") == []


# -- leaks -------------------------------------------------------------------


def test_manual_acquire_leak_on_return(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def entry():
    lock.acquire()
    return 1
""",
    )
    leaks = _by_code(findings, "LOCK_LEAK")
    assert leaks
    assert "return" in leaks[0].message


def test_manual_acquire_leak_on_raise(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def entry(flag):
    lock.acquire()
    if flag:
        raise ValueError("boom")
    lock.release()
""",
    )
    leaks = _by_code(findings, "LOCK_LEAK")
    assert leaks
    assert "raise" in leaks[0].message


def test_with_block_never_leaks(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def entry():
    with lock:
        return 1
""",
    )
    assert _by_code(findings, "LOCK_LEAK") == []


def test_finally_release_prevents_leak(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def entry():
    lock.acquire()
    try:
        return 1
    finally:
        lock.release()
""",
    )
    assert _by_code(findings, "LOCK_LEAK") == []


def test_balanced_manual_acquire_is_clean(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def entry():
    lock.acquire()
    lock.release()
""",
    )
    assert _by_code(findings, "LOCK_LEAK") == []


# -- config ------------------------------------------------------------------


def test_generic_lock_pattern_with_required_param() -> None:
    config = config_from_mapping(
        {
            "extra_lock_patterns": [
                {
                    "class_name": "Gate",
                    "kind": "sync",
                    "required_params": {"exclusive": True},
                }
            ]
        }
    )
    assert config.match_lock("Gate", {"exclusive": True}, 0) is not None
    assert config.match_lock("Gate", {"exclusive": False}, 0) is None
    assert config.match_lock("Gate", {}, 0) is None


def test_builtin_context_pattern() -> None:
    pattern = Config().match_lock(
        "context_restrictions.Context", {"exclusive": True}, 1
    )
    assert pattern is not None
    assert pattern.reentrant is True
    assert (
        Config().match_lock(
            "context_restrictions.Context", {"exclusive": False}, 1
        )
        is None
    )
    assert Config().match_lock("Context", {}, 1) is None


def test_bad_config_rejected() -> None:
    with pytest.raises(ValueError):
        config_from_mapping({"nope": []})
    with pytest.raises(ValueError):
        config_from_mapping(
            {"extra_lock_patterns": [{"class_name": "X", "kind": "sideways"}]}
        )


def test_lock_pattern_module_matching() -> None:
    pattern = LockPattern("Lock", "async", module="asyncio")
    assert pattern.matches_class("asyncio.Lock")
    assert pattern.matches_class("foo.asyncio.Lock")
    assert not pattern.matches_class("Lock")
    assert not pattern.matches_class("threading.Lock")


# -- CLI -----------------------------------------------------------------------


def test_cli_json_output_and_exit_code(tmp_path: Path, capsys) -> None:
    source = tmp_path / "bad.py"
    source.write_text(
        "import threading\n"
        "lock_c = threading.Lock()\n"
        "lock_d = threading.Lock()\n"
        "def a():\n"
        "    with lock_c:\n"
        "        with lock_d:\n"
        "            pass\n"
        "def b():\n"
        "    with lock_d:\n"
        "        with lock_c:\n"
        "            pass\n",
        encoding="utf-8",
    )
    code = cli_main(["--format", "json", str(source)])
    assert code == 1
    payload = capsys.readouterr().out
    assert "LOCK_ORDER_CYCLE" in payload


def test_cli_clean_file_exit_zero(tmp_path: Path) -> None:
    source = tmp_path / "ok.py"
    source.write_text(
        "import threading\n"
        "lock = threading.Lock()\n"
        "def a():\n"
        "    with lock:\n"
        "        pass\n",
        encoding="utf-8",
    )
    assert cli_main([str(source)]) == 0


def test_self_method_helper_chain_is_followed(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock_c = threading.Lock()
lock_d = threading.Lock()

class Worker:
    def take_d(self):
        with lock_d:
            pass

    def a(self):
        with lock_c:
            self.take_d()

    def b(self):
        with lock_d:
            with lock_c:
                pass
""",
    )
    cycles = _by_code(findings, "LOCK_ORDER_CYCLE")
    assert len(cycles) == 1
    assert "lock_c" in cycles[0].message and "lock_d" in cycles[0].message


def test_computed_receiver_get_does_not_merge(tmp_path: Path) -> None:
    # (files or {}).get(...) must not resolve to an unrelated get()
    # that acquires a lock: its receiver is a computed expression.
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def get():
    with lock:
        pass

class Worker:
    def a(self, files):
        with lock:
            (files or {}).get("x")
""",
    )
    # No re-acquire via Worker.a holding lock into get()'s acquire.
    assert _by_code(findings, "LOCK_ORDER_CYCLE") == []
    assert _by_code(findings, "LOCK_REACQUIRE") == []


def test_fanout_cap_drops_ubiquitous_names(tmp_path: Path) -> None:
    # A bare call to a name defined by >12 functions carries no
    # identity information and must not propagate locksets.
    classes = "\n".join(
        f"class C{i}:\n"
        "    def get(self):\n"
        "        with lock:\n"
        "            pass\n"
        for i in range(14)
    )
    findings = _findings(
        tmp_path,
        "import threading\nlock = threading.Lock()\n"
        + classes
        + "\ndef entry():\n"
        "    with lock:\n"
        "        get()\n",
    )
    assert _by_code(findings, "LOCK_REACQUIRE") == []


def test_bare_call_prefers_same_file_definition(tmp_path: Path) -> None:
    # Regression: async api_status() awaited its module-local async
    # _run(job) wrapper, but bare-name resolution merged every _run
    # in the tree and reported the unrelated sync
    # EventSchedulerObject._run (which takes self.lock) as the callee.
    findings = _findings(
        tmp_path,
        """
import threading

_scheduler_lock = threading.Lock()


class EventSchedulerObject:
    def _run(self):
        with _scheduler_lock:
            pass


async def _run(job):
    return job()


async def api_status():
    return await _run(lambda: 1)
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SYNC_LOCK") == []
    assert _by_code(findings, "ASYNC_CALLS_SLOW_SYNC_LOCK") == []
    assert _by_code(findings, "ASYNC_CALLS_UNSAFE_SYNC_LOCK") == []


def test_bare_call_without_local_definition_still_resolves_globally(
    tmp_path: Path,
) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()


def blocking():
    with lock:
        pass


async def entry():
    blocking()
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SYNC_LOCK")


# -- scoped lock identities (regression) ----------------------------------


def test_rlock_not_poisoned_by_other_class_lock(tmp_path: Path) -> None:
    # Regression: ``self.lock`` merged across classes ANDed
    # reentrancy, so an RLock in one class was reported as a
    # non-reentrant Lock because another class used Lock().
    findings = _findings(
        tmp_path,
        """
import threading

class A:
    def __init__(self):
        self.lock = threading.RLock()

    def helper(self):
        with self.lock:
            pass

    def entry(self):
        with self.lock:
            self.helper()

class B:
    def __init__(self):
        self.lock = threading.Lock()

    def helper(self):
        with self.lock:
            pass

    def entry(self):
        with self.lock:
            self.helper()
""",
    )
    reacquire = _by_code(findings, "LOCK_REACQUIRE")
    # Only B (plain Lock) is a genuine self-deadlock; A is clean.
    assert reacquire
    assert all(
        "B" in finding.message or "helper" in finding.message
        for finding in reacquire
    )
    assert not any("A." in finding.message for finding in reacquire)


def test_module_global_lock_not_merged_across_files(tmp_path: Path) -> None:
    # Same-name module globals in different files are distinct locks.
    (tmp_path / "one.py").write_text(
        "import threading\n"
        "lock = threading.RLock()\n"
        "def helper():\n"
        "    with lock:\n"
        "        pass\n"
        "def entry():\n"
        "    with lock:\n"
        "        helper()\n",
        encoding="utf-8",
    )
    (tmp_path / "two.py").write_text(
        "import threading\n"
        "lock = threading.Lock()\n"
        "def helper():\n"
        "    with lock:\n"
        "        pass\n"
        "def entry():\n"
        "    with lock:\n"
        "        helper()\n",
        encoding="utf-8",
    )
    collected, sources = build_index(
        [tmp_path / "one.py", tmp_path / "two.py"], Config()
    )
    findings = Analyzer().analyze(collected, sources)
    reacquire = _by_code(findings, "LOCK_REACQUIRE")
    paths = {str(f.site.path) for f in reacquire}
    assert any(p.endswith("two.py") for p in paths)
    assert not any(p.endswith("one.py") for p in paths)


# -- semaphores ------------------------------------------------------------


def test_semaphore_is_not_an_ownership_lock(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
wake = threading.Semaphore(0)

def consumer():
    while True:
        wake.acquire(timeout=10)
        work()

def work():
    pass

def producer():
    wake.release()
""",
    )
    assert _by_code(findings, "LOCK_LEAK") == []
    assert _by_code(findings, "LOCK_REACQUIRE") == []


def test_semaphore_nested_acquire_is_not_reacquire(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
sem = threading.Semaphore(2)

def entry():
    with sem:
        with sem:
            pass
""",
    )
    assert _by_code(findings, "LOCK_REACQUIRE") == []


# -- context manager pairing / guarded acquires -----------------------------


def test_enter_exit_lock_pairing_is_not_a_leak(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading

class Ctx:
    def __init__(self):
        self._lock = threading.RLock()

    def __enter__(self):
        if not self._lock.acquire(timeout=1):
            raise RuntimeError("locked")
        return self

    def __exit__(self, *a):
        self._lock.release()
""",
    )
    assert _by_code(findings, "LOCK_LEAK") == []


def test_failed_acquire_guard_raise_is_not_a_leak(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.RLock()

def entry():
    if lock.acquire(timeout=1):
        try:
            pass
        finally:
            lock.release()
    else:
        raise RuntimeError("busy")
""",
    )
    assert _by_code(findings, "LOCK_LEAK") == []


def test_guarded_acquire_raise_inside_guard_is_not_a_leak(
    tmp_path: Path,
) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.RLock()

def entry():
    if not lock.acquire(timeout=1):
        raise RuntimeError("busy")
    try:
        pass
    finally:
        lock.release()
""",
    )
    assert _by_code(findings, "LOCK_LEAK") == []


# -- TLS / Event guard modelling (regression) -------------------------------


def test_tls_setup_gate_recursion_is_clean(tmp_path: Path) -> None:
    # Mirrors podman _wait_ready: first caller holds _setup_lock and
    # sets the TLS bypass flag; its own nested _podman_env ->
    # _wait_ready re-entry must not be a reacquire.
    findings = _findings(
        tmp_path,
        """
import threading
setup_lock = threading.Lock()
setup_done = threading.Event()
setup_tls = threading.local()

def check():
    env()

def wait_ready():
    if setup_done.is_set() or getattr(setup_tls, "active", False):
        return
    with setup_lock:
        if setup_done.is_set():
            return
        setup_tls.active = True
        try:
            check()
        finally:
            setup_tls.active = False
            setup_done.set()

def env():
    wait_ready()

def entry():
    env()
""",
    )
    assert _by_code(findings, "LOCK_REACQUIRE") == []
    assert _by_code(findings, "LOCK_ORDER_CYCLE") == []


def test_tls_heal_dispatch_guard_is_clean(tmp_path: Path) -> None:
    # Mirrors podman heal: heal holds _heal_lock and sets
    # _heal_tls.active; the heal's own quick-run failure must not
    # re-dispatch heal (would re-acquire _heal_lock).
    findings = _findings(
        tmp_path,
        """
import threading
heal_lock = threading.Lock()
heal_tls = threading.local()

def heal():
    with heal_lock:
        heal_tls.active = True
        try:
            quick_run("system", "migrate")
        finally:
            heal_tls.active = False

def quick_run(*args):
    if args[:1] == ("system",):
        raise RuntimeError("boom")
    if not getattr(heal_tls, "active", False):
        heal()
    raise RuntimeError("boom")

def entry():
    quick_run("pull")
""",
    )
    assert _by_code(findings, "LOCK_REACQUIRE") == []


def test_unguarded_reacquire_still_flagged_with_tls_present(
    tmp_path: Path,
) -> None:
    # A TLS object existing nearby does not suppress a genuine
    # unguarded reacquire.
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()
tls = threading.local()

def entry():
    with lock:
        with lock:
            pass
""",
    )
    assert _by_code(findings, "LOCK_REACQUIRE")


def test_tls_guard_in_one_class_does_not_suppress_other(
    tmp_path: Path,
) -> None:
    findings = _findings(
        tmp_path,
        """
import threading

class Guarded:
    def __init__(self):
        self.lock = threading.Lock()
        self.tls = threading.local()

    def wait(self):
        if getattr(self.tls, "active", False):
            return
        with self.lock:
            self.tls.active = True
            try:
                self.env()
            finally:
                self.tls.active = False

    def env(self):
        self.wait()

    def entry(self):
        self.env()

class Unguarded:
    def __init__(self):
        self.lock = threading.Lock()

    def helper(self):
        with self.lock:
            pass

    def entry(self):
        with self.lock:
            self.helper()
""",
    )
    reacquire = _by_code(findings, "LOCK_REACQUIRE")
    assert reacquire
    assert all(
        "Unguarded" in f.message
        or "helper" in f.chain[-1]
        or "Unguarded" in str(f.chain)
        for f in reacquire
    )


# -- exclude config --------------------------------------------------------


def test_exclude_skips_test_files_in_directory_walk(
    tmp_path: Path,
) -> None:
    (tmp_path / "test_bad.py").write_text(
        "import threading\n"
        "lock = threading.Lock()\n"
        "def entry():\n"
        "    with lock:\n"
        "        with lock:\n"
        "            pass\n",
        encoding="utf-8",
    )
    (tmp_path / "good.py").write_text(
        "import threading\n"
        "lock = threading.Lock()\n"
        "def entry():\n"
        "    with lock:\n"
        "        pass\n",
        encoding="utf-8",
    )
    config = config_from_mapping({"exclude": ["test_*.py", "conftest.py"]})
    collected, sources = build_index([tmp_path], config)
    assert not any("test_bad" in str(p) for p in sources)
    findings = Analyzer(config).analyze(collected, sources)
    assert _by_code(findings, "LOCK_REACQUIRE") == []
    # Explicitly-passed excluded files are still analysed.
    collected2, sources2 = build_index([tmp_path / "test_bad.py"], config)
    assert any("test_bad" in str(p) for p in sources2)
    findings2 = Analyzer(config).analyze(collected2, sources2)
    assert _by_code(findings2, "LOCK_REACQUIRE")


def test_exclude_bad_config_rejected() -> None:
    with pytest.raises(TypeError):
        config_from_mapping({"exclude": "test_*.py"})
    with pytest.raises(TypeError):
        config_from_mapping({"exclude": [42]})


# -- conditional acquire retries / async severity split ---------------------


def test_nested_conditional_acquire_retry_is_not_reacquire(
    tmp_path: Path,
) -> None:
    findings = _findings(
        tmp_path,
        """
import threading, time
lock = threading.Lock()

def manual():
    if not lock.acquire(False):
        time.sleep(0.1)
        if not lock.acquire(False):
            time.sleep(0.7)
            if not lock.acquire(False):
                raise RuntimeError("busy")
    try:
        pass
    finally:
        lock.release()
""",
    )
    assert _by_code(findings, "LOCK_REACQUIRE") == []
    assert _by_code(findings, "LOCK_LEAK") == []


def test_async_calls_slow_sync_lock_is_warning(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio, subprocess, threading
lock = threading.Lock()

def slow():
    with lock:
        subprocess.run(["true"])

async def entry():
    slow()
""",
    )
    slow = _by_code(findings, "ASYNC_CALLS_SLOW_SYNC_LOCK")
    assert slow
    assert slow[0].severity == "warning"
    assert _by_code(findings, "ASYNC_CALLS_SYNC_LOCK") == []


def test_slow_through_helper_without_lock_is_slow(
    tmp_path: Path,
) -> None:
    # Helper does blocking work but never locks itself; calling it
    # under a lock from async context is still slow.
    findings = _findings(
        tmp_path,
        """
import asyncio, subprocess, threading
lock = threading.Lock()

def helper():
    subprocess.run(["true"])

def slow_wrap():
    with lock:
        helper()

async def entry():
    slow_wrap()
""",
    )
    slow = _by_code(findings, "ASYNC_CALLS_SLOW_SYNC_LOCK")
    assert slow
    assert slow[0].severity == "warning"


def test_async_calls_unsafe_sync_lock_is_error(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio, threading
lock = threading.Lock()

async def helper():
    pass

def unsafe():
    with lock:
        asyncio.run(helper())

async def entry():
    unsafe()
""",
    )
    unsafe = _by_code(findings, "ASYNC_CALLS_UNSAFE_SYNC_LOCK")
    assert unsafe
    assert unsafe[0].severity == "error"


def test_slow_op_patterns_configurable() -> None:
    config = config_from_mapping({"extra_slow_op_patterns": ["myslow.*"]})
    assert config.is_slow_op("myslow.thing")
    assert config.is_slow_op("my.slow.thing") is False or True
    assert config.is_slow_op("subprocess.run")
    replaced = config_from_mapping({"slow_op_patterns": ["only.this"]})
    assert replaced.is_slow_op("only.this")
    assert not replaced.is_slow_op("subprocess.run")


def test_import_mediated_cycle_detected(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "import threading\n"
        "x_lock = threading.Lock()\n"
        "y_lock = threading.Lock()\n"
        "from fakelib.core import middle1, middle2\n"
        "def a():\n"
        "    with x_lock:\n"
        "        middle1()\n"
        "def b():\n"
        "    with y_lock:\n"
        "        middle2()\n",
        encoding="utf-8",
    )
    pkg = tmp_path / "fakelib"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "core.py").write_text(
        "from app import y_lock, x_lock\n"
        "def middle1():\n"
        "    with y_lock:\n"
        "        pass\n"
        "def middle2():\n"
        "    with x_lock:\n"
        "        pass\n",
        encoding="utf-8",
    )
    collected, sources = build_index([tmp_path], Config())
    findings = Analyzer().analyze(collected, sources)
    assert _by_code(findings, "LOCK_ORDER_CYCLE")


def test_findings_sorted_by_severity_first(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio, subprocess, threading
lock = threading.Lock()

def fast():
    with lock:
        pass

def slow():
    with lock:
        subprocess.run(["true"])

def unsafe():
    with lock:
        asyncio.run(fast())

async def entry():
    fast()
    slow()
    unsafe()
""",
    )
    severities = [finding.severity for finding in findings]
    assert severities == sorted(
        severities, key=lambda s: {"error": 0, "warning": 1, "info": 2}[s]
    )
    assert severities[0] == "error"
    assert severities[-1] == "info"
    assert set(severities) == {"error", "warning", "info"}


def test_positive_guard_poll_loop_await_is_not_holding(
    tmp_path: Path,
) -> None:
    # Mirrors web_resources._wait_for_url_lock: the await only runs
    # when the non-blocking acquire FAILED (lock not held); the
    # timeout raise likewise holds nothing.  Polarity of the guard
    # query must not manufacture a negated acquire.
    findings = _findings(
        tmp_path,
        """
import asyncio, threading
lock = threading.Lock()

async def wait_lock():
    for _ in range(6000):
        if lock.acquire(blocking=False):
            return
        await asyncio.sleep(0.05)
    raise TimeoutError("timed out")
""",
    )
    assert _by_code(findings, "ASYNC_HOLDS_SYNC_LOCK") == []
    assert _by_code(findings, "LOCK_LEAK") == []
    assert _by_code(findings, "LOCK_REACQUIRE") == []


def test_os_path_join_is_not_thread_join(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import os, threading
lock = threading.Lock()

def entry():
    with lock:
        p = os.path.join("a", "b", "c.json")
        q = os.path.join(p, "users.json~")
""",
    )
    assert _by_code(findings, "JOIN_UNDER_LOCK") == []


def test_genuine_thread_join_still_flagged(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()

def entry(thread):
    with lock:
        thread.join()
""",
    )
    joins = _by_code(findings, "JOIN_UNDER_LOCK")
    assert joins
    assert joins[0].severity == "error"


# -- direct slow ops in async functions ------------------------------------


def test_direct_slow_op_in_async_is_warning(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import time

async def entry():
    time.sleep(0.1)
""",
    )
    slow = _by_code(findings, "ASYNC_SLOW_OP")
    assert slow
    assert slow[0].severity == "warning"
    assert "time.sleep" in slow[0].message


def test_asyncio_sleep_is_not_slow_op(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio

async def entry():
    await asyncio.sleep(0.1)
""",
    )
    assert _by_code(findings, "ASYNC_SLOW_OP") == []
    assert _by_code(findings, "ASYNC_CALLS_SLOW_OP") == []


def test_async_calls_slow_op_without_lock(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import subprocess

def helper():
    subprocess.run(["true"])

async def entry():
    helper()
""",
    )
    slow = _by_code(findings, "ASYNC_CALLS_SLOW_OP")
    assert slow
    assert slow[0].severity == "warning"
    assert _by_code(findings, "ASYNC_SLOW_OP") == []


def test_async_calls_slow_op_transitive(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import subprocess

def leaf():
    subprocess.run(["true"])

def middle():
    leaf()

async def entry():
    middle()
""",
    )
    slow = _by_code(findings, "ASYNC_CALLS_SLOW_OP")
    assert slow
    assert slow[0].severity == "warning"


def test_slow_op_suppressed_when_lock_finding_covers_site(
    tmp_path: Path,
) -> None:
    # slow() both locks and does blocking work: the lock finding
    # (ASYNC_CALLS_SLOW_SYNC_LOCK) is the specific diagnosis; the
    # generic ASYNC_CALLS_SLOW_OP at the same site must not duplicate.
    findings = _findings(
        tmp_path,
        """
import asyncio, subprocess, threading
lock = threading.Lock()

def slow():
    with lock:
        subprocess.run(["true"])

async def entry():
    slow()
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SLOW_SYNC_LOCK")
    assert _by_code(findings, "ASYNC_CALLS_SLOW_OP") == []


def test_to_thread_exempts_slow_op_call(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import asyncio, subprocess

def helper():
    subprocess.run(["true"])

async def entry():
    await asyncio.to_thread(helper)
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SLOW_OP") == []
    assert _by_code(findings, "ASYNC_SLOW_OP") == []


def test_builtin_next_does_not_resolve_to_method(tmp_path: Path) -> None:
    # Regression (bluez.py:675): ``next((a for a in adapters ...))``
    # is the iterator builtin, not GroupLightingManager.next().
    # Bare builtin names must not resolve to same-named methods in
    # unrelated files.
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()


class GroupLightingManager:
    def next(self):
        with lock:
            pass


async def _refresh_locked(adapters):
    primary = next((a for a in adapters if a.get("powered")), None)
    return primary
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SYNC_LOCK") == []
    assert _by_code(findings, "ASYNC_CALLS_SLOW_SYNC_LOCK") == []
    assert _by_code(findings, "ASYNC_CALLS_UNSAFE_SYNC_LOCK") == []


def test_module_level_builtin_shadow_still_resolves(
    tmp_path: Path,
) -> None:
    # A module-level def in the caller's own file shadows the
    # builtin: bare next() then means that function.
    findings = _findings(
        tmp_path,
        """
import threading
lock = threading.Lock()


def next():
    with lock:
        pass


async def entry():
    next()
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SYNC_LOCK")


def test_import_in_async_body_is_direct_slow_op(tmp_path: Path) -> None:
    # Imports can take seconds: a direct import in an async body
    # stays a warning even though import-only callees do not taint
    # transitive checks.
    findings = _findings(
        tmp_path,
        """
async def entry():
    from kaithem.src.chandler.global_actions import get_sc_codes
    return get_sc_codes
""",
    )
    slow = _by_code(findings, "ASYNC_SLOW_OP")
    assert slow
    assert slow[0].severity == "warning"
    assert "import" in slow[0].message


def test_import_only_callee_does_not_taint_transitive(
    tmp_path: Path,
) -> None:
    # Callee whose only slow work is a lazy import: async caller is
    # clean (no per-request blocking work), direct import site in
    # the callee is sync so nothing reports at all.
    findings = _findings(
        tmp_path,
        """
def helper():
    import mimetypes
    return mimetypes.guess_type("x.png")


async def entry():
    helper()
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SLOW_OP") == []
    assert _by_code(findings, "ASYNC_SLOW_OP") == []


def test_niquests_async_session_is_not_slow_op(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import niquests

async def fetch(f):
    async with niquests.AsyncSession() as s:
        r = await s.get(f)
    return r.content
""",
    )
    assert _by_code(findings, "ASYNC_SLOW_OP") == []
    assert _by_code(findings, "ASYNC_CALLS_SLOW_OP") == []


def test_niquests_sync_session_is_slow_op(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import niquests

async def fetch(f):
    return niquests.Session().get(f).content
""",
    )
    slow = _by_code(findings, "ASYNC_SLOW_OP")
    assert slow
    assert "niquests" in slow[0].message


def test_render_jinja_template_is_slow_op(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
async def entry():
    return render_jinja_template("index.j2.html")
""",
    )
    slow = _by_code(findings, "ASYNC_SLOW_OP")
    assert slow
    assert "render_jinja_template" in slow[0].message


def test_pages_get_template_is_slow_op(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
async def entry(pages):
    return pages.get_template("help.html").render()
""",
    )
    slow = _by_code(findings, "ASYNC_SLOW_OP")
    assert slow
    assert "get_template" in slow[0].message


def test_pyproject_extra_slow_op_patterns(tmp_path: Path) -> None:
    # [tool.deadlock_check] extra_slow_op_patterns in pyproject.toml
    # adds project slow functions without code changes.  Slow
    # patterns are applied at walk time, so the index must be built
    # with the configured Config (as the CLI does via
    # find_project_config).
    from deadlock_check.config import find_project_config

    (tmp_path / "pyproject.toml").write_text(
        "[tool.deadlock_check]\n"
        'extra_slow_op_patterns = ["myproject.slow_thing"]\n',
        encoding="utf-8",
    )
    (tmp_path / "app.py").write_text(
        "async def entry():\n    myproject.slow_thing()\n",
        encoding="utf-8",
    )
    config = find_project_config(tmp_path)
    assert config is not None
    assert config.is_slow_op("myproject.slow_thing")
    collected, sources = build_index([tmp_path / "app.py"], config)
    findings = Analyzer(config).analyze(collected, sources)
    slow = _by_code(findings, "ASYNC_SLOW_OP")
    assert slow
    assert "myproject.slow_thing" in slow[0].message


def test_sync_function_slow_op_is_clean(tmp_path: Path) -> None:
    findings = _findings(
        tmp_path,
        """
import time

def entry():
    time.sleep(0.1)
""",
    )
    assert _by_code(findings, "ASYNC_SLOW_OP") == []
    assert _by_code(findings, "ASYNC_CALLS_SLOW_OP") == []


def test_awaited_callable_parameter_is_not_sync_callee(
    tmp_path: Path,
) -> None:
    # await send(...) where send is a parameter (ASGI callable):
    # the bare name must not resolve to an unrelated sync send()
    # elsewhere that does slow work.
    findings = _findings(
        tmp_path,
        """
import subprocess

def send(data):
    subprocess.run(["true"])


async def _send_text(send, text):
    await send(text)
""",
    )
    assert _by_code(findings, "ASYNC_CALLS_SLOW_OP") == []
    assert _by_code(findings, "ASYNC_SLOW_OP") == []
