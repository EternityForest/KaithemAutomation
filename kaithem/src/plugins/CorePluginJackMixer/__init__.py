# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import copy
import datetime
import json
import logging
import os
import subprocess
import threading
import time
import traceback
import uuid
from typing import Any, override

import quart
import structlog
from icemedia.iceflow import GstreamerPipeline as Pipeline
from scullery import jacktools, scheduling, workers

from kaithem.api import lifespan
from kaithem.api.modules import resolve_file_resource
from kaithem.api.util import get_builtin_datadir
from kaithem.api.web import render_html_file
from kaithem.src import (
    alerts,
    apps_page,
    dialogs,
    directories,
    fsutil,
    messagebus,
    modules_state,
    pages,
    quart_app,
    tagpoints,
    util,
    widgets,
)
from kaithem.src.plugins.CorePluginJackMixer import mixerfx

global_api = widgets.APIWidget()
global_api.require("system_admin")

# Configured list of mixer channel strips
channels: dict[str, dict[str, Any]] = {}

log = structlog.get_logger("system.mixer")

dummy_src_lock = threading.Lock()

recorder = None

# Some things will auto connect to sys inputs if we don't give
# them a source
dummy_silence_source: subprocess.Popen[str] | None = None
dummy_silence_sink: subprocess.Popen[str] | None = None

staticdir = get_builtin_datadir()

audio_api: str = os.environ.get("KAITHEM_AUDIO_API", "pipewire").lower().strip()

if audio_api == "pipewire":
    SOURCE_ELEMENT = "pipewiresrc"
    SINK_ELEMENT = "pipewiresink"

    SOURCE_ELEMENT_PARAMS = {
        "blocksize": 128,
        "stream_properties": {"node.autoconnect": "false"},
        # Try to prevent connectiong to some nonsese video thing
        # and doing
        # video-info video-info.c:540:gst_video_info_from_caps:
        # wrong name 'audio/x-raw', expected video/ or image/
        "connect_when_available": "audio",
    }
    SINK_ELEMENT_PARAMS = {"blocksize": 128, "mode": 2, "async": False}
elif audio_api == "jack":
    SOURCE_ELEMENT = "jackaudiosrc"
    SINK_ELEMENT = "jackaudiosink"

    SOURCE_ELEMENT_PARAMS = {
        "blocksize": 1024,
        "connect": 0,
        "buffer_time": 42666,  # 2x quantum (~42.6 ms)
        "latency_time": 21333,  # 1x quantum (~21.3 ms)
        "slave_method": 0,
    }

    SINK_ELEMENT_PARAMS = {
        "blocksize": 1024,
        "connect": 0,
        "buffer_time": 42666,
        "latency_time": 21333,
        "async": False,  # Avoid async state/clock stalls on live JACK sinks
        "slave_method": 0,
    }
else:
    raise ValueError(f"Unknown AUDIO_API: {audio_api}")


class BeatDetector:
    def __init__(self, name: str):
        self.last_beat = time.time()
        self.peaks: float = 0
        self.avg: float = 0
        self.tc = 1 / 20
        self.sens = 0.75
        self.sens_fast = 0.83
        self.tag = tagpoints.Tag(f"/jackmixer/channels/{name}.beats")

    def update(self, db: float):
        now = time.time()

        x = now - self.last_beat
        if x > 0.08:
            sens = self.sens
            if x < 0.23:
                sens = self.sens_fast
            if db > (1 - sens) * self.avg + sens * self.peaks:
                if db > self.avg + 1.5:
                    if x > 0.5 or db > self.avg + 3:
                        self.last_beat = now
                        self.tag.value = self.tag.value + 1

        self.peaks = max(db, self.peaks)
        self.peaks = self.peaks * (1 - self.tc) + db * self.tc

        self.avg = self.avg * (1 - self.tc) + db * self.tc
        self.avg = max(-40, self.avg)


def start_dummy_source_if_needed():
    with dummy_src_lock:
        global dummy_silence_source
        if dummy_silence_source is not None:
            try:
                if dummy_silence_source.poll() is None:
                    return
            except Exception:
                logging.info("Exception checking dummy source, retrying")

        for i in range(25):
            if [
                i.name
                for i in jacktools.get_ports()
                if i.name.startswith("SILENCE")
            ]:
                return
            time.sleep(0.1)

        if SINK_ELEMENT == "pipewiresink":
            dummy_silence_source = subprocess.Popen(
                f"gst-launch-1.0 audiotestsrc volume=0 ! capsfilter caps=audio/x-raw,format=F32LE ! {SINK_ELEMENT} client-name=SILENCE",  # noqa: E501
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=True,
            )
        else:
            dummy_silence_source = subprocess.Popen(
                f"gst-launch-1.0 audiotestsrc volume=0 ! capsfilter caps=audio/x-raw,format=F32LE ! {SINK_ELEMENT} blocksize=64 buffer-time=1000 slave-method=0 async=true connect=0 client-name=SILENCE",  # noqa: E501
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=True,
            )

        for i in range(25):
            if [
                i.name
                for i in jacktools.get_ports()
                if i.name.startswith("SILENCE")
            ]:
                return
            time.sleep(0.1)

        raise RuntimeError("Failed to start dummy source")


def start_dummy_sink_if_needed():
    with dummy_src_lock:
        global dummy_silence_sink
        if dummy_silence_sink is not None:
            try:
                if dummy_silence_sink.poll() is None:
                    return
            except Exception:
                logging.info("Exception checking dummy source, retrying")

        for i in range(25):
            if [
                i.name
                for i in jacktools.get_ports()
                if i.name.startswith("DUMMYSINK")
            ]:
                return
            time.sleep(0.1)

        dummy_silence_sink = subprocess.Popen(
            f"gst-launch-1.0 {SOURCE_ELEMENT} client-name=DUMMYSINK | fakesink",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=True,
        )

        for i in range(25):
            if [
                i.name
                for i in jacktools.get_ports()
                if i.name.startswith("DUMMYSINK")
            ]:
                return
            time.sleep(0.1)

        raise RuntimeError("Failed to start dummy sink")


def onPortAdd(t, m):
    # Not everty tiny sound effects needs to mess up the UI
    # Only audio ports belong in the mixer datalists (matching sendState);
    # forwarding MIDI ports would pollute the audio in/out lists.
    if m.is_audio and not m.clientName.startswith("kplayer"):
        global_api.send(["newport", m.name, {}, m.is_input])


