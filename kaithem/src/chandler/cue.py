"""
This is largely a data class and indexing for Cue objects.
Cues always belongs to groups, they are very much tightly coupled.
Be aware of the circular import with groups.py

The class loads its __slots__ from a schema at runtime.

"""

from __future__ import annotations

import copy
import datetime
import json
import logging
import time
import traceback
import uuid
import weakref
from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING, Any, override

from scullery import messagebus, scheduling, snake_compat
from typing_extensions import TypedDict

from kaithem.src.validation_util import validate_args

from .. import schemas, scriptbindings, util
from . import core
from .core import disallow_special
from .global_actions import ShortcutCodeListener, normalize_shortcut

if TYPE_CHECKING:
    from .groups import Group


cues: weakref.WeakValueDictionary[str, Cue] = weakref.WeakValueDictionary()

# All the properties that can be saved and loaded
# are actually defined in the schema
cue_schema = schemas.get_schema("chandler/cue")

# These are in the schema but the corresponding entry on the object has
# an underscore and there's getters and setters.
stored_as_property = [
    "markdown",
    "track",
    "sound",
    "slide",
    "shortcut",
    "length_randomize",
    "rules",
    "inherit_rules",
    "rules_poll_rate",
    "length",
    "schedule_at",
    "sound_loops",
]

slots = list(cue_schema["properties"].keys()) + [
    "id",
    "closing",
    "changed",
    "name",
    "group",
    "inherit",
    "onEnter",
    "onExit",
    "shortcut_listener",
    "error_lockout",
    "scheduler_object",
    "_scheduled_func",
    "_provider",
    "__weakref__",
]
s2 = []
for i in slots:
    if i not in stored_as_property:
        s2.append(i)
    else:
        s2.append("_" + i)
slots = s2


allowedCueNameSpecials = "_~."


def upgrade_legacy_lighting_values(d: dict[str, Any]):
    if "values" not in d:
        return d

    collected_imported: list[EffectData] = []

    for i in d["values"]:
        collected_imported.append(
            {
                "type": "direct",
                "id": str(uuid.uuid4()),
                "config": {},
                "keypoints": [
                    {
                        "target": i,
                        "values": d[i],
                    }
                    for i in d
                ],
            }
        )

    logging.warning("Upgrading legacy lighting values")

    messagebus.post_message(
        "/system/notifications/warnings/",
        "Upgrading legacy lighting value format, please re-save the board.",
    )

    d.pop("values")
    d["lighting_effects"] = collected_imported


def number_to_shortcut(number: int | float | str):
    s = str((Decimal(number) / 1000).quantize(Decimal("0.001")))
    # https://stackoverflow.com/questions/11227620/drop-trailing-zeros-from-decimal
    s = s.rstrip("0").rstrip(".") if "." in s else s
    return s


def fnToCueName(fn: str):
    """
    Convert the given file name to a cue name that is more human-readable
     And suitable for use as a cue name
    Takes a string `fn` as input and returns a processed cue name string.
    """
    num = None
    try:
        num = float(fn.split(" ")[0].strip())
        fn = fn.split(" ", 1)[1]
    except Exception:  # pragma: no-cover - defensive teardown/best-effort path
        pass

    try:
        if num is None:
            num = float(fn.split("_")[0].strip())
            fn = fn.split("_", 1)[1]

    except Exception:  # pragma: no-cover - defensive teardown/best-effort path
        pass

    try:
        if num is None:
            num = float(fn.split("-")[0].strip())
            fn = fn.split("-", 1)[1]

    except Exception:  # pragma: no-cover - defensive teardown/best-effort path
        pass

    try:
        if num is None:
            num = float(fn.split(".")[0].strip())
            fn = fn.split(".", 1)[1]
    except Exception:  # pragma: no-cover - defensive teardown/best-effort path
        pass

    fn = fn.lstrip("-_~#.")
    fn = fn.strip()

    if "." in fn:
        fn = ".".join(fn.split(".")[:-1])

    # Nicely Handle stuff of the form "84. trackname"
    if num is not None:
        num = f"{num:.4f}".rstrip("0").rstrip(".")
        fn = f"track_{num}_{fn.split('.', 1)[-1].strip()}"

    fn = fn.replace("-", "_")
    fn = fn.replace(":", "_")

    # Sometimes used as a stylized S
    fn = fn.replace("$", "S")
    fn = fn.replace("@", "_at_")

    # Usually going to be the number sign, we can ditch
    fn = fn.replace("#", "")

    # Handle spaces already there or not
    fn = fn.replace(" & ", " and ")
    fn = fn.replace("&", " and ")
    fn = fn.replace(" ", "_")

    for i in r"""\~!@#$%^&*()+`-=[]\{}|;':"./,<>?""":
        if i not in allowedCueNameSpecials:
            fn = fn.replace(i, "")

    if fn[0] in "1234567890":
        fn = "x" + fn

    # Largely for freesound
    fn = fn.replace("__", "_")
    fn = fn.replace("__", "_")

    return fn


