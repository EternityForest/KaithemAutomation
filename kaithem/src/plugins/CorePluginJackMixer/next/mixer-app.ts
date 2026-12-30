// SPDX-License-Identifier: GPL-3.0-or-later
// Mixer board UI (Lit). Talks to the Kaithem app only: REST proxy
// routes under /settings/mixer/<board>/api/... for mutations and
// state, APIWidget pushes for levels/meters/monitor frames.
// Effect controls are rendered from engine manifests.

import { LitElement, html, nothing } from 'lit';
import type { TemplateResult } from 'lit';

import './smooth-range.ts';
import './routing-popover.ts';
import './midi-piano.ts';
import type { RoutingSourceGroup, RoutingTable } from './routing-popover.ts';
import type { PianoTarget } from './midi-piano.ts';

interface ApiWidgetLike {
  send(value: unknown): void;
  upd: (value: unknown) => void;
}
type ApiWidgetCtor = new (uuid: string) => ApiWidgetLike;

interface ManifestOption {
  label: string;
  value: number;
}
interface ManifestControl {
  index: number;
  symbol: string;
  label: string;
  widget: string;
  default?: number;
  min?: number;
  max?: number;
  step?: number;
  unit?: string;
  curve?: string;
  integer?: boolean;
  frameworkShadowed?: boolean;
  options?: ManifestOption[];
}
interface ManifestMeter {
  index: number;
  symbol: string;
  label: string;
  min?: number;
  max?: number;
  unit?: string;
}
interface ManifestAudioPort {
  index: number;
  symbol: string;
  name: string;
  designation?: string;
}
interface Manifest {
  uri: string;
  name: string;
  source?: string;
  kind?: string;
  audioIn?: number;
  audioOut?: number;
  midiIn?: number;
  midiOut?: number;
  dynamicPorts?: boolean;
  audioInputs?: ManifestAudioPort[];
  audioOutputs?: ManifestAudioPort[];
  midiInputs?: ManifestAudioPort[];
  midiOutputs?: ManifestAudioPort[];
  controls: ManifestControl[];
  meters?: ManifestMeter[];
  actions?: string[];
}
interface EffectState {
  id: string;
  uri: string;
  inputs: string[];
  params: Record<string, number>;
  destination?: string;
  input_routes?: Record<string, string[]>;
  output?: number;
  midi_inputs?: string[];
  midi_routes?: Record<string, string[]>;
  midi_output?: number;
}
interface ChannelState {
  channels: number;
  input: string | null;
  outputs: string[];
  midi_input?: string | null;
  midi_output?: string | null;
  effects: EffectState[];
  fader_db: number;
}
interface RecorderState {
  channels: number;
  individual_ports: boolean;
  inputs: string[];
  input_routes?: Record<string, string[]>;
  format: string;
  bitrate_kbps: number;
  vbr: boolean;
  split_minutes: number;
  target_module: string;
}
interface RecorderSegment {
  path: string;
  frames: number;
  startEpochMs?: number;
}
interface RecorderStatusInfo {
  recording: boolean;
  framesWritten: number;
  droppedBlocks: number;
  currentPath?: string | null;
  segments?: RecorderSegment[];
  error?: string | null;
  startedWall?: number;
  startedEpochMs?: number | null;
  sampleRate: number;
  channels: number;
}
interface Preset {
  channels: Record<string, ChannelState>;
  recorders?: Record<string, RecorderState>;
}

interface ScanStatus {
  state: string;
  generation?: number;
  plugin_count?: number;
  supported_count?: number;
  error?: string;
}

interface PortsResponse {
  inputs: string[];
  outputs: string[];
  audioInputs?: string[];
  audioOutputs?: string[];
  midiInputs?: string[];
  midiOutputs?: string[];
  ownPorts?: string[];
}

interface MonitorSession {
  port: string;
  messageType: number;
  decoder: AudioDecoder | null;
  nextPlayTime: number;
  renewTimer: ReturnType<typeof globalThis.setInterval> | null;
  error: string;
}

function fnv1a32(s: string): number {
  let h = 0x81_1c_9d_c5;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 0x01_00_01_93);
  }
  return h >>> 0;
}

export class MixerApp extends LitElement {
  static properties = {
    boardname: { type: String },
    boardApiUuid: { type: String },
    globalApiUuid: { type: String },
  };
  declare boardname: string;
  declare boardApiUuid: string;
  declare globalApiUuid: string;

  private preset: Preset = { channels: {} };
  private manifests = new Map<string, Manifest>();
  private catalog: Manifest[] = [];
  private catalogComplete = false;
  private scanStatus: ScanStatus = { state: 'idle' };
  private portsIn: string[] = [];
  private portsOut: string[] = [];
  private midiPortsIn: string[] = [];
  private midiPortsOut: string[] = [];
  private dingStatuses = new Map<string, string>();
  private pianoOpen = false;
  private confirmState: {
    title: string;
    message: string;
    action: () => void;
  } | null = null;
  private levels = new Map<string, number>();
  private statuses = new Map<string, string>();
  private meters = new Map<string, Map<number, number>>(); // addrHash -> slot -> value
  private effectsByHash = new Map<string, string>(); // addrHash string -> address
  private loadedPreset = '';
  private presetNames: string[] = [];
  private ready = false;
  private fxSearch = '';
  private addFxFor: string | null = null;
  private newChannelName = '';
  private newRecorderName = '';
  private modules: string[] = [];
  private boardModule = '';
  private recorderStatuses = new Map<string, RecorderStatusInfo>();
  private recorderBusy = new Set<string>();
  private recorderPollTimer: ReturnType<typeof globalThis.setInterval> | null =
    null;
  private newPresetName = '';
  private recordStatus = '';
  private lastError = '';
  private monitors = new Map<string, MonitorSession>();
  private audioCtx: AudioContext | null = null;
  private routeTarget:
    | { kind: 'effect-inputs'; channel: string; effectId: string }
    | { kind: 'effect-midi-inputs'; channel: string; effectId: string }
    | { kind: 'channel-input'; channel: string }
    | { kind: 'channel-midi-input'; channel: string }
    | { kind: 'channel-outputs'; channel: string }
    | { kind: 'channel-midi-output'; channel: string }
    | { kind: 'send-dest'; channel: string; effectId: string }
    | { kind: 'recorder-inputs'; recorder: string }
    | { kind: 'recorder-input-port'; recorder: string; port: number }
    | null = null;
  private popoverOpen = false;
  private api: ApiWidgetLike | null = null;

  constructor() {
    super();
    this.boardname = '';
    this.boardApiUuid = '';
    this.globalApiUuid = '';
  }

  override createRenderRoot(): HTMLElement {
    return this;
  }

  override connectedCallback(): void {
    super.connectedCallback();
    void this.init();
  }

  override disconnectedCallback(): void {
    if (this.recorderPollTimer) {
      clearInterval(this.recorderPollTimer);
      this.recorderPollTimer = null;
    }
    for (const m of this.monitors.values()) {
      if (m.renewTimer) clearInterval(m.renewTimer);
      this.closeDecoder(m);
    }
    this.monitors.clear();
    super.disconnectedCallback();
  }

  private closeDecoder(session: MonitorSession): void {
    const dec = session.decoder;
    session.decoder = null;
    if (dec && dec.state !== 'closed') {
      try {
        dec.close();
      } catch {
        // Already closed by the browser (error path); nothing to do.
      }
    }
  }

  private apiBase(): string {
    return `/settings/mixer/${encodeURIComponent(this.boardname)}/api`;
  }