def onPortRemove(t, m):
    if not m.clientName.startswith("kplayer"):
        global_api.send(["rmport", m.name])


messagebus.subscribe("/system/jack/newport", onPortAdd)
messagebus.subscribe("/system/jack/delport", onPortRemove)


effectTemplates_data = mixerfx.effectTemplates_data

effectTemplates = effectTemplates_data


channelTemplate = {
    "type": "audio",
    "effects": [effectTemplates["fader"]],
    "input": "",
    "output": "",
    "fader": -60,
    "soundFuse": 3,
}


specialCaseParamCallbacks = {}


# Returning true enables the default param setting action
def beq3(e, p, v):
    if p == "2:freq":
        e.set_property("2:bandwidth", v * 0.3)
    return True


def echo(e, p, v):
    if p == "delay":
        e.set_property("delay", v * 1000000)
        return False
    return True


def queue(e, p, v):
    if p == "min-threshold-time":
        e.set_property("min-threshold-time", v * 1000000)
        # Set to something short to clear the already
        # buffered crap through leakage
        e.set_property("max-size-time", v * 1000000)
        # We should be able to depend on JACK not to let us get
        # horribly out of sync,
        # The read rate should be exactly the write rate, so we give
        # As much buffer as you can before delay sounds worse than dropouts.
        e.set_property("max-size-time", v * 1000000 + 50 * 1000 * 1000)

        return False
    return True


specialCaseParamCallbacks["3beq"] = beq3
specialCaseParamCallbacks["echo"] = echo
specialCaseParamCallbacks["queue"] = queue

# Returning true enables the default param setting action


def send(e, p, v):
    if v > -60:
        e.set_property("volume", 10 ** (float(v) / 20))
    else:
        e.set_property("volume", 0)


specialCaseParamCallbacks["send"] = send


class BaseChannel:
    pass


class Recorder(Pipeline):
    def __init__(
        self,
        name: str = "krecorder",
        channels: int = 2,
        pattern: str = "mixer_",
    ):
        Pipeline.__init__(self, realtime=70)
        self.src = self.add_element(
            SOURCE_ELEMENT,
            client_name=f"{name}_in",
            **SOURCE_ELEMENT_PARAMS,
        )

        # It is not ginna start unless we can make the connection to the silence thing
        # Before the thing even exists...
        self.silencein = jacktools.Airwire(
            "SILENCE", name, force_combining=True
        )

        def f():
            for i in range(100):
                try:
                    if [
                        i.name
                        for i in jacktools.get_ports()
                        if i.name.startswith(name)
                    ]:
                        break
                except Exception:
                    print(traceback.format_exc())
                time.sleep(0.1)

                try:
                    self.silencein.connect()
                except Exception:
                    log.exception("Failed to connect silence")

        workers.do(f)

        self.capsfilter = self.add_element(
            "capsfilter",
            caps=f"audio/x-raw,format=F32LE,channels={str(channels)}",
        )

        filename = os.path.join(
            directories.vardir,
            "recordings",
            "mixer",
            f"{pattern + datetime.datetime.now().isoformat()}.opus",
        )

        if not os.path.exists(
            os.path.join(directories.vardir, "recordings", "mixer")
        ):
            os.makedirs(os.path.join(directories.vardir, "recordings", "mixer"))

        self.add_element("queue")
        self.add_element("audioconvert")
        self.add_element("opusenc", bitrate=96000)

        self.add_element("oggmux")
        self.add_element("filesink", location=filename)


