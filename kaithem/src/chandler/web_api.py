import json
import uuid

import quart
import quart.ctx
import structlog
from jsonschema import Draft202012Validator
from quart import request
from scullery import snake_compat

from kaithem.api.web import quart_app, require

from .core import boards, cl_context
from .cue import EffectData, cue_schema, cues
from .generator_plugins import lighting_generators
from .groups import group_schema, groups

logger = structlog.get_logger(__name__)


@quart_app.route("/chandler/plugin-info")
def chandler_list_plugins():
    require("chandler_operator")

    x = {
        "kaithem.chandler.lighting-generator": lighting_generators,
    }

    return quart.Response(json.dumps(x), mimetype="application/json")


@quart_app.route("/chandler/api/go-to-cue-by-cue-id/<cue_id>", methods=["PUT"])
async def api_go_to_cue_by_cue_id(cue_id: str):
    require("chandler_operator")
    c = cues[cue_id]
    g = c.group()
    assert g
    g.goto_cue(c.name)
    return {"success": True}


@quart_app.route(
    "/chandler/api/go-to-cue-by-name/<group>/<cue_name>", methods=["PUT"]
)
async def api_go_to_cue_by_name(group: str, cue_name: str):
    require("chandler_operator")
    g = groups[group]
    g.goto_cue(cue_name)
    return {"success": True}


@quart_app.route("/chandler/api/group-go/<group_id>", methods=["PUT"])
async def group_go(group_id: str):
    require("chandler_operator")
    x = groups[group_id]
    x.go()
    return {"success": True}


@quart_app.route(
    "/chandler/api/refresh-group-cue-providers/<group_id>", methods=["PUT"]
)
async def refresh_group_cue_providers(group_id: str):
    require("chandler_operator")
    x = groups[group_id]
    x.refresh_cue_providers()
    return {"success": True}


@quart_app.route("/chandler/api/group-stop/<group_id>", methods=["PUT"])
async def group_stop(group_id: str):
    require("chandler_operator")
    x = groups[group_id]
    x.stop()
    return {"success": True}


@quart_app.route(
    "/chandler/api/delete-group/<board>/<group_id>", methods=["PUT"]
)
async def delete_chandler_group(board: str, group_id: str):
    require("system_admin")
    x = groups[group_id]
    x.stop()
    board_obj = boards[board]
    board_obj.cl_del_group(group_id)

    return {"success": True}


@quart_app.route(
    "/chandler/api/add-group/<board>/<group_name>", methods=["PUT"]
)
async def add_chandler_group(board: str, group_name: str):
    require("system_admin")
    board_obj = boards[board]
    board_obj.cl_add_group(group_name)
    return {"success": True}


@quart_app.route(
    "/chandler/api/set-fixture-class/<board>/<fixture_type_name>",
    methods=["PUT"],
)
async def set_fixture_class(board: str, fixture_type_name: str):
    """Set a fixture class definition."""
    require("chandler_operator")

    data = json.loads(await request.body)

    ch_info = []
    for i in data["channels"]:
        assert isinstance(i, dict)
        assert "name" in i
        assert "type" in i
        ch_info.append(i)

    data["channels"] = ch_info

    @quart.ctx.copy_current_request_context
    def f():
        with cl_context:
            b = boards[board]
            b.cl_set_fixture_type(fixture_type_name, data)
        return {"success": True}

    return await f()


@quart_app.route(
    "/chandler/api/set-fixture-class-opz/<board>",
    methods=["PUT"],
)
async def set_fixture_class_opz(board: str):
    """Set a fixture class from OPZ/DDF format (simplified channel types)."""
    require("chandler_operator")

    data = json.loads(await request.body)

    x: list[dict[str, str | float]] = []
    for i in data["channels"]:
        i = str(i)
        if i in ("red", "green", "blue", "white", "fog", "uv"):
            x.append({"name": i, "type": i})
        elif i.startswith("knob"):
            x.append({"name": i, "type": "generic"})
        elif i == "intensity":
            x.append({"name": "dim", "type": "intensity"})
        elif i == "off":
            x.append({"name": i, "type": "fixed", "value": 0})
        elif i == "on":
            x.append({"name": i, "type": "fixed", "value": 255})
        elif i.isnumeric():
            x.append({"name": i, "type": "fixed", "value": int(i)})
        elif i == "color":
            x.append({"name": "hue", "type": "hue"})
        else:
            raise RuntimeError("Unknown channel type: " + i)

    fix = {"channels": x}

    importedname = data["name"].replace("-", " ").replace("/", " ")

    @quart.ctx.copy_current_request_context
    def f():
        with cl_context:
            b = boards[board]
            b.fixture_classes[importedname] = fix
            b.cl_reload_fixture_assignment_data()
        return {"success": True}

    return await f()


