"""This file implements ChandlerScript, a DSL for pipelines of events triggered
by commands, called bindings.

This module is application agnostic. Applications inject their own values,
commands, and event sources through ``globalUsrFunctions``,
``predefinedcommands``, and ``register_event_provider``.
"""

from __future__ import annotations

# SPDX-License-Identifier: GPL-3.0-or-later
import copy
import datetime
import inspect
import logging
import math
import random
import re
import subprocess
import threading
import time
import traceback
import weakref
from collections.abc import Callable
from typing import Any, Protocol, override

import simpleeval
from scullery import workers
from scullery.scheduling import scheduler
from typing_extensions import TypedDict

# pyrefly: ignore [bad-assignment]
simpleeval.MAX_POWER = 1024  # ty: ignore[invalid-assignment]


# Command metadata type definitions
class CommandArgManifest(TypedDict):
    """Metadata for a single command argument."""

    name: str  # Parameter name
    type: str  # Type hint string (str, float, int, bool, etc)
    default: str  # UI display default (must be explicit string)


class CommandManifest(TypedDict):
    """Metadata for a complete command function."""

    doc: str  # Docstring/description
    args: list[CommandArgManifest]  # List of arguments


class EventBindingCommandConfig(TypedDict):
    command: str


class LoadedEventBindingCommand(TypedDict, extra_items=Any):
    command: FunctionBlock


class EventBindingPipelineConfig(TypedDict):
    event: str
    commands: list[EventBindingCommandConfig]


class LoadedEventBindingPipeline(TypedDict):
    event: str
    commands: list[LoadedEventBindingCommand]


class NamespaceGetter:
    """Takes a dict and a prefix.
    Responds to attr requests with dict[prefix+.+key]"""

    def __init__(self, d, prefix):
        self.__attr_prefix = prefix
        self.__attr_dict = d

    def __getattr__(self, k):
        return self.__attr_dict[f"{self.__attr_prefix}.{k}"]


def safesqrt(x):
    if x > 10**30:
        raise RuntimeError("Too High of number for sqrt")
    return math.sqrt(x)


def millis():
    return time.monotonic() * 1000


def _mentions_name(text: str, name: str) -> bool:
    "True if name appears as a standalone token in text."
    return (
        re.search(
            r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])",
            text,
        )
        is not None
    )


# API subject to change, user defined blocks not supported yets
class FunctionBlock:
    doc: str = ""
    args: list[CommandArgManifest] = []

    @classmethod
    def manifest(cls) -> CommandManifest:
        """Build manifest from class attributes."""
        m: CommandManifest = {"doc": cls.doc, "args": cls.args}
        return m

    def get_script_context(self) -> BaseChandlerScriptContext:
        return self.ctx

    def get_underscore_val(self) -> Any:
        return self.ctx.variables.get("_")

    def __init__(self, ctx: BaseChandlerScriptContext, *args, **kwargs):
        assert isinstance(ctx, BaseChandlerScriptContext)
        self.ctx: BaseChandlerScriptContext = ctx

    # def call(self) -> Any:
    #     raise NotImplementedError

    def close(self):
        pass


class StatelessFunction(FunctionBlock):
    """Base class for stateless command functions.

    Define command metadata as class attributes (doc, args).
    The manifest property auto-builds CommandManifest from these attributes.
    """


class SetVar(StatelessFunction):
    doc = "Set a variable"
    args = [
        {"name": "name", "type": "str", "default": "var1"},
        {"name": "value", "type": "any", "default": "=42"},
    ]

    def call(self, name, value):
        ctx = self.get_script_context()
        if not isinstance(name, str):
            raise TypeError("Var name must be string")
        if name in globalConstants or name in ctx.constants:
            raise NameError(f"Key {name} is a constant")
        ctx.setVar(name, value)


class DefaultVar(StatelessFunction):
    doc = "Get a variable or return default value"
    args = [
        {"name": "name", "type": "str", "default": "var1"},
        {"name": "default", "type": "any", "default": "=42"},
    ]

    def call(self, name, default):
        ctx = self.get_script_context()
        try:
            return ctx._nameLookup(name)
        except KeyError:
            return default