  private async rest<T>(
    method: string,
    path: string,
    body?: unknown
  ): Promise<T> {
    const resp = await fetch(`${this.apiBase()}${path}`, {
      method,
      headers:
        body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!resp.ok) {
      const text = await resp.text();
      throw new Error(
        `${method} ${path} -> ${resp.status}: ${text.slice(0, 200)}`
      );
    }
    return (await resp.json()) as T;
  }

  private async init(): Promise<void> {
    try {
      const wm = (await import('/static/js/widget.mjs')) as {
        APIWidget: ApiWidgetCtor;
      };
      this.api = new wm.APIWidget(this.boardApiUuid);
      this.api.upd = (value: unknown) => this.onPush(value);
      this.api.send(['refresh']);
    } catch (error) {
      console.error('mixer app init failed', error);
    }
    await this.refreshAll();
    try {
      const mods = await this.rest<{
        modules: string[];
        boardModule: string;
      }>('GET', '/modules');
      this.modules = mods.modules ?? [];
      this.boardModule = mods.boardModule ?? '';
    } catch (error) {
      console.error('recorder modules fetch failed', error);
    }
    void this.pollRecorders();
    this.ready = true;
    this.requestUpdate();
  }

  private onPush(value: unknown): void {
    if (!Array.isArray(value) || value.length === 0) return;
    const [kind, a, b, c] = value as [string, string, number, number];
    switch (kind) {
      case 'lv': {
        this.levels.set(a, b);
        this.requestUpdate();

        break;
      }
      case 'status': {
        this.statuses.set(a, String(b));
        this.requestUpdate();

        break;
      }
      case 'loadedPreset': {
        this.loadedPreset = String(a);
        this.requestUpdate();

        break;
      }
      case 'presets': {
        this.presetNames = Array.isArray(a) ? (a as string[]) : [];
        this.requestUpdate();

        break;
      }
      case 'channels':
      case 'inports':
      case 'outports':
      case 'midiinports':
      case 'midioutports':
      case 'effectTypes':
      case 'ui_ready': {
        // State changed server-side: refetch truth via REST (throttled by rAF).
        void this.refreshAll();

        break;
      }
      case 'effectScanStatus': {
        this.scanStatus = (a as unknown as ScanStatus) ?? { state: 'idle' };
        if (this.scanStatus.state === 'ready') {
          this.catalogComplete = false;
          void this.refreshCatalog();
        }
        this.requestUpdate();

        break;
      }
      case 'dingStatus': {
        this.dingStatuses.set(String(a), String(b));
        if (String(b).startsWith('error')) {
          this.lastError = `Ding failed: ${String(b)}`;
        }
        this.requestUpdate();

        break;
      }
      case 'meter': {
        const hash = String(a);
        let m = this.meters.get(hash);
        if (!m) {
          m = new Map();
          this.meters.set(hash, m);
        }
        m.set(Number(b), Number(c));
        this.requestUpdate();

        break;
      }
      case 'monitor': {
        this.onMonitorFrame(Number(a), String(b));

        break;
      }
      case 'recordingStatus': {
        this.recordStatus = String(a);
        this.requestUpdate();

        break;
      }
      case 'recorderStatus': {
        void this.pollRecorders();

        break;
      }
      // No default
    }
  }

  private refreshInFlight: Promise<void> | null = null;
  private refreshQueued = false;

  private async refreshAll(): Promise<void> {
    if (this.refreshInFlight) {
      this.refreshQueued = true;
      return this.refreshInFlight;
    }
    this.refreshInFlight = (async () => {
      try {
        const [preset, ports] = await Promise.all([
          this.rest<Preset>('GET', '/preset'),
          this.rest<PortsResponse>('GET', '/ports'),
        ]);
        this.preset = preset;
        for (const name of [...this.recorderStatuses.keys()]) {
          if (!preset.recorders?.[name]) this.recorderStatuses.delete(name);
        }
        this.portsIn = ports.audioInputs ?? ports.inputs ?? [];
        this.portsOut = ports.audioOutputs ?? ports.outputs ?? [];
        this.midiPortsIn = ports.midiInputs ?? [];
        this.midiPortsOut = ports.midiOutputs ?? [];
        this.rebuildHashMap();
        this.requestUpdate();
        // Catalog loads separately so a slow LV2 scan never
        // blocks board rendering.
        if (!this.catalogComplete) {
          void this.refreshCatalog();
        }
      } catch (error) {
        console.error('mixer refresh failed', error);
      } finally {
        this.refreshInFlight = null;
        if (this.refreshQueued) {
          this.refreshQueued = false;
          void this.refreshAll();
        }
      }
    })();
    return this.refreshInFlight;
  }

  private catalogInFlight: Promise<void> | null = null;

  private async refreshCatalog(): Promise<void> {
    if (this.catalogInFlight) return this.catalogInFlight;
    this.catalogInFlight = (async () => {
      try {
        const effects = await this.rest<{
          effects: Manifest[];
          scan?: ScanStatus;
          catalogGeneration?: number;
        }>('GET', '/effects');
        if (effects.scan) this.scanStatus = effects.scan;
        this.catalog = effects.effects ?? [];
        for (const e of this.catalog) this.manifests.set(e.uri, e);
        // Only a ready scan's catalog is complete; a partial
        // (still scanning) list must not be treated as final.
        this.catalogComplete = this.scanStatus.state === 'ready';
        this.requestUpdate();
      } catch (error) {
        console.error('catalog refresh failed', error);
      } finally {
        this.catalogInFlight = null;
      }
    })();
    return this.catalogInFlight;
  }

  private rebuildHashMap(): void {
    this.effectsByHash.clear();
    for (const [name, ch] of Object.entries(this.preset.channels)) {
      for (const fx of ch.effects) {
        const addr = `channel/${name}/effect/${fx.id}`;
        this.effectsByHash.set(String(fnv1a32(addr)), addr);
      }
    }
  }

  private async manifestFor(uri: string): Promise<Manifest | undefined> {
    const cached = this.manifests.get(uri);
    if (cached) return cached;
    try {
      const m = await this.rest<Manifest>(
        'GET',
        `/effects/manifest?uri=${encodeURIComponent(uri)}`
      );
      this.manifests.set(uri, m);
      return m;
    } catch {
      return undefined;
    }
  }

  private async setParams(patch: Record<string, number>): Promise<void> {
    // Optimistic local update.
    for (const [addr, v] of Object.entries(patch)) {
      const m = /^channel\/([^/]+)\/effect\/([^/]+)\/(.+)$/.exec(addr);
      if (m) {
        const fx = this.preset.channels[m[1]]?.effects.find(
          (e) => e.id === m[2]
        );
        if (fx) fx.params[m[3]] = v;
      }
    }
    this.requestUpdate();
    try {
      await this.rest('POST', '/params', patch);
    } catch (error) {
      console.error('setParams failed', error);
      await this.refreshAll();
    }
  }

  private async mutatePreset(mutate: (p: Preset) => void): Promise<void> {
    const next: Preset = JSON.parse(JSON.stringify(this.preset)) as Preset;
    mutate(next);
    this.preset = next;
    this.requestUpdate();
    try {
      await this.rest('POST', '/preset', next);
      this.lastError = '';
      this.rebuildHashMap();
    } catch (error) {
      console.error('preset mutation failed', error);
      this.lastError = String(error);
      this.requestUpdate();
      await this.refreshAll();
    }
  }

  // -- confirmations, ding, scan, piano ------------------------------------

  private askConfirm(title: string, message: string, action: () => void): void {
    this.confirmState = { title, message, action };
    this.requestUpdate();
    // Native <dialog>: focus Cancel (the safe default).
    this.updateComplete.then(() => {
      const dlg = this.querySelector<HTMLDialogElement>('.mixer-confirm');
      const cancelBtn = dlg?.querySelector<HTMLButtonElement>('[data-testid="confirm-cancel"]');
      (cancelBtn ?? dlg)?.focus();
      dlg?.showModal();
    });
  }

  private closeConfirm(confirmed: boolean): void {
    const state = this.confirmState;
    this.confirmState = null;
    const dlg = this.querySelector<HTMLDialogElement>('.mixer-confirm');
    if (dlg?.open) dlg.close();
    this.requestUpdate();
    if (confirmed) state?.action();
  }

  private renderConfirm(): TemplateResult {
    const c = this.confirmState;
    return html`<dialog
      class="mixer-confirm"
      aria-label=${c?.title ?? 'Confirm'}
      @cancel=${() => {
        this.confirmState = null;
      }}
    >
      <h3>${c?.title ?? ''}</h3>
      <p>${c?.message ?? ''}</p>
      <div class="mixer-routing-actions">
        <button
          type="button"
          data-testid="confirm-cancel"
          @click=${() => this.closeConfirm(false)}
        >
          Cancel
        </button>
        <button
          type="button"
          data-testid="confirm-ok"
          @click=${() => this.closeConfirm(true)}
        >
          Delete
        </button>
      </div>
    </dialog>`;
  }

  private async ding(channel: string): Promise<void> {
    this.dingStatuses.set(channel, 'starting…');
    this.requestUpdate();
    try {
      await this.rest('POST', `/channels/${encodeURIComponent(channel)}/ding`, {});
      this.dingStatuses.set(channel, 'playing');
    } catch (error) {
      console.error('ding failed', error);
      this.dingStatuses.set(channel, `error: ${String(error)}`);
      this.lastError = `Ding failed: ${String(error)}`;
    }
    this.requestUpdate();
  }

  private async rescanEffects(): Promise<void> {
    try {
      const resp = await this.rest<{ started: boolean; scan?: ScanStatus }>(
        'POST',
        '/effects/rescan',
        {},
      );
      if (resp.scan) this.scanStatus = resp.scan;
      this.lastError = '';
    } catch (error) {
      console.error('rescan failed', error);
      this.lastError = `Rescan failed: ${String(error)}`;
    }
    this.requestUpdate();
  }

  private pianoTargets(): PianoTarget[] {
    const targets: PianoTarget[] = [];
    for (const [name, ch] of Object.entries(this.preset.channels)) {
      targets.push({
        address: `channel/${name}/midi`,
        label: `${name} (channel MIDI in)`,
      });
      for (const fx of ch.effects) {
        const m = this.manifests.get(fx.uri);
        const n = m?.midiIn ?? 0;
        const fxName = m?.name ?? fx.uri;
        for (let i = 0; i < n; i++) {
          targets.push({
            address: `channel/${name}/effect/${fx.id}/midi-in${i}`,
            label: `${name}: ${fxName} (MIDI in ${i + 1})`,
          });
        }
      }
    }
    return targets;
  }

  // -- monitor playback ---------------------------------------------------

  private ensureAudioCtx(): AudioContext {
    if (!this.audioCtx) {
      this.audioCtx = new AudioContext({ sampleRate: 48_000 });
    }
    return this.audioCtx;
  }

  private async toggleMonitor(port: string, channels: number): Promise<void> {
    const existing = this.monitors.get(port);
    if (existing) {
      await this.rest('POST', '/monitor', { port, enabled: false }).catch(
        () => {}
      );
      if (existing.renewTimer) clearInterval(existing.renewTimer);
      this.closeDecoder(existing);
      this.monitors.delete(port);
      this.requestUpdate();
      return;
    }
    const resp = await this.rest<{ messageType: number }>('POST', '/monitor', {
      port,
      enabled: true,
    });
    const ctx = this.ensureAudioCtx();
    void ctx.resume().catch(() => {});
    let decoder: AudioDecoder | null = null;
    try {
      decoder = new AudioDecoder({
        output: (data) => this.playDecoded(port, data),
        error: (e) => {
          console.error('opus decode error', e);
          const sess = this.monitors.get(port);
          if (sess) {
            sess.error = `decode error: ${String(e)}`;
            this.closeDecoder(sess);
            this.requestUpdate();
          }
        },
      });
      decoder.configure({
        codec: 'opus',
        sampleRate: 48_000,
        numberOfChannels: channels,
      });
    } catch (error) {
      console.error('opus decoder configure failed', error);
      decoder = null;
    }
    const session: MonitorSession = {
      port,
      messageType: resp.messageType,
      decoder,
      nextPlayTime: 0,
      renewTimer: globalThis.setInterval(() => {
        void this.rest('POST', '/monitor', { port, enabled: true }).catch(
          () => {}
        );
      }, 3000),
      error: decoder ? '' : 'WebCodecs Opus unavailable in this browser',
    };
    this.monitors.set(port, session);
    this.requestUpdate();
  }

  private playDecoded(port: string, data: AudioData): void {
    const session = this.monitors.get(port);
    const ctx = this.audioCtx;
    if (!session || !ctx) {
      data.close();
      return;
    }
    const buffer = new AudioBuffer({
      length: data.numberOfFrames,
      sampleRate: data.sampleRate,
      numberOfChannels: data.numberOfChannels,
    });
    for (let ch = 0; ch < data.numberOfChannels; ch++) {
      const plane = new Float32Array(data.numberOfFrames);
      data.copyTo(plane, { planeIndex: ch, format: 'f32-planar' });
      buffer.copyToChannel(plane, ch);
    }
    data.close();
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(ctx.destination);
    const now = ctx.currentTime;
    if (session.nextPlayTime < now) session.nextPlayTime = now + 0.05;
    src.start(session.nextPlayTime);
    session.nextPlayTime += buffer.duration;
  }

  private onMonitorFrame(messageType: number, b64: string): void {
    for (const session of this.monitors.values()) {
      if (session.messageType !== messageType) continue;
      const dec = session.decoder;
      // Closed/unconfigured decoders (e.g. after an error) must not
      // be fed: doing so throws on every 20 ms frame.
      if (!dec || dec.state !== 'configured') {
        if (dec) {
          session.error = 'opus decoder stopped (browser closed the codec)';
          this.closeDecoder(session);
          this.requestUpdate();
        }
        break;
      }
      const bin = atob(b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      if (bytes.length < 4) return;
      const seq = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(0, true);
      const packet = bytes.subarray(4);
      try {
        dec.decode(
          new EncodedAudioChunk({
            type: 'key',
            timestamp: seq * 20_000,
            data: packet,
          })
        );
      } catch (error) {
        // Synchronous throw (invalid state raced with us): tear down
        // once and stay quiet until the user re-enables monitoring.
        session.error = `decode failed: ${String(error)}`;
        this.closeDecoder(session);
        this.requestUpdate();
      }
      break;
    }
  }

  // -- routing ------------------------------------------------------------

  /** This board's own JACK client name (the engine sanitizes the
   * resource name the same way when naming its client). */
  private ownJackClient(): string {
    return (this.boardname || '').replace(/[^a-zA-Z0-9_-]/g, '_');
  }

  /** `Client:*` whole-client wildcard items for a JACK port list.
   * The engine expands these against the client's live ports,
   * ordered by canonical channel position (FL, FR, FC, LFE, ...). */
  private jackWildcardItems(
    ports: string[]
  ): { address: string; label: string }[] {
    const clients = [...new Set(ports.map((p) => p.split(':')[0]))].sort();
    return clients
      .filter((c) => c !== this.ownJackClient())
      .map((c) => ({ address: `jack/${c}:*`, label: `${c}:*` }));
  }

  private sourceGroups(includeJack = true): RoutingSourceGroup[] {
    const groups: RoutingSourceGroup[] = [];
    const internal: { address: string; label: string }[] = [];
    for (const [name, ch] of Object.entries(this.preset.channels)) {
      internal.push({
        address: `channel/${name}/input`,
        label: `${name} input`,
      });
      for (const fx of ch.effects) {
        const fxLabel = `${name}: ${this.manifests.get(fx.uri)?.name ?? fx.uri}`;
        internal.push({
          address: `channel/${name}/effect/${fx.id}`,
          label: fxLabel,
        });
        if (fx.uri === 'builtin:split-multichannel') {
          // Mono taps: out1 = Ch 1, out2 = Ch 2, ... (out0 is the
          // combined passthrough, i.e. the bare address above).
          for (let i = 0; i < ch.channels; i++) {
            internal.push({
              address: `channel/${name}/effect/${fx.id}/out${i + 1}`,
              label: `${fxLabel} — Ch ${i + 1}`,
            });
          }
        }
      }
      internal.push({
        address: `channel/${name}/output`,
        label: `${name} output`,
      });
    }
    if (internal.length > 0) groups.push({ label: 'Mixer', items: internal });
    if (includeJack && this.portsOut.length > 0) {
      groups.push({
        label: 'JACK sources',
        items: this.portsOut.map((p) => ({ address: `jack/${p}`, label: p })),
      });
    }
    return groups;
  }

  private jackOutputGroups(): RoutingSourceGroup[] {
    const wild = this.jackWildcardItems(this.portsIn);
    return [
      ...(wild.length > 0
        ? [{ label: 'JACK destinations (whole client)', items: wild }]
        : []),
      {
        label: 'JACK destinations',
        items: this.portsIn.map((p) => ({ address: `jack/${p}`, label: p })),
      },
    ];
  }

  private midiSourceGroups(): RoutingSourceGroup[] {
    const groups: RoutingSourceGroup[] = [];
    const internal: { address: string; label: string }[] = [];
    for (const [name, ch] of Object.entries(this.preset.channels)) {
      internal.push({
        address: `channel/${name}/midi`,
        label: `${name} MIDI in`,
      });
      for (const fx of ch.effects) {
        const m = this.manifests.get(fx.uri);
        if ((m?.midiOut ?? 0) > 0) {
          internal.push({
            address: `channel/${name}/effect/${fx.id}/midi`,
            label: `${name}: ${m?.name ?? fx.uri} (MIDI out)`,
          });
          for (let i = 0; i < (m?.midiOut ?? 0); i++) {
            internal.push({
              address: `channel/${name}/effect/${fx.id}/midi${i}`,
              label: `${name}: ${m?.name ?? fx.uri} (MIDI out ${i + 1})`,
            });
          }
        }
      }
      internal.push({
        address: `channel/${name}/midi-output`,
        label: `${name} MIDI out`,
      });
    }
    if (internal.length > 0) groups.push({ label: 'Mixer MIDI', items: internal });
    if (this.midiPortsOut.length > 0) {
      groups.push({
        label: 'JACK MIDI sources',
        items: this.midiPortsOut.map((p) => ({
          address: `jack-midi/${p}`,
          label: p,
        })),
      });
    }
    return groups;
  }

  private midiDestGroups(): RoutingSourceGroup[] {
    return [
      {
        label: 'JACK MIDI destinations',
        items: this.midiPortsIn.map((p) => ({
          address: `jack-midi/${p}`,
          label: p,
        })),
      },
    ];
  }

  private async openRouting(
    target: NonNullable<MixerApp['routeTarget']>,
  ): Promise<void> {
    this.routeTarget = target;
    // Refresh first so the popover's first paint has current ports.
    await this.refreshAll();
    this.popoverOpen = true;
    this.requestUpdate();
  }

  private async applyRoutingTable(
    routes: Record<string, string[]>,
    output: number,
  ): Promise<void> {
    const t = this.routeTarget;
    if (!t) return;
    if (t.kind === 'effect-inputs') {
      await this.mutatePreset((p) => {
        const fx = p.channels[t.channel]?.effects.find((e) => e.id === t.effectId);
        if (fx) {
          fx.input_routes = routes;
          fx.output = output;
        }
      });
    } else if (t.kind === 'effect-midi-inputs') {
      await this.mutatePreset((p) => {
        const fx = p.channels[t.channel]?.effects.find((e) => e.id === t.effectId);
        if (fx) {
          fx.midi_routes = routes;
          fx.midi_output = output;
        }
      });
    } else if (t.kind === 'recorder-input-port') {
      await this.mutatePreset((p) => {
        const rec = p.recorders?.[t.recorder];
        if (rec) {
          rec.input_routes = {
            ...(rec.input_routes ?? {}),
            [String(t.port)]: routes['0'] ?? [],
          };
        }
      });
    }
    this.routeTarget = null;
  }

  private async applyRouting(addresses: string[]): Promise<void> {
    const t = this.routeTarget;
    if (!t) return;
    switch (t.kind) {
      case 'effect-inputs': {
        await this.mutatePreset((p) => {
          const fx = p.channels[t.channel]?.effects.find(
            (e) => e.id === t.effectId
          );
          if (fx) fx.inputs = addresses;
        });

        break;
      }
      case 'channel-input': {
        const first = addresses[0] ? addresses[0] : null;
        await this.mutatePreset((p) => {
          const ch = p.channels[t.channel];
          if (ch) ch.input = first;
        });

        break;
      }
      case 'channel-outputs': {
        await this.mutatePreset((p) => {
          const ch = p.channels[t.channel];
          if (ch) ch.outputs = addresses;
        });

        break;
      }
      case 'effect-midi-inputs': {
        await this.mutatePreset((p) => {
          const fx = p.channels[t.channel]?.effects.find(
            (e) => e.id === t.effectId
          );
          if (fx) fx.midi_inputs = addresses;
        });

        break;
      }
      case 'channel-midi-input': {
        const first = addresses[0] ? addresses[0] : null;
        await this.mutatePreset((p) => {
          const ch = p.channels[t.channel];
          if (ch) ch.midi_input = first;
        });

        break;
      }
      case 'channel-midi-output': {
        const first = addresses[0] ? addresses[0] : null;
        await this.mutatePreset((p) => {
          const ch = p.channels[t.channel];
          if (ch) ch.midi_output = first;
        });

        break;
      }
      case 'send-dest': {
        const first = addresses[0] ?? null;
        await this.mutatePreset((p) => {
          const fx = p.channels[t.channel]?.effects.find(
            (e) => e.id === t.effectId
          );
          if (fx) fx.destination = first?.replace(/^jack\//, '') ?? undefined;
        });

        break;
      }
      case 'recorder-inputs': {
        await this.mutatePreset((p) => {
          const rec = p.recorders?.[t.recorder];
          if (rec) rec.inputs = addresses;
        });

        break;
      }
      case 'recorder-input-port': {
        await this.mutatePreset((p) => {
          const rec = p.recorders?.[t.recorder];
          if (rec) {
            rec.input_routes = {
              ...(rec.input_routes ?? {}),
              [String(t.port)]: addresses,
            };
          }
        });

        break;
      }
      // No default
    }
    this.routeTarget = null;
  }

  // -- rendering -------------------------------------------------------------

  private paramValue(
    _channel: string,
    fx: EffectState,
    symbol: string
  ): number {
    const v = fx.params[symbol];
    if (typeof v === 'number') return v;
    return (
      this.manifests.get(fx.uri)?.controls.find((c) => c.symbol === symbol)
        ?.default ?? 0
    );
  }

  private renderControl(
    channel: string,
    fx: EffectState,
    c: ManifestControl
  ): TemplateResult {
    const addrBase = `channel/${channel}/effect/${fx.id}`;
    const value = this.paramValue(channel, fx, c.symbol);
    const rowId = `param-row-${c.symbol}`;
    if (c.widget === 'select' && c.options) {
      return html`<tr data-testid="${rowId}">
        <td>${c.label}</td>
        <td>
          <select
            @change="${(e: Event) => {
              const sel = e.target as HTMLSelectElement;
              void this.setParams({
                [`${addrBase}/${c.symbol}`]: Number(sel.value),
              });
            }}"
          >
            ${c.options.map(
              (o) =>
                html`<option
                  value="${o.value}"
                  ?selected="${o.value === value}"
                >
                  ${o.label}
                </option>`
            )}
          </select>
        </td>
        <td></td>
      </tr>`;
    }
    if (c.widget === 'toggle') {
      return html`<tr data-testid="${rowId}">
        <td>${c.label}</td>
        <td>
          <input
            type="checkbox"
            .checked=${value !== 0}
            @change="${(e: Event) => {
              const cb = e.target as HTMLInputElement;
              void this.setParams({
                [`${addrBase}/${c.symbol}`]: cb.checked ? 1 : 0,
              });
            }}"
          />
        </td>
        <td></td>
      </tr>`;
    }
    if (c.widget === 'button') {
      return html`<tr data-testid="${rowId}">
        <td>${c.label}</td>
        <td>
          <button
            @pointerdown="${() =>
              void this.setParams({ [`${addrBase}/${c.symbol}`]: 1 })}"
            @pointerup="${() =>
              void this.setParams({ [`${addrBase}/${c.symbol}`]: 0 })}"
            @pointerleave="${() =>
              void this.setParams({ [`${addrBase}/${c.symbol}`]: 0 })}"
          >
            ${c.label}
          </button>
        </td>
        <td></td>
      </tr>`;
    }
    if (c.widget === 'jackdest') {
      const dest = fx.destination ?? '';
      return html`<tr data-testid="${rowId}">
        <td>${c.label}</td>
        <td>
          <select
            @change="${(e: Event) => {
              const sel = e.target as HTMLSelectElement;
              void this.mutatePreset((p) => {
                const f = p.channels[channel]?.effects.find(
                  (x) => x.id === fx.id
                );
                if (f) f.destination = sel.value || undefined;
              });
            }}"
          >
            <option value="" ?selected="${!dest}">(none)</option>
            ${this.portsIn.map(
              (p) =>
                html`<option value="${p}" ?selected="${p === dest}">
                  ${p}
                </option>`
            )}
          </select>
        </td>
        <td></td>
      </tr>`;
    }
    // slider (log-aware)
    const min = c.min ?? 0;
    const max = c.max ?? 1;
    const isLog = c.curve === 'logarithmic' && min > 0;
    const toPos = (v: number): number =>
      isLog
        ? (Math.log(Math.max(v, min)) - Math.log(min)) /
          (Math.log(max) - Math.log(min))
        : v;
    const fromPos = (t: number): number =>
      isLog ? Math.exp(Math.log(min) + t * (Math.log(max) - Math.log(min))) : t;
    const pos = toPos(value);
    return html`<tr data-testid="${rowId}">
      <td>${c.label}${c.unit ? ` (${c.unit})` : ''}</td>
      <td>
        <smooth-range
          .value=${pos}
          .min=${isLog ? 0 : min}
          .max=${isLog ? 1 : max}
          .step=${c.step ?? 0}
          vtitle="${c.label}"
          @smooth-input="${(e: CustomEvent<number>) => {
            const raw = isLog ? fromPos(e.detail) : e.detail;
            const rounded = c.integer ? Math.round(raw) : raw;
            void this.setParams({ [`${addrBase}/${c.symbol}`]: rounded });
          }}"
        ></smooth-range>
      </td>
      <td data-testid="param-value" class="num-param-value">
        ${c.integer
          ? Math.round(value)
          : value.toFixed(c.step && c.step < 1 ? 2 : 1)}
      </td>
    </tr>`;
  }

  private renderEffect(
    channel: string,
    fx: EffectState,
    index: number,
    count: number
  ): TemplateResult {
    const manifest = this.manifests.get(fx.uri);
    const addr = `channel/${channel}/effect/${fx.id}`;
    const hash = String(fnv1a32(addr));
    const meterVals = this.meters.get(hash);
    const monitoring = this.monitors.has(addr);
    const chWidth = this.preset.channels[channel]?.channels ?? 2;
    return html`<div
      data-testid="${`effect-box-${fx.uri}`}"
      class="mixer-effect"
    >
      <details open>
        <summary data-testid="effect-title-id" class="tool-bar undecorated">
          <p>${manifest?.name ?? fx.uri}</p>
          <button
            data-testid="move-effect-up-button"
            title="Move up"
            ?disabled="${index === 0}"
            @click="${(e: Event) => {
              e.preventDefault();
              void this.moveEffect(channel, fx.id, index - 1);
            }}"
          >
            ↑
          </button>
          <button
            data-testid="move-effect-down-button"
            title="Move down"
            ?disabled="${index === count - 1}"
            @click="${(e: Event) => {
              e.preventDefault();
              void this.moveEffect(channel, fx.id, index + 1);
            }}"
          >
            ↓
          </button>
          <button
            title="Route inputs"
            @click="${(e: Event) => {
              e.preventDefault();
              void this.openRouting({
                kind: 'effect-inputs',
                channel,
                effectId: fx.id,
              });
            }}"
          >
            Route…
          </button>
          ${(manifest?.midiIn ?? 0) > 0
            ? html`<button
                data-testid="midi-route-button"
                title="Route MIDI inputs"
                @click="${(e: Event) => {
                  e.preventDefault();
                  void this.openRouting({
                    kind: 'effect-midi-inputs',
                    channel,
                    effectId: fx.id,
                  });
                  }}"
              >
                MIDI…
              </button>`
            : nothing}
          <button
            title="${this.monitors.get(addr)?.error ?? 'Monitor (Opus)'}"
            data-testid="monitor-button"
            ?aria-pressed="${monitoring}"
            @click="${(e: Event) => {
              e.preventDefault();
              void this.toggleMonitor(addr, chWidth);
            }}"
          >
            ${monitoring ? '◉ Monitor' : '○ Monitor'}${this.monitors.get(addr)
              ?.error
              ? ' ⚠'
              : ''}
          </button>
          <button
            data-testid="delete-effect-button"
            title="Delete effect"
            @click="${(e: Event) => {
              e.preventDefault();
              const label = manifest?.name ?? fx.uri;
              this.askConfirm(
                'Delete effect?',
                `Delete “${label}” from channel “${channel}”? This cannot be undone.`,
                () => void this.deleteEffect(channel, fx.id),
              );
            }}"
          >
            ✕
          </button>
        </summary>
        <table class="mixer-params">
          ${manifest
            ? manifest.controls.map((c) => this.renderControl(channel, fx, c))
            : html`<tr>
                <td>Loading manifest…</td>
              </tr>`}
          ${manifest?.meters?.map(
            (m) =>
              html`<tr>
                <td>${m.label}</td>
                <td>
                  <meter
                    min="${m.min ?? -60}"
                    max="${m.max ?? 0}"
                    .value=${meterVals?.get(m.index) ?? m.min ?? 0}
                  ></meter>
                </td>
                <td>
                  ${(meterVals?.get(m.index) ?? 0).toFixed(1)}${m.unit
                    ? ` ${m.unit}`
                    : ''}
                </td>
              </tr>`
          ) ?? nothing}
        </table>
      </details>
    </div>`;
  }

  private chainPrev(channel: string, effectId: string): string {
    const ch = this.preset.channels[channel];
    if (!ch) return `channel/${channel}/input`;
    const idx = ch.effects.findIndex((e) => e.id === effectId);
    if (idx <= 0) return `channel/${channel}/input`;
    // Sends do not break the chain.
    for (let i = idx - 1; i >= 0; i--) {
      if (ch.effects[i].uri !== 'builtin:send') {
        return `channel/${channel}/effect/${ch.effects[i].id}`;
      }
    }
    return `channel/${channel}/input`;
  }

  private async moveEffect(
    channel: string,
    fxId: string,
    position: number
  ): Promise<void> {
    try {
      await this.rest(
        'POST',
        `/channels/${encodeURIComponent(channel)}/effects/${encodeURIComponent(fxId)}/move`,
        { position }
      );
      await this.refreshAll();
    } catch (error) {
      console.error('move failed', error);
    }
  }

  private async deleteEffect(channel: string, fxId: string): Promise<void> {
    try {
      await this.rest(
        'DELETE',
        `/channels/${encodeURIComponent(channel)}/effects/${encodeURIComponent(fxId)}`
      );
      await this.refreshAll();
    } catch (error) {
      console.error('delete effect failed', error);
    }
  }

  // -- recorders ---------------------------------------------------------
  // Top-level preset objects rendered as columns after the channels.
  // Config edits mutate the whole preset (structural, engine rebuild);
  // start/stop/status go through the Python supervisor routes, which
  // resolve the target module directory and proxy the Rust engine.

  private async addRecorder(): Promise<void> {
    const name = this.newRecorderName.trim();
    if (!name) return;
    try {
      await this.rest('POST', '/recorders', { name, channels: 2 });
      this.newRecorderName = '';
      await this.refreshAll();
      void this.pollRecorders();
    } catch (error) {
      console.error('add recorder failed', error);
      this.lastError = `Add recorder failed: ${String(error)}`;
      this.requestUpdate();
    }
  }

  private async deleteRecorder(name: string): Promise<void> {
    try {
      await this.rest(
        'DELETE',
        `/recorders/${encodeURIComponent(name)}`
      );
      this.recorderStatuses.delete(name);
      await this.refreshAll();
    } catch (error) {
      console.error('delete recorder failed', error);
      this.lastError = `Delete recorder failed: ${String(error)}`;
      this.requestUpdate();
    }
  }

  private async setRecorder(
    name: string,
    patch: Partial<RecorderState>
  ): Promise<void> {
    await this.mutatePreset((p) => {
      const rec = p.recorders?.[name];
      if (rec) Object.assign(rec, patch);
    });
  }

  private ensureRecorderPolling(): void {
    if (this.recorderPollTimer) return;
    this.recorderPollTimer = globalThis.setInterval(() => {
      void this.pollRecorders();
    }, 500);
  }

  private async pollRecorders(): Promise<void> {
    const names = Object.keys(this.preset.recorders ?? {});
    let anyRecording = false;
    let fetched = false;
    for (const name of names) {
      try {
        const st = await this.rest<RecorderStatusInfo>(
          'GET',
          `/recorders/${encodeURIComponent(name)}/status`
        );
        this.recorderStatuses.set(name, st);
        fetched = true;
        if (st.recording) anyRecording = true;
      } catch {
        // Engine restarting or recorder just deleted; keep last state.
      }
    }
    if (anyRecording) {
      this.ensureRecorderPolling();
    } else if (this.recorderPollTimer) {
      clearInterval(this.recorderPollTimer);
      this.recorderPollTimer = null;
    }
    if (fetched || anyRecording) this.requestUpdate();
  }

  private async recorderToggle(name: string): Promise<void> {
    if (this.recorderBusy.has(name)) return;
    const recording = this.recorderStatuses.get(name)?.recording ?? false;
    this.recorderBusy.add(name);
    this.requestUpdate();
    try {
      await this.rest(
        'POST',
        `/recorders/${encodeURIComponent(name)}/${recording ? 'stop' : 'start'}`,
        {}
      );
      this.lastError = '';
    } catch (error) {
      console.error('recorder toggle failed', error);
      this.lastError = `Recorder failed: ${String(error)}`;
    } finally {
      this.recorderBusy.delete(name);
    }
    await this.pollRecorders();
  }

  private fmtClock(totalSeconds: number): string {
    const s = Math.max(0, Math.floor(totalSeconds));
    const hh = String(Math.floor(s / 3600)).padStart(2, '0');
    const mm = String(Math.floor((s / 60) % 60)).padStart(2, '0');
    const ss = String(s % 60).padStart(2, '0');
    return `${hh}:${mm}:${ss}`;
  }

  private recorderElapsed(st: RecorderStatusInfo): number {
    if (st.framesWritten > 0 && st.sampleRate > 0) {
      return st.framesWritten / st.sampleRate;
    }
    if (st.startedWall) {
      return Math.max(0, Date.now() / 1000 - st.startedWall);
    }
    return 0;
  }

  private addressLabel(addr: string): string {
    for (const group of this.sourceGroups()) {
      const hit = group.items.find((i) => i.address === addr);
      if (hit) return hit.label;
    }
    return addr.replace(/^channel\//, '').replace(/^jack\//, '');
  }

  private addrListLabel(addrs?: string[]): string {
    return addrs?.length
      ? addrs.map((a) => this.addressLabel(a)).join(', ')
      : '(none)';
  }

  private renderRecorder(name: string, rec: RecorderState): TemplateResult {
    const st = this.recorderStatuses.get(name);
    const recording = st?.recording ?? false;
    const busy = this.recorderBusy.has(name);
    const isWav = rec.format === 'wav_bwf';
    const bitrates = [
      ...new Set([rec.bitrate_kbps, 64, 96, 128, 160, 192, 256, 320]),
    ].sort((a, b) => a - b);
    const moduleOptions =
      this.modules.length > 0
        ? this.modules
        : this.boardModule
          ? [this.boardModule]
          : [];
    const targetModule = rec.target_module || this.boardModule;
    const segmentCount = st?.segments?.length ?? 0;
    const currentBase = st?.currentPath
      ? (st.currentPath.split(/[\\/]/).pop() ?? st.currentPath)
      : '';
    const portRouteLabel = (port: number): string =>
      this.addrListLabel(
        rec.input_routes?.[String(port)] ??
          (rec.inputs?.[port] ? [rec.inputs[port]] : [])
      );
    return html`<div
      data-testid="${`recorder-box-${name}`}"
      class="card mixer-channel mixer-recorder"
    >
      <div class="mixer-channel-head tool-bar">
        <p>
          <strong>${name}</strong>
          <small>Recorder</small>
        </p>
        ${recording
          ? html`<span class="mixer-rec-status"
              >● REC
              <span
                class="numval"
                data-testid="${`recorder-clock-${name}`}"
                >${this.fmtClock(
                  this.recorderElapsed(
                    st ?? ({} as RecorderStatusInfo)
                  )
                )}</span
              ></span
            >`
          : html`<p><small>idle</small></p>`}
        <button
          data-testid="${`recorder-toggle-${name}`}"
          ?disabled="${busy}"
          @click="${() => void this.recorderToggle(name)}"
        >
          ${busy ? '…' : recording ? '■ Stop' : '● Record'}
        </button>
        <button
          data-testid="${`delete-recorder-${name}`}"
          ?disabled="${recording}"
          title="${recording
            ? 'Stop the recording first'
            : 'Delete recorder'}"
          @click="${() => {
            this.askConfirm(
              'Delete recorder?',
              `Delete recorder “${name}”? Recorded files are kept. This cannot be undone.`,
              () => void this.deleteRecorder(name)
            );
          }}"
        >
          Delete
        </button>
      </div>

      <div class="mixer-recorder-config">
        <label>
          Format
          <select
            data-testid="${`recorder-format-${name}`}"
            ?disabled="${recording}"
            @change="${(e: Event) => {
              const sel = e.target as HTMLSelectElement;
              void this.setRecorder(name, { format: sel.value });
            }}"
          >
            <option value="opus_mp4" ?selected="${rec.format === 'opus_mp4'}">
              Opus MP4 (default)
            </option>
            <option value="ogg_opus" ?selected="${rec.format === 'ogg_opus'}">
              Ogg/Opus
            </option>
            <option value="mp3" ?selected="${rec.format === 'mp3'}">MP3</option>
            <option value="wav_bwf" ?selected="${rec.format === 'wav_bwf'}">
              WAV/BWF
            </option>
          </select>
        </label>
        <label>
          Bitrate
          <select
            data-testid="${`recorder-bitrate-${name}`}"
            ?disabled="${recording || isWav}"
            @change="${(e: Event) => {
              const sel = e.target as HTMLSelectElement;
              void this.setRecorder(name, {
                bitrate_kbps: Number(sel.value),
              });
            }}"
          >
            ${bitrates.map(
              (b) =>
                html`<option
                  value="${b}"
                  ?selected="${b === rec.bitrate_kbps}"
                >
                  ${b} kbps
                </option>`
            )}
          </select>
        </label>
        <label class="line">
          <input
            type="checkbox"
            class="toggle"
            data-testid="${`recorder-vbr-${name}`}"
            ?checked="${rec.vbr}"
            ?disabled="${recording || isWav}"
            @change="${(e: Event) => {
              const cb = e.target as HTMLInputElement;
              void this.setRecorder(name, { vbr: cb.checked });
            }}"
          />
          VBR (else CBR)
        </label>
        <label>
          Channels
          <select
            data-testid="${`recorder-channels-${name}`}"
            ?disabled="${recording}"
            @change="${(e: Event) => {
              const sel = e.target as HTMLSelectElement;
              void this.setRecorder(name, {
                channels: Number(sel.value),
              });
            }}"
          >
            ${[...new Set([rec.channels, 1, 2, 4, 6, 8])]
              .sort((a, b) => a - b)
              .map(
              (n) =>
                html`<option
                  value="${n}"
                  ?selected="${n === rec.channels}"
                >
                  ${n}
                </option>`
            )}
          </select>
        </label>
        <label class="line">
          <input
            type="checkbox"
            class="toggle"
            data-testid="${`recorder-individual-${name}`}"
            ?checked="${rec.individual_ports}"
            ?disabled="${recording}"
            @change="${(e: Event) => {
              const cb = e.target as HTMLInputElement;
              void this.setRecorder(name, {
                individual_ports: cb.checked,
              });
            }}"
          />
          Individual input ports
        </label>
        <label>
          Save in module
          <select
            data-testid="${`recorder-module-${name}`}"
            ?disabled="${recording || moduleOptions.length === 0}"
            @change="${(e: Event) => {
              const sel = e.target as HTMLSelectElement;
              void this.setRecorder(name, { target_module: sel.value });
            }}"
          >
            ${moduleOptions.map(
              (m) =>
                html`<option
                  value="${m}"
                  ?selected="${m === targetModule}"
                >
                  ${m}
                </option>`
            )}
          </select>
        </label>
        <label>
          Split files
          <select
            data-testid="${`recorder-split-${name}`}"
            ?disabled="${recording}"
            @change="${(e: Event) => {
              const sel = e.target as HTMLSelectElement;
              void this.setRecorder(name, {
                split_minutes: Number(sel.value),
              });
            }}"
          >
            ${![0, 10, 30, 60, 120, 240].includes(rec.split_minutes)
              ? html`<option
                  value="${rec.split_minutes}"
                  selected
                >
                  ${rec.split_minutes} min
                </option>`
              : nothing}
            ${[
              [0, 'Off'],
              [10, '10 min'],
              [30, '30 min'],
              [60, '1 h'],
              [120, '2 h'],
              [240, '4 h'],
            ].map(
              ([mins, label]) =>
                html`<option
                  value="${mins}"
                  ?selected="${mins === rec.split_minutes}"
                >
                  ${label}
                </option>`
            )}
          </select>
        </label>
      </div>

      <div class="mixer-recorder-routes">
        ${rec.individual_ports
          ? Array.from({ length: rec.channels }, (_, port) => port).map(
              (port) =>
                html`<button
                  data-testid="${`recorder-route-${name}-${port}`}"
                  title="Route input for channel ${port + 1}"
                  @click="${() =>
                    void this.openRouting({
                      kind: 'recorder-input-port',
                      recorder: name,
                      port,
                    })}"
                >
                  Ch ${port + 1}: ${portRouteLabel(port)}
                </button>`
            )
          : html`<button
              data-testid="${`recorder-route-${name}`}"
              title="Recorder input sources (summed)"
              @click="${() =>
                void this.openRouting({
                  kind: 'recorder-inputs',
                  recorder: name,
                })}"
            >
              In: ${this.addrListLabel(rec.inputs)}
            </button>`}
      </div>

      ${currentBase
        ? html`<p
            class="mixer-recorder-file"
            title="${st?.currentPath ?? ''}"
          >
            ${currentBase}${segmentCount > 1
              ? ` (${segmentCount} segments)`
              : ''}
          </p>`
        : nothing}
      ${st && st.droppedBlocks > 0
        ? html`<p class="mixer-error" role="alert">
            Dropped ${st.droppedBlocks} audio block(s) while recording
          </p>`
        : nothing}
      ${st?.error
        ? html`<p class="mixer-error" role="alert">${st.error}</p>`
        : nothing}
    </div>`;
  }