@quart_app.route(
    "/chandler/api/rm-fixture-class/<board>/<fixture_type_name>",
    methods=["PUT"],
)
async def rm_fixture_class(board: str, fixture_type_name: str):
    """Remove a fixture class."""
    require("chandler_operator")

    @quart.ctx.copy_current_request_context
    def f():
        with cl_context:
            b = boards[board]
            del b.fixture_classes[fixture_type_name]
            b.cl_reload_fixture_assignment_data()

        return {"success": True}

    return await f()


@quart_app.route("/chandler/api/import-file/<board>", methods=["PUT", "POST"])
async def import_setup(board: str):
    require("chandler_operator")

    form = await quart.request.form

    body = (await quart.request.files)["file"].read()

    @quart.ctx.copy_current_request_context
    def f():
        with cl_context:
            b = boards[board]

            b.cl_import_from_resource_file(
                body,
                fixture_types="fixture_types" in form,
                universes="universes" in form,
                fixture_assignments="fixture_assignments" in form,
                fixture_presets="fixture_presets" in form,
            )

        return quart.redirect(f"/chandler/config/{board}")

    return await f()


@quart_app.route("/chandler/api/all-cues/<board>")
async def all_cues(board: str):
    require("chandler_operator")

    @quart.ctx.copy_current_request_context
    def f():
        with cl_context:
            d = {}
            b = boards[board]

            for i in b.groups:
                for j in b.groups[i].cues:
                    c = b.groups[i].cues[j]
                    d[c.id] = c.get_ui_data()

        return json.dumps(d)

    return await f()


@quart_app.route("/chandler/api/set-cue-properties/<cue_id>", methods=["PUT"])
async def set_cue_properties(cue_id: str):
    """Set all properties given in the form data.

    camelCase top level keys are converted to snake_case to that
    web code can use JS conventions.
    """
    require("chandler_operator")

    kw = json.loads(await request.body)

    @quart.ctx.copy_current_request_context
    def f():
        for key in kw:
            val = kw[key]
            prop = snake_compat.camel_to_snake(key)

            # there are runtime only properties not in the schema
            # TODO maybe they should be in the schema too?
            if prop in cue_schema["properties"]:
                prop_schema = cue_schema["properties"][prop]
                # Todo do we really want to automatically do this?
                if prop_schema.get("type") == "string":
                    val = str(val)
                elif prop_schema.get("type") == "number":
                    val = float(val)
                elif prop_schema.get("type") == "integer":
                    val = int(val)
                elif prop_schema.get("type") == "boolean":
                    val = bool(val)

                validator = Draft202012Validator(prop_schema)
                if not validator.is_valid(val):
                    raise ValueError(f"Invalid value for cue {prop}: {val}")

            # Try to get the attr, to ensure that it actually exists.
            old = getattr(cues[cue_id], prop)

            setattr(cues[cue_id], prop, val)

            if not old == val:
                cue = cues[cue_id]
                group = cue.group()
                if group:
                    group.board.pushCueMeta(cue_id, [prop])

            # if not getattr(cues[cue_id], prop) == val:
            #     logger.warning(
            #         f"""User set property {prop} on cue {cue_id} to {val} but
            #         it was set to {getattr(cues[cue_id], prop)}"""
            #     )

        return {"success": True}

    return await f()


@quart_app.route(
    "/chandler/api/set-cue-value/<cue_id>/<effect>/<universe>/<channel>",
    methods=["PUT"],
)
async def set_cue_value_rest(
    cue_id: str, effect: str, universe: str, channel: str
):
    require("chandler_operator")
    v = json.loads(quart.request.args["value"])

    cue = cues[cue_id]
    group = cue.group()
    if group:
        board = group.board
    else:
        raise RuntimeError("Cue has no group")

    if isinstance(v, str):
        try:
            v = float(v)
        except ValueError:
            pass

    cue.set_value_immediate(effect, universe, channel, v)

    if v is None:
        # Count of values in the metadata changed
        board.pushCueData(cue_id)

    return {"success": True}