class OnChangeBlock(FunctionBlock):
    doc = "Trigger only when input value changes from previous input"
    args = [{"name": "input", "type": "str", "default": "=_"}]

    def __init__(self, ctx: BaseChandlerScriptContext, *args, **kwargs):
        super().__init__(ctx, *args, **kwargs)
        self.lastValue = None

    def call(self, input: Any = "=_", **kwds: Any) -> Any:
        """
        If the input is the same as the last input,
        or this is the first input, return None
        """
        if self.lastValue is None:
            self.lastValue = input
        elif self.lastValue == input:
            return None
        else:
            self.lastValue = input
            return self.lastValue


class OnRisingEdgeBlock(FunctionBlock):
    doc = "Trigger only when input value changes from falsy to truthy"
    args = [{"name": "input", "type": "str", "default": "=_"}]

    def __init__(self, ctx: BaseChandlerScriptContext, *args, **kwargs):
        super().__init__(ctx, *args, **kwargs)
        self.lastValue = True

    def call(self, input: Any = "=_", **kwds: Any) -> Any:
        if self.lastValue:
            self.lastValue = input
            return None
        if not input:
            self.lastValue = input
            return None
        else:
            self.lastValue = input
            return self.lastValue


class OnCounterIncreaseBlock(FunctionBlock):
    doc = "Trigger when the counter increases, or when it wraps back around"
    args = [{"name": "input", "type": "str", "default": "=_"}]

    def __init__(self, ctx: BaseChandlerScriptContext, *args, **kwargs):
        super().__init__(ctx, *args, **kwargs)
        self.lastValue = None

    def call(self, input=0, **kwds: Any) -> Any:
        if self.lastValue is None:
            self.lastValue = input
        elif self.lastValue == input:
            return None

        # When the counter wraps around
        # If the difference is less that 255, it's probably not wrapping,
        # It's probably just a race.
        elif (input < self.lastValue) and (self.lastValue - input) < 255:
            self.lastValue = input
            return None
        else:
            self.lastValue = input
            return self.lastValue


class LowPassFilterBlock(FunctionBlock):
    doc = "Low pass filter with the given time constant"
    args = [
        {"name": "input", "type": "number", "default": "=_"},
        {"name": "tc", "type": "number", "default": "1.0"},
    ]

    def __init__(self, ctx: BaseChandlerScriptContext, *args, **kwargs):
        super().__init__(ctx, *args, **kwargs)
        self.state: float = 0.0
        self.t = 0

    def call(self, input: int | float, tc=1.0, **kwds: Any) -> Any:
        if self.t == 0:
            self.t = time.time()
            self.state = input
            return input

        sps = 1 / (time.time() - self.t)
        self.t = time.time()

        # Don't allow sudden jumps, even if the time constant says otherwise
        if sps < 1:
            sps = 1

        # Approximate the blend amount
        # This is an AI generated approximation
        x = tc * sps
        # This line added by trial and error
        x = x * 2
        x = 1.0 - x / (1.0 + x + 0.5 * x * x)

        self.state = x * self.state + (1 - x) * input

        return self.state


class CooldownBlock(FunctionBlock):
    doc = "Continue executing rule only N times per T seconds"
    args = [
        {"name": "limit", "type": "number", "default": "1"},
        {"name": "window", "type": "number", "default": "1.0"},
    ]

    def __init__(self, ctx: BaseChandlerScriptContext, *args, **kwargs):
        super().__init__(ctx, *args, **kwargs)
        self.credits = 0
        self.timestamp = 0

    def call(self, limit=1.0, window=1.0, **kwds: Any) -> Any:
        t = time.monotonic()
        self.credits = min(
            float(limit),
            self.credits + ((t - self.timestamp) / float(window)),
        )
        self.timestamp = t

        if self.credits >= 1:
            self.credits -= 1
            return self.get_underscore_val()

        return None