  private renderChannel(name: string, ch: ChannelState): TemplateResult {
    const level = this.levels.get(name) ?? -99;
    const status = this.statuses.get(name) ?? '';
    const monitoringOut = this.monitors.has(`channel/${name}/output`);
    return html`<div
      data-testid="${`channel-box-${name}`}"
      class="card mixer-channel"
    >
      <div class="mixer-channel-head tool-bar">
        <p><strong>${name}</strong>
        <small data-testid="channel-status"
          >${status}</small
        ></p>
        <button
          data-testid="channel-input"
          title="Channel input source"
          @click="${() =>
            void this.openRouting({ kind: 'channel-input', channel: name })}"
        >
          In: ${ch.input ? ch.input.replace(/^jack\//, '') : '(none)'}
        </button>
        <button
          data-testid="channel-midi-input"
          title="Channel MIDI input source"
          @click="${() =>
            void this.openRouting({
              kind: 'channel-midi-input',
              channel: name,
            })}"
        >
          MIDI In: ${ch.midi_input
            ? ch.midi_input.replace(/^(jack-midi|jack)\//, '')
            : '(none)'}
        </button>
        <button
          data-testid="ding-button"
          title="Play test tone via mpv into this channel's input"
          @click="${() => void this.ding(name)}"
        >
          🔔 Ding${this.dingStatuses.get(name)
            ? ` (${this.dingStatuses.get(name)})`
            : ''}
        </button>
        <button
          title="${this.monitors.get(`channel/${name}/output`)?.error ??
          'Monitor channel output (Opus)'}"
          data-testid="monitor-output-button"
          ?aria-pressed="${monitoringOut}"
          @click="${() =>
            void this.toggleMonitor(`channel/${name}/output`, ch.channels)}"
        >
          ${monitoringOut ? '◉ Monitor out' : '○ Monitor out'}
        </button>
        <button
          data-testid="delete-button"
          @click="${() => {
            this.askConfirm(
              'Delete channel?',
              `Delete channel “${name}” and all its effects? This cannot be undone.`,
              () => {
                void (async () => {
                  try {
                    await this.rest(
                      'DELETE',
                      `/channels/${encodeURIComponent(name)}`
                    );
                    await this.refreshAll();
                  } catch (error) {
                    console.error('delete channel failed', error);
                  }
                })();
              },
            );
          }}"
        >
          Delete
        </button>
      </div>

      <div data-testid="effect-chain" class="mixer-chain">
        ${ch.effects.map((fx, i) =>
          this.renderEffect(name, fx, i, ch.effects.length)
        )}
      </div>

      <div class="mixer-channel-foot tool-bar">
        <button
          data-testid="show-effects-menu"
          @click="${() => {
            this.addFxFor = this.addFxFor === name ? null : name;
            this.requestUpdate();
          }}"
        >
          Add effect…
        </button>
        <button
          data-testid="channel-output"
          title="Channel outputs"
          @click="${() =>
            void this.openRouting({ kind: 'channel-outputs', channel: name })}"
        >
          Out:
          ${ch.outputs.map((o) => o.replace(/^jack\//, '')).join(', ') ||
          '(none)'}
        </button>
        <button
          data-testid="channel-midi-output"
          title="Channel MIDI output destination"
          @click="${() =>
            void this.openRouting({
              kind: 'channel-midi-output',
              channel: name,
            })}"
        >
          MIDI Out: ${ch.midi_output
            ? ch.midi_output.replace(/^(jack-midi|jack)\//, '')
            : '(none)'}
        </button>
        <label class="grow">
          Fader
          <smooth-range
            data-testid="channel-fader"
            .value=${Math.max(ch.fader_db, -60)}
            .min=${-60}
            .max=${12}
            .step=${0.25}
            @smooth-input="${(e: CustomEvent<number>) => {
              void this.setParams({ [`channel/${name}/output`]: e.detail });
            }}"
          ></smooth-range>
        </label>
      </div>
      <div class="tool-bar">
            <meter
          data-testid="channel-level-meter"
          min="-60"
          max="3"
          low="-59"
          high="-3"
          .value=${Math.max(level, -60)}
        ></meter>
        <p style="width: 5em" data-testid="channel-level-value">
          ${level <= -90 ? '−∞' : `${level.toFixed(1)} dB`}
        </p>
        </div>
      ${this.addFxFor === name ? this.renderAddEffectMenu(name) : nothing}
    </div>`;
  }