@quart_app.route(
    "/chandler/api/set-cue-keypoint-position/<cue_id>/<effect>/<universe>",
    methods=["PUT"],
)
async def set_cue_keypoint_position(cue_id: str, effect: str, universe: str):
    require("chandler_operator")
    cue = cues[cue_id]
    group = cue.group()
    if group:
        board = group.board
    else:
        raise RuntimeError("Cue has no group")

    if "position" in quart.request.args:
        v = json.loads(quart.request.args["position"])
        if v is not None:
            fx = cue.get_effect_by_id(effect)
            if fx:
                kp = cue.get_fixture_keypoint(effect, universe)
                if kp:
                    fx["keypoints"].remove(kp)
                    fx["keypoints"].insert(v, kp)

    board.pushCueData(cue_id)

    return {"success": True}


@quart_app.route(
    "/chandler/api/set-cue-keypoint-meta/<cue_id>/<effect>/<universe>/<channel>",
    methods=["PUT"],
)
async def set_cue_keypoint_meta(
    cue_id: str, effect: str, universe: str, key: str
):
    require("chandler_operator")
    cue = cues[cue_id]
    group = cue.group()
    if group:
        board = group.board
    else:
        raise RuntimeError("Cue has no group")

    if "value" in quart.request.args:
        v = json.loads(quart.request.args["value"])

        g = cue.getGroup()

        g.set_cue_keypoint_key(cue_id, effect, universe, key, v)

    board.pushCueData(cue_id)

    return {"success": True}


@quart_app.route(
    "/chandler/api/set-cue-effect-meta/<cue_id>/<effect>",
    methods=["PUT"],
)
async def set_cue_effect_rest(cue_id: str, effect: str):
    require("chandler_operator")
    v = json.loads(quart.request.args["value"])

    cue = cues[cue_id]
    group = cue.group()
    if group:
        board = group.board
    else:
        raise RuntimeError("Cue has no group")

    if not v:
        fx = cue.get_effect_by_id(effect)
        if fx:
            cue.lighting_effects.remove(fx)
            group.lighting_manager.refresh()
    else:
        with cl_context:
            x = cue.get_effect_by_id(effect)

            if not x:
                y: EffectData = {
                    "type": "direct",
                    "id": str(uuid.uuid4()),
                    "keypoints": [],
                    "config": {},
                }
                cue.lighting_effects.append(y)
                x = y

            x.update(v)
            group.lighting_manager.refresh()

    board.pushCueData(cue_id)

    return {"success": True}


@quart_app.route(
    "/chandler/api/set-group-properties/<group_id>", methods=["PUT"]
)
async def set_group_properties(group_id: str):
    """Set all properties given in the form data.

    camelCase top level keys are converted to snake_case to that
    web code can use JS conventions.

    Needs system_admin, because these are saved show settings and some
    of them, like cue_providers, choose which folders can be read.
    """
    require("system_admin")

    kw = json.loads(await request.body)

    @quart.ctx.copy_current_request_context
    def f():
        for key in kw:
            val = kw[key]
            prop = snake_compat.camel_to_snake(key)

            if prop in group_schema["properties"]:
                prop_schema = group_schema["properties"][prop]
                # Todo do we really want to automatically do this?
                if prop_schema.get("type") == "string":
                    val = str(val).strip()
                elif prop_schema.get("type") == "number":
                    val = float(val)
                elif prop_schema.get("type") == "integer":
                    val = int(val)
                elif prop_schema.get("type") == "boolean":
                    val = bool(val)

                validator = Draft202012Validator(prop_schema)
                if not validator.is_valid(val):
                    raise ValueError(f"Invalid value for cue {prop}: {val}")

            group = groups[group_id]
            # Generic setter for things that are just simple value sets.

            # Try to get the attr, to ensure that it actually exists.
            old = getattr(group, prop)

            setattr(group, prop, val)

            if not old == val:
                group.board.push_group_meta(group_id, keys=[prop])

        return {"success": True}

    return await f()


@quart_app.route(
    "/chandler/api/delete-universe/<board>/<name>", methods=["PUT"]
)
async def delete_universe(board: str, name: str):
    """Remove a configured universe from the given board."""
    require("system_admin")
    board_obj = boards[board]
    board_obj.cl_delete_universe(name)
    return {"success": True}


@quart_app.route("/chandler/api/group-add-time/<group_id>", methods=["PUT"])
async def group_add_time(group_id: str):
    """Add extra time (in minutes) to a group's cue length."""
    require("chandler_operator")
    kw = json.loads(await request.body)
    board = groups[group_id].board
    board.cl_add_time_to_group(group_id, float(kw["minutes"]))
    return {"success": True}