class HysteresisBlock(FunctionBlock):
    doc = """Add hysteresis to the input.
Only continues when changes are bigger than the window. """
    args = [
        {"name": "input", "type": "number", "default": "=_"},
        {"name": "window", "type": "number", "default": "1.0"},
    ]

    def __init__(self, ctx: BaseChandlerScriptContext, *args, **kwargs):
        super().__init__(ctx, *args, **kwargs)
        self.last_mark = None
        self.direction = 0

    def call(self, input=0.0, window=1.0, **kwds: Any) -> Any:
        v: float = input

        if self.last_mark is None:
            self.last_mark = v
            return None

        if self.direction == 1:
            upper = self.last_mark
            lower = self.last_mark - window

        elif self.direction == -1:
            upper = self.last_mark + window
            lower = self.last_mark

        else:
            upper = self.last_mark + (window / 2)
            lower = self.last_mark - (window / 2)

        if v >= upper:
            self.direction = 1
            self.last_mark = v
            return v
        elif v <= lower:
            self.direction = -1
            self.last_mark = v
            return v

        return None


globalUsrFunctions = {
    "unixtime": time.time,
    "millis": millis,
    "random": random.random,
    "randint": random.randint,
    "floor": math.floor,
    "max": max,
    "min": min,
    "log": math.log,
    "log10": math.log10,
    "sin": math.sin,
    "cos": math.cos,
    "sqrt": safesqrt,
}


globalConstants = {"e": math.e, "pi": math.pi}


class PassAction(StatelessFunction):
    doc = "Does nothing and returns True, continuing the action"
    args = []

    def call(self):
        return True


class Maybe(StatelessFunction):
    doc = "Return True with some percent chance, else stop the action"
    args = [{"name": "chance", "type": "number", "default": "50"}]

    def call(self, chance=50):
        return True if random.random() * 100 > chance else None


class ContinueIf(StatelessFunction):
    doc = """Continue if the first parameter is True.
The param can be an expression like '= event.value=50'"""
    args = [{"name": "v", "type": "str", "default": ""}]

    def call(self, v):
        return v if v else None


class Return(StatelessFunction):
    doc = "Return the input value"
    args = [{"name": "v", "type": "str", "default": ""}]

    def call(self, v):
        return v


class Shell(StatelessFunction):
    doc = "Run a system shell command line and return the output"
    args = [{"name": "cmd", "type": "str", "default": ""}]

    def call(self, cmd: str):
        """Run a system shell command line and return the output"""
        return (
            subprocess.check_output(cmd, shell=True, timeout=10)
            .decode("utf-8")
            .strip()
        )


# Use context_info.event from inside any function,
# the value will be a (name,value) tuple for the event
context_info = threading.local()

predefinedcommands: dict[str, type[FunctionBlock]] = {
    "pass": PassAction,
    "maybe": Maybe,
    "return": Return,
    "continue_if": ContinueIf,
    "on_change": OnChangeBlock,
    "lowpass": LowPassFilterBlock,
    "hysteresis": HysteresisBlock,
    "on_rising_edge": OnRisingEdgeBlock,
    "on_count": OnCounterIncreaseBlock,
    "cooldown": CooldownBlock,
    "shell": Shell,
    "var": DefaultVar,
    "set": SetVar,
}


lock = threading.RLock()


class Observable:
    """A subscription to an event source for one script context.

    Event providers return one of these when a context binds an event name.
    ``emit`` notifies the context, and ``close`` releases provider resources.
    """

    # True if the context should call poll() periodically while subscribed.
    needs_polling: bool = False

    def __init__(self, context: BaseChandlerScriptContext, event_name: str):
        self.context = weakref.ref(context)
        self.event_name = event_name
        self.closed = False

    def get_context(self) -> BaseChandlerScriptContext | None:
        return self.context()

    def emit(
        self, value: Any = None, timestamp: float | None = None, sync=False
    ):
        "Notify the bound context that this event happened."
        ctx = self.context()
        if ctx is not None and not self.closed:
            ctx.event(self.event_name, value, timestamp=timestamp, sync=sync)

    def poll(self):
        "Called periodically by the context when needs_polling is True."

    def close(self):
        "Release any resources used by this subscription."
        self.closed = True


class EventProvider(Protocol):
    """Supplies an Observable when a context binds a matching event name."""

    def subscribe(
        self, event_name: str, context: BaseChandlerScriptContext
    ) -> Observable | None:
        "Return an Observable, or None if this provider does not handle it."


