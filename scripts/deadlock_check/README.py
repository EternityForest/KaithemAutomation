# SPDX-License-Identifier: GPL-3.0-or-later
"""Static deadlock analysis for Python code.

Detects, mostly:

* **lock-order cycles** — inconsistent acquisition order between two
  (or more) locks, directly, through helpers, or through mutual
  recursion (``LOCK_ORDER_CYCLE``);
* **re-acquisition of a non-reentrant lock** in the same task/thread,
  which deadlocks immediately — notably ``asyncio.Lock`` through a
  helper (``LOCK_REACQUIRE``);
* **awaiting while holding a synchronous lock** in an ``async def``
  (``ASYNC_HOLDS_SYNC_LOCK``);
* **synchronous bridges** (``Future.result()``,
  ``run_coroutine_threadsafe(...).result()``, ...) and
  **``Thread.join()`` / ``Event.wait()`` / ``Queue.get()``** while
  holding a lock (``BRIDGE_UNDER_LOCK``, ``JOIN_UNDER_LOCK``,
  ``WAIT_UNDER_LOCK``);
* **async functions calling sync functions that acquire threading
  locks** directly instead of via ``asyncio.to_thread`` /
  ``loop.run_in_executor`` (``ASYNC_CALLS_SYNC_LOCK``, info when the
  hold looks fast; ``ASYNC_CALLS_SLOW_SYNC_LOCK``, warning, when the
  callee does slow work under the lock; ``ASYNC_CALLS_UNSAFE_SYNC_LOCK``,
  error, when it awaits/bridges under the lock);
* **suspected-slow operations in async functions**, with or without a
  lock — directly (``ASYNC_SLOW_OP``, warning) or via a sync callee
  (``ASYNC_CALLS_SLOW_OP``, warning); subprocess, sync network
  clients, ``time.sleep``, template rendering
  (``render_jinja_template`` / ``get_template``), and direct
  ``import`` statements in an async body (imports can take seconds
  in a real-time system, so they stay warnings).  Configurable via
  ``slow_op_patterns`` / ``extra_slow_op_patterns`` in
  ``[tool.deadlock_check]``; async-native APIs (``asyncio.sleep``,
  ``niquests.AsyncSession``, ``httpx.AsyncClient``) and awaited
  callables are exempt, and a callee whose only slow work is lazy
  imports does not taint transitive callers.
* **manual ``acquire()`` without a matching release on an exit path**
  (``LOCK_LEAK``).

How it works
------------
Locations are matched by name, not by importing the analysed code
(stdlib ``ast`` only, like the companion ``route_taint`` tool).

1. **State graph** — a worklist fixpoint over ``(Function, LockSet)``
   states.  A call propagates the caller's held locks into the
   callee; entry states are seeded from ``@*.entry_point``
   decorators.  Per-function entry locksets are widened by union when
   a budget (``max_states_per_function``) is exceeded.
2. **Lock-order graph** — edge ``X -> Y`` whenever ``Y`` is acquired
   while ``X`` is held, with a witness site and call chain.
   Cycles are strongly connected components (rustworkx), reported
   with a concrete cycle (``C -> D -> C``) and per-edge witnesses.

Lock identity is the dotted receiver that was assigned a lock
constructor (``self._lock``, ``obj.lock``, a module global).
Container accesses (``locks[k]``) collapse to a family key
(``locks[]``).  Different instances assigned to the same key share an
identity — a deliberate may-analysis over-approximation.

Recognising locks
-----------------
A lock is created where a constructor call matches a *pattern*:
class name (plus optional module prefix) and required keyword
parameters.  Builtins cover ``threading.Lock``/``RLock``,
``asyncio.Lock``/``Semaphore``, and any ``Context(exclusive=True)``
(any module — that is how ``context_restrictions.Context`` counts,
and only when ``exclusive=True``).

Patterns are configurable via ``--config file.json`` or a
``[tool.deadlock_check]`` table in ``pyproject.toml``::

    [tool.deadlock_check]
    extra_lock_patterns = [
        { class_name = "Gate", kind = "sync",
          required_params = { exclusive = true } },
    ]

``kind`` is ``"sync"`` or ``"async"``; ``"*"`` as a required-param
value means "any value".  ``lock_patterns`` replaces the builtins;
``extra_lock_patterns`` appends.  Also configurable:
``bridge_methods``, ``join_methods``, ``max_states_per_function``,
``slow_op_patterns`` / ``extra_slow_op_patterns`` (dotted-name globs
for suspected-slow operations).

Waiving a finding: add ``# pragma: deadlock-ok`` on or near the line.

Limitations (by design, v1)
---------------------------
* Name-based resolution: same-named functions/methods from different
  classes are merged (may-analysis).  False positives are possible
  where shadowing disambiguates at runtime.  Calls resolving to more
  than a dozen same-named functions (``__init__``, ``get``, ``close``)
  are dropped from lockset propagation (they carry no identity
  information at that fan-out); reachability still sees them.  A
  non-empty entry lockset already covered by the union of a
  function's known entry locksets is pruned (it adds no
  may-information); the empty lockset is always kept.
* ``with`` on an unresolved expression is ignored (not every context
  manager is a lock).
* Locks held across ``yield`` in generators are treated like awaits.
* ``Condition.wait()`` is exempt (it releases the underlying lock).
* Reachability for cycle findings is "can any root reach any edge";
  callback/registration entry points are not modelled.
* Local-hazard checks (await / bridge / join / wait under lock) only
  report locks acquired in the emitting function itself.  Locksets
  inherited through calls still feed lock-order edges and
  re-acquire checks (the cross-function cases), but attributing an
  inherited lockset to a distant ``await`` site proved too noisy
  on real trees.
* Attribute calls resolve by dotted name, except ``self.method()``
  which resolves by tail name (own-class dispatch).  Calls through
  computed receivers (``(x or {}).get()``) emit no call event.
* Bare calls prefer a module-level definition in the caller's own
  file, then any same-file definition, then the global pool — a bare
  name never silently merges definitions from unrelated modules
  when the caller's module defines the name itself.  A bare call to
  a Python builtin name (``next(...)``, ``set(...)``, ``id(...)``)
  binds to the builtin unless the caller's file defines that name
  at module level.  Awaited calls (``await send(...)``) are never
  resolved to sync callees for the async-caller checks: an awaited
  callable is async by construction.

Running
-------
::

    scripts/check_deadlocks.py [--config locks.json] [--strict]
                               [--format text|json] [PATH ...]

Exit code 1 on any error-severity finding (``--strict`` also for
warnings), 0 otherwise, 2 on bad config/paths.

As a library::

    from pathlib import Path

    from deadlock_check import Analyzer, Config
    from deadlock_check.project import build_index

    collected, sources = build_index([Path("myapp")], Config())
    findings = Analyzer().analyze(collected, sources)

Requires ``rustworkx`` (project dev dependency group, or
``pip install rustworkx``).
"""