class ChannelStrip(Pipeline, BaseChannel):
    def __init__(
        self,
        name: str,
        board: MixingBoard,
        channels: int = 2,
        input=None,
        outputs=[],
        soundFuse=3,
    ):
        try:
            self.name = name

            # Wait up to 5s before even trying to do anything
            # to see if the ports from perhaps a previous iteration
            # are still there
            for i in range(10):
                if not self.check_ports():
                    break
                else:
                    time.sleep(0.5)
            if self.check_ports():
                raise RuntimeError(
                    "The ports that this channel needs already exist"
                )

            self.input = input
            self._input = None
            self.outputs = outputs
            self._outputs = []
            self.sends = []
            self.sendAirwires: dict = {}

            Pipeline.__init__(self, name)

            start_dummy_source_if_needed()
            # start_dummy_sink_if_needed()
            self.board: MixingBoard = board
            self.levelTag = tagpoints.Tag(f"/jackmixer/channels/{name}.level")
            self.levelTag.min = -90
            self.levelTag.max = 3
            self.levelTag.hi = -3
            self.levelTag.unit = "dB"
            self.levelTag.writable = False
            self.levelTag.expose("view_status")

            # Set default
            self.levelTag.value = -90
            self.lastLevel = 0
            self.lastRMS = 0
            self.lastNormalVolumeLevel = time.time()
            # Limit how often we can clear the alert
            self.alertRatelimitTime = time.time() + 10
            self.soundFuseSetting = soundFuse
            self.lastPushedLevel = time.time()
            self.effectsById = {}
            self.effectDataById = {}
            self.faderLevel = -60
            self.channels = channels

            self.beat_detector = BeatDetector(name=name)

            # Are we already doing a loudness cutoff?
            self.doingFeedbackCutoff = False

            self.created_time = time.time()

            if not input or not input.startswith("rtplisten://"):
                self.src = self.add_element(
                    SOURCE_ELEMENT,
                    client_name=f"{name}_in",
                    **SOURCE_ELEMENT_PARAMS,
                )

                self.capsfilter = self.add_element(
                    "capsfilter",
                    caps=f"audio/x-raw,format=F32LE,channels={str(channels)}",
                )
            else:
                self.src = self.add_element(
                    "udpsrc", port=int(input.split("://")[1])
                )
                self.capsfilter = self.add_element(
                    "capsfilter",
                    caps="application/x-rtp, media=(string)audio, clock-rate=(int)48000, encoding-name=(string)X-GST-OPUS-DRAFT-SPITTKA-00, payload=(int)96, ssrc=(uint)950073154, clock-base=(uint)639610336, seqnum-base=(uint)55488",  # noqa
                )
                self.add_element("rtpjitterbuffer")
                self.add_element("rtpopusdepay")
                self.add_element("opusdec")
                self.add_element("audioconvert")
                self.add_element("audioresample")

            self.faderTag = tagpoints.Tag(f"/jackmixer/channels/{name}.fader")
            self.faderTag.subscribe(self._faderTagHandler)
            self.faderTag.max = 20
            self.faderTag.min = -60
            self.faderTag.lo = -59
            self.faderTag.hi = 3
            self.faderTag.unit = "dB"
            self.faderTag.expose("view_status")

            self.mute = False

            self.effectParamTags = {}

            self.usingJack = True

            self.levelTag.set_alarm(
                "volume", "value>soundFuseSetting", trip_delay=0.3
            )

            # self.loudnessAlert = alerts.Alert(self.name+".abnormalvolume", priority='info')

        except Exception:
            print(traceback.format_exc())
            # Ensure fully cleaned up if any failure
            self.stop()
            raise

    def check_ports(self, execptions: bool = False):
        "Check that the ports actually exist"
        try:
            if not [
                i.name
                for i in jacktools.get_ports()
                if i.name.startswith(f"{self.name}_in:")
            ]:
                return False
            if not [
                i.name
                for i in jacktools.get_ports()
                if i.name.startswith(f"{self.name}_out:")
            ]:
                return False
        except Exception:
            if execptions:
                raise
            return False
        return True

    @property
    def soundFuseSetting(self):
        return self._soundFuseSetting

    @soundFuseSetting.setter
    def soundFuseSetting(self, v):
        self._soundFuseSetting = v
        self.levelTag.eval_context["soundFuseSetting"] = v

    def finalize(self, wait: float = 3):
        with self.lock:
            self.sink = self.add_element(
                SINK_ELEMENT,
                client_name=f"{self.name}_out",
                **SINK_ELEMENT_PARAMS,
            )

        # It is not going to start unless we can make
        # the connection to the silence thing
        # Before the thing even exists...
        # so we start it then do the connection in the background
        self.silencein = jacktools.Airwire(
            "SILENCE", f"{self.name}_in", force_combining=True
        )
        # self.dummyout = jacktools.Airwire(f"{self.name}_out", "DUMMYSINK")

        def f():
            for i in range(100):
                try:
                    if [
                        i.name
                        for i in jacktools.get_ports()
                        if i.name.startswith(f"{self.name}_in:")
                    ]:
                        break
                except Exception:
                    print(traceback.format_exc())
                time.sleep(0.1)
            self.silencein.connect()

        workers.do(f)

        self.start(timeout=wait)

        for i in range(25):
            try:
                if [
                    i.name
                    for i in jacktools.get_ports()
                    if i.name.startswith(f"{self.name}_in:")
                ]:
                    break
            except Exception:
                print(traceback.format_exc())
            time.sleep(0.2)

        for i in range(25):
            try:
                if [
                    i.name
                    for i in jacktools.get_ports()
                    if i.name.startswith(f"{self.name}_out:")
                ]:
                    break
            except Exception:
                print(traceback.format_exc())
            time.sleep(0.2)

        # do it here, after things are set up
        self.faderTag.value = self.initialFader
        # Call directly, the tag might think we are already at the right level, if we are remaking a channel
        # and had set the element volume to zero directly but not the tag.
        self._faderTagHandler(self.faderTag.value, None, None)

    def connect(self, restore=[]):
        self._outputs = []

        # wait till it exists for real
        for i in range(8):
            pt = jacktools.get_ports()
            p = [i.name for i in pt]
            p2 = [i.clientName for i in pt]
            p = p + p2
            if (f"{self.name}_out" in p) and (f"{self.name}_in") in p:
                break
            else:
                time.sleep(0.5)

        for i in self.outputs:
            x = jacktools.Airwire(
                f"{self.name}_out", i, force_combining=(self.channels == 1)
            )
            try:
                x.connect()
            except Exception:
                log.exception("Failed to conneect airwire")
            self._outputs.append(x)

        self.setInput(self.input)

        for i in restore:
            for j in i[1]:
                try:
                    jacktools.connect(i[0], j)
                except Exception:
                    log.exception("Failed to conneect airwire")
        for i in self.sendAirwires:
            try:
                self.sendAirwires[i].connect()
            except Exception:
                log.exception("Failed to conneect airwire")

    def stop(self, at_exit=False):
        try:
            if hasattr(self, "faderTag"):
                self.faderTag.unsubscribe(self._faderTagHandler)
        except Exception:
            log.exception(
                "Failed to unsubscribe from fader tag:" + str(self.faderTag)
            )

        with self.lock:
            # At exit don't bother, I don't think it's really needed
            # At all now that pipewire crashes less than the old daemon
            if not at_exit:
                for i in self.sendAirwires:
                    self.sendAirwires[i].disconnect()
                if self._input:
                    self._input.disconnect()
                for i in self._outputs:
                    i.disconnect()

        name = self.name

        Pipeline.stop(self)

        if not at_exit:
            # wait till jack catches up
            for i in range(15):
                p = [i.name for i in jacktools.get_ports()]
                p2 = [i.clientName for i in jacktools.get_ports()]
                p = p + p2
                # Todo check the sends as well?
                if f"{name}_out" in p:
                    time.sleep(0.5)
                else:
                    # Give a little extra time just in case
                    time.sleep(0.25)
                    break

    def backup(self):
        c = []

        for i in jacktools.get_ports(f"{self.name}_in:"):
            c.append((i, jacktools.get_connections(i)))
        for i in jacktools.get_ports(f"{self.name}_out:"):
            c.append((i, jacktools.get_connections(i)))
        return c

    def setInput(self, input):
        with self.lock:
            self.input = input
            if self._input:
                self._input.disconnect()
            self._input = jacktools.Airwire(
                self.input,
                f"{self.name}_in",
                force_combining=(self.channels == 1),
            )
            try:
                self._input.connect()
            except Exception:
                log.exception("Failed to conneect airwire")

    def setOutputs(self, outputs):
        with self.lock:
            self.outputs = outputs
            for i in self._outputs:
                i.disconnect()

            self._outputs = []
            for i in self.outputs:
                x = jacktools.Airwire(
                    f"{self.name}_out", i, force_combining=(self.channels == 1)
                )
                self._outputs.append(x)
                try:
                    x.connect()
                except Exception:
                    log.exception("Failed to conneect airwire")

    def addSend(self, target, id, volume=-60):
        # I hate doing things like this...
        # But senda apparently use a lot of low level pipeline manipulation
        # that has to be done on
        # the other side.
        with self.lock:
            if not isinstance(target, str):
                raise ValueError("Target must be string")

            cname = f"{self.name}_send{str(len(self.sends))}"

            linkTo = self.add_element("tee")
            linkTo = self.add_element(
                "queue", connect_to_output=linkTo, sidechain=True
            )

            linkTo = vl = self.add_element(
                "volume",
                volume=10 ** (volume / 20),
                connect_to_output=linkTo,
                sidechain=True,
            )
            linkTo = self.add_element(
                "audioconvert", connect_to_output=linkTo, sidechain=True
            )

            self.add_element(
                SINK_ELEMENT,
                client_name=cname,
                connect_to_output=linkTo,
                sidechain=True,
                **SINK_ELEMENT_PARAMS,
            )

            self.effectsById[id] = vl

            d = effectTemplates["send"]
            d["params"]["*destination"]["value"] = target
            d["params"]["*db_volume"]["value"] = volume
            self.effectDataById[id] = d

            self.sendAirwires[id] = jacktools.Airwire(
                cname, target, force_combining=(self.channels == 1)
            )
            self.sends.append(vl)
            try:
                self.sendAirwires[id].connect()
            except Exception:
                log.exception("Failed to conneect airwire")
            self.sendAirwires[id].send_source = cname

    def loadData(self, d):
        self.mute = d.get("mute", False)

        end_chain = []

        for effect_data in d["effects"]:
            if d.get("bypass", False):
                continue
            if "id" not in effect_data or not effect_data["id"]:
                effect_data["id"] = str(uuid.uuid4())
            if effect_data["type"] == "fader":
                self.fader = self.add_element("volume")
                # Set to 0 until all is set up
                self.initialFader = d["fader"]
                self.fader.set_property("volume", 0.0)
            # Special case this, it's made of multiple gstreamer blocks and also airwires
            elif effect_data["type"] == "send":
                self.addSend(
                    effect_data["params"]["*destination"]["value"],
                    effect_data["id"],
                    effect_data["params"]["*db_volume"]["value"],
                )

            else:
                # Sidechain lets us split off a whole effect chain that does not
                # feed the main chain.
                if effect_data.get("sidechain", 0):
                    linkTo = self.add_element("tee")
                    self.add_element(
                        "queue",
                        leaky=2,
                        max_size_time=100_0000_0000,
                        name=f"mainchainq_{effect_data['id']}",
                        connect_to_output=linkTo,
                    )
                    linkTo = self.add_element(
                        "queue",
                        leaky=2,
                        sidechain=True,
                        connect_to_output=linkTo,
                        max_size_buffers=1,
                        name=f"sidechainq_{effect_data['id']}",
                    )
                    sidechain = True

                else:
                    # Default link to prev
                    linkTo = None
                    sidechain = False

                supports = []
                if "preSupportElements" in effect_data:
                    for j in effect_data["preSupportElements"]:
                        linkTo = self.add_element(
                            j["gstElement"],
                            **j["gstSetup"] or {},
                            auto_insert_audio_convert=True,
                            sidechain=sidechain,
                            connect_to_output=linkTo
                            if (not j.get("noConnectInput", False))
                            else False,
                        )
                        supports.append(linkTo)

                # Prioritize specific mono or stereo version of elements
                if self.channels == 1 and "monoGstElement" in effect_data:
                    linkTo = self.effectsById[effect_data["id"]] = (
                        self.add_element(
                            effect_data["monoGstElement"],
                            **effect_data["gstSetup"] or {},
                            sidechain=sidechain,
                            auto_insert_audio_convert=True,
                            connect_to_output=linkTo
                            if (not effect_data.get("noConnectInput", False))
                            else False,
                            connect_when_available=effect_data.get(
                                "connect_when_available", None
                            ),
                        )
                    )
                elif self.channels == 2 and "stereoGstElement" in effect_data:
                    linkTo = self.effectsById[effect_data["id"]] = (
                        self.add_element(
                            effect_data["stereoGstElement"],
                            **effect_data["gstSetup"] or {},
                            sidechain=sidechain,
                            auto_insert_audio_convert=True,
                            connect_to_output=linkTo
                            if (not effect_data.get("noConnectInput", False))
                            else False,
                            connect_when_available=effect_data.get(
                                "connect_when_available", None
                            ),
                        )
                    )
                else:
                    linkTo = self.effectsById[effect_data["id"]] = (
                        self.add_element(
                            effect_data["gstElement"],
                            **effect_data["gstSetup"],
                            sidechain=sidechain,
                            auto_insert_audio_convert=True,
                            connect_to_output=linkTo
                            if (not effect_data.get("noConnectInput", False))
                            else False,
                            connect_when_available=effect_data.get(
                                "connect_when_available", None
                            ),
                        )
                    )

                elmt = linkTo
                # pyrefly: ignore [missing-attribute]
                linkTo.preSupports = supports

                self.effectDataById[effect_data["id"]] = effect_data

                supports = []
                if "postSupportElements" in effect_data:
                    for j in effect_data["postSupportElements"]:
                        linkTo = self.add_element(
                            j["gstElement"],
                            **j["gstSetup"],
                            auto_insert_audio_convert=True,
                            sidechain=sidechain,
                            connect_to_output=linkTo
                            if (not j.get("noConnectInput", False))
                            else False,
                        )
                        supports.append(linkTo)

                if "endChainSupportElements" in effect_data:
                    for j in effect_data["endChainSupportElements"]:
                        end_chain.append(j)

                # pyrefly: ignore [missing-attribute]
                elmt.postSupports = supports

                for j in effect_data["params"]:
                    if j == "bypass":
                        continue

                    if effect_data["type"] == "file_resource":
                        p = resolve_file_resource(
                            effect_data["params"][j]["value"]
                        )
                        if not p:
                            raise RuntimeError(
                                f"Failed to resolve file resource {effect_data['params'][j]['value']}"
                            )

                        self.set_property(
                            self.effectsById[effect_data["id"]],
                            j,
                            p,
                        )

                    elif effect_data["type"] in specialCaseParamCallbacks:
                        x = specialCaseParamCallbacks[effect_data["type"]]
                        if x(
                            self.effectsById[effect_data["id"]],
                            j,
                            effect_data["params"][j]["value"],
                        ):
                            self.set_property(
                                self.effectsById[effect_data["id"]],
                                j,
                                effect_data["params"][j]["value"],
                            )
                    else:
                        self.setEffectParam(
                            effect_data["id"],
                            j,
                            effect_data["params"][j]["value"],
                        )

                # Sidechain FX have a bug where they always cause an output to the system channel, we have to work around
                # That with a hack.  Basically sidechains only exist to let us to alternative outputs anyway.
                if effect_data.get("silenceMainChain", False):
                    self.add_element("volume", volume=0)
        for j in end_chain:
            self.add_element(
                j["gstElement"],
                **j["gstSetup"],
                auto_insert_audio_convert=True,
            )

        self.setInput(d["input"])
        self.setOutputs(d["output"].split(","))

    def setEffectParam(self, effectId, param, value):
        "Set val after casting, and return properly typed val"
        with self.lock:
            try:
                paramData = self.effectDataById[effectId]["params"][param]
            except KeyError:
                raise ValueError("Unknown effect or param", effectId, param)

            paramData["value"] = value
            t = paramData["type"]

            if t == "float":
                value = float(value)

            if t == "bool":
                value = value > 0.5

            if t == "enum":
                value = float(value)
                if value % 1 == 0:
                    value = int(value)

            if t == "int":
                value = int(value)

            if t == "string.int":
                try:
                    value = int(value)
                except Exception:
                    value = 0

            # One type of special case
            if param[0] == "*":
                if param == "*destination":
                    # Keep the old origin, just swap the destination
                    if effectId in self.sendAirwires:
                        self.sendAirwires[effectId].disconnect()
                        self.sendAirwires[effectId] = jacktools.Airwire(
                            self.sendAirwires[effectId].send_source,
                            value,
                            force_combining=(self.channels == 1),
                        )
                        try:
                            self.sendAirwires[effectId].connect()
                        except Exception:
                            pass

                elif param == "*db_volume":
                    self.effectsById[effectId].set_property(
                        "volume", 10 ** (value / 20)
                    )

            elif param == "bypass":
                pass
            else:
                if t in specialCaseParamCallbacks:
                    r = specialCaseParamCallbacks[t](
                        self.effectsById[effectId], param, value
                    )
                    if r:
                        if r == "pause":
                            self.pause()
                        self.set_property(
                            self.effectsById[effectId], param, value
                        )
                        if r == "pause":
                            self.play()

                else:
                    fx = self.effectsById[effectId]
                    if param.startswith("preSupport."):
                        v = param.split(".", 2)
                        fx = fx.preSupports[int(v[1])]
                        param = v[2]

                    if param.startswith("postSupport."):
                        v = param.split(".", 2)
                        fx = fx.postSupports[int(v[1])]
                        param = v[2]

                    self.set_property(fx, param, value)
        return value

    def addLevelDetector(self):
        self.levelDetector = self.add_element(
            "level",
            post_messages=True,
            peak_ttl=300 * 1000 * 1000,
            peak_falloff=60,
            interval=10**9 / 30,
        )

    def on_level_message(self, src, rms, level):
        if self.board:
            self.beat_detector.update(rms)
            rms = max(rms, -90)

            self.doSoundFuse(rms)
            if abs(level - self.lastLevel) < 3:
                if time.time() - self.lastPushedLevel < 1:
                    return True
            else:
                if time.time() - self.lastPushedLevel < 0.07:
                    return True

            # Avoid having to do the whole tag lock thing if
            # the value hasn't changed, it's not critcal and the
            # race condition is fine
            if not self.levelTag.last_value == rms:
                self.levelTag.value = rms

            level = max(round(level, 2), -99)
            self.board.channels[self.name]["level"] = level
            self.lastPushedLevel = time.time()
            self.lastLevel = level
            self.board.pushLevel(self.name, level)

    def doSoundFuse(self, rms):
        # Highly dynamic stuff is less likely to be feedback.
        # Don't count feedback if there's any decrease
        # Aside from very small decreases, there's likely other stuff happening too.
        # But if we are close to clipping ignore that
        if not (
            ((self.lastRMS < (rms + 1.5)) or rms > -2)
            and rms > self.soundFuseSetting
        ):
            self.lastNormalVolumeLevel = time.time()
        self.lastRMS = rms
        if time.time() - self.lastNormalVolumeLevel > 0.2:
            # self.loudnessAlert.trip()
            self.alertRatelimitTime = time.time()

            if not self.doingFeedbackCutoff:
                self.doingFeedbackCutoff = True

                def f():
                    "Greatly reduce volume, then slowly increase it, till the user does something about it"
                    try:
                        print("FEEDBACK DETECTED!!!!")
                        faderval = self.faderTag.value
                        self.setFader(faderval - 18)
                        c = self.faderTag.value
                        time.sleep(0.25)
                        # Detect manual action
                        if not c == self.faderTag.value:
                            return
                        t = 18

                        time.sleep(2.5)
                        # Detect manual action
                        if not c == self.faderTag.value:
                            return

                        # Slowly go back up

                        while t:
                            t -= 1
                            self.setFader(faderval - t)
                            c = self.faderTag.value

                            # Wait longer on that last one before we exit,
                            # To ensure it worked
                            if t == 1:
                                time.sleep(1)
                            time.sleep(0.1)
                            # Detect manual action
                            if not c == self.faderTag.value:
                                return

                            if self.levelTag.value > self.soundFuseSetting - 3:
                                t += 3
                                self.setFader(faderval - t)
                                c = self.faderTag.value

                                time.sleep(1)
                                # Detect manual action
                                if not c == self.faderTag.value:
                                    return

                        # Return to normal
                        self.setFader(faderval)
                    finally:
                        print("FEEDBACK HANDLER EXIT")
                        self.doingFeedbackCutoff = False

                workers.do(f)

        elif time.time() - self.alertRatelimitTime > 10:
            # self.loudnessAlert.release()
            self.alertRatelimitTime = time.time()

    def _faderTagHandler(self, level, t, a):
        # Note: We don't set the configured data fader level here.
        self.board.api.send(["fader", self.name, level])

        if self.fader:
            try:
                if self.mute:
                    self.fader.set_property("volume", 0)
                else:
                    if level > -60:
                        self.fader.set_property(
                            "volume", 10 ** (float(level) / 20)
                        )
                    else:
                        self.fader.set_property("volume", 0)
            except Exception:
                self.board.reloadChannel(self.name)

    def setFader(self, level):
        # Let the _faderTagHandler handle it.
        self.faderTag.value = level

    def setMute(self, m):
        self.mute = m
        self._faderTagHandler(self.faderTag.value, 0, 0)
        if self.board:
            self.board.api.send(["mute", self.name, self.mute])