class TimeObservable(Observable):
    "Repeating event generated from an RRULE selector."

    def __init__(
        self,
        context: BaseChandlerScriptContext,
        event_name: str,
        selector_factory: Callable[[str, datetime.datetime], Any],
    ):
        super().__init__(context, event_name)
        name = event_name.strip()
        if name == "@":
            raise ValueError("Empty time event")

        self.selector = selector_factory(name[1:], datetime.datetime.now())
        self.nextruntime = self.selector.after(
            datetime.datetime.now(), False
        ).timestamp()
        self.next = scheduler.schedule(self.handler, self.nextruntime, False)
        context.onTimerChange(self.event_name, self.nextruntime)

    def handler(self, *a, **k):
        ctx = self.context()
        if not ctx or self.closed:
            return
        nextruntime = self.selector.after(datetime.datetime.now(), False)
        try:
            self.emit()
            self.nextruntime = nextruntime.timestamp()
            self.next = scheduler.schedule(
                self.handler, self.nextruntime, False
            )
            ctx.onTimerChange(self.event_name, self.nextruntime)
        finally:
            del ctx

    @override
    def close(self):
        super().close()
        try:
            self.next.unregister()
        except Exception:  # pragma: no-cover - defensive teardown/best-effort path
            pass


class ScheduledPollObservable(Observable):
    "Event that fires at a fixed ~24Hz rate while bound."

    def __init__(self, context: BaseChandlerScriptContext, event_name: str):
        super().__init__(context, event_name)
        self.next = scheduler.schedule_repeating(self._tick, 1 / 24.0)

    def _tick(self):
        self.emit()

    @override
    def close(self):
        super().close()
        try:
            self.next.unregister()
        except Exception:  # pragma: no-cover - defensive teardown/best-effort path
            pass


class ExpressionObservable(Observable):
    """Polled expression event. ``=expr`` always fires,
    ``=^expr`` only if truthy."""

    needs_polling = True

    @override
    def poll(self):
        ctx = self.context()
        if not ctx or self.closed:
            return
        name = self.event_name
        try:
            ctx.eval_times = 0
            if name.startswith("=^"):
                r = ctx.eval(name[2:])
                if not r:
                    return
            else:
                r = ctx.eval(name[1:])
            ctx.event(name, r, ctx.eval_times or time.time())
        except Exception:
            ctx.event(
                "script.error",
                f"{ctx.contextName}\n{traceback.format_exc(chain=True)}",
            )
            raise


class TimeEventProvider:
    "Handles @schedule events using an injected RRULE selector factory."

    def subscribe(
        self, event_name: str, context: BaseChandlerScriptContext
    ) -> Observable | None:
        if not event_name.strip().startswith("@"):
            return None
        if _rrule_selector_factory is None:
            return None
        return TimeObservable(context, event_name, _rrule_selector_factory)


class ExpressionEventProvider:
    "Handles = and =^ polled expression events."

    def subscribe(
        self, event_name: str, context: BaseChandlerScriptContext
    ) -> Observable | None:
        if event_name.strip().startswith("="):
            return ExpressionObservable(context, event_name)
        return None


class PollEventProvider:
    "Handles the script.poll event."

    def subscribe(
        self, event_name: str, context: BaseChandlerScriptContext
    ) -> Observable | None:
        if event_name.strip() == "script.poll":
            return ScheduledPollObservable(context, event_name)
        return None


_rrule_selector_factory: Callable[[str, datetime.datetime], Any] | None = None


def set_rrule_selector_factory(
    factory: Callable[[str, datetime.datetime], Any],
):
    "Inject the application RRULE parser used by TimeEventProvider."
    global _rrule_selector_factory
    _rrule_selector_factory = factory


# Built-in providers are tried first, in order. Applications may append their
# own providers with register_event_provider.
event_providers: list[EventProvider] = [
    TimeEventProvider(),
    ExpressionEventProvider(),
    PollEventProvider(),
]


def register_event_provider(provider: EventProvider):
    "Register an external event provider. Providers are tried in order."
    event_providers.append(provider)
    return provider


# Set by the application integration to report leaked command registrations.
command_gc_warning: Callable[[str], None] | None = None


