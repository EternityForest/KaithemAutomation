<!--
  Media command editor for one cue.

  The cue's media_commands array (play/stop/volume JSON objects) is
  shown as a table; each row's popover edits the full command.  Every
  parameter is optional — empty fields are dropped from the saved
  command, so the common case stays one line in the YAML.  Play
  commands carry their own output picker (jack:/screen:/web:).
-->
<template>
  <div class="flex-col gaps w-full" data-testid="media-commands">
    <div class="tool-bar noselect w-full">
      <h4 class="grow">Media commands</h4>
      <button
        type="button"
        :disabled="props.no_edit"
        data-testid="add-play-command"
        v-on:click="addCommand('play')">
        <i class="mdi mdi-play"></i>Play
      </button>
      <button
        type="button"
        :disabled="props.no_edit"
        data-testid="add-stop-command"
        v-on:click="addCommand('stop')">
        <i class="mdi mdi-stop"></i>Stop
      </button>
      <button
        type="button"
        :disabled="props.no_edit"
        data-testid="add-volume-command"
        v-on:click="addCommand('volume')">
        <i class="mdi mdi-volume-medium"></i>Volume
      </button>
    </div>

    <p v-if="!commands.length" class="subtle" data-testid="media-commands-empty">
      No media commands. Media keeps playing across cues until a stop
      command or the group stopping.
    </p>

    <table class="w-full" v-if="commands.length">
      <thead>
        <tr>
          <th>Offset</th>
          <th>Op</th>
          <th>Channel</th>
          <th>Target</th>
          <th></th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="(cmd, index) in commands"
          v-bind:key="index"
          data-testid="media-command-row">
          <td class="numval">{{ show(cmd.offset) }}</td>
          <td>
            <span class="badge-88">{{ cmd.op }}</span>
          </td>
          <td>{{ show(cmd.channel) }}</td>
          <td>
            <template v-if="cmd.op === 'play'">
              <span v-bind:title="cmd.file">{{ basename(cmd.file) }}</span>
              <small class="subtle"> {{ show(cmd.output) }}</small>
            </template>
            <template v-else-if="cmd.op === 'volume'">
              → {{ show(cmd.volume) }}
              <small class="subtle" v-if="cmd.fade !== undefined">fade {{ cmd.fade }}</small>
            </template>
            <template v-else-if="cmd.op === 'stop'">
              <small class="subtle">fade {{ show(cmd.fade) }}</small>
            </template>
          </td>
          <td>
            <button
              type="button"
              class="nogrow"
              :disabled="props.no_edit"
              :popovertarget="'mediaCmdPop' + index"
              data-testid="edit-media-command">
              <i class="mdi mdi-pencil"></i>Edit
            </button>
          </td>
        </tr>
      </tbody>
    </table>

    <!-- Per-command popover editors (full command, all params) -->
    <div
      v-for="(cmd, index) in commands"
      v-bind:key="'pop' + index"
      class="window modal paper margin"
      popover
      :id="'mediaCmdPop' + index"
      data-testid="media-command-popover">
      <header>
        <div class="tool-bar">
          <h4>{{ cmd.op }} command</h4>
          <button
            type="button"
            class="nogrow"
            :popovertarget="'mediaCmdPop' + index"
            popovertargetaction="hide">
            <i class="mdi mdi-close"></i>Close
          </button>
        </div>
      </header>
      <div class="stacked-form padding">
        <label>
          Offset (s after cue entry)
          <input
            type="number"
            step="0.1"
            :disabled="props.no_edit"
            v-bind:value="cmd.offset ?? ''"
            v-on:change="setField(index, 'offset', $event.target.value)" />
        </label>
        <label>
          Channel (empty = group default)
          <input
            type="text"
            :disabled="props.no_edit"
            :placeholder="cmd.op === 'play' ? 'e.g. music' : ''"
            v-bind:value="cmd.channel ?? ''"
            v-on:change="setField(index, 'channel', $event.target.value)" />
        </label>

        <template v-if="cmd.op === 'play'">
          <label>
            File or URL
            <input
              type="text"
              :disabled="props.no_edit"
              v-bind:value="cmd.file ?? ''"
              v-on:change="setField(index, 'file', $event.target.value)" />
          </label>
          <label>
            Output
            <div class="flex-row gaps">
              <input
                type="text"
                class="grow"
                :disabled="props.no_edit"
                placeholder="jack:… / screen:… / web:"
                v-bind:value="cmd.output ?? ''"
                v-on:change="setField(index, 'output', $event.target.value)" />
              <button
                type="button"
                :popovertarget="'outputPicker' + index"
                data-testid="open-output-picker">
                <i class="mdi mdi-speaker-wireless"></i>Pick…
              </button>
            </div>
          </label>
          <label>
            Crossfade (s; empty = cue fade-in, then group)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.crossfade ?? ''"
              v-on:change="setField(index, 'crossfade', $event.target.value)" />
          </label>
          <label>
            Volume (raw, before group alpha; empty = 1)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.volume ?? ''"
              v-on:change="setField(index, 'volume', $event.target.value)" />
          </label>
          <label>
            Start position (s into file)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.start ?? ''"
              v-on:change="setField(index, 'start', $event.target.value)" />
          </label>
          <label>
            Speed
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.speed ?? ''"
              v-on:change="setField(index, 'speed', $event.target.value)" />
          </label>
          <label>
            Wind up (s of speed ramp at start)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.wind_up ?? ''"
              v-on:change="setField(index, 'wind_up', $event.target.value)" />
          </label>
          <label>
            Wind down (s of speed ramp at end)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.wind_down ?? ''"
              v-on:change="setField(index, 'wind_down', $event.target.value)" />
          </label>
          <label>
            Loops (empty = once)
            <input
              type="number"
              step="1"
              min="1"
              :disabled="props.no_edit"
              v-bind:value="cmd.loops ?? ''"
              v-on:change="setField(index, 'loops', $event.target.value)" />
          </label>
          <label>
            Loop forever
            <input
              type="checkbox"
              class="toggle"
              :disabled="props.no_edit"
              v-bind:checked="cmd.loop_forever === true"
              v-on:change="setField(index, 'loop_forever', $event.target.checked)" />
          </label>
        </template>

        <template v-if="cmd.op === 'stop'">
          <label>
            Fade out (s)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.fade ?? ''"
              v-on:change="setField(index, 'fade', $event.target.value)" />
          </label>
          <label>
            Wind down (s)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.wind_down ?? ''"
              v-on:change="setField(index, 'wind_down', $event.target.value)" />
          </label>
          <label>
            Volume at end of fade (empty = 0)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.volume ?? ''"
              v-on:change="setField(index, 'volume', $event.target.value)" />
          </label>
        </template>

        <template v-if="cmd.op === 'volume'">
          <label>
            Destination volume (raw, before group alpha)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.volume ?? ''"
              v-on:change="setField(index, 'volume', $event.target.value)" />
          </label>
          <label>
            Fade time (s)
            <input
              type="number"
              step="0.1"
              min="0"
              :disabled="props.no_edit"
              v-bind:value="cmd.fade ?? ''"
              v-on:change="setField(index, 'fade', $event.target.value)" />
          </label>
        </template>

        <div class="tool-bar">
          <button
            type="button"
            class="danger"
            :disabled="props.no_edit"
            v-on:click="removeCommand(index)"
            data-testid="delete-media-command">
            <i class="mdi mdi-delete"></i>Delete
          </button>
        </div>
      </div>
    </div>

    <!-- Per-play-command output picker popovers -->
    <div
      v-for="(cmd, index) in commands"
      v-bind:key="'out' + index"
      class="window modal paper margin"
      popover
      :id="'outputPicker' + index"
      data-testid="output-picker">
      <header>
        <div class="tool-bar">
          <h4>Output for this play command</h4>
          <button
            type="button"
            class="nogrow"
            :popovertarget="'outputPicker' + index"
            popovertargetaction="hide">
            <i class="mdi mdi-close"></i>Close
          </button>
        </div>
      </header>
      <div class="padding flex-col gaps">
        <p class="subtle">
          Empty output = the group's default. Screens are addressed by
          their global screen ID; bare <code>screen:</code> is this
          group's default screen.
        </p>
        <div class="tool-bar">
          <button
            type="button"
            v-on:click="pickOutput(index, '')"
            data-testid="output-default">
            Group default
          </button>
          <button
            type="button"
            v-on:click="pickOutput(index, 'screen:')"
            data-testid="output-group-screen">
            <i class="mdi mdi-monitor"></i>Group screen (screen:)
          </button>
          <button
            type="button"
            v-on:click="pickOutput(index, 'web:')"
            data-testid="output-web">
            Web player (web:)
          </button>
        </div>
        <details>
          <summary><i class="mdi mdi-monitor-screen"></i>Presentation screens</summary>
          <div class="padding flex-col gaps">
            <p v-if="!screens.length" class="subtle">No screens yet.</p>
            <div
              v-for="screen in screens"
              v-bind:key="screen.key"
              class="flex-row gaps">
              <p class="grow">
                {{ screen.title }}
                <small class="subtle">{{ screen.key }}</small>
              </p>
              <button
                type="button"
                v-if="screen.screen_id"
                v-on:click="pickOutput(index, 'screen:' + screen.screen_id)">
                screen:{{ screen.screen_id }}
              </button>
              <button
                type="button"
                v-if="screen.kind === 'virtual'"
                v-on:click="
                  pickOutput(index, 'screen:virtual:' + screen.group_id)
                ">
                This group's virtual screen
              </button>
            </div>
          </div>
        </details>
        <details>
          <summary><i class="mdi mdi-speaker"></i>JACK outputs</summary>
          <div class="padding flex-col gaps">
            <p v-if="!props.soundcards || !props.soundcards.length" class="subtle">
              No JACK outputs reported.
            </p>
            <div
              v-for="device in props.soundcards"
              v-bind:key="device || '__default__'"
              class="flex-row gaps">
              <p class="grow">{{ device || '(auto/default)' }}</p>
              <button
                type="button"
                v-on:click="pickOutput(index, device ? 'jack:' + device : '')">
                jack:{{ device || 'auto' }}
              </button>
              <button
                type="button"
                v-if="device"
                v-on:click="props.testsoundcard(device, 0, 48000)">
                Test
              </button>
            </div>
          </div>
        </details>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from "vue";