lastAutoReload = [0]

actionLockout = {}


class MixingBoard:
    def __init__(self, module: str, resource: str, data=None, *args, **kwargs):
        class WrappedLink(widgets.APIWidget):
            @override
            def on_new_subscriber(s, user, connection_id, **kw):
                def f():
                    self.sendState()

                workers.do(f)

        self.module = module
        self.resource = resource

        a = apps_page.App(
            f"{module}:{resource}",
            f"{resource}",
            f"/settings/mixer/{module}:{resource}",
            module=module,
            resource=resource,
        )

        a.footer = "Mixing Board"
        self.app = a
        apps_page.add_app(a)

        self.resourcedata: modules_state.ResourceDictType = data or {
            "presets": {}
        }

        modules_state.mutable_copy_resource(self.resourcedata)

        if "presets" not in self.resourcedata:
            self.resourcedata["presets"] = {}

        self.api = WrappedLink()
        self.api.require("system_admin")
        self.api.attach(self.f)
        self.channels = {}
        self.channelObjects: dict[str, ChannelStrip] = {}
        self.channelAlerts = {}
        self.lock = threading.RLock()
        self.channelStatus = {}
        # Purely a started/stopped latch, cleared in stop().  We do not try to
        # detect the audio server from here: process name checks fail in
        # containers with their own PID namespace, and jacktools already
        # creates/recreates its own JACK client and reconnects airwires as
        # needed if the server is missing or restarts.
        self.running = True
        self.loadedPreset = "default"

        if "default" in self.resourcedata["presets"]:
            workers.do(lambda: self.loadPreset("default"))

        self.checker = scheduling.scheduler.every_minute(self.poll)

    def loadData(self, d):
        with self.lock:
            self._loadData(d)

    def reload(self):
        self.loadData(self.channels)

    def poll(self):
        if not self.running:
            return

        # This could iterationerror, just ignore it and move on for now
        for name, i in list(self.channelObjects.items()):
            if i.created_time < (time.time() - 60):
                if not i.check_ports():
                    logging.error(
                        f"Ports for {name} not found, remaking channel"
                    )
                    self.reloadChannel(name)

        # A channel with no live object never gets looked at above, so if it
        # failed to load (audio server was not up yet, etc) it would stay dead
        # forever.  Keep retrying it.
        for name in list(self.channels):
            if self.channels[name].get("type", "audio") != "audio":
                continue
            if name not in self.channelObjects:
                logging.error(f"Channel {name} not running, remaking channel")
                self.reloadChannel(name)

    def _loadData(self, x):
        # Raise an error if it can't be serialized
        json.dumps(x)
        if not isinstance(x, dict):
            raise TypeError("Data must be a dict")

        self.channels = x
        if not self.running:
            return
        for i in self.channels:
            log.info(f"Creating mixer channel {i}")
            try:
                self._createChannel(i, self.channels[i])
            except Exception as e:
                messagebus.post_message(
                    "/system/notifications/errors",
                    f"Failed to create mixer channel {i} see logs.",
                )
                log.exception(f"Could not create channel {i}")
                self.pushStatus(i, f"error {str(e)}")

    def sendChannels(self):
        m = self.module
        mf = modules_state.getModuleDir(m)
        mf = os.path.join(mf, "__filedata__/media")

        c = copy.deepcopy(self.channels)

        # Placeholder here to not mess up vue rendering
        for i in c:
            c[i]["level"] = -99
            resolved = os.path.join(mf, c[i].get("label_image", ""))
            if os.path.isfile(resolved):
                c[i]["labelImageTimestamp"] = os.path.getmtime(resolved)

        self.api.send(["channels", c])

    def sendState(self):
        if not self.running:
            return
        inPorts = jacktools.get_port_names_with_aliases(
            is_audio=True, is_input=True
        )
        outPorts = jacktools.get_port_names_with_aliases(
            is_audio=True, is_output=True
        )
        midiOutPorts = jacktools.get_port_names_with_aliases(
            is_midi=True, is_output=True
        )
        midiInPorts = jacktools.get_port_names_with_aliases(
            is_midi=True, is_input=True
        )

        self.api.send(["inports", {i: {} for i in inPorts}])
        self.api.send(["outports", {i: {} for i in outPorts}])
        self.api.send(["midiinports", {i: {} for i in midiInPorts}])
        self.api.send(["midioutports", {i: {} for i in midiOutPorts}])

        self.api.send(["effectTypes", effectTemplates])

        if self.lock.acquire(timeout=5):
            try:
                self.sendChannels()

                for i in self.channels:
                    self.pushStatus(i)

                self.api.send(["loadedPreset", self.loadedPreset])

                self.sendPresets()

                if recorder:
                    self.api.send(["recordingStatus", "recording"])
                else:
                    self.api.send(["recordingStatus", "off"])
                self.api.send(["ui_ready"])
            finally:
                self.lock.release()

    def sendPresets(self):
        self.api.send(
            ["presets", list(self.resourcedata.get("presets", {}).keys())]
        )

    def createChannel(self, name, data={}):
        if not self.running:
            return

        with self.lock:
            if name in self.channelObjects:
                self.channelObjects[name].stop()
            self._createChannel(name, data)

    def _createChannel(self, name, data=channelTemplate):
        self.pushStatus(name, "loading")

        if name not in self.channelAlerts:
            self.channelAlerts[name] = alerts.Alert(
                f"Mixer channel {name}",
                priority="error",
                trip_delay=35,
                auto_ack=True,
            )

        for i in range(8):
            try:
                self._createChannelAttempt(name, data, wait=(10))
                self.channelAlerts[name].release()
                self.pushStatus(name, "running")
                break
            except Exception as e:
                self.channelAlerts[name].trip("Failed to load channel")
                log.exception("Failed to create channel, retrying")
                self.pushStatus(name, f"failed {str(e)}")
                time.sleep(2**i)

    def _createChannelAttempt(self, name, data=channelTemplate, wait=3):
        if not self.running:
            return
        "Create a channel given the name and the data for it"
        self.channels[name] = data
        self.sendChannels()
        for i in self.channels:
            self.pushStatus(i)
        self.pushStatus(name, "loading")

        if "type" not in data or data["type"] == "audio":
            backup = []
            if name in self.channelObjects:
                self.pushStatus(name, "stopping old")

                backup = self.channelObjects[name].backup()
                try:
                    self.channelObjects[name].stop()
                    time.sleep(1)
                except Exception:
                    log.exception(
                        "Error stopping old channel with that name, continuing"
                    )

            self.pushStatus(name, "loading")

            time.sleep(0.01)
            time.sleep(0.01)
            time.sleep(0.01)
            time.sleep(0.01)
            time.sleep(0.01)
            p = None
            try:
                p = ChannelStrip(
                    name,
                    board=self,
                    channels=data.get("channels", 2),
                    soundFuse=data.get("soundFuse", 3),
                    input=data.get("input"),
                )
                self.channelObjects[name] = p
                p.fader = None
                p.loadData(data)
                p.addLevelDetector()
                p.finalize(wait)

                p.connect(restore=backup)
                self.pushStatus(name, "running")
            except Exception:
                if p:
                    p.stop()
                raise

    def deleteChannel(self, name):
        with self.lock:
            self._deleteChannel(name)

    def _deleteChannel(self, name):
        if name in self.channelObjects:
            try:
                self.channelObjects[name].stop()
            except Exception:
                logging.exception("Exception deleting mixer channel")
            del self.channelObjects[name]

        if name in self.channels:
            del self.channels[name]

        if name in self.channelAlerts:
            self.channelAlerts[name].release()
            del self.channelAlerts[name]

        self.sendChannels()
        for i in self.channels:
            self.pushStatus(i)

    def pushLevel(self, cn, d):
        if not self.running:
            return
        self.api.send(["lv", cn, round(d, 2)])

    def pushStatus(self, cn, s=None):
        if s:
            self.channelStatus[cn] = s
        else:
            s = self.channelStatus.get(cn, "not running")
        self.api.send(["status", cn, s])

    def setFader(self, channel, level):
        "Set the fader of a given channel to the given level"
        if not self.running:
            return

        try:
            c = self.channelObjects[channel]
        except KeyError:
            return

        c.setFader(level)

        if c.faderTag.current_source == "default":
            self.channels[channel]["fader"] = float(level)

    def savePreset(self, presetName):
        if not presetName:
            raise ValueError("Empty preset name")
        with modules_state.modulesLock:
            with self.lock:
                util.disallowSpecialChars(presetName)
                self.resourcedata["presets"][presetName] = copy.deepcopy(
                    self.channels
                )
                modules_state.raw_insert_resource(
                    self.module, self.resource, self.resourcedata
                )

                self.loadedPreset = presetName
                self.api.send(["loadedPreset", self.loadedPreset])

    def deletePreset(self, presetName):
        if presetName not in self.resourcedata["presets"]:
            raise ValueError("No such preset")
        with modules_state.modulesLock:
            with self.lock:
                del self.resourcedata["presets"][presetName]
                modules_state.raw_insert_resource(
                    self.module, self.resource, self.resourcedata
                )

    def loadPreset(self, presetName: str):
        with self.lock:
            x = list(self.channels)
            for i in x:
                self._deleteChannel(i)

            if presetName in self.resourcedata["presets"]:  # type: ignore
                self._loadData(self.resourcedata["presets"][presetName])  # type: ignore
            else:
                log.error(f"No such preset {str(presetName)}")

            self.loadedPreset = presetName
            self.api.send(["loadedPreset", self.loadedPreset])

    def reloadChannel(self, name):
        # It may have been deleted since the caller looked
        if name not in self.channels:
            return

        # disallow spamming
        if not actionLockout.get(name, 0) > time.time() - 10:
            actionLockout[name] = time.time()
            self._createChannel(name, self.channels[name])
            actionLockout.pop(name, None)

    def f(self, user, data):
        def f2():
            global recorder
            if data[0] == "refresh":
                self.sendState()

            elif data[0] == "test":
                from icemedia import sound_player as sound

                sound.test(output=data[1])

            elif data[0] == "addChannel":
                # No overwrite
                if data[1] in self.channels:
                    return
                # No empty names
                if not data[1]:
                    return
                util.disallowSpecialChars(data[1])
                c = copy.deepcopy(channelTemplate)
                c["channels"] = data[2]
                self.createChannel(data[1], c)

            elif data[0] == "setEffects":
                "Directly set the effects data of a channel"
                with self.lock:
                    self.channels[data[1]]["effects"] = data[2]
                    self.sendChannels()
                    for i in self.channels:
                        self.pushStatus(i)
                    self._createChannel(data[1], self.channels[data[1]])

            elif data[0] == "setFuse":
                self.channels[data[1]]["soundFuse"] = float(data[2])
                self.channelObjects[data[1]].soundFuseSetting = float(data[2])

            elif data[0] == "setInput":
                self.channels[data[1]]["input"] = data[2]
                if not self.running:
                    return
                self.channelObjects[data[1]].setInput(data[2])

            elif data[0] == "setMute":
                self.channels[data[1]]["mute"] = bool(data[2])
                if not self.running:
                    return
                self.channelObjects[data[1]].setMute(data[2])

            elif data[0] == "setOutput":
                self.channels[data[1]]["output"] = data[2]

                if not self.running:
                    return
                self.channelObjects[data[1]].setOutputs(data[2].split(","))

            elif data[0] == "setFader":
                "Directly set the effects data of a channel"
                self.setFader(data[1], data[2])

            elif data[0] == "setParam":
                "Directly set the effects data of a channel. Packet is channel, effectID, paramname, val"

                for i in self.channels[data[1]]["effects"]:
                    if i["id"] == data[2]:
                        i["params"][data[3]]["value"] = data[4]
                if not self.running:
                    return
                self.channelObjects[data[1]].setEffectParam(
                    data[2], data[3], data[4]
                )
                self.api.send(["param", data[1], data[2], data[3], data[4]])

                if [data[3]] == "bypass":
                    self._createChannel(data[1], self.channels[data[1]])

            elif data[0] == "addEffect":
                with self.lock:
                    fx = copy.deepcopy(effectTemplates[data[2]])

                    fx["id"] = str(uuid.uuid4())
                    self.channels[data[1]]["effects"].append(fx)
                    self.sendChannels()
                    for i in self.channels:
                        self.pushStatus(i)
                    self._createChannel(data[1], self.channels[data[1]])

            elif data[0] == "refreshChannel":
                self.reloadChannel(data[1])

            elif data[0] == "rmChannel":
                self.deleteChannel(data[1])

            elif data[0] == "savePreset":
                self.savePreset(data[1])
                self.sendPresets()

            elif data[0] == "loadPreset":
                self.loadPreset(data[1])

            elif data[0] == "deletePreset":
                self.deletePreset(data[1])
                self.sendPresets()

            elif data[0] == "record":
                with self.lock:
                    if not recorder:
                        try:
                            recorder = Recorder(
                                name="recorder_"
                                + self.module
                                + "_"
                                + self.resource,
                                pattern=data[1],
                                channels=int(data[2]),
                            )
                            recorder.start()
                        except Exception as e:
                            self.api.send(["recordingStatus", str(e)])
                            raise

                    self.api.send(["recordingStatus", "recording"])

            elif data[0] == "stopRecord":
                with self.lock:
                    try:
                        recorder.sendEOS()
                    except Exception:
                        pass

                    try:
                        recorder.stop()
                    except Exception:
                        pass
                    recorder = None
                    self.api.send(["recordingStatus", "off"])

            elif data[0] == "set_label_image":
                self.channels[data[1]]["label_image"] = data[2]
                self.sendChannels()

            else:
                raise ValueError("Unknown command: " + data[0])

        workers.do(f2)

    def stop(self):
        # Shut down in opposite order we started in
        with self.lock:
            self.running = False
            for i in list(self.channelObjects.keys()):
                self.channelObjects[i].stop(at_exit=True)

        try:
            self.checker.unregister()
        except Exception:
            log.exception("Failed to unregister checker")

        try:
            apps_page.remove_app(self.app)
        except Exception:
            log.exception("Failed to remove app icon")