class ScriptActionKeeper:
    """Type-checking registry for script command classes."""

    def __init__(self):
        self.scriptcommands: weakref.WeakValueDictionary[
            str, type[FunctionBlock]
        ] = weakref.WeakValueDictionary()
        self.debug_refs = {}

    def __setitem__(self, key, value: type[FunctionBlock]):
        if not isinstance(key, str):
            raise TypeError("Keys must be string function names")

        if not (isinstance(value, type) and issubclass(value, FunctionBlock)):
            raise TypeError("Script commands must be FunctionBlock subclasses")

        self.scriptcommands[key] = value

        manifest: CommandManifest = value.manifest()
        self._validate_manifest(key, value, manifest)

        def warn_chandler_gc(x):
            if command_gc_warning:
                command_gc_warning(key)

        self.debug_refs[key] = weakref.ref(value, warn_chandler_gc)

    def __getitem__(self, key):
        return self.scriptcommands[key]

    def __contains__(self, key):
        return key in self.scriptcommands

    def get(self, k, d):
        return self.scriptcommands.get(k, d)

    def _validate_manifest(
        self,
        name: str,
        func: type[FunctionBlock],
        manifest: CommandManifest,
    ) -> None:
        """Validate that the explicit manifest matches the call signature."""
        sig = inspect.signature(func.call)  # ty: ignore[missing-attribute]
        params = [p for p in sig.parameters if p != "self"]
        manifest_args = [arg["name"] for arg in manifest["args"]]

        if params != manifest_args:
            raise ValueError(
                f"Command '{name}' manifest args {manifest_args} "
                f"don't match signature params {params}"
            )


class Event:
    def __init__(self, name, val, timestamp=None):
        self.name = name
        self.value = val
        self.time = timestamp or time.time()
        self.millis = millis()


