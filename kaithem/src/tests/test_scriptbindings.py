import datetime
import time

import pytest

from kaithem.src import scriptbindings
from kaithem.src.scriptbindings import (
    BaseChandlerScriptContext,
    Observable,
    ScriptActionKeeper,
    StatelessFunction,
)


def set_got_commands(*names: str):
    return [{"command": "set", "name": name, "value": "=_"} for name in names]


def wait_for(predicate, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    assert predicate()


def test_explicit_event_without_provider():
    ctx = BaseChandlerScriptContext()
    try:
        ctx.addBindings(
            [
                {
                    "event": "custom.event",
                    "commands": set_got_commands("got"),
                }
            ]
        )
        ctx.startTimers()

        assert "custom.event" not in ctx.event_observables

        ctx.event("custom.event", 5, sync=True)
        assert ctx.variables["got"] == 5
    finally:
        ctx.clearBindings()


def test_now_runs_and_stays_bound():
    ctx = BaseChandlerScriptContext()
    try:
        ctx.addBindings([{"event": "now", "commands": set_got_commands("got")}])
        wait_for(lambda: "got" in ctx.variables)
        assert ctx.variables["got"] is True

        # It is not removed after the first run.
        ctx.event("now", 2, sync=True)
        assert ctx.variables["got"] == 2
    finally:
        ctx.clearBindings()


def test_expression_and_truthy_expression_events():
    ctx = BaseChandlerScriptContext()
    try:
        ctx.setVar("x", 0)
        ctx.addBindings(
            [
                {"event": "=x", "commands": set_got_commands("always")},
                {"event": "=^x", "commands": set_got_commands("truthy")},
            ]
        )
        ctx.startTimers()
        wait_for(lambda: "always" in ctx.variables)

        assert ctx.variables["always"] == 0
        assert "truthy" not in ctx.variables

        ctx.setVar("x", 3)
        wait_for(lambda: "truthy" in ctx.variables)

        assert ctx.variables["always"] == 3
        assert ctx.variables["truthy"] == 3
    finally:
        ctx.clearBindings()


def test_set_var_only_refreshes_referenced_variables():
    ctx = BaseChandlerScriptContext()
    try:
        ctx.setVar("watched", 0)
        ctx.addBindings(
            [{"event": "=^watched", "commands": [{"command": "pass"}]}]
        )
        ctx.startTimers()

        ctx.setVar("unrelated", 1)
        assert ctx.need_refresh_for_variable["unrelated"] is False

        ctx.setVar("watched", 1)
        assert ctx.need_refresh_for_variable["watched"] is True
    finally:
        ctx.clearBindings()


class _RecordingObservable(Observable):
    def __init__(self, context, event_name):
        super().__init__(context, event_name)
        self.emitted = []

    def emit(self, value=None, timestamp=None, sync=False):
        self.emitted.append(value)
        super().emit(value, timestamp=timestamp, sync=sync)


class _NeverProvider:
    def subscribe(self, event_name, context):
        return None


class _TestProvider:
    def __init__(self):
        self.observable = None

    def subscribe(self, event_name, context):
        if event_name == "provider.event":
            self.observable = _RecordingObservable(context, event_name)
            return self.observable
        return None


def test_event_provider_first_match_and_close():
    never = _NeverProvider()
    provider = _TestProvider()
    scriptbindings.event_providers.extend([never, provider])
    ctx = BaseChandlerScriptContext()
    try:
        ctx.addBindings(
            [
                {
                    "event": "provider.event",
                    "commands": set_got_commands("got"),
                }
            ]
        )
        ctx.startTimers()

        observable = ctx.event_observables["provider.event"]
        assert isinstance(observable, _RecordingObservable)

        observable.emit(9, sync=True)
        assert observable.emitted == [9]
        assert ctx.variables["got"] == 9

        ctx.clearBindings()
        assert observable.closed
        assert ctx.event_observables == {}
    finally:
        scriptbindings.event_providers.remove(never)
        scriptbindings.event_providers.remove(provider)


def test_observable_emit_after_close_does_nothing():
    ctx = BaseChandlerScriptContext()
    observable = Observable(ctx, "closed.event")
    observable.close()
    observable.emit(1, sync=True)
    assert ctx.variables == {}


class _FakeSelector:
    def __init__(self):
        self.after_calls = 0

    def after(self, ref, inc):
        self.after_calls += 1
        return datetime.datetime.now() + datetime.timedelta(hours=1)


def test_time_event_provider():
    selectors = []
    original_factory = scriptbindings._rrule_selector_factory

    def factory(rule, ref):
        selector = _FakeSelector()
        selectors.append((rule, selector))
        return selector

    scriptbindings.set_rrule_selector_factory(factory)

    class TimeContext(BaseChandlerScriptContext):
        def __init__(self):
            self.timer_changes = []
            super().__init__()

        def onTimerChange(self, timer, nextRunTime):
            self.timer_changes.append((timer, nextRunTime))

    ctx = TimeContext()
    try:
        ctx.addBindings(
            [{"event": "@daily", "commands": [{"command": "pass"}]}]
        )
        ctx.startTimers()

        observable = ctx.event_observables["@daily"]
        assert isinstance(observable, scriptbindings.TimeObservable)
        assert observable.nextruntime > time.time()
        assert selectors[0][0] == "daily"
        assert ctx.timer_changes[0][0] == "@daily"

        ctx.clearBindings()
        assert observable.closed
    finally:
        scriptbindings.set_rrule_selector_factory(original_factory)
        ctx.clearBindings()


def test_empty_time_event_is_rejected():
    original_factory = scriptbindings._rrule_selector_factory
    ctx = BaseChandlerScriptContext()
    scriptbindings.set_rrule_selector_factory(lambda r, ref: _FakeSelector())
    try:
        ctx.addBindings([{"event": "@", "commands": [{"command": "pass"}]}])
        with pytest.raises(ValueError):
            ctx.startTimers()
    finally:
        scriptbindings.set_rrule_selector_factory(original_factory)
        ctx.clearBindings()


def test_legacy_rules_are_rejected():
    ctx = BaseChandlerScriptContext()
    with pytest.raises(TypeError):
        ctx.addBindings([["event", [["pass"]]]])  # type: ignore
    with pytest.raises(TypeError):
        ctx.addBindingsFromDict([["event", [["pass"]]]])  # type: ignore


def test_invalid_bindings_are_rejected():
    ctx = BaseChandlerScriptContext()
    with pytest.raises(ValueError):
        ctx.addBindings([{"event": "", "commands": []}])
    with pytest.raises(TypeError):
        ctx.addBindings([{"event": "e", "commands": "bad"}])  # type: ignore
    with pytest.raises(ValueError):
        ctx.addBindings([{"event": "e", "commands": [{}]}])


def test_script_action_keeper_requires_manifests():
    keeper = ScriptActionKeeper()

    class Good(StatelessFunction):
        doc = "good"
        args = [{"name": "x", "type": "str", "default": ""}]

        def call(self, x):
            return x

    keeper["good"] = Good
    assert keeper["good"] is Good

    with pytest.raises(TypeError):
        keeper["bad"] = lambda: None  # type: ignore

    class Bad(StatelessFunction):
        doc = "bad"
        args = [{"name": "x", "type": "str", "default": ""}]

        def call(self, y):
            return y

    with pytest.raises(ValueError):
        keeper["bad"] = Bad


def test_event_timestamp_is_preserved():
    seen = []

    class RecordTime(StatelessFunction):
        doc = "record time"
        args = []

        def call(self):
            seen.append(self.get_script_context().eventValueStack[-1].time)
            return True

    ctx = BaseChandlerScriptContext()
    ctx.commands["record_time"] = RecordTime
    try:
        ctx.addBindings(
            [{"event": "timed", "commands": [{"command": "record_time"}]}]
        )
        ctx.event("timed", 1, timestamp=12345, sync=True)
        assert seen[-1] == 12345
    finally:
        ctx.clearBindings()


def test_special_variable_hook_and_force():
    class CheckedContext(BaseChandlerScriptContext):
        def specialVariableHook(self, k, v):
            if k.startswith("$"):
                raise NameError("special")

    ctx = CheckedContext()
    with pytest.raises(NameError):
        ctx.setVar("$x", 1)
    ctx.setVar("$x", 1, force=True)
    assert ctx.variables["$x"] == 1


def test_context_functions_are_available():
    def addone(ctx, x):
        return x + 1

    ctx = BaseChandlerScriptContext(contextFunctions={"addone": addone})
    assert ctx.eval("addone(1)") == 2


def test_context_name_is_preserved():
    ctx = BaseChandlerScriptContext(contextName="mycontext")
    assert ctx.contextName == "mycontext"


def test_poll_rate_is_clamped():
    ctx = BaseChandlerScriptContext()
    ctx.set_poll_rate(0)
    assert ctx.pollrate == 1
    ctx.set_poll_rate(10000)
    assert ctx.pollrate == 1000