@quart_app.route(
    "/chandler/api/rename-cue/<group_id>/<old>/<new>", methods=["PUT"]
)
async def rename_cue(group_id: str, old: str, new: str):
    """Rename a cue within a group."""
    require("system_admin")
    board = groups[group_id].board
    board.cl_rename_cue(group_id, old, new)
    return {"success": True}


@quart_app.route(
    "/chandler/api/new-cue-from-sound/<board>/<group_id>", methods=["PUT"]
)
async def new_cue_from_sound(board: str, group_id: str):
    """Create a new cue preconfigured to play the given sound file."""
    require("system_admin")
    kw = json.loads(await request.body)
    boards[board].cl_new_cue_from_sound(group_id, kw["path"])
    return {"success": True}


@quart_app.route(
    "/chandler/api/new-cue-from-slide/<board>/<group_id>", methods=["PUT"]
)
async def new_cue_from_slide(board: str, group_id: str):
    """Create a new cue preconfigured to show the given slide file."""
    require("system_admin")
    kw = json.loads(await request.body)
    boards[board].cl_new_cue_from_slide(group_id, kw["path"])
    return {"success": True}


@quart_app.route(
    "/chandler/api/rm-fix-from-cue/<cue_id>/<effect>/<fixture>",
    methods=["PUT"],
)
async def rm_fix_from_cue(cue_id: str, effect: str, fixture: str):
    """Remove a fixture keypoint from a cue's effect."""
    require("system_admin")
    cue = cues[cue_id]
    group = cue.group()
    if group is None:
        raise RuntimeError("Cue has no group")
    group.board.cl_rm_fix_from_cue(cue_id, effect, fixture)
    return {"success": True}


@quart_app.route("/chandler/api/cue-meta/<cue_id>")
async def get_cue_meta(cue_id: str):
    """Return the UI metadata for a single cue,
    or ``None`` if the cue is gone."""

    require("chandler_operator")
    if cue_id not in cues:
        return {"cue_id": cue_id, "data": None}
    return {"cue_id": cue_id, "data": cues[cue_id].get_ui_data()}


@quart_app.route("/chandler/api/set-preset/<board>", methods=["PUT"])
async def set_preset(board: str):
    """Set or delete a fixture preset by name.

    Pass {"name": ..., "data": null} to delete.
    """
    require("system_admin")
    kw = json.loads(await request.body)
    boards[board].cl_set_preset(kw["name"], kw.get("data"))
    return {"success": True}


# ---------------------------------------------------------------------------
# Media channels (live override page + outputs listing)
# ---------------------------------------------------------------------------

_MEDIA_CHANNELS_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Media channels</title>
<link rel="stylesheet" href="/api/style/style.css" />
<style>
  body { margin: 1rem; }
  table { border-collapse: collapse; width: 100%; }
  th, td { border: var(--thin-border); padding: 0.35rem 0.5rem; text-align: left; }
  .playing { color: var(--success-fg); font-weight: bold; }
  .idle { color: var(--warning-fg); }
  input[type="number"] { width: 5.5rem; }
</style>
</head>
<body>
<main>
  <h1>Media channels — <span id="groupName">…</span></h1>
  <p>
    Every channel this group has used. Volume overrides set the raw
    (pre-alpha) volume; group alpha still multiplies on top.
  </p>
  <p>
    <button id="refreshBtn" type="button">Refresh</button>
    <a id="viewerLink" class="button" href="#" target="_blank">Group screen viewer</a>
    <span id="summary" class="subtle"></span>
  </p>
  <table>
    <thead>
      <tr>
        <th>Channel</th><th>State</th><th>File</th><th>Output</th>
        <th>Raw volume</th><th>Ends</th><th>Actions</th>
      </tr>
    </thead>
    <tbody id="rows"></tbody>
  </table>
  <p id="error" class="error"></p>
</main>
<script type="module">
const params = new URLSearchParams(location.search);
const groupId = params.get("group");
const rowsEl = document.getElementById("rows");
const errorEl = document.getElementById("error");

function fmtTime(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleTimeString();
}

