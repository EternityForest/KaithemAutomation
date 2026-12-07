import time
import uuid

import pytest

from kaithem.src import scriptbindings, tagpoints
from kaithem.src.chandler import scriptbindings_integration as integration


def wait_for(predicate, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    assert predicate()


def unique_tag(prefix: str = "/scriptbindings_test_"):
    return prefix + uuid.uuid4().hex


def test_integration_injects_cfg_and_set_tag():
    assert "cfg" in scriptbindings.globalUsrFunctions
    assert scriptbindings.predefinedcommands["set_tag"] is integration.SetTag

    ctx = integration.ChandlerScriptContext()
    assert "cfg" in ctx.functions
    assert ctx.lookup_command("set_tag") is integration.SetTag


def test_set_tag_and_tag_value():
    ctx = integration.ChandlerScriptContext()
    in_name = unique_tag()
    out_name = unique_tag()

    in_tag = tagpoints.Tag(in_name)
    in_tag.value = 5
    initial_subscribers = len(in_tag._subscribers)

    block = integration.SetTag(ctx)
    try:
        assert ctx.eval(f"tv('{in_name}')") == 5

        block.call(out_name, "hello")
        assert tagpoints.StringTag(out_name).value == "hello"

        assert block.call(out_name, None) is True
        assert out_name not in block.tagClaims
    finally:
        block.close()
        ctx.clearBindings()

    assert len(in_tag._subscribers) == initial_subscribers


def test_tag_change_triggers_poll():
    ctx = integration.ChandlerScriptContext()
    name = unique_tag()
    tag = tagpoints.Tag(name)
    tag.value = 0

    try:
        ctx.addBindings(
            [
                {
                    "event": f"=^tv('{name}')",
                    "commands": [
                        {"command": "set", "name": "got", "value": "=_"}
                    ],
                }
            ]
        )
        ctx.startTimers()

        assert "got" not in ctx.variables

        tag.value = 1
        wait_for(lambda: ctx.variables.get("got") == 1)
    finally:
        ctx.clearBindings()


def test_tag_variables_are_not_writable():
    ctx = integration.ChandlerScriptContext()
    with pytest.raises(NameError):
        ctx.setVar("$tag:/not_writable", 1)
    ctx.setVar("$tag:/not_writable", 1, force=True)
    assert ctx.variables["$tag:/not_writable"] == 1
