// SPDX-License-Identifier: GPL-3.0-or-later
// Mixer board UI (Lit). Talks to the Kaithem app only: REST proxy
// routes under /settings/mixer/<board>/api/... for mutations and
// state, APIWidget pushes for levels/meters/monitor frames.
// Effect controls are rendered from engine manifests.

import { LitElement, html, nothing } from 'lit';
import type { TemplateResult } from 'lit';
import { property } from 'lit/decorators.js';

import './smooth-range.ts';
import './routing-popover.ts';
import type { RoutingSourceGroup } from './routing-popover.ts';

interface ApiWidgetLike {
  send(value: unknown): void;
  upd: (value: unknown) => void;
}
type ApiWidgetCtor = new (uuid: string) => ApiWidgetLike;

interface ManifestOption { label: string; value: number }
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
interface Manifest {
  uri: string;
  name: string;
  source?: string;
  audioIn?: number;
  audioOut?: number;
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
}
interface ChannelState {
  channels: number;
  input: string | null;
  outputs: string[];
  effects: EffectState[];
  fader_db: number;
}
interface Preset { channels: Record<string, ChannelState> }

interface MonitorSession {
  port: string;
  messageType: number;
  decoder: AudioDecoder | null;
  nextPlayTime: number;
  renewTimer: ReturnType<typeof globalThis.setInterval> | null;
  error: string;
}

function fnv1a32(s: string): number {
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return h >>> 0;
}

export class MixerApp extends LitElement {
  @property({ type: String }) boardname = '';
  @property({ type: String }) boardApiUuid = '';
  @property({ type: String }) globalApiUuid = '';

  private preset: Preset = { channels: {} };
  private manifests = new Map<string, Manifest>();
  private catalog: Manifest[] = [];
  private portsIn: string[] = [];
  private portsOut: string[] = [];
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
  private newPresetName = '';
  private recordStatus = '';
  private monitors = new Map<string, MonitorSession>();
  private audioCtx: AudioContext | null = null;
  private routeTarget:
    | { kind: 'effect-inputs'; channel: string; effectId: string }
    | { kind: 'channel-input'; channel: string }
    | { kind: 'channel-outputs'; channel: string }
    | { kind: 'send-dest'; channel: string; effectId: string }
    | null = null;
  private popoverOpen = false;
  private api: ApiWidgetLike | null = null;

  override createRenderRoot(): HTMLElement {
    return this;
  }

  override connectedCallback(): void {
    super.connectedCallback();
    void this.init();
  }

  override disconnectedCallback(): void {
    for (const m of this.monitors.values()) {
      if (m.renewTimer) clearInterval(m.renewTimer);
      m.decoder?.close();
    }
    this.monitors.clear();
    super.disconnectedCallback();
  }

  private apiBase(): string {
    return `/settings/mixer/${encodeURIComponent(this.boardname)}/api`;
  }