def STOP():
    global dummy_silence_source, dummy_silence_sink
    # Shut down in opposite order we started in
    for board in boards.values():
        with board.lock:
            board.running = False
            for i in board.channelObjects:
                board.channelObjects[i].stop(at_exit=True)

    try:
        if dummy_silence_source is not None:
            dummy_silence_source.terminate()
            dummy_silence_source = None
        if dummy_silence_sink is not None:
            dummy_silence_sink.terminate()
            dummy_silence_sink = None
    except Exception:
        logging.exception("Exception stopping dummy source")


lifespan.at_shutdown(STOP)


td = os.path.join(os.path.dirname(__file__), "html", "mixer.html")


@quart_app.app.route("/settings/mixer/<boardname>/<channel>/image")
async def get_label_image(boardname: str, channel: int):
    pages.require("system_admin")

    @quart.ctx.copy_current_request_context
    def f():
        c = boards[boardname].channels[channel].get("label_image", "")
        m = boards[boardname].module
        mf = os.path.join(  # pragma: allow-unsafe-traversal -- constant media dir under module dir
            modules_state.getModuleDir(m), "__filedata__", "media"
        )

        try:
            fn = fsutil.safe_join(mf, c)
        except ValueError:
            quart.abort(404)
        if os.path.isfile(fn):
            return fn
        quart.abort(404)

    fn = await f()
    return await quart.send_file(fn)