cue_provider_types: dict[str, type[CueProvider]] = {}


def recalc_all_cue_schedules(*_a, **_k):
    for i in cues.values():
        i.schedule()


messagebus.subscribe("/system/time_adjusted", recalc_all_cue_schedules)


class CueProvider:
    def __init__(self, url: str, group: Group, *_a: Any, **_k: Any):
        self.discovered_cues: dict[str, Cue] = {}
        self.url = url
        self.group = group
        # Some subclasses may import from a dire and we also want that to
        # be a media dir
        self.dir: str = ""

    def get_dir_for_cue(self, cue: Cue) -> str | None:
        """If cue is from filesystem, return the folder it came from"""
        return None

    def save_cue(self, cue: Cue):
        # Save user changes to a cue
        raise NotImplementedError

    def scan_cues(self) -> dict[str, Cue]:
        """Given a group, return a list of the cues we
        provide to that group, indexed by ID.

        Also updates the `discovered_cues` attribute with the new cues.

        This method must not blow away user changes to cues, it must just return
        the same old cue for ones that still exists, however it can
        just not return a certain cue if it doesn't exist.
        """
        raise NotImplementedError

    def delete_saved_user_cue_data(self, cue: Cue):
        raise NotImplementedError

    def validate_property_update(self, cue: Cue, prop: str, value: Any):
        return value


property_update_handlers: dict[str, list[Callable[[Cue, str, Any], None]]] = {}


def add_cue_property_update_handler(
    name: str, handler: Callable[[Cue, str, Any], None]
):
    if name not in property_update_handlers:
        property_update_handlers[name] = []
    property_update_handlers[name].append(handler)


first_property_error_while_loading: list[bool] = [False]


class Keypoint(TypedDict, extra_items=Any):
    # Universe or fixture
    target: str
    values: dict[str, int | float | str | None]


class EffectData(TypedDict):
    type: str
    config: dict[str, Any]
    keypoints: list[Keypoint]
    id: str