import { setCueProperty as boardSetCueProperty } from "./boardapi.mjs";

const props = defineProps([
  "no_edit",
  "currentcue",
  "soundcards",
  "testsoundcard",
  "setcueproperty",
]);

const screens = ref([]);

async function loadScreens() {
  try {
    const response = await fetch("/presentation-screen/api/screens");
    if (!response.ok) return;
    const data = await response.json();
    screens.value = data.screens || [];
  } catch {
    screens.value = [];
  }
}

onMounted(loadScreens);

const commands = computed(() => props.currentcue?.mediaCommands || []);

function show(value) {
  return value === undefined || value === null || value === "" ? "—" : value;
}

function basename(path) {
  if (!path) return "—";
  const parts = String(path).split(/[\\/]/);
  return parts[parts.length - 1] || String(path);
}

function cleaned(cmd) {
  const out = {};
  for (const [key, value] of Object.entries(cmd)) {
    if (value === "" || value === null || value === undefined) continue;
    if (key === "loop_forever" && value !== true) continue;
    out[key] = value;
  }
  return out;
}

function save(next) {
  // The parent dialog forwards its setcueproperty prop; fall back to
  // the direct board API import if a parent forgets to pass it, so
  // picking an output can never die on an undefined prop.
  const setter =
    typeof props.setcueproperty === "function"
      ? props.setcueproperty
      : boardSetCueProperty;
  setter(props.currentcue.id, "mediaCommands", next);
}

function addCommand(op) {
  const cmd = { op };
  if (op === "play") cmd.file = "";
  save([...commands.value.map(cleaned), cmd]);
}

function removeCommand(index) {
  const next = commands.value.filter((_, i) => i !== index).map(cleaned);
  save(next);
}

function numericFields() {
  return new Set([
    "offset", "crossfade", "volume", "fade", "wind_up", "wind_down",
    "loops", "start", "speed",
  ]);
}

function setField(index, field, raw) {
  const next = commands.value.map((cmd, i) => {
    const copy = { ...cmd };
    if (i !== index) return cleaned(copy);
    if (field === "loop_forever") {
      if (raw === true) copy.loop_forever = true;
      else delete copy.loop_forever;
    } else if (numericFields().has(field)) {
      if (raw === "" || raw === null) {
        delete copy[field];
      } else {
        const num = Number(raw);
        copy[field] = Number.isFinite(num) ? num : raw;
      }
    } else {
      const text = String(raw ?? "").trim();
      if (text === "") delete copy[field];
      else copy[field] = text;
    }
    return cleaned(copy);
  });
  save(next);
}

function pickOutput(index, output) {
  setField(index, "output", output);
}
</script>