@quart_app.app.route(
    "/settings/mixer/<boardname>/<channel>/set_channel_img", methods=["POST"]
)
async def set_mixer_channel_label(boardname: str, channel: int):
    pages.require("system_admin")
    kw = dict(await quart.request.form)
    kw.update(quart.request.args)

    fn = kw["resource"][len("media/") :]

    boards[boardname].channels[channel]["label_image"] = fn

    workers.do(boards[boardname].sendChannels)

    return "OK"


htmlfile = os.path.join(
    staticdir,
    "static/vite/kaithem/src/plugins/CorePluginJackMixer/next/index.html",
)


@quart_app.app.route("/settings/mixer/<boardname>")
def handle_mixer_plugin(boardname: str):
    pages.require("system_admin")
    return render_html_file(
        htmlfile,
        title=f"Mixing Board: {boardname}",
    )


@quart_app.app.route("/settings/mixer/<boardname>/config")
def mixer_config(boardname: str):
    """Provide mixer configuration as JSON for client-side initialization"""
    pages.require("system_admin")

    try:
        board = boards[boardname]
        return quart.jsonify(
            {
                "boardApiUuid": board.api.uuid,
                "globalApiUuid": global_api.uuid,
                "boardResource": board.resource,
                "boardModule": board.module,
            }
        )
    except KeyError:
        return quart.jsonify({"error": "Board not found"}), 404


