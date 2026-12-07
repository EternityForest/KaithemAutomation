"""Kaithem-specific injections for the generic script binding engine."""

from __future__ import annotations

# SPDX-License-Identifier: GPL-3.0-or-later
from typing import Any

from kaithem.api import lifespan

from .. import scriptbindings, settings_overrides, tagpoints, util
from ..scriptbindings import BaseChandlerScriptContext, FunctionBlock


def cfg(key: str):
    "Read a Kaithem setting override."
    return settings_overrides.get_val(key)


scriptbindings.globalUsrFunctions["cfg"] = cfg

scriptbindings.set_rrule_selector_factory(util.get_rrule_selector)


def _warn_command_gc(key: str):
    if not lifespan.is_shutting_down:
        print(f"Chandler action {key} is no longer valid")


scriptbindings.command_gc_warning = _warn_command_gc


class SetTag(FunctionBlock):
    doc = (
        "Set a Tagpoint. If a priority is given, set the given claim priority."
    )
    args = [
        {
            "name": "tag",
            "type": "TagpointName",
            "default": "foo",
        },
        {"name": "value", "type": "any", "default": "=0"},
        {"name": "priority", "type": "number", "default": "0"},
    ]

    def __init__(self, ctx: BaseChandlerScriptContext, *args, **kwargs):
        super().__init__(ctx, *args, **kwargs)
        self.tagpoints = {}
        self.tagClaims = {}

    def close(self):
        for i in self.tagClaims:
            if not self.tagClaims[i].name == "default":
                self.tagClaims[i].release()
        self.tagClaims = {}

    def call(
        self,
        tag="chandlerscript_tag_foo",
        value: float | int | str = 0,
        priority=0,
    ):
        """Set a Tagpoint.

        If a priority is given, set the given claim priority, and the claim
        will persist until it is released or the group is stopped.

        If priority empty or zero, just set the default base value layer,
        and the value will stay until overwritten or the tag is deleted.

        Use a value of None to unset existing tags. If the tag does not
        exist, the type is auto-guessed based on the type of the value.
        None will silently return and do nothing if the tag does not exist.
        """

        if not tag[0] == "/":
            tag = f"/{tag}"

        if value is None:
            claim = self.tagClaims.pop(tag, None)
            if claim is not None and claim.name != "default":
                claim.release()
            return True

        tagType = (
            tagpoints.StringTag if isinstance(value, str) else tagpoints.Tag
        )

        if str(priority).strip():
            priority = float(priority)
        else:
            priority = None

        if tag in self.tagClaims:
            tc = self.tagClaims[tag]
            tc.set(value)
            self.get_script_context().setVar(f"$tag:{tag}", value, True)
        else:
            self.tagpoints[tag] = tagType(tag)

            if priority:
                tc = tagType(tag).claim(
                    value=value,  # type: ignore
                    priority=priority,
                    name="ChandlerFunctionBlock",
                )
            else:
                tc = tagType(tag).default_claim

            self.tagClaims[tag] = tc

            tc.set(value)
            self.get_script_context().setVar(f"$tag:{tag}", value, True)

        return True


scriptbindings.predefinedcommands["set_tag"] = SetTag

# Re-exported for consumers that need all available commands.
predefinedcommands = scriptbindings.predefinedcommands


class ChandlerScriptContext(BaseChandlerScriptContext):
    "Script context with Kaithem tagpoint support."

    def onTagChange(self, tagname, val, timestamp):
        """We make a best effort to run this synchronously. If we cannot,
        We let the background thread handle it.
        """

        def f():
            if isinstance(val, str) and len(val) > 16000:
                raise RuntimeError(f"{tagname} val too long for chandlerscript")
            self.setVar(f"$tag:{tagname}", val, True)
            self.checkPollEvents()

        if len(self.event_queue) > 128:
            raise RuntimeError("Too Many queued events!!!")

        # All tag point changes happen async
        self.do_async(f)

    def setupTag(self, tag: tagpoints.GenericTagPointClass[Any]):
        if tag.name in self.tagpoints:
            return

        def onchange(v, ts, an):
            self.onTagChange(tag.name, v, ts)

        tag.subscribe(onchange)
        self.tagHandlers[tag.name] = (tag, onchange)
        self.tagpoints[tag.name] = tag

    def canGetTagpoint(self, t: str):
        if t not in self.tagpoints and len(self.tagpoints) > 128:
            raise RuntimeError("Too many tagpoints")
        return t

    def specialVariableHook(self, k, v):
        if k.startswith("$tag:"):
            raise NameError(
                "Tagpoint variables are not writable. "
                "Use setTag(name, value, claimPriority)"
            )

    def on_clearBindingsHook(self):
        for i in self.tagHandlers:
            self.tagHandlers[i][0].unsubscribe(self.tagHandlers[i][1])

            try:
                self.setVar(f"$tag:{i}", "Unsubscribed", force=True)
            except Exception:
                pass

        # Clear all the tagpoints that we may have been watching for changes
        self.tagHandlers = {}
        self.tagpoints: dict[str, tagpoints.GenericTagPointClass[Any]] = {}

    def __init__(self, *a, **k):
        BaseChandlerScriptContext.__init__(self, *a, **k)

        self.tagHandlers = {}
        self.tagpoints: dict[str, tagpoints.GenericTagPointClass[Any]] = {}

        self.pollrate = 1.0

        def tagpoint(t):
            tagName = self.canGetTagpoint(t)
            if not tagName:
                raise RuntimeError(f"It seems you do not have access to:{t}")
            tag = tagpoints.Tag(tagName)
            self.setupTag(tag)
            self.setVar(f"$tag:{tag.name}", tag.value, True)
            self.eval_times = max(tag.timestamp, self.eval_times)
            return tag.value

        def stringtagpoint(t):
            tagName = self.canGetTagpoint(t)
            if not tagName:
                raise RuntimeError(f"It seems you do not have access to:{t}")
            tag = tagpoints.StringTag(tagName)
            self.setupTag(tag)
            self.setVar(f"$tag:{tag.name}", tag.value, True)
            self.eval_times = max(tag.timestamp, self.eval_times)
            return tag.value

        c = {}

        c["tagValue"] = tagpoint
        c["tv"] = tagpoint

        c["stringTagValue"] = stringtagpoint
        c["stv"] = stringtagpoint

        self.functions.update(c)