  private async rest<T>(method: string, path: string, body?: unknown): Promise<T> {
    const resp = await fetch(`${this.apiBase()}${path}`, {
      method,
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!resp.ok) {
      const text = await resp.text();
      throw new Error(`${method} ${path} -> ${resp.status}: ${text.slice(0, 200)}`);
    }
    return (await resp.json()) as T;
  }

  private async init(): Promise<void> {
    try {
      const wm = (await import('/static/js/widget.mjs')) as { APIWidget: ApiWidgetCtor };
      this.api = new wm.APIWidget(this.boardApiUuid);
      this.api.upd = (value: unknown) => this.onPush(value);
      this.api.send(['refresh']);
    } catch (e) {
      console.error('mixer app init failed', e);
    }
    await this.refreshAll();
    this.ready = true;
    this.requestUpdate();
  }

  private onPush(value: unknown): void {
    if (!Array.isArray(value) || value.length === 0) return;
    const [kind, a, b, c] = value as [string, string, number, number];
    if (kind === 'lv') {
      this.levels.set(a, b);
      this.requestUpdate();
    } else if (kind === 'status') {
      this.statuses.set(a, String(b));
      this.requestUpdate();
    } else if (kind === 'loadedPreset') {
      this.loadedPreset = String(a);
      this.requestUpdate();
    } else if (kind === 'presets') {
      this.presetNames = Array.isArray(b) ? (b as string[]) : [];
      this.requestUpdate();
    } else if (kind === 'channels' || kind === 'inports' || kind === 'outports'
      || kind === 'effectTypes' || kind === 'ui_ready') {
      // State changed server-side: refetch truth via REST (throttled by rAF).
      void this.refreshAll();
    } else if (kind === 'meter') {
      const hash = String(a);
      let m = this.meters.get(hash);
      if (!m) {
        m = new Map();
        this.meters.set(hash, m);
      }
      m.set(Number(b), Number(c));
      this.requestUpdate();
    } else if (kind === 'monitor') {
      this.onMonitorFrame(Number(a), String(b));
    } else if (kind === 'recordingStatus') {
      this.recordStatus = String(a);
      this.requestUpdate();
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
        // Catalog is static per engine process: fetch once.
        const presetP = this.rest<Preset>('GET', '/preset');
        const portsP = this.rest<{ inputs: string[]; outputs: string[] }>('GET', '/ports');
        const effectsP = this.catalog.length
          ? Promise.resolve({ effects: this.catalog })
          : this.rest<{ effects: Manifest[] }>('GET', '/effects');
        const [preset, effects, ports] = await Promise.all([presetP, effectsP, portsP]);
        this.preset = preset;
        if (!this.catalog.length) {
          this.catalog = effects.effects ?? [];
          for (const e of this.catalog) this.manifests.set(e.uri, e);
        }
        this.portsIn = (ports.inputs ?? []).filter((p) => !/midi/i.test(p));
        this.portsOut = (ports.outputs ?? []).filter((p) => !/midi/i.test(p));
        this.rebuildHashMap();
        this.requestUpdate();
      } catch (e) {
        console.error('mixer refresh failed', e);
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
        `/effects/manifest?uri=${encodeURIComponent(uri)}`,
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
        const fx = this.preset.channels[m[1]]?.effects.find((e) => e.id === m[2]);
        if (fx) fx.params[m[3]] = v;
      }
    }
    this.requestUpdate();
    try {
      await this.rest('POST', '/params', patch);
    } catch (e) {
      console.error('setParams failed', e);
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
      this.rebuildHashMap();
    } catch (e) {
      console.error('preset mutation failed', e);
      await this.refreshAll();
    }
  }

  // -- monitor playback ---------------------------------------------------

  private ensureAudioCtx(): AudioContext {
    if (!this.audioCtx) {
      this.audioCtx = new AudioContext({ sampleRate: 48000 });
    }
    return this.audioCtx;
  }