boards: dict[str, MixingBoard] = {}


class MixingBoardType(modules_state.ResourceType):
    def blurb(self, module, resource, data):
        return f"""
        <div class="tool-bar">
            <a href="/settings/mixer/{module}:{resource}">
            Mixing Board</a>
        </div>
        """

    def on_load(self, module, resource, data):
        x = boards.pop(f"{module}:{resource}", None)
        boards[f"{module}:{resource}"] = MixingBoard(module, resource, data)
        if x:
            x.stop()

    def on_move(self, module, resource, to_module, to_resource, data):
        x = boards.pop(f"{module}:{resource}", None)
        if x:
            boards[f"{to_module}:{to_resource}"] = x

    def on_update(self, module, resource, data):
        self.on_load(module, resource, data)

    def on_unload(self, module, name, value):
        boards[f"{module}:{name}"].stop()
        del boards[f"{module}:{name}"]

    def on_create_request(self, module, name, kwargs):
        d = {"resource": {"type": self.type}}
        return d

    def on_update_request(self, module, resource, data, kwargs):
        d = data
        kwargs.pop("name", None)
        kwargs.pop("Save", None)
        return d

    def create_page(self, module, path):
        d = dialogs.SimpleDialog("New Mixer")
        d.text_input("name", title="Resource Name")

        d.submit_button("Save")
        return d.render(self.get_create_target(module, path))

    def edit_page(self, module, name, value):
        d = dialogs.SimpleDialog("Editing Mixer")
        d.text("Edit the board in the mixer UI")

        return d.render(self.get_update_target(module, name))


drt = MixingBoardType(
    "mixing_board",
    mdi_icon="tune-vertical-variant",
    title="Mixing Board",
    priority=10,
)
modules_state.resource_types["mixing_board"] = drt