class Cue:
    "A static set of values with a fade in and out duration"

    __slots__ = slots

    def __init__(
        self,
        parent: Group,
        name: str,
        number: int | None = None,
        forceAdd: bool = False,
        id: str | None = None,
        onEnter: Callable[..., Any] | None = None,
        onExit: Callable[..., Any] | None = None,
        provider: str | None = None,
        insert_after_number: int | None = None,
        **kw: Any,
    ):
        self.group: weakref.ref[Group] = weakref.ref(parent)

        # If a Cue Provider is specified, we do not save it to
        # The show file like normal, the provider will tell us how to save it
        self._provider: str = ""

        # declare vars.
        # Cannot enter cue because it loaded with errors
        self.error_lockout: bool = False

        self.shortcut_listener: ShortcutCodeListener | None = None

        # Used for the deletion cleanup, mostly
        # Just for shortcuts.
        self.closing: bool = False

        self.name: str
        self.number: int
        self._inherit_rules: str
        self.reentrant: bool
        self.sound_volume: float | str
        self._sound_loops: int
        self.named_for_sound: bool
        self.notes: str
        self.alpha: float
        self.fade_in: float
        self.sound_fade_out: float
        self.sound_fade_in: float
        self._length: float | str = 0
        self.rel_length: bool = False
        self._length_randomize: float
        self._rules_poll_rate: float = 1.0
        self.next_cue: str
        self._track: bool = False
        self._shortcut: str
        self.trigger_shortcut: str
        self._sound: str = ""
        self._slide: str = ""
        self.sound_output: str
        self.sound_start_position: str | int | float
        self.media_speed: str
        self.media_wind_up: str
        self.media_wind_down: str
        self.probability: float | str
        self.media_commands: list[dict[str, Any]] = []

        self.lighting_effects: list[EffectData]
        """
        Outer dict is the effect, inner is the universe,
        innermost is the channel
        Normally we have exactly one effect called "direct",
        where we directly set channel values.
        """
        self.checkpoint: bool
        self.label_image: str
        self.metadata: dict[str, str | int | float | bool | None]

        self._markdown: str = kw.get("markdown", "").strip()

        self._sound = ""
        self._rules: list[scriptbindings.EventBindingPipelineConfig] = []

        # Natural language recurring start tim
        self._schedule_at: str = ""
        self.scheduler_object: scheduling.Event | None = None
        self._scheduled_func: Callable[..., Any] | None = None

        if id:
            disallow_special(id)

        if not name.strip():
            raise ValueError("Cue name cannot be empty")
        if not name.strip() == name:
            raise ValueError("Cue name cannot have leading or trailing spaces")

        disallow_special(name, allowedCueNameSpecials)
        if name[0] in "1234567890":
            name = "x" + name

        # This is so we can loop through them and push to gui
        self.id: str = id or uuid.uuid4().hex

        if self.id in cues:
            raise ValueError("Cue ID already exists")

        self.name = name

        if insert_after_number is not None:
            self.number = parent.get_number_for_new_cue(
                after=insert_after_number
            )
        else:
            # Odd circular dependency
            try:
                self.number = number or parent.cues_ordered[-1].number + 5000
            except Exception:
                self.number = 5000

        upgrade_legacy_lighting_values(kw)
        # Set up all the underscore internal vals for
        # the properties before settingthe actual
        # properties
        for i in cue_schema["properties"]:
            if i in stored_as_property:
                setattr(
                    self,
                    "_" + i,
                    copy.deepcopy(cue_schema["properties"][i]["default"]),
                )

        # Most of the data is loaded here based on what's in the schema
        for i in cue_schema["properties"]:
            # number is special because of auto increment
            if not i == "number":
                if i in kw:
                    try:
                        setattr(self, i, kw[i])
                    except Exception:
                        self.error_lockout = True
                        setattr(
                            self,
                            i,
                            copy.deepcopy(
                                cue_schema["properties"][i]["default"]
                            ),
                        )
                        logging.exception(
                            "Failed to set "
                            + i
                            + " on cue to "
                            + util.saferepr(kw[i])
                        )
                        if not first_property_error_while_loading[0]:
                            first_property_error_while_loading[0] = True
                            messagebus.post_message(
                                "/system/notifications/errors",
                                "Invalid value for "
                                + i
                                + " on cue "
                                + self.name
                                + ". Only first such error notified",
                            )
                else:
                    setattr(
                        self,
                        i,
                        copy.deepcopy(cue_schema["properties"][i]["default"]),
                    )

        for i in kw:
            if i not in cue_schema["properties"]:
                logging.error(
                    "Unknown cue data key "
                    + i
                    + " loading anyway but data may be lost"
                )

        self._rules = self.validate_rules(self._rules)
        self._migrate_legacy_media()

        # Now unused
        # self.script = script
        self.onEnter = onEnter
        self.onExit = onExit

        parent._add_cue(self, forceAdd=forceAdd)

        cues[self.id] = self
        self.push()

        # Do last so that the provider's validation stuff doesn't have to deal
        # with half set up cues
        self._provider = (provider or "").strip()

    @override
    def __setattr__(self, name: str, value: Any) -> None:
        if not hasattr(self, "group"):
            if name == "group":
                object.__setattr__(self, name, value)
                return

        g = self.group()
        if not g:
            if name != "group":
                logging.error(
                    "Cue "
                    + self.name
                    + " is an invalid cue because it has no group, can't set "
                    + name
                )
            return

        if name == "_provider":
            object.__setattr__(self, name, value)
            return

        if self._provider:
            p = g.get_cue_provider(self._provider)
            p.validate_property_update(self, name, value)

        object.__setattr__(self, name, value)
        if name in property_update_handlers:
            for i in property_update_handlers[name]:
                i(self, name, value)

    @property
    def is_active(self):
        g = self.group()
        if hasattr(g, "cue"):
            if g and g.cue is self:
                return True
        return False

    @property
    def provider(self):
        return self._provider

    @provider.setter
    def provider(self, value: str):
        raise RuntimeError("Provider is read only")

    def _migrate_legacy_media(self):
        """Turn legacy sound/slide fields into media_commands, once.

        Runs at load: a cue that already has media_commands keeps them
        as-is.  Otherwise a legacy sound becomes a play command on the
        default channel and a legacy slide becomes a play command on
        the "slide" channel, both routed to screen: outputs (the
        group's default screen, typically its virtual screen) unless
        the legacy sound_output named a JACK device.  The legacy
        fields are then cleared so the next save drops them; cue-exit
        fades (sound_fade_out/media_wind_down) have no equivalent and
        are dropped, replaced by explicit stop commands.
        """
        if self.media_commands:
            return
        if not (self._sound or self._slide):
            return

        commands: list[dict[str, Any]] = []

        if self._sound and self._sound != "__keep__":
            cmd: dict[str, Any] = {"op": "play", "file": self._sound}
            out = str(getattr(self, "sound_output", "") or "")
            if out == "groupwebplayer":
                cmd["output"] = "screen:"
            elif out:
                cmd["output"] = "jack:" + out
            if getattr(self, "sound_volume", 1) not in (1, "1", ""):
                cmd["volume"] = self.sound_volume
            loops = getattr(self, "_sound_loops", 0)
            if loops and (loops < 0 or loops > 900_000_000):
                # Legacy "-1" was stored as a huge sentinel by the
                # sound_loops setter; both spell forever.
                cmd["loop_forever"] = True
            elif loops and loops > 1:
                cmd["loops"] = loops
            if getattr(self, "sound_start_position", 0) not in (0, "0", ""):
                cmd["start"] = self.sound_start_position
            if getattr(self, "media_speed", 1) not in (1, "1", ""):
                cmd["speed"] = self.media_speed
            if getattr(self, "media_wind_up", 0) not in (0, "0", ""):
                cmd["wind_up"] = self.media_wind_up
            fade_in = getattr(self, "sound_fade_in", 0)
            if fade_in not in (0, "0", ""):
                # -1 meant "no fade, ignore group crossfade"; in the
                # new model that is an explicit crossfade of 0.
                cmd["crossfade"] = (
                    0 if float(fade_in or 0) < 0 else fade_in
                )
            commands.append(cmd)

        if self._slide:
            commands.append(
                {"op": "play", "channel": "slide", "file": self._slide,
                 "output": "screen:"}
            )

        self.media_commands = commands
        self._sound = ""
        self._slide = ""
        logging.info(
            "Migrated legacy media on cue %s to media_commands", self.name
        )

    def _sync_legacy_media_to_commands(self):
        """Reflect post-construction legacy sound/slide writes as commands.

        Load-time migration runs in __init__; scripts and tests that
        assign cue.sound/cue.slide afterwards must still take effect.
        The first play command on the default/slide channel is
        created or updated from the legacy fields; clearing a legacy
        field removes its command.
        """
        if not hasattr(self, "media_commands"):
            return

        def upsert(channel: str, build):
            for cmd in self.media_commands:
                if cmd.get("op") == "play" and cmd.get("channel", "") == channel:
                    built = build()
                    if built is None:
                        self.media_commands.remove(cmd)
                    else:
                        cmd.update(built)
                        cmd.pop("loop_forever", None) if not built.get("loop_forever") else None
                    return
            built = build()
            if built is not None:
                self.media_commands.append(built)

        def sound_cmd():
            if not self._sound or self._sound == "__keep__":
                return None
            cmd: dict[str, Any] = {"op": "play", "file": self._sound}
            out = str(getattr(self, "sound_output", "") or "")
            cmd["output"] = (
                "screen:" if out == "groupwebplayer"
                else ("jack:" + out if out else "screen:")
                if not self.media_commands else out or "screen:"
            )
            # Preserve any output already chosen on the existing
            # command; only the legacy spelling routes here.
            for existing in self.media_commands:
                if existing.get("op") == "play" and not existing.get("channel"):
                    cmd["output"] = existing.get("output", cmd["output"])
                    break
            if getattr(self, "sound_volume", 1) not in (1, "1", ""):
                cmd["volume"] = self.sound_volume
            loops = getattr(self, "_sound_loops", 0)
            if loops and (loops < 0 or loops > 900_000_000):
                cmd["loop_forever"] = True
            elif loops and loops > 1:
                cmd["loops"] = loops
            if getattr(self, "sound_start_position", 0) not in (0, "0", ""):
                cmd["start"] = self.sound_start_position
            if getattr(self, "media_speed", 1) not in (1, "1", ""):
                cmd["speed"] = self.media_speed
            if getattr(self, "media_wind_up", 0) not in (0, "0", ""):
                cmd["wind_up"] = self.media_wind_up
            fade_in = getattr(self, "sound_fade_in", 0)
            if fade_in not in (0, "0", ""):
                cmd["crossfade"] = (
                    0 if float(fade_in or 0) < 0 else fade_in
                )
            return cmd

        def slide_cmd():
            if not self._slide:
                return None
            return {
                "op": "play",
                "channel": "slide",
                "file": self._slide,
                "output": "screen:",
            }

        upsert("", sound_cmd)
        upsert("slide", slide_cmd)

    def get_fixture_keypoint(
        self, effect: str, fixture: str
    ) -> Keypoint | None:
        """Return the keypoint targetting the given fixture,
        or None if not found"""
        fx = self.get_effect_by_id(effect)
        if not fx:
            return None
        for k in fx["keypoints"]:
            if k["target"] == fixture:
                return k
        return None

    def get_effect_by_id(self, id: str) -> EffectData | None:
        for k in self.lighting_effects:
            if k["id"] == id:
                return k
        return None

    @override
    def __repr__(self):
        gr = None
        if hasattr(self, "group"):
            gr = self.group()
        ac = False
        if gr:
            g = gr.name
            if hasattr(gr, "cue") and gr.cue is self:
                ac = gr.cue is self
        else:
            g = "None"
        try:
            return f"Cue({self.name}, id={self.id}, group={g}, active={ac})"
        except Exception:
            return "Cue(init not done or data corrupted)"

    def serialize(self):
        x2 = {}
        # The schema decides what properties we save
        for i in schemas.get_schema("chandler/cue")["properties"]:
            x2[i] = getattr(self, i)

        schemas.suppress_defaults("chandler/cue", x2)

        return copy.deepcopy(x2)

    def getGroup(self):
        s = self.group()
        if not s:
            raise RuntimeError("Group must have been deleted")
        return s

    def clone(self, name: str):
        if name in self.getGroup().cues:
            raise ValueError("Cannot duplicate cue names in one group")

        n = self.getGroup().get_number_for_new_cue(after=self.number)

        cuedata = self.serialize()
        cuedata["number"] = n
        if "id" in cuedata:
            del cuedata["id"]
        if "shortcut" in cuedata:
            del cuedata["shortcut"]
        if "named_for_sound" in cuedata:
            del cuedata["named_for_sound"]

        # TODO?
        if "schedule_at" in cuedata:
            del cuedata["schedule_at"]

        c = Cue(
            self.getGroup(),
            name,
            **cuedata,
        )

        core.add_data_pusher_to_all_boards(lambda s: s.pushCueMeta(c.id))
        core.add_data_pusher_to_all_boards(lambda s: s.pushCueData(c.id))

    @property
    def track(self):
        return self._track

    @track.setter
    def track(self, val: bool):
        # pyrefly: ignore [unnecessary-type-conversion]
        v = bool(val)
        if v == self._track:
            return
        self._track = v
        self.getGroup().poll_again_flag = True

        def f():
            self.getGroup().refresh_lighting()

        core.serialized_async_with_core_lock(f)

    def setNumber(self, n: int | float | str):
        """Can take a string representing a decimal number
        for best accuracy, saves as *1000 fixed point"""
        if self.shortcut == number_to_shortcut(self.number):
            self.shortcut = number_to_shortcut(
                int((Decimal(n) * Decimal(1000)).quantize(1))
            )
        self.number = int((Decimal(n) * Decimal(1000)).quantize(1))

        # re-sort the cuelist
        self.getGroup()._nl_insert_cue_sorted(None)

        self.push(["number", "shortcut"])

    @property
    def markdown(self):
        return self._markdown

    @markdown.setter
    def markdown(self, s: str):
        s = s.strip().replace("\r", "")
        if not s == self._markdown:
            self._markdown = s
            self.push(["markdown"])

    @property
    def length(self):
        return self._length

    @length.setter
    def length(self, val: int | float | str):
        try:
            val = float(val)
        except Exception:
            if not isinstance(val, str):
                raise TypeError("Invalid cue length")

        if val == self._length:
            return
        if self.is_active:
            g = self.getGroup()
            g.recalc_cue_len()
        self._length = val
        self.push(["length"])

    @property
    def sound_loops(self) -> int:
        return self._sound_loops

    @sound_loops.setter
    def sound_loops(self, val: int):
        if val == self._sound_loops:
            return

        try:
            # pyrefly: ignore [unnecessary-type-conversion]
            val = int(val)
        except Exception:  # pragma: no-cover - defensive teardown/best-effort path
            pass

        val = val if (not val == -1) else 99999999999999999

        self._sound_loops = val
        self.push(["sound_loops"])

    def validate_rules(
        self,
        r: (
            list[dict[str, Any]]
            | list[scriptbindings.EventBindingPipelineConfig]
        ),
    ) -> list[scriptbindings.EventBindingPipelineConfig]:
        """Validate explicit dict-format rules.

        Legacy nested-list rules are rejected.
        """
        r = r or []
        if not isinstance(r, list):
            raise TypeError("Rules must be a list")

        for rule in r:
            if not isinstance(rule, dict):
                raise TypeError(
                    "Legacy list-format rules are no longer supported. "
                    "Use dict pipelines: [{'event': ..., 'commands': [...]}]"
                )
            event = rule.get("event")
            if not isinstance(event, str) or not event.strip():
                raise ValueError(f"Invalid or empty event name: {rule}")
            commands = rule.get("commands")
            if not isinstance(commands, list):
                raise TypeError(f"Missing commands list: {rule}")
            for command in commands:
                if not isinstance(command, dict) or not isinstance(
                    command.get("command"), str
                ):
                    raise TypeError(f"Invalid command: {command}")

        return json.loads(json.dumps(r, ensure_ascii=False))

    @property
    def rules(self) -> list[scriptbindings.EventBindingPipelineConfig]:
        return self._rules

    @rules.setter
    def rules(
        self,
        r: list[dict[str, Any]]
        | list[scriptbindings.EventBindingPipelineConfig],
    ):
        r = self.validate_rules(r)
        self._rules = r or []
        if self.is_active:
            self.getGroup().refresh_rules()

    @property
    def inherit_rules(self) -> str:
        return self._inherit_rules

    @inherit_rules.setter
    def inherit_rules(self, r: str):
        r = r.strip()
        self._inherit_rules = r
        if self.is_active:
            self.getGroup().refresh_rules()

    @property
    def rules_poll_rate(self) -> float:
        return self._rules_poll_rate

    @rules_poll_rate.setter
    def rules_poll_rate(self, val: float):
        val = float(val)
        self._rules_poll_rate = val
        if self.is_active:
            self.getGroup().refresh_rules()

    @property
    def length_randomize(self) -> float:
        return self._length_randomize

    @length_randomize.setter
    def length_randomize(self, val: float):
        changed = val != self._length_randomize
        self._length_randomize = float(val or 0)

        if changed and self.is_active:
            g = self.group()
            if g:
                g.recalc_randomize_modifier()
            self.push(["length_randomize"])

    def goto_if_scene_active(
        self, ts: float | None = None, cause: str = "generic"
    ):
        """Go to this cue if the scene it belongs to is active"""
        if ts is None:
            ts = time.time()
        x = self.getGroup()
        if x and x.is_active():
            x.goto_cue(self.name, ts, cause=cause)

    @property
    def schedule_at(self):
        return self._schedule_at

    @schedule_at.setter
    def schedule_at(self, val: str):
        if val and (not val.startswith("@")):
            val = "@" + val

        if val == self._schedule_at:
            return

        self._schedule_at = val
        if not self.schedule():
            raise RuntimeError("Failed to schedule cue for any future time.")

    def schedule(self) -> bool:
        s = False
        try:
            val = self.schedule_at
            x = self.scheduler_object

            if x:
                scheduling.scheduler.remove(x)
                self.scheduler_object = None

            # Sanity check
            if time.time() > 1732341365:
                if len(self._schedule_at) > 1:
                    ref = datetime.datetime.now()

                    selector = util.get_rrule_selector(val[1:], ref)
                    a: datetime.datetime | None = selector.after(ref)

                    if a:
                        if not a.tzinfo:
                            a = a.astimezone()

                        a2 = a.timestamp()

                        def f():
                            try:
                                grp = self.getGroup()
                                if grp.enable_timing:
                                    self.goto_if_scene_active(a2)
                            except Exception:
                                print(traceback.format_exc())

                        self.scheduler_object = scheduling.scheduler.schedule(
                            f, a2, True
                        )
                        self._scheduled_func = f

            s = True

        except Exception:
            print(traceback.format_exc())
            try:
                g = self.getGroup()
                g.event("error", f"Failed to schedule {self._schedule_at}")
            except Exception:
                print(traceback.format_exc())

        try:
            g = self.getGroup()
            g.find_next_scheduled_cue()
        except Exception:
            logging.exception("Failed to find next scheduled cue")
            print(traceback.format_exc())

        self.push(["schedule_at"])

        return s

    @property
    def slide(self):
        if self._slide:
            return self._slide
        for cmd in getattr(self, "media_commands", []) or []:
            if cmd.get("op") == "play" and cmd.get("channel") == "slide":
                return str(cmd.get("file") or "")
        return ""

    @slide.setter
    def slide(self, val: str):
        g = self.getGroup()
        b = g.board

        soundfolders = core.getSoundFolders(extra_folders=b.media_folders)

        s = val
        for i in soundfolders:
            s = val
            # Make paths relative.
            if not i.endswith("/"):
                i = i + "/"
            if s.startswith(i):
                s = s[len(i) :]
                break

        self._slide = s
        self._sync_legacy_media_to_commands()
        self.push(["slide"])

    @property
    def sound(self):
        if self._sound:
            return self._sound
        # Fallback for legacy readers: the default channel's play file.
        for cmd in getattr(self, "media_commands", []) or []:
            if cmd.get("op") == "play" and not cmd.get("channel"):
                return str(cmd.get("file") or "")
        return ""

    @sound.setter
    def sound(self, val: str):
        g = self.getGroup()
        b = g.board

        soundfolders = core.getSoundFolders(extra_folders=b.media_folders)
        s = ""
        if val:
            for i in soundfolders:
                s = val
                # Make paths relative.
                if not i.endswith("/"):
                    i = i + "/"
                if s.startswith(i):
                    s = s[len(i) :]
                    break
            assert s

        s = s.strip()
        if s and self.sound and self.named_for_sound:
            self.push(["sound"])
            raise RuntimeError(
                """This cue was named for a specific sound file,
                forbidding change to avoid confusion.
                To override, set to no sound first"""
            )

        self._sound = s
        self._sync_legacy_media_to_commands()
        self.push(["sound"])

    def close(self):
        self.closing = True
        if self._shortcut:
            self.shortcut = ""

    def on_shortcut_called(self, code: str, time: float, props: dict[str, Any]):
        x = self.getGroup()

        exclude = props.get("exclude", "")

        if x.name == exclude:
            return

        self.goto_if_scene_active(ts=time, cause="shortcut")

    @property
    def shortcut(self):
        return self._shortcut

    @shortcut.setter
    def shortcut(self, code: str):
        code = normalize_shortcut(code)

        disallow_special(code, allow="._")

        if code == "__generate__from__number__":
            code = number_to_shortcut(self.number)

        def f():
            if self.shortcut_listener:
                self.shortcut_listener.close()

            self.shortcut_listener = ShortcutCodeListener(
                code, self.on_shortcut_called
            )

        if not code == self._shortcut:
            core.serialized_async_with_core_lock(f)
            push = True
        else:
            push = False

        self._shortcut = code

        if not self.closing:
            if push:
                self.push(["shortcut"])

    # TODO what is the difference with immediate?
    # document it
    def set_value_immediate(
        self,
        effect: str,
        universe: str,
        channel: str,
        value: str | int | float | None,
    ):
        """If the universe/channel is not present, it is added to the end"""
        gr = self.getGroup()
        gr.set_cue_value(self.name, effect, universe, channel, value)

    @validate_args
    def set_value(
        self,
        effect: str,
        universe: str,
        channel: str,
        value: str | int | float | None,
    ):
        """If the universe/channel is not present, it is added to the end"""
        # Allow [] for range effects
        disallow_special(universe, allow="_@./[:],")

        # pyrefly: ignore [unnecessary-type-conversion]
        channel = str(channel)
        if not channel:
            raise ValueError("Channel cannot be empty")
        if channel.strip() != channel:
            raise ValueError("Name cannot begin or end with whitespace")

        group = self.getGroup()

        if not group:
            raise RuntimeError("The group doesn't exist")

        reset = False

        fx = self.get_effect_by_id(effect)

        if not fx:
            raise RuntimeError("Effect doesn't exist")

        if value is not None:
            if not self.get_effect_by_id(effect):
                raise RuntimeError("Effect doesn't exist")

            keypoint: Keypoint | None = self.get_fixture_keypoint(
                effect, universe
            )
            if not keypoint:
                keypoint = {
                    "target": universe,
                    "values": {},
                }
                fx["keypoints"].append(keypoint)
                reset = True

            if channel not in keypoint["values"]:
                reset = True

            keypoint["values"][channel] = value
        else:
            empty = False

            keypoint: Keypoint | None = self.get_fixture_keypoint(
                effect, universe
            )
            if not keypoint:
                return

            if keypoint["target"] == universe:
                if channel in keypoint["values"]:
                    del keypoint["values"][channel]

            if not keypoint["values"]:
                empty = True
                fx["keypoints"].remove(keypoint)

            if empty:
                self.pushData()
        self.pushoneval(effect, universe, channel, value)

        return reset

    def get_ui_data(self, keys: list[str] | None = None):
        group = self.group()
        if not group:
            raise RuntimeError("Cue belongs to nonexistant group")

        # Stuff that never gets saved, it's runtime UI stuff
        d2 = {
            "id": self.id,
            "error_lockout": self.error_lockout,
            "name": self.name,
            "next": self.next_cue if self.next_cue else "",
            "group": group.id,
            "number": self.number / 1000.0,
            "prev": group.getParent(self.name),
            "hasLightingData": len(self.lighting_effects),
            "labelImageTimestamp": (
                self.getGroup().board.get_file_timestamp_if_exists(
                    self.label_image
                )
            ),
            "provider": self.provider,
            "scheduled_for": self.scheduler_object.time
            if self.scheduler_object
            else None,
        }

        d = {}

        if not keys:
            # All the stuff that's just a straight 1 to 1 copy of the attributes
            # are the same as whats in the save file
            for i in schemas.get_schema("chandler/cue")["properties"]:
                d[i] = getattr(self, i)
        else:
            for i in keys:
                d[i] = getattr(self, i)

        # Important that d2 takes priority
        d.update(d2)

        # not metadata, sent separately
        d.pop("lighting_effects", None)

        # Web frontend still uses ye olde camel case
        d = snake_compat.camelify_dict_keys(d)

        return d

    def push(self, keys: list[str] | None = None):
        # Not even set up yet don't bother
        if self.id in cues:
            core.add_data_pusher_to_all_boards(
                lambda s: s.pushCueMeta(self.id, keys)
            )

    def pushData(self):
        core.add_data_pusher_to_all_boards(lambda s: s.pushCueData(self.id))

    def pushoneval(
        self, e: str, u: str, ch: str | int, v: str | float | int | None
    ):
        core.add_data_pusher_to_all_boards(
            lambda s: s.linkSend(["scv", self.id, e, u, ch, v])
        )