  private renderAddEffectMenu(channel: string): TemplateResult {
    const q = this.fxSearch.toLowerCase();
    const all = this.catalog.filter(
      (e) =>
        !q ||
        e.name.toLowerCase().includes(q) ||
        e.uri.toLowerCase().includes(q)
    );
    const list = all.slice(0, 60);
    return html`<div data-testid="effects-menu" class="mixer-effects-menu">
      <input
        type="search"
        placeholder="Search effects…"
        .value=${this.fxSearch}
        @input="${(e: Event) => {
          this.fxSearch = (e.target as HTMLInputElement).value;
          this.requestUpdate();
        }}"
      />
      ${all.length > 60
        ? html`<div class="mixer-effects-note">
            Showing 60 of ${all.length} — refine search
          </div>`
        : nothing}
      <div class="mixer-effects-list">
        ${list.map(
          (e) => {
            const badge =
              e.kind === 'instrument'
                ? ' 🎹 instrument'
                : e.kind === 'midi-processor'
                  ? ' 🎛 MIDI'
                  : (e.midiIn ?? 0) > 0 || (e.midiOut ?? 0) > 0
                    ? ' 🎛'
                    : '';
            return html`<button
              data-testid="${`add-effect-${e.uri}`}"
              title="${e.uri}"
              @click="${async () => {
                try {
                  await this.rest(
                    'POST',
                    `/channels/${encodeURIComponent(channel)}/effects`,
                    {
                      uri: e.uri,
                    }
                  );
                  this.addFxFor = null;
                  await this.refreshAll();
                } catch (error) {
                  console.error('add effect failed', error);
                }
              }}"
            >
              ${e.name}${badge}
            </button>`;
          }
        )}
      </div>
    </div>`;
  }

  override render() {
    const channelNames = Object.keys(this.preset.channels);
    return html`
      <div class="mixer-board">
        <header class="mixer-header">
          <h2>Mixing Board</h2>
          <div class="tool-bar">
            ${this.ready ? '' : html`<p class="warning">Loading</p>`}
            ${this.lastError
              ? html`<span class="mixer-error" role="alert error"
                  >${this.lastError}</span
                >`
              : nothing}
            <label>
              Preset
              <select
                data-testid="preset-select"
                @change="${(e: Event) => {
                  const sel = e.target as HTMLSelectElement;
                  this.api?.send(['loadPreset', sel.value]);
                }}"
              >
                ${this.presetNames.map(
                  (p) =>
                    html`<option
                      value="${p}"
                      ?selected="${p === this.loadedPreset}"
                    >
                      ${p}
                    </option>`
                )}
              </select>
            </label>
            <input
              data-testid="new-preset-name"
              type="text"
              placeholder="New preset name"
              .value=${this.newPresetName}
              @input="${(e: Event) => {
                this.newPresetName = (e.target as HTMLInputElement).value;
              }}"
            />
            <button
              data-testid="save-preset-button"
              @click="${() => {
                if (this.newPresetName)
                  this.api?.send(['savePreset', this.newPresetName]);
              }}"
            >
              Save
            </button>
            <button
              data-testid="delete-preset-button"
              title="Delete selected preset"
              @click="${() => {
                if (this.loadedPreset) {
                  const name = this.loadedPreset;
                  this.askConfirm(
                    'Delete preset?',
                    `Delete preset “${name}”? This cannot be undone.`,
                    () => this.api?.send(['deletePreset', name]),
                  );
                }
              }}"
            >
              Delete preset
            </button>
            <span data-testid="scan-status" class="mixer-scan-status">
              ${this.scanStatus.state === 'running'
                ? '🔎 Scanning LV2 plugins…'
                : this.scanStatus.state === 'ready'
                  ? `LV2 plugins: ${this.scanStatus.supported_count ?? this.catalog.length} ready`
                  : this.scanStatus.state === 'failed'
                    ? `LV2 scan failed${this.scanStatus.error ? `: ${this.scanStatus.error}` : ''}`
                    : 'LV2 scan idle'}
            </span>
            <button
              data-testid="rescan-button"
              title="Rescan LV2 plugins"
              ?disabled="${this.scanStatus.state === 'running'}"
              @click="${() => void this.rescanEffects()}"
            >
              Rescan plugins
            </button>
            <button
              data-testid="piano-button"
              title="Virtual piano (ephemeral MIDI test keys)"
              @click="${() => {
                this.pianoOpen = !this.pianoOpen;
                this.requestUpdate();
              }}"
            >
              🎹 Piano
            </button>
          </div>
          ${this.recordStatus && this.recordStatus !== 'off'
            ? html`<span data-testid="recording-status" class="mixer-rec-status"
                >${this.recordStatus}</span
              >`
            : nothing}
        </header>

        <div class="mixer-channels">
          ${channelNames.map((n) =>
            this.renderChannel(n, this.preset.channels[n])
          )}
          ${Object.keys(this.preset.recorders ?? {}).map((n) =>
            this.renderRecorder(n, (this.preset.recorders ?? {})[n])
          )}
        </div>

        <div class="tool-bar">
          <input
            data-testid="new-channel-name"
            type="text"
            placeholder="New channel name"
            .value=${this.newChannelName}
            @input="${(e: Event) => {
              this.newChannelName = (e.target as HTMLInputElement).value;
            }}"
          />
          <button
            data-testid="add-stereo-channel"
            @click="${async () => {
              await this.addChannel(2);
            }}"
          >
            <span class="mdi mdi-plus"></span>
            Stereo
          </button>
          <button
            data-testid="add-mono-channel"
            @click="${async () => {
              await this.addChannel(1);
            }}"
          >
            <span class="mdi mdi-plus"></span>
            Mono
          </button>
          <input
            data-testid="new-recorder-name"
            type="text"
            placeholder="New recorder name"
            .value=${this.newRecorderName}
            @input="${(e: Event) => {
              this.newRecorderName = (e.target as HTMLInputElement).value;
            }}"
          />
          <button
            data-testid="add-recorder"
            @click="${async () => {
              await this.addRecorder();
            }}"
          >
            <span class="mdi mdi-plus"></span>
            Recorder
          </button>
        </div>

        <mixer-routing-popover
          .table=${this.popoverTable()}
          .sources=${this.popoverSources()}
          .selected=${this.popoverSelected()}
          .multiple=${this.routeTarget?.kind === 'effect-inputs' ||
          this.routeTarget?.kind === 'effect-midi-inputs' ||
          this.routeTarget?.kind === 'recorder-inputs' ||
          this.routeTarget?.kind === 'channel-outputs'}
          .title=${this.popoverTitle()}
          .open=${this.popoverOpen}
          @routing-select=${(e: CustomEvent<string[]>) => {
            this.popoverOpen = false;
            void this.applyRouting(e.detail);
          }}
          @routing-table-select=${(e: CustomEvent<{ routes: Record<string, string[]>; output: number }>) => {
            this.popoverOpen = false;
            void this.applyRoutingTable(e.detail.routes, e.detail.output);
          }}
          @routing-close=${() => {
            this.popoverOpen = false;
            this.requestUpdate();
          }}
        ></mixer-routing-popover>

        <mixer-midi-piano
          .open=${this.pianoOpen}
          .targets=${this.pianoTargets()}
          @midi-inject=${(e: CustomEvent) => {
            void this.rest('POST', '/midi/inject', e.detail).catch((err) =>
              console.error('midi inject failed', err),
            );
          }}
          @piano-close=${() => {
            this.pianoOpen = false;
            this.requestUpdate();
          }}
        ></mixer-midi-piano>

        ${this.renderConfirm()}
      </div>
    `;
  }

  private popoverTable(): RoutingTable | null {
    const t = this.routeTarget;
    if (t?.kind === 'recorder-input-port') {
      const rec = this.preset.recorders?.[t.recorder];
      if (!rec) return null;
      const rows = this.sourceGroups(false).flatMap((g) => g.items);
      const routed = rec.input_routes?.[String(t.port)];
      const values: Record<string, string[]> = {};
      if (routed?.length) {
        values['0'] = routed;
      } else if (rec.inputs?.[t.port]) {
        values['0'] = [rec.inputs[t.port]];
      }
      return { columns: [`Ch ${t.port + 1}`], rows, values };
    }
    if (!t || (t.kind !== 'effect-inputs' && t.kind !== 'effect-midi-inputs'))
      return null;
    const ch = this.preset.channels[t.channel];
    const fx = ch?.effects.find((e) => e.id === t.effectId);
    if (!ch || !fx) return null;
    const manifest = this.manifests.get(fx.uri);
    const isMidi = t.kind === 'effect-midi-inputs';
    const w = ch.channels;
    if (!isMidi && fx.uri === 'builtin:split-multichannel') {
      // Single combined input: the simple source list is the right UI.
      return null;
    }
    if (!isMidi && fx.uri === 'builtin:combine-multichannel') {
      // One mono input per host channel, combined into the chain.
      const rows = this.sourceGroups(false).flatMap((g) => g.items);
      const values: Record<string, string[]> = {};
      for (let g = 0; g < w; g++) {
        const routed = fx.input_routes?.[String(g)];
        if (routed?.length) {
          values[String(g)] = routed;
        } else if (g === 0) {
          values['0'] =
            fx.inputs.length > 0
              ? fx.inputs
              : [this.chainPrev(t.channel, fx.id)];
        }
      }
      return {
        columns: Array.from({ length: w }, (_, g) => `Ch ${g + 1}`),
        rows,
        values,
      };
    }
    const audioIn = isMidi ? (manifest?.midiIn ?? 0) : (manifest?.audioIn ?? w);
    const audioOut = isMidi
      ? (manifest?.midiOut ?? 0)
      : (manifest?.audioOut ?? w);
    if (!isMidi) {
      const simple =
        (audioIn === w && audioOut === w) ||
        (audioIn === 1 && audioOut === 1 && w === 2) ||
        (audioIn === 2 && audioOut === 2 && w === 1);
      if (simple) return null;
    }
    // MIDI tables are per-port (width 1); audio tables group by
    // graph width.
    const groupW = isMidi ? 1 : w;
    const inPorts = Math.max(1, Math.ceil(audioIn / groupW));
    const outPorts = Math.max(1, Math.ceil(audioOut / groupW));
    const portLabel = (
      ports: { name: string }[] | undefined,
      group: number,
    ): string => {
      const names = (ports ?? [])
        .slice(group * groupW, group * groupW + groupW)
        .map((p) => p.name || '?');
      return names.length ? names.join(' + ') : `port ${group}`;
    };
    const columns = Array.from({ length: inPorts }, (_, g) =>
      portLabel(isMidi ? manifest?.midiInputs : manifest?.audioInputs, g),
    );
    const outputs =
      outPorts > 1
        ? Array.from({ length: outPorts }, (_, g) =>
            portLabel(isMidi ? manifest?.midiOutputs : manifest?.audioOutputs, g),
          )
        : undefined;
    const rows = (
      isMidi ? this.midiSourceGroups() : this.sourceGroups(false)
    ).flatMap((g) => g.items);
    const values: Record<string, string[]> = {};
    for (let g = 0; g < inPorts; g++) {
      if (isMidi) {
        const routed = fx.midi_routes?.[String(g)];
        if (routed?.length) {
          values[String(g)] = routed;
        } else if (g === 0) {
          values[String(g)] =
            fx.midi_inputs && fx.midi_inputs.length > 0
              ? fx.midi_inputs
              : [this.midiChainPrev(t.channel, fx.id)];
        }
      } else {
        const routed = fx.input_routes?.[String(g)];
        if (routed?.length) {
          values[String(g)] = routed;
        } else if (g === 0) {
          values[String(g)] =
            fx.inputs.length ? fx.inputs : [this.chainPrev(t.channel, fx.id)];
        }
      }
    }
    return {
      columns,
      rows,
      values,
      outputs,
      selectedOutput: isMidi ? (fx.midi_output ?? 0) : (fx.output ?? 0),
    };
  }

  private midiChainPrev(channel: string, effectId: string): string {
    const ch = this.preset.channels[channel];
    if (!ch) return `channel/${channel}/midi`;
    const idx = ch.effects.findIndex((e) => e.id === effectId);
    for (let i = idx - 1; i >= 0; i--) {
      const m = this.manifests.get(ch.effects[i].uri);
      if ((m?.midiOut ?? 0) > 0) {
        return `channel/${channel}/effect/${ch.effects[i].id}/midi`;
      }
    }
    return `channel/${channel}/midi`;
  }

  private popoverSources(): RoutingSourceGroup[] {
    const t = this.routeTarget;
    if (!t) return [];
    if (
      t.kind === 'effect-inputs' ||
      t.kind === 'recorder-inputs' ||
      t.kind === 'recorder-input-port'
    )
      // No JACK audio sources in graph contexts: individual JACK
      // ports are not graph sources (the engine would resolve them
      // to silence, and single ports cannot feed multichannel graph
      // ports). JACK wiring happens at channel input/outputs,
      // including whole-client `Client:*` wildcards there.
      return this.sourceGroups(false);
    if (t.kind === 'effect-midi-inputs') return this.midiSourceGroups();
    if (t.kind === 'channel-input') {
      const wild = this.jackWildcardItems(this.portsOut);
      return [
        ...(wild.length > 0
          ? [{ label: 'JACK sources (whole client)', items: wild }]
          : []),
        {
          label: 'JACK sources',
          items: [
            { address: '', label: '(none)' },
            ...this.portsOut.map((p) => ({ address: `jack/${p}`, label: p })),
          ],
        },
      ];
    }
    if (t.kind === 'channel-midi-input') {
      return [
        {
          label: 'JACK MIDI sources',
          items: [
            { address: '', label: '(none)' },
            ...this.midiPortsOut.map((p) => ({
              address: `jack-midi/${p}`,
              label: p,
            })),
          ],
        },
        ...this.midiSourceGroups(),
      ];
    }
    if (t.kind === 'channel-midi-output') {
      return [
        {
          label: 'JACK MIDI destinations',
          items: [
            { address: '', label: '(none)' },
            ...this.midiPortsIn.map((p) => ({
              address: `jack-midi/${p}`,
              label: p,
            })),
          ],
        },
      ];
    }
    return this.jackOutputGroups();
  }

  private popoverSelected(): string[] {
    const t = this.routeTarget;
    if (!t) return [];
    if (t.kind === 'recorder-inputs') {
      return this.preset.recorders?.[t.recorder]?.inputs ?? [];
    }
    if (t.kind === 'recorder-input-port') {
      const rec = this.preset.recorders?.[t.recorder];
      return (
        rec?.input_routes?.[String(t.port)] ??
        (rec?.inputs?.[t.port] ? [rec.inputs[t.port]] : [])
      );
    }
    const ch = this.preset.channels[t.channel];
    if (!ch) return [];
    if (t.kind === 'effect-inputs') {
      const fx = ch.effects.find((e) => e.id === t.effectId);
      return fx && fx.inputs.length > 0
        ? fx.inputs
        : [this.chainPrev(t.channel, t.effectId)];
    }
    if (t.kind === 'effect-midi-inputs') {
      const fx = ch.effects.find((e) => e.id === t.effectId);
      return fx && fx.midi_inputs && fx.midi_inputs.length > 0
        ? fx.midi_inputs
        : [this.midiChainPrev(t.channel, t.effectId)];
    }
    if (t.kind === 'channel-input') return ch.input ? [ch.input] : [];
    if (t.kind === 'channel-midi-input')
      return ch.midi_input ? [ch.midi_input] : [];
    if (t.kind === 'channel-outputs') return ch.outputs;
    if (t.kind === 'channel-midi-output')
      return ch.midi_output ? [ch.midi_output] : [];
    return [];
  }

  private popoverTitle(): string {
    const t = this.routeTarget;
    if (!t) return 'Routing';
    if (t.kind === 'effect-inputs') return `Inputs of ${t.effectId}`;
    if (t.kind === 'effect-midi-inputs') return `MIDI inputs of ${t.effectId}`;
    if (t.kind === 'channel-input') return `${t.channel} input`;
    if (t.kind === 'channel-midi-input') return `${t.channel} MIDI input`;
    if (t.kind === 'channel-outputs') return `${t.channel} outputs`;
    if (t.kind === 'channel-midi-output') return `${t.channel} MIDI output`;
    if (t.kind === 'recorder-inputs') return `${t.recorder} recorder input`;
    if (t.kind === 'recorder-input-port')
      return `${t.recorder} recorder Ch ${t.port + 1} input`;
    return 'Routing';
  }

  private async addChannel(channels: number): Promise<void> {
    const name = this.newChannelName.trim();
    if (!name) return;
    try {
      await this.rest('POST', '/channels', { name, channels });
      this.newChannelName = '';
      await this.refreshAll();
    } catch (error) {
      console.error('add channel failed', error);
    }
  }
}

customElements.define('mixer-app', MixerApp);