class BaseChandlerScriptContext:
    def __init__(
        self,
        parentContext: BaseChandlerScriptContext | None = None,
        gil: threading.RLock | None = None,
        functions: dict[str, Callable[..., Any]] | None = None,
        variables: dict[str, Any] | None = None,
        constants: dict[str, Any] | None = None,
        contextFunctions: dict[str, Callable[..., Any]] | None = None,
        contextName: str = "ScriptContext",
        wait_for_all_async_commands_callback: Callable[[], Any] | None = None,
    ):
        # Used so external code can give us a
        # way to wait for any custom events to be done.
        self.wait_for_all_async_commands_callback = (
            wait_for_all_async_commands_callback
        )

        # Used as a backup plan to be able to do things in a background thread
        # when doing so directly would cause a deadlock
        self.event_queue: list[Callable[[], Any]] = []

        # Map event names to loaded pipelines. Each pipeline is a dict with
        # an event name and a list of loaded commands.
        self.event_listeners: list[LoadedEventBindingPipeline] = []

        self.variables: dict[str, Any] = (
            variables if variables is not None else {}
        )
        self.commands = ScriptActionKeeper()

        self.children: dict[int, weakref.ref[BaseChandlerScriptContext]] = {}
        self.children_iterable: dict[
            int, weakref.ref[BaseChandlerScriptContext]
        ] = {}
        self.constants: dict[str, Any] = (
            constants if (constants is not None) else {}
        )
        self.contextName = contextName

        # Cache whether or not any binding is watching a variable.
        # False positives are acceptable, it's just a slight performance hit.
        self.need_refresh_for_variable: dict[str, bool] = {}

        # Used to track stuff like tag values that have timestamps
        # Tag value getters set it to the highest
        #  of the tag time and its current val.
        # Set it to 0, run an eval, the value gives
        #  you a time to use as event timestamp
        self.eval_times = 0

        # Used for detecting loops.  .d Must be 0 whenever we are not CURRENTLY,
        # as in right now, in this thread, executing an event. Not a pure stack
        # or semaphore, when you queue up an event, that event will run at one
        # higher than the event that created it, And always return to 0 when it
        # is not actively executing event code, to ensure that things not caused
        # directly by an event Don't have a nonzero depth.

        # It'ts not even tracking recursion really, more like async causation,
        # or parenthood back to an event not caused my another event.

        # The whole point is not to let an event create another event, which
        # runs the first event, etc.
        self.eventRecursionDepth = threading.local()

        # Should we propagate events to children
        self.propagateEvents = False

        # Used to allow objects named foo.bar to be accessed as actual
        # attributes of a foo obj,

        # Even though we use a flat list of vars.
        self.namespaces: dict[str, NamespaceGetter] = {}

        # Event providers subscribe once per event name. Events without a
        # matching provider can still be triggered explicitly.
        self.event_observables: dict[str, Observable] = {}
        self._subscribed_events: set[str] = set()
        self.pollrate = 1.0
        self.poller = None
        self.slowpoller = None
        selfid = id(self)

        # Stack to keep track of the $event variable for the current event we
        # are running, For nested events
        self.eventValueStack: list[Event] = []

        if parentContext:

            def delf(*a, **K):
                with lock:
                    del parentContext.children[selfid]
                    parentContext.children_iterable = (
                        parentContext.children.copy()
                    )

            with lock:
                parentContext.children[id(self)] = weakref.ref(self, delf)
                parentContext.children_iterable = parentContext.children.copy()

        self.parentContext = parentContext

        # Vars that have changed since last time we
        # Cleared the list. Used for telling the GUI
        # client about the current set of variables
        self.changedVariables: dict[str, Any] = {}

        functions = (functions or {}).copy()
        functions.update(globalUsrFunctions)

        c = {}
        # Wrap them, so the first param becomes this context object.

        def wrap(self, f):
            def wrapped(*a, **k):
                return f(self, *a, **k)

            return wrapped

        ctx_functions = contextFunctions or {}
        for i in ctx_functions:
            c[i] = wrap(self, ctx_functions[i])

        functions.update(c)

        self.functions = functions

        self.evaluator = simpleeval.SimpleEval(
            functions=functions, names=self._nameLookup
        )

        if not gil:
            self.gil = threading.RLock()
        else:
            self.gil = gil

    def waitForEvents(self, timeout=None):
        st = time.time()
        while self.event_queue:
            if timeout and time.time() - st > timeout:
                raise TimeoutError("Timed out waiting for events")
            time.sleep(0.001)

    def checkPollEvents(self):
        "Ask every polled-event observable to evaluate itself."
        with self.gil:
            observables = list(self.event_observables.values())

        for observable in observables:
            if observable.needs_polling:
                observable.poll()

    def do_async(self, f):
        self.event_queue.append(f)
        workers.do(self.doEventQueue)

    def doEventQueue(self, allowAsync=True):
        # Run all events in the queue, under the gil.
        while self.event_queue:
            if self.gil.acquire(timeout=20):
                # Run them all as one block
                try:
                    while self.event_queue:
                        try:
                            if self.event_queue:
                                self.event_queue.pop(False)()
                        except Exception:
                            logging.exception("Error in script context")
                finally:
                    self.gil.release()
            else:
                raise RuntimeError(
                    "Event queue stalled, Queued events are still buffered"
                )

    def onTimerChange(self, timer, nextRunTime):
        pass

    def lookup_command(self, c: str) -> type[FunctionBlock]:
        a = self.commands.get(c, None)
        if a:
            return a
        if self.parentContext:
            return self.parentContext.lookup_command(c)
        else:
            if c in predefinedcommands:
                return predefinedcommands[c]

        raise ValueError(f"No such command: {c}")

    def _runCommand(self, c: LoadedEventBindingCommand):
        # ContextCommands take precedence
        f: Callable[..., Any] = c["command"].call  # ty: ignore[missing-attribute]

        args = {}
        for i in c:
            if i != "command":
                args[i] = self.preprocessArgument(c[i])

        return f(**args)

    def stopAfterThisHandler(self):
        """Don't handle any more bindings for this event,
        but continue the current binding"""
        self.stopScriptFlag = True

    def event(self, evt, val=None, timestamp=None, sync=False):
        """Queue an event. Queued events run FIFO on a worker thread.

        sync=True runs the event immediately in the calling thread.
        """

        # Capture the depth we are at, so we can make sure that _event knows if
        # it was caused by another event.
        #
        try:
            depth = self.eventRecursionDepth.d
        except AttributeError:
            # Hasn't been set in this thread
            depth = 0

        def f():
            self._event(evt, val, depth, timestamp=timestamp)

        if len(self.event_queue) > 128:
            raise RuntimeError("Too Many queued events!!!")

        if sync:
            f()
        else:
            self.do_async(f)

    def _event(self, evt, val, depth, timestamp=None):
        handled = False

        # Tell any functions we call that they are running at elevated depth.
        self.eventRecursionDepth.d = depth + 1
        context_info.engine = self

        try:
            if self.eventRecursionDepth.d > 8:
                raise RecursionError(
                    "Cannot nest more than 8 events directly causing each other"
                )

            if not isinstance(val, Event):
                self.eventValueStack.append(Event(evt, val, timestamp))
            else:
                val.name = evt
                self.eventValueStack.append(val)

            context_info.event = (evt, val)
            self.variables["_"] = True if val is None else val

            self.stopScriptFlag = False
            try:
                for pipeline in self.event_listeners:
                    if evt == pipeline["event"]:
                        handled = True
                        if self.stopScriptFlag:
                            break
                        for command in pipeline["commands"]:
                            x = self._runCommand(command)
                            if x is None:
                                break
                            self.variables["_"] = x

            except Exception:
                logging.exception("Error running script command")
                self.event(
                    "script.error",
                    f"{self.contextName}\n{traceback.format_exc(chain=True)}",
                )
                raise

        finally:
            if self.eventValueStack:
                self.eventValueStack.pop()

            # We are done running the event, now we can set to 0 The depth must
            # be 0, because there is no event currently running till the queued
            # ones happen. This is not a stack or semaphore!
            self.eventRecursionDepth.d = 0
            context_info.event = None

        # #Propagate events to all children
        # if self.propagateEvents:
        #     for i in self.children_iterable:
        #         x = i()
        #         if x:
        #             x.event(i)
        #     del x

        return handled

    def preprocessArgument(self, a: Any):
        if isinstance(a, str):
            if not a:
                return None
            if a.startswith("="):
                return self.eval(a[1:])
            # Looks like a number, it is a number
            try:
                a = float(a)
            except Exception:  # pragma: no-cover - defensive teardown/best-effort path
                pass

        return a

    def eval(self, a: Any):
        return self.evaluator.eval(a)

    def addNamespace(self, name):
        """If name is foo, Makes variables named 'foo.bar'
        accessible via an actual foo obj.
        Kind of a hack to allow a flat list of vars"""

        self.namespaces[name] = NamespaceGetter(self.variables, name)

    def _nameLookup(self, n):
        if not isinstance(n, str):
            n = n.id

        if n == "event":
            return self.eventValueStack[-1]

        if n in self.variables:
            self.need_refresh_for_variable[n] = True
            return self.variables[n]

        if n in globalConstants:
            return globalConstants[n]

        if n in self.constants:
            return self.constants[n]

        if n in self.namespaces:
            return self.namespaces[n]

        raise NameError(f"No such name: {n}")

    def setVar(self, k: str, v: Any, force=False):
        """Set a variable.

        force=True bypasses specialVariableHook and automatic poll refresh,
        for internal values such as tag mirrors.
        """
        if not self.gil.acquire(timeout=10):
            raise RuntimeError("Could not get lock")
        try:
            if not force:
                self.specialVariableHook(k, v)

            self.variables[k] = v
            self.changedVariables[k] = v
            self.onVarSet(k, v)
            if not force:
                if k not in self.need_refresh_for_variable:
                    self.need_refresh_for_variable[k] = any(
                        self._binding_mentions(i, k)
                        for i in self.event_listeners
                    )
                if self.need_refresh_for_variable[k]:
                    self.checkPollEvents()
        finally:
            self.gil.release()

    def specialVariableHook(self, k: str, v: Any):
        "Called before setting a variable unless force=True."

    def _binding_mentions(
        self, pipeline: LoadedEventBindingPipeline, name: str
    ) -> bool:
        "True if the event name or an argument expression mentions name."
        if _mentions_name(pipeline["event"], name):
            return True
        for command in pipeline["commands"]:
            for key, value in command.items():
                if key == "command":
                    continue
                if isinstance(value, str) and _mentions_name(value, name):
                    return True
        return False

    def onVarSet(self, k: str, v: Any):
        pass

    def addBindings(self, b: list[EventBindingPipelineConfig]):
        """Add explicit dict-format bindings.

        Legacy list-format rules are rejected.
        """
        if not b:
            return
        if not isinstance(b, list) or not isinstance(b[0], dict):
            raise TypeError(
                "Legacy list-format rules are no longer supported. "
                "Use dict pipelines: [{'event': ..., 'commands': [...]}]"
            )
        self.addBindingsFromDict(b)

    def set_poll_rate(self, hz: float):
        if hz > 1000:
            hz = 1000
        if hz < 1:
            hz = 1

        self.pollrate = hz
        if not self.slowpoller:
            return
        self.slowpoller.interval = 1.0 / hz

    def _import_dict_bindings(self, rules: list[EventBindingPipelineConfig]):
        """Load explicit dict-format bindings.

        Args:
            rules: [{"event": "evt", "commands": [{"command": "name", ...}]}]
        """
        if not isinstance(rules, list):
            raise TypeError("Bindings must be a list")

        for rule in rules:
            if not isinstance(rule, dict):
                raise TypeError(
                    "Legacy list-format rules are no longer supported. "
                    "Use dict pipelines: [{'event': ..., 'commands': [...]}]"
                )
            event_name = rule.get("event")
            if not isinstance(event_name, str) or not event_name.strip():
                raise ValueError(f"Invalid or empty event name: {rule}")
            if not isinstance(rule.get("commands"), list):
                raise TypeError(f"Missing commands list: {rule}")

        rules = copy.deepcopy(rules)
        loaded_rules: list[LoadedEventBindingPipeline] = []
        has_now = False

        with self.gil:
            for rule in rules:
                event_name = rule["event"]
                if event_name == "now":
                    has_now = True

                actions: list[EventBindingCommandConfig] = rule["commands"]

                loaded_actions: list[LoadedEventBindingCommand] = []

                for action in actions:
                    cmd_name = action.get("command", "")
                    if not cmd_name:
                        raise ValueError(
                            "Missing command in action: " + str(action)
                        )

                    x = self.lookup_command(cmd_name)
                    cmd = x(self)

                    a: LoadedEventBindingCommand = action  # type: ignore
                    a["command"] = cmd

                    loaded_actions.append(a)
                loaded_rules.append(
                    {"event": event_name, "commands": loaded_actions}
                )

            self.event_listeners.extend(loaded_rules)

            # Bindings changed, so variable reference caches are stale.
            self.need_refresh_for_variable = {}

        if has_now:
            # The listener is intentionally kept so "now" can also be
            # triggered explicitly later.
            self.event("now")

        # Run once so polled expressions and tag lookups initialize.
        self.checkPollEvents()

    def addBindingsFromDict(self, rules: list[EventBindingPipelineConfig]):
        "Add explicit dict-format bindings."
        self._import_dict_bindings(rules)

    def onBindingAdded(self, evt: str):
        "Called when a binding is added that listens to evt."

    def _subscribe_event(self, event_name: str):
        if event_name in self._subscribed_events:
            return
        self._subscribed_events.add(event_name)

        for provider in event_providers:
            observable = provider.subscribe(event_name, self)
            if observable is not None:
                self.event_observables[event_name] = observable
                break

        self.onBindingAdded(event_name)

    def startTimers(self):
        """Subscribe to every bound event and start the poll loop if needed."""
        need_check = False
        with self.gil:
            for pipeline in self.event_listeners:
                self._subscribe_event(pipeline["event"])

            need_check = any(
                i.needs_polling for i in self.event_observables.values()
            )

            if need_check and not self.slowpoller:
                self.slowpoller = scheduler.schedule_repeating(
                    self.checkPollEvents, 1.0 / self.pollrate
                )

        # Run right away for faster response.
        if need_check:
            self.checkPollEvents()

    def poll(self):
        self.event("script.poll")

    def on_clearBindingsHook(self):
        pass

    def clearBindings(self):
        """Clear event bindings and associated data like timers."""
        with self.gil:
            for i in self.event_listeners:
                for j in i["commands"]:
                    if not isinstance(j["command"], StatelessFunction):
                        j["command"].close()

            # Cache is invalidated, bindings have changed.
            self.need_refresh_for_variable = {}

            self.event_listeners = []

            for observable in self.event_observables.values():
                observable.close()
            self.event_observables = {}
            self._subscribed_events = set()

            if self.poller:
                self.poller.unregister()
                self.poller = None

            if self.slowpoller:
                self.slowpoller.unregister()
                self.slowpoller = None

            self.on_clearBindingsHook()

    def clearState(self):
        """Only called manually at times like stopping a chandler group."""
        with self.gil:
            self.clearBindings()

            self.variables = {}
            self.changedVariables = {}