  private async toggleMonitor(port: string, channels: number): Promise<void> {
    const existing = this.monitors.get(port);
    if (existing) {
      await this.rest('POST', '/monitor', { port, enabled: false }).catch(() => undefined);
      if (existing.renewTimer) clearInterval(existing.renewTimer);
      existing.decoder?.close();
      this.monitors.delete(port);
      this.requestUpdate();
      return;
    }
    const resp = await this.rest<{ messageType: number }>('POST', '/monitor', {
      port,
      enabled: true,
    });
    const ctx = this.ensureAudioCtx();
    void ctx.resume().catch(() => undefined);
    let decoder: AudioDecoder | null = null;
    try {
      decoder = new AudioDecoder({
        output: (data) => this.playDecoded(port, data),
        error: (e) => console.error('opus decode error', e),
      });
      decoder.configure({
        codec: 'opus',
        sampleRate: 48000,
        numberOfChannels: channels,
      });
    } catch (e) {
      console.error('opus decoder configure failed', e);
      decoder = null;
    }
    const session: MonitorSession = {
      port,
      messageType: resp.messageType,
      decoder,
      nextPlayTime: 0,
      renewTimer: globalThis.setInterval(() => {
        void this.rest('POST', '/monitor', { port, enabled: true }).catch(() => undefined);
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
      if (session.messageType !== messageType || !session.decoder) continue;
      const bin = atob(b64);
      const bytes = new Uint8Array(bin.length + 4);
      for (let i = 0; i < bin.length; i++) bytes[i + 4] = bin.charCodeAt(i);
      const seq = new DataView(bytes.buffer).getUint32(0, true);
      const packet = bytes.subarray(4);
      try {
        session.decoder.decode(
          new EncodedAudioChunk({
            type: 'key',
            timestamp: seq * 20000,
            data: packet,
          }),
        );
      } catch (e) {
        console.error('opus decode failed', e);
      }
      break;
    }
  }

  // -- routing ------------------------------------------------------------

  private sourceGroups(): RoutingSourceGroup[] {
    const groups: RoutingSourceGroup[] = [];
    const internal: { address: string; label: string }[] = [];
    for (const [name, ch] of Object.entries(this.preset.channels)) {
      internal.push({ address: `channel/${name}/input`, label: `${name} input` });
      for (const fx of ch.effects) {
        internal.push({
          address: `channel/${name}/effect/${fx.id}`,
          label: `${name}: ${this.manifests.get(fx.uri)?.name ?? fx.uri}`,
        });
      }
      internal.push({ address: `channel/${name}/output`, label: `${name} output` });
    }
    if (internal.length) groups.push({ label: 'Mixer', items: internal });
    if (this.portsOut.length) {
      groups.push({
        label: 'JACK sources',
        items: this.portsOut.map((p) => ({ address: `jack/${p}`, label: p })),
      });
    }
    return groups;
  }

  private jackOutputGroups(): RoutingSourceGroup[] {
    return [
      {
        label: 'JACK destinations',
        items: this.portsIn.map((p) => ({ address: `jack/${p}`, label: p })),
      },
    ];
  }

  private openRouting(
    target: NonNullable<MixerApp['routeTarget']>,
  ): void {
    this.routeTarget = target;
    this.popoverOpen = true;
    this.requestUpdate();
    // Ports may have changed since load; refresh before showing.
    void this.refreshAll();
  }

  private async applyRouting(addresses: string[]): Promise<void> {
    const t = this.routeTarget;
    if (!t) return;
    if (t.kind === 'effect-inputs') {
      await this.mutatePreset((p) => {
        const fx = p.channels[t.channel]?.effects.find((e) => e.id === t.effectId);
        if (fx) fx.inputs = addresses;
      });
    } else if (t.kind === 'channel-input') {
      const first = addresses[0] ? addresses[0] : null;
      await this.mutatePreset((p) => {
        const ch = p.channels[t.channel];
        if (ch) ch.input = first;
      });
    } else if (t.kind === 'channel-outputs') {
      await this.mutatePreset((p) => {
        const ch = p.channels[t.channel];
        if (ch) ch.outputs = addresses;
      });
    } else if (t.kind === 'send-dest') {
      const first = addresses[0] ?? null;
      await this.mutatePreset((p) => {
        const fx = p.channels[t.channel]?.effects.find((e) => e.id === t.effectId);
        if (fx) fx.destination = first?.replace(/^jack\//, '') ?? undefined;
      });
    }
    this.routeTarget = null;
  }

  // -- rendering -------------------------------------------------------------

  private paramValue(channel: string, fx: EffectState, symbol: string): number {
    const v = fx.params[symbol];
    if (typeof v === 'number') return v;
    return this.manifests.get(fx.uri)?.controls.find((c) => c.symbol === symbol)?.default ?? 0;
  }

  private renderControl(channel: string, fx: EffectState, c: ManifestControl): TemplateResult {
    const addrBase = `channel/${channel}/effect/${fx.id}`;
    const value = this.paramValue(channel, fx, c.symbol);
    const rowId = `param-row-${c.symbol}`;
    if (c.widget === 'select' && c.options) {
      return html`<tr data-testid=${rowId}>
        <td>${c.label}</td>
        <td>
          <select
            @change=${(e: Event) => {
              const sel = e.target as HTMLSelectElement;
              void this.setParams({ [`${addrBase}/${c.symbol}`]: Number(sel.value) });
            }}
          >
            ${c.options.map(
              (o) => html`<option value=${o.value} ?selected=${o.value === value}>${o.label}</option>`,
            )}
          </select>
        </td>
        <td></td>
      </tr>`;
    }
    if (c.widget === 'toggle') {
      return html`<tr data-testid=${rowId}>
        <td>${c.label}</td>
        <td>
          <input
            type="checkbox"
            .checked=${value !== 0}
            @change=${(e: Event) => {
              const cb = e.target as HTMLInputElement;
              void this.setParams({ [`${addrBase}/${c.symbol}`]: cb.checked ? 1 : 0 });
            }}
          />
        </td>
        <td></td>
      </tr>`;
    }
    if (c.widget === 'button') {
      const isRecorder = fx.uri === 'builtin:recorder';
      return html`<tr data-testid=${rowId}>
        <td>${c.label}</td>
        <td>
          ${isRecorder
            ? html`<button
                @click=${() => void this.recorderToggle(channel, fx.id)}
              >
                ${this.recordStatus === 'recording' ? 'Stop recording' : 'Start recording'}
              </button>`
            : html`<button
                @pointerdown=${() => void this.setParams({ [`${addrBase}/${c.symbol}`]: 1 })}
                @pointerup=${() => void this.setParams({ [`${addrBase}/${c.symbol}`]: 0 })}
                @pointerleave=${() => void this.setParams({ [`${addrBase}/${c.symbol}`]: 0 })}
              >
                ${c.label}
              </button>`}
        </td>
        <td></td>
      </tr>`;
    }
    if (c.widget === 'jackdest') {
      const dest = fx.destination ?? '';
      return html`<tr data-testid=${rowId}>
        <td>${c.label}</td>
        <td>
          <select
            @change=${(e: Event) => {
              const sel = e.target as HTMLSelectElement;
              void this.mutatePreset((p) => {
                const f = p.channels[channel]?.effects.find((x) => x.id === fx.id);
                if (f) f.destination = sel.value || undefined;
              });
            }}
          >
            <option value="" ?selected=${!dest}>(none)</option>
            ${this.portsIn.map(
              (p) => html`<option value=${p} ?selected=${p === dest}>${p}</option>`,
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
      isLog ? (Math.log(Math.max(v, min)) - Math.log(min)) / (Math.log(max) - Math.log(min)) : v;
    const fromPos = (t: number): number =>
      isLog ? Math.exp(Math.log(min) + t * (Math.log(max) - Math.log(min))) : t;
    const pos = toPos(value);
    return html`<tr data-testid=${rowId}>
      <td>${c.label}${c.unit ? ` (${c.unit})` : ''}</td>
      <td>
        <smooth-range
          .value=${pos}
          .min=${isLog ? 0 : min}
          .max=${isLog ? 1 : max}
          .step=${c.step ?? 0}
          vtitle=${c.label}
          @smooth-input=${(e: CustomEvent<number>) => {
            const raw = isLog ? fromPos(e.detail) : e.detail;
            const rounded = c.integer ? Math.round(raw) : raw;
            void this.setParams({ [`${addrBase}/${c.symbol}`]: rounded });
          }}
        ></smooth-range>
      </td>
      <td data-testid="param-value" class="num-param-value">
        ${c.integer ? Math.round(value) : value.toFixed(c.step && c.step < 1 ? 2 : 1)}
      </td>
    </tr>`;
  }

  private async recorderToggle(channel: string, fxId: string): Promise<void> {
    const action = this.recordStatus === 'recording' ? 'record-stop' : 'record-start';
    try {
      const resp = await this.rest<{ ok: boolean; path?: string }>(
        'POST',
        `/channels/${encodeURIComponent(channel)}/effects/${encodeURIComponent(fxId)}/action`,
        { action },
      );
      this.recordStatus = action === 'record-start' ? 'recording' : 'off';
      if (resp.path) this.recordStatus = `${this.recordStatus}: ${resp.path}`;
    } catch (e) {
      this.recordStatus = `error: ${String(e)}`;
    }
    this.requestUpdate();
  }

  private renderEffect(channel: string, fx: EffectState, index: number, count: number): TemplateResult {
    const manifest = this.manifests.get(fx.uri);
    const addr = `channel/${channel}/effect/${fx.id}`;
    const hash = String(fnv1a32(addr));
    const meterVals = this.meters.get(hash);
    const monitoring = this.monitors.has(addr);
    const chWidth = this.preset.channels[channel]?.channels ?? 2;
    return html`<div data-testid=${`effect-box-${fx.uri}`} class="mixer-effect">
      <details open>
        <summary data-testid="effect-title-id" class="tool-bar">
          <span>${manifest?.name ?? fx.uri}</span>
          <span class="mixer-effect-id">${fx.id.slice(0, 8)}</span>
          <button
            data-testid="move-effect-up-button"
            title="Move up"
            ?disabled=${index === 0}
            @click=${(e: Event) => {
              e.preventDefault();
              void this.moveEffect(channel, fx.id, index - 1);
            }}
          >↑</button>
          <button
            data-testid="move-effect-down-button"
            title="Move down"
            ?disabled=${index === count - 1}
            @click=${(e: Event) => {
              e.preventDefault();
              void this.moveEffect(channel, fx.id, index + 1);
            }}
          >↓</button>
          <button
            title="Route inputs"
            @click=${(e: Event) => {
              e.preventDefault();
              this.openRouting({ kind: 'effect-inputs', channel, effectId: fx.id });
            }}
          >Route…</button>
          <button
            title="Monitor (Opus)"
            data-testid="monitor-button"
            ?aria-pressed=${monitoring}
            @click=${(e: Event) => {
              e.preventDefault();
              void this.toggleMonitor(addr, chWidth);
            }}
          >${monitoring ? '◉ Monitor' : '○ Monitor'}</button>
          <button
            data-testid="delete-effect-button"
            title="Delete effect"
            @click=${(e: Event) => {
              e.preventDefault();
              void this.deleteEffect(channel, fx.id);
            }}
          >✕</button>
        </summary>
        <table class="mixer-params">
          ${manifest
            ? manifest.controls.map((c) => this.renderControl(channel, fx, c))
            : html`<tr><td>Loading manifest…</td></tr>`}
          ${manifest?.meters?.map(
            (m) => html`<tr>
              <td>${m.label}</td>
              <td>
                <meter
                  min=${m.min ?? -60}
                  max=${m.max ?? 0}
                  .value=${meterVals?.get(m.index) ?? m.min ?? 0}
                ></meter>
              </td>
              <td>${(meterVals?.get(m.index) ?? 0).toFixed(1)}${m.unit ? ` ${m.unit}` : ''}</td>
            </tr>`,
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

  private async moveEffect(channel: string, fxId: string, position: number): Promise<void> {
    try {
      await this.rest(
        'POST',
        `/channels/${encodeURIComponent(channel)}/effects/${encodeURIComponent(fxId)}/move`,
        { position },
      );
      await this.refreshAll();
    } catch (e) {
      console.error('move failed', e);
    }
  }

  private async deleteEffect(channel: string, fxId: string): Promise<void> {
    try {
      await this.rest(
        'DELETE',
        `/channels/${encodeURIComponent(channel)}/effects/${encodeURIComponent(fxId)}`,
      );
      await this.refreshAll();
    } catch (e) {
      console.error('delete effect failed', e);
    }
  }

  private renderChannel(name: string, ch: ChannelState): TemplateResult {
    const level = this.levels.get(name) ?? -99;
    const status = this.statuses.get(name) ?? '';
    const monitoringOut = this.monitors.has(`channel/${name}/output`);
    return html`<div data-testid=${`channel-box-${name}`} class="card mixer-channel">
      <div class="mixer-channel-head tool-bar">
        <strong>${name}</strong>
        <small data-testid="channel-status" style="border: none">${status}</small>
        <button
          data-testid="channel-input"
          title="Channel input source"
          @click=${() =>
            this.openRouting({ kind: 'channel-input', channel: name })}
        >
          In: ${ch.input ? ch.input.replace(/^jack\//, '') : '(none)'}
        </button>
        <button
          data-testid="monitor-output-button"
          ?aria-pressed=${monitoringOut}
          @click=${() => void this.toggleMonitor(`channel/${name}/output`, ch.channels)}
        >
          ${monitoringOut ? '◉ Monitor out' : '○ Monitor out'}
        </button>
        <button
          data-testid="delete-button"
          @click=${async () => {
            try {
              await this.rest('DELETE', `/channels/${encodeURIComponent(name)}`);
              await this.refreshAll();
            } catch (e) {
              console.error('delete channel failed', e);
            }
          }}
        >
          Delete
        </button>
      </div>

      <div data-testid="effect-chain" class="mixer-chain">
        ${ch.effects.map((fx, i) => this.renderEffect(name, fx, i, ch.effects.length))}
      </div>

      <div class="mixer-channel-foot tool-bar">
        <button
          data-testid="show-effects-menu"
          @click=${() => {
            this.addFxFor = this.addFxFor === name ? null : name;
            this.requestUpdate();
          }}
        >
          Add effect…
        </button>
        <button
          data-testid="channel-output"
          title="Channel outputs"
          @click=${() =>
            this.openRouting({ kind: 'channel-outputs', channel: name })}
        >
          Out: ${ch.outputs.map((o) => o.replace(/^jack\//, '')).join(', ') || '(none)'}
        </button>
        <label>
          Fader
          <smooth-range
            data-testid="channel-fader"
            .value=${Math.max(ch.fader_db, -60)}
            .min=${-60}
            .max=${12}
            .step=${0.25}
            @smooth-input=${(e: CustomEvent<number>) => {
              void this.setParams({ [`channel/${name}/output`]: e.detail });
            }}
          ></smooth-range>
        </label>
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
      (e) => !q || e.name.toLowerCase().includes(q) || e.uri.toLowerCase().includes(q),
    );
    const list = all.slice(0, 60);
    return html`<div data-testid="effects-menu" class="mixer-effects-menu">
      <input
        type="search"
        placeholder="Search effects…"
        .value=${this.fxSearch}
        @input=${(e: Event) => {
          this.fxSearch = (e.target as HTMLInputElement).value;
          this.requestUpdate();
        }}
      />
      ${all.length > 60 ? html`<div class="mixer-effects-note">Showing 60 of ${all.length} — refine search</div>` : nothing}
      <div class="mixer-effects-list">
        ${list.map(
          (e) => html`<button
            data-testid=${`add-effect-${e.uri}`}
            title=${e.uri}
            @click=${async () => {
              try {
                await this.rest('POST', `/channels/${encodeURIComponent(channel)}/effects`, {
                  uri: e.uri,
                });
                this.addFxFor = null;
                await this.refreshAll();
              } catch (err) {
                console.error('add effect failed', err);
              }
            }}
          >
            ${e.name}
          </button>`,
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
          <span>${this.ready ? '' : 'Loading…'}</span>
          <label>
            Preset
            <select
              data-testid="preset-select"
              @change=${(e: Event) => {
                const sel = e.target as HTMLSelectElement;
                this.api?.send(['loadPreset', sel.value]);
              }}
            >
              ${this.presetNames.map(
                (p) => html`<option value=${p} ?selected=${p === this.loadedPreset}>${p}</option>`,
              )}
            </select>
          </label>
          <input
            data-testid="new-preset-name"
            type="text"
            placeholder="New preset name"
            .value=${this.newPresetName}
            @input=${(e: Event) => {
              this.newPresetName = (e.target as HTMLInputElement).value;
            }}
          />
          <button
            data-testid="save-preset-button"
            @click=${() => {
              if (this.newPresetName) this.api?.send(['savePreset', this.newPresetName]);
            }}
          >
            Save
          </button>
          <button
            data-testid="delete-preset-button"
            title="Delete selected preset"
            @click=${() => {
              if (this.loadedPreset) this.api?.send(['deletePreset', this.loadedPreset]);
            }}
          >
            Delete preset
          </button>
          ${this.recordStatus && this.recordStatus !== 'off'
            ? html`<span data-testid="recording-status" class="mixer-rec-status">${this.recordStatus}</span>`
            : nothing}
        </header>

        <div class="mixer-channels">
          ${channelNames.map((n) => this.renderChannel(n, this.preset.channels[n]))}
        </div>

        <div class="mixer-add-channel">
          <input
            data-testid="new-channel-name"
            type="text"
            placeholder="New channel name"
            .value=${this.newChannelName}
            @input=${(e: Event) => {
              this.newChannelName = (e.target as HTMLInputElement).value;
            }}
          />
          <button
            data-testid="add-stereo-channel"
            @click=${async () => {
              await this.addChannel(2);
            }}
          >
            Add stereo channel
          </button>
          <button
            data-testid="add-mono-channel"
            @click=${async () => {
              await this.addChannel(1);
            }}
          >
            Add mono channel
          </button>
        </div>

        <mixer-routing-popover
          .sources=${this.popoverSources()}
          .selected=${this.popoverSelected()}
          .multiple=${this.routeTarget?.kind === 'effect-inputs' || this.routeTarget?.kind === 'channel-outputs'}
          .title=${this.popoverTitle()}
          .open=${this.popoverOpen}
          @routing-select=${(e: CustomEvent<string[]>) => {
            this.popoverOpen = false;
            void this.applyRouting(e.detail);
          }}
        ></mixer-routing-popover>
      </div>
    `;
  }

  private popoverSources(): RoutingSourceGroup[] {
    const t = this.routeTarget;
    if (!t) return [];
    if (t.kind === 'effect-inputs') return this.sourceGroups();
    if (t.kind === 'channel-input') {
      return [
        {
          label: 'JACK sources',
          items: [
            { address: '', label: '(none)' },
            ...this.portsOut.map((p) => ({ address: `jack/${p}`, label: p })),
          ],
        },
      ];
    }
    return this.jackOutputGroups();
  }

  private popoverSelected(): string[] {
    const t = this.routeTarget;
    if (!t) return [];
    const ch = this.preset.channels[t.channel];
    if (!ch) return [];
    if (t.kind === 'effect-inputs') {
      const fx = ch.effects.find((e) => e.id === t.effectId);
      return fx && fx.inputs.length ? fx.inputs : [this.chainPrev(t.channel, t.effectId)];
    }
    if (t.kind === 'channel-input') return ch.input ? [ch.input] : [];
    if (t.kind === 'channel-outputs') return ch.outputs;
    return [];
  }

  private popoverTitle(): string {
    const t = this.routeTarget;
    if (!t) return 'Routing';
    if (t.kind === 'effect-inputs') return `Inputs of ${t.effectId}`;
    if (t.kind === 'channel-input') return `${t.channel} input`;
    if (t.kind === 'channel-outputs') return `${t.channel} outputs`;
    return 'Routing';
  }

  private async addChannel(channels: number): Promise<void> {
    const name = this.newChannelName.trim();
    if (!name) return;
    try {
      await this.rest('POST', '/channels', { name, channels });
      this.newChannelName = '';
      await this.refreshAll();
    } catch (e) {
      console.error('add channel failed', e);
    }
  }
}

customElements.define('mixer-app', MixerApp);