async function load() {
  errorEl.textContent = "";
  try {
    const resp = await fetch("/chandler/api/media-channels/" + encodeURIComponent(groupId));
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    document.getElementById("groupName").textContent = data.group_name || groupId;
    document.getElementById("viewerLink").href = "/virtual-screen/viewer/" + encodeURIComponent(groupId);
    document.getElementById("summary").textContent =
      data.is_playing ? "something is playing" : "nothing playing";
    rowsEl.replaceChildren();
    for (const ch of data.channels) {
      const tr = document.createElement("tr");
      const stateCell = document.createElement("td");
      stateCell.textContent = ch.playing ? "▶ playing" : "idle";
      stateCell.className = ch.playing ? "playing" : "idle";
      tr.append(
        cell(ch.channel || "(default)"),
        stateCell,
        cell(ch.file || "—"),
        cell(ch.output || "—"),
      );
      const volCell = document.createElement("td");
      const volInput = document.createElement("input");
      volInput.type = "number";
      volInput.step = "0.1";
      volInput.min = "0";
      volInput.value = ch.raw_volume;
      volInput.dataset.channel = ch.channel;
      volCell.append(volInput);
      tr.appendChild(volCell);
      tr.appendChild(cell(ch.end_time ? fmtTime(ch.end_time) : (ch.playing ? "no planned end" : "—")));

      const actions = document.createElement("td");
      const setBtn = document.createElement("button");
      setBtn.type = "button";
      setBtn.textContent = "Set volume";
      setBtn.addEventListener("click", () => override(ch.channel, { volume: parseFloat(volInput.value) }));
      const stopBtn = document.createElement("button");
      stopBtn.type = "button";
      stopBtn.textContent = "Stop";
      stopBtn.disabled = !ch.playing;
      stopBtn.addEventListener("click", () => override(ch.channel, { stop: true }));
      actions.append(setBtn, " ", stopBtn);
      tr.appendChild(actions);
      rowsEl.appendChild(tr);
    }
    if (!data.channels.length) {
      const tr = document.createElement("tr");
      tr.appendChild(cell("No channels used yet"));
      rowsEl.appendChild(tr);
    }
  } catch (e) {
    errorEl.textContent = String(e);
  }
}

function cell(text) {
  const td = document.createElement("td");
  td.textContent = text;
  return td;
}

async function override(channel, body) {
  const resp = await fetch(
    "/chandler/api/media-channels/" + encodeURIComponent(groupId) + "/" + encodeURIComponent(channel),
    { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
  );
  if (!resp.ok) {
    errorEl.textContent = "Override failed: HTTP " + resp.status;
    return;
  }
  await load();
}

document.getElementById("refreshBtn").addEventListener("click", load);
load();
setInterval(load, 5000);
</script>
</body>
</html>
"""


@quart_app.route("/chandler/media-channels/<group_id>")
async def media_channels_page(group_id: str):
    """Iframe-embeddable live view of a group's media channels."""
    require("chandler_operator")
    return quart.Response(_MEDIA_CHANNELS_PAGE, mimetype="text/html")


@quart_app.route("/chandler/api/media-channels/<group_id>")
async def media_channels_list(group_id: str):
    require("chandler_operator")
    group = groups[group_id]
    return {
        "group_id": group_id,
        "group_name": group.name,
        "is_playing": group.media_interpreter.is_playing(),
        "planned_end": group.media_interpreter.planned_end(),
        "channels": group.media_interpreter.list_channels(),
    }


@quart_app.route(
    "/chandler/api/media-channels/<group_id>/<channel>", methods=["PUT"]
)
async def media_channel_override(group_id: str, channel: str):
    """Manually override one channel: {volume?, stop?, play_file?, output?}"""
    require("chandler_operator")
    group = groups[group_id]
    kw = json.loads(await request.body)

    @quart.ctx.copy_current_request_context
    def f():
        state = group.media_interpreter.override_channel(
            channel,
            volume=kw.get("volume"),
            stop=bool(kw.get("stop")),
            play_file=kw.get("play_file"),
            output=kw.get("output"),
        )
        return {"success": True, "channel": state}

    return await f()


@quart_app.route("/chandler/api/media-outputs")
async def media_outputs_list():
    """All selectable outputs: JACK devices and presentation screens."""
    require("chandler_operator")

    from kaithem.src.plugins.CorePluginPresentationScreen import list_screens

    from .soundmanager import list_outputs

    screens = []
    for runtime in list_screens():
        screens.append(
            {
                "key": runtime.key,
                "kind": runtime.viewer_kind(),
                "title": runtime.title,
                "screen_id": runtime.screen_id,
                "module": runtime.module or "",
                "resource": runtime.resource or "",
                "group_id": runtime.group_id or "",
                "output": (
                    f"screen:{runtime.screen_id}"
                    if runtime.screen_id
                    else "screen:"
                ),
            }
        )
    return {
        "jack_outputs": list_outputs(),
        "screens": screens,
    }
