<template>
  <div
    v-if="props.currentcue && props.editinggroup"
    class="window w-full modal"
    popover
    id="cueMediaDialog"
    ontoggle="globalThis.handleDialogState(event)">
    <header>
      <div class="tool-bar">
        <h4>{{ props.currentcue.name }} Media</h4>
        <button
          class="nogrow"
          type="button"
          popovertarget="cueMediaDialog"
          popovertargetaction="hide"
          data-testid="close-cue-media">
          <i class="mdi mdi-close"></i>Close
        </button>
      </div>
    </header>

    <div class="flex-row gaps padding">
      <section class="card w-sm-full grow">
        <media-commands
          :no_edit="props.no_edit"
          :currentcue="props.currentcue"
          :soundcards="props.soundcards"
          :testsoundcard="props.testsoundcard"
          :setcueproperty="props.setcueproperty"></media-commands>

        <div class="stacked-form margin">
          <label>
            Cue length mode
            <span class="flex-row gaps">
              <label>
                <input
                  :disabled="props.no_edit"
                  type="checkbox"
                  v-on:change="
                    setCueProperty(props.currentcue.id, 'relLength', $event.target.checked)
                  "
                  v-bind:checked="props.currentcue.relLength" />
                Length after all media ends
              </label>
            </span>
          </label>
          <label>
            Label Image
            <input
              :disabled="props.no_edit"
              placeholder="No picture file"
              data-testid="cue-label-image-control"
              v-bind:value="props.currentcue.labelImage"
              v-on:change="
                setCueProperty(props.currentcue.id, 'labelImage', $event.target.value)
              " />
            <button
              class="button"
              popovertarget="iframeDialog"
              @click="
                iframeDialog = getExcalidrawCueLink(
                  props.editinggroup.name,
                  props.currentcue
                )
              ">
              Draw
            </button>
          </label>
          <label v-if="props.currentcue.labelImage.length > 0">
            Label Image Preview
            <img
              :src="
                '/chandler/WebMediaServer?labelImg=' +
                encodeURIComponent(props.currentcue.id) +
                '&amp;timestamp=' +
                encodeURIComponent(props.currentcue.labelImageTimestamp)
              "
              class="h-center"
              style="max-height: 4em" />
          </label>
        </div>

        <p class="padding">
          <a
            class="button"
            target="_blank"
            :href="'/chandler/media-channels/' + props.editinggroup.id">
            <i class="mdi mdi-monitor-eye"></i>Live media channels
          </a>
          <a
            class="button"
            target="_blank"
            :href="'/virtual-screen/viewer/' + props.editinggroup.id">
            <i class="mdi mdi-monitor"></i>Group screen viewer
          </a>
        </p>
      </section>

      <section
        class="w-sm-double flex-col gaps"
        data-testid="media-browser-container">
        <media-browser :no_edit="props.no_edit" :selectfolders="false">
          <template v-slot="slotProps">
            <button
              v-on:click="addPlayCommand(slotProps.filename, '')">
              Add play
            </button>
            <button
              v-on:click="addPlayCommand(slotProps.filename, 'screen:')">
              Add play (screen)
            </button>
            <button v-on:click="newCueFromSound(props.groupname, slotProps.filename)">
              New(sound)
            </button>
            <button v-on:click="previewSound(slotProps.filename)">
              Preview
            </button>
            <button v-on:click="newCueFromSlide(props.groupname, slotProps.filename)">
              New(slide)
            </button>
            <button
              v-on:click="
                setCueProperty(
                  props.currentcue.id,
                  'labelImage',
                  slotProps.relfilename
                )
              "
              v-if="
                slotProps.filename.endsWith('.jpg') ||
                slotProps.filename.endsWith('.svg') ||
                slotProps.filename.endsWith('.png') ||
                slotProps.filename.endsWith('.gif') ||
                slotProps.filename.endsWith('.jpeg') ||
                slotProps.filename.endsWith('.avif')
              ">
              Set Label
            </button>
          </template>
        </media-browser>
      </section>
    </div>
  </div>
</template>

<script setup>
import { getExcalidrawCueLink, iframeDialog } from "./editor.mjs";
import {
  newCueFromSound,
  newCueFromSlide,
  setCueProperty,
} from "./boardapi.mjs";

import MediaBrowser from "./media-browser.vue";
import MediaCommands from "./media-commands.vue";

const props = defineProps([
  "no_edit",
  "soundcards",
  "currentcue",
  "editinggroup",
  "groupname",
  "setgroupproperty",
  "testsoundcard",
]);

function addPlayCommand(filename, output) {
  const commands = [...(props.currentcue.mediaCommands || [])];
  const cmd = { op: "play", file: filename };
  if (output) cmd.output = output;
  commands.push(cmd);
  setCueProperty(props.currentcue.id, "mediaCommands", commands);
}

function previewSound(s) {
  document.querySelector("#soundpreviewdialog").show();
  var t = [".mp3", ".ogg", ".wav", ".oga", ".opus", ".aac", ".flac"];
  for (let i of t) {
    if (s.endsWith(i)) {
      document.querySelector("#soundpreview").src =
        "/chandler/WebMediaServer?file=" + encodeURIComponent(s);
      document.querySelector("#soundpreview").currentTime = 0;
      document.querySelector("#soundpreview").play();
      document.querySelector("#textpreview").src = "";
      document.querySelector("#textpreview").style.display = "none";
      document.querySelector("#soundpreview").style.display = "block";
      return;
    }
  }
  document.querySelector("#textpreview").src =
    "/chandler/WebMediaServer?file=" + encodeURIComponent(s);
  document.querySelector("#soundpreview").src = "";
  document.querySelector("#textpreview").style.display = "block";
  document.querySelector("#soundpreview").style.display = "none";
}
</script>
