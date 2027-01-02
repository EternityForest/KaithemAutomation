// SPDX-License-Identifier: GPL-3.0-or-later
// Voice Agent console.
//
// The live admin page for one voice_agent resource. It streams utterances
// over a WebSocket, saves settings through the REST API, edits the keyword
// to Chandler shortcut mappings, tweaks the wake phrase and AI agent, mutes
// the recognizer, and types utterances by hand. Because it persists through
// the same resource data the schema editor uses, the two stay in sync.

import { LitElement, html, nothing } from "lit";
import type { TemplateResult } from "lit";

import {
  getMeta,
  getState,
  listDevices,
  listOutputDevices,
  listShortcuts,
  sendTranscript,
  setConfig,
  setMute,
  VoiceAgentSocket,
  type AgentResponseEvent,
  type AudioDevice,
  type ConfigEvent,
  type ErrorEvent,
  type JackPort,
  type KeywordEvent,
  type KeywordMapping,
  type MuteEvent,
  type SessionEvent,
  type StateEvent,
  type SttStatus,
  type SttStatusEvent,
  type TranscriptEvent,
  type TtsModel,
  type VoiceConfigPatch,
  type VoiceMeta,
  type VoiceState,
} from "./voice-agent-api.ts";

type LogKind = "transcript" | "keyword" | "agent" | "error" | "info";

interface LogEntry {
  id: number;
  kind: LogKind;
  label: string;
  text: string;
  at: Date;
}

/** The editable copy of a resource's settings, before it is saved. */
interface Form {
  jack_input: string;
  moonshine_model: string;
  wake_phrase: string;
  wake_timeout: string;
  agent_id: string;
  output_tokens: string;
  tts_model: string;
  tts_device: string;
  keywords: KeywordMapping[];
}

const MAX_LOG_ENTRIES = 200;

const STT_LABELS: Record<SttStatus, string> = {
  starting: "Speech starting",
  running: "Speech ready",
  failed: "Speech down, retrying",
};

const DEFAULT_MOONSHINE_MODEL = "small-streaming";

function blankForm(): Form {
  return {
    jack_input: "",
    moonshine_model: DEFAULT_MOONSHINE_MODEL,
    wake_phrase: "",
    wake_timeout: "3",
    agent_id: "",
    output_tokens: "240",
    tts_model: "",
    tts_device: "",
    keywords: [],
  };
}

function formFromState(state: VoiceState): Form {
  return {
    jack_input: state.jack_input,
    moonshine_model: state.moonshine_model,
    wake_phrase: state.wake_phrase,
    wake_timeout: String(state.wake_timeout),
    agent_id: state.agent_id,
    output_tokens: String(state.output_tokens),
    tts_model: state.tts_model,
    tts_device: state.tts_device,
    keywords: state.keywords.map((mapping) => ({ ...mapping })),
  };
}

function describeError(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function formatTime(date: Date): string {
  return date.toLocaleTimeString("en-GB", {
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export class VoiceAgent extends LitElement {
  static override properties = {
    state: { state: true },
    form: { state: true },
    meta: { state: true },
    devices: { state: true },
    outputDevices: { state: true },
    shortcuts: { state: true },
    logs: { state: true },
    connected: { state: true },
    dirty: { state: true },
    loading: { state: true },
    saving: { state: true },
    error: { state: true },
    notice: { state: true },
    manualInput: { state: true },
    newKeyword: { state: true },
    newShortcut: { state: true },
  };

  override createRenderRoot() {
    return this;
  }

  declare state: VoiceState | null;
  declare form: Form;
  declare meta: VoiceMeta | null;
  declare devices: JackPort[];
  declare outputDevices: AudioDevice[];
  declare shortcuts: string[];
  declare logs: LogEntry[];
  declare connected: boolean;
  declare dirty: boolean;
  declare loading: boolean;
  declare saving: boolean;
  declare error: string;
  declare notice: string;
  declare manualInput: string;
  declare newKeyword: string;
  declare newShortcut: string;

  private module = "";
  private resource = "";
  private ws: VoiceAgentSocket | null = null;
  private logCounter = 0;
  private destroyed = false;
  private readonly deviceListId = `va-devices-${Math.random()
    .toString(36)
    .slice(2)}`;
  private readonly outputDeviceListId = `va-output-devices-${Math.random()
    .toString(36)
    .slice(2)}`;
  private readonly shortcutListId = `va-shortcuts-${Math.random()
    .toString(36)
    .slice(2)}`;

  constructor() {
    super();
    this.state = null;
    this.form = blankForm();
    this.meta = null;
    this.devices = [];
    this.outputDevices = [];
    this.shortcuts = [];
    this.logs = [];
    this.connected = false;
    this.dirty = false;
    this.loading = true;
    this.saving = false;
    this.error = "";
    this.notice = "";
    this.manualInput = "";
    this.newKeyword = "";
    this.newShortcut = "";
  }

  override connectedCallback(): void {
    super.connectedCallback();
    const params = new URLSearchParams(globalThis.location.search);
    this.module = (params.get("module") ?? "").trim();
    this.resource = (params.get("resource") ?? "").trim();
    void this.initialise();
  }

  override disconnectedCallback(): void {
    super.disconnectedCallback();
    this.destroyed = true;
    this.ws?.disconnect();
    this.ws = null;
  }

  protected override updated(): void {
    const log = this.renderRoot.querySelector<HTMLElement>(".va-log");
    if (log) {
      log.scrollTop = log.scrollHeight;
    }
  }

  // -- loading and live updates -----------------------------------------

  private async initialise(): Promise<void> {
    if (!this.module || !this.resource) {
      this.loading = false;
      this.error = "No voice agent was named in the URL.";
      return;
    }
    try {
      const [meta, devices, outputDevices, shortcuts] = await Promise.all([
        getMeta(),
        listDevices(),
        listOutputDevices(),
        listShortcuts(),
      ]);
      if (this.destroyed) {
        return;
      }
      this.meta = meta;
      this.devices = devices;
      this.outputDevices = outputDevices;
      this.shortcuts = shortcuts;
      this.form = {
        ...blankForm(),
        moonshine_model:
          meta.moonshine_models[0]?.slug ?? DEFAULT_MOONSHINE_MODEL,
      };

      const state = await getState(this.module, this.resource);
      if (this.destroyed) {
        return;
      }
      this.applyState(state, true);
      this.connect();
    } catch (error) {
      this.error = describeError(error);
    } finally {
      this.loading = false;
      this.requestUpdate();
    }
  }

  private connect(): void {
    const socket = new VoiceAgentSocket(this.module, this.resource);
    socket.onStatusChange = (connected) => {
      this.connected = connected;
    };
    socket.on("state", (event) => {
      this.applyState((event as StateEvent).state, false);
    });
    socket.on("config", (event) => {
      this.applyState((event as ConfigEvent).state, false);
    });
    socket.on("transcript", (event) => {
      const e = event as TranscriptEvent;
      const label = e.source === "manual" ? "Typed" : "STT";
      this.addLog("transcript", label, e.text);
    });
    socket.on("keyword", (event) => {
      const e = event as KeywordEvent;
      this.addLog(
        "keyword",
        "Keyword",
        `${e.keyword} → ${e.shortcut || "(no shortcut)"}`,
      );
    });
    socket.on("agent_response", (event) => {
      this.addLog("agent", "Agent", (event as AgentResponseEvent).text);
    });
    socket.on("error", (event) => {
      this.addLog("error", "Error", (event as ErrorEvent).text);
    });
    socket.on("session", (event) => {
      const e = event as SessionEvent;
      if (this.state) {
        this.state = { ...this.state, session_active: e.active };
      }
      this.addLog(
        "info",
        "Session",
        e.active ? "Command session open" : "Command session closed",
      );
    });
    socket.on("mute", (event) => {
      const e = event as MuteEvent;
      if (this.state) {
        this.state = { ...this.state, muted: e.muted };
      }
    });
    socket.on("stt_status", (event) => {
      const e = event as SttStatusEvent;
      if (this.state) {
        this.state = {
          ...this.state,
          stt_status: e.status,
          stt_message: e.text,
        };
      }
    });
    this.ws = socket;
    void socket.connect().catch((error) => {
      this.addLog("error", "Error", describeError(error));
    });
  }

  private applyState(state: VoiceState, force: boolean): void {
    this.state = state;
    if (force || !this.dirty) {
      this.form = formFromState(state);
    }
  }

  private addLog(kind: LogKind, label: string, text: string): void {
    this.logs = [
      ...this.logs,
      { id: this.logCounter++, kind, label, text, at: new Date() },
    ].slice(-MAX_LOG_ENTRIES);
  }

  // -- edits ------------------------------------------------------------

  private editForm(patch: Partial<Form>): void {
    this.form = { ...this.form, ...patch };
    this.dirty = true;
    this.notice = "";
  }

  private revert(): void {
    if (this.state) {
      this.form = formFromState(this.state);
    }
    this.dirty = false;
    this.notice = "";
  }

  private async save(): Promise<void> {
    if (this.saving) {
      return;
    }
    this.saving = true;
    this.error = "";
    this.notice = "";
    try {
      const patch: VoiceConfigPatch = {
        jack_input: this.form.jack_input.trim(),
        moonshine_model: this.form.moonshine_model,
        wake_phrase: this.form.wake_phrase.trim(),
        wake_timeout: this.form.wake_timeout.trim(),
        agent_id: this.form.agent_id.trim(),
        output_tokens: this.form.output_tokens.trim(),
        tts_model: this.form.tts_model.trim(),
        tts_device: this.form.tts_device.trim(),
        keywords: this.form.keywords.map((mapping) => ({
          keyword: mapping.keyword.trim(),
          shortcut: mapping.shortcut.trim(),
        })),
      };
      const state = await setConfig(this.module, this.resource, patch);
      this.applyState(state, true);
      this.dirty = false;
      this.notice = "Settings saved.";
    } catch (error) {
      this.error = describeError(error);
    } finally {
      this.saving = false;
      this.requestUpdate();
    }
  }

  private async toggleMute(): Promise<void> {
    const next = !(this.state?.muted ?? false);
    try {
      const state = await setMute(this.module, this.resource, next);
      this.applyState(state, false);
    } catch (error) {
      this.error = describeError(error);
      this.requestUpdate();
    }
  }

  private async submitManual(event: Event): Promise<void> {
    event.preventDefault();
    const text = this.manualInput.trim();
    if (!text) {
      return;
    }
    this.manualInput = "";
    if (this.ws && this.connected) {
      this.ws.sendTranscript(text);
      return;
    }
    try {
      await sendTranscript(this.module, this.resource, text);
      this.addLog("transcript", "Typed", text);
    } catch (error) {
      this.addLog("error", "Error", describeError(error));
    }
  }

  private addKeyword(): void {
    const keyword = this.newKeyword.trim();
    const shortcut = this.newShortcut.trim();
    if (!keyword && !shortcut) {
      return;
    }
    this.form = {
      ...this.form,
      keywords: [...this.form.keywords, { keyword, shortcut }],
    };
    this.newKeyword = "";
    this.newShortcut = "";
    this.dirty = true;
    this.notice = "";
  }

  private removeKeyword(index: number): void {
    this.editKeywords(
      this.form.keywords.filter((_mapping, i) => i !== index),
    );
  }

  private editKeyword(index: number, patch: Partial<KeywordMapping>): void {
    this.editKeywords(
      this.form.keywords.map((mapping, i) =>
        i === index ? { ...mapping, ...patch } : mapping,
      ),
    );
  }

  private editKeywords(keywords: KeywordMapping[]): void {
    this.form = { ...this.form, keywords };
    this.dirty = true;
    this.notice = "";
  }

  // -- rendering --------------------------------------------------------

  override render(): TemplateResult {
    if (this.loading) {
      return html`<div class="va-message">Loading…</div>`;
    }
    if (!this.state) {
      return html`<div class="va-message va-error">${this.error}</div>`;
    }
    return html`
      <div class="va-shell flex-col">
        ${this.renderHeader()}
        <main class="va-main flex-col">
          ${this.error
            ? html`<div class="va-banner va-error">${this.error}</div>`
            : nothing}
          ${this.notice
            ? html`<div class="va-banner va-notice">${this.notice}</div>`
            : nothing}
          ${this.renderRecognition()} ${this.renderKeywords()}
          ${this.renderAgent()} ${this.renderSpeech()} ${this.renderFeed()}
        </main>
      </div>
    `;
  }

  private renderSttStatus(): TemplateResult | typeof nothing {
    const status = this.state?.stt_status;
    if (!status || !this.connected) {
      return nothing;
    }
    const style = {
      starting: "va-pill-off",
      running: "va-pill-on",
      failed: "va-pill-error",
    }[status];
    return html`<span
      class="va-pill ${style}"
      title="${this.state?.stt_message ?? ""}"
      >${STT_LABELS[status]}</span
    >`;
  }

  private renderHeader(): TemplateResult {
    const active = this.state?.session_active ?? false;
    const title = this.state?.title || this.resource;
    return html`
      <header class="va-header flex-row">
        <div class="grow">
          <h1 class="va-title">${title}</h1>
          <p class="va-subtitle">${this.module}/${this.resource}</p>
        </div>
        ${active
          ? html`<span class="va-pill va-pill-active">Listening</span>`
          : nothing}
        <span
          class="va-pill ${this.connected ? "va-pill-on" : "va-pill-off"}"
        >
          ${this.connected ? "Connected" : "Disconnected"}
        </span>
        ${this.renderSttStatus()}
        <button
          type="button"
          ?disabled="${!this.dirty}"
          @click="${() => this.revert()}"
        >
          Revert
        </button>
        <button
          class="va-button-primary"
          type="button"
          ?disabled="${!this.dirty || this.saving}"
          @click="${() => void this.save()}"
        >
          ${this.saving ? "Saving…" : "Save"}
        </button>
      </header>
    `;
  }

  private renderRecognition(): TemplateResult {
    return html`
      <section class="va-section">
        <h2>Recognition</h2>
        <div class="va-field">
          <label for="va-device">JACK audio source</label>
          <input
            id="va-device"
            class="w-full"
            list="${this.deviceListId}"
            placeholder="Unconnected (reconnects when it appears)"
            .value="${this.form.jack_input}"
            @input="${(e: Event) =>
              this.editForm({
                jack_input: (e.target as HTMLInputElement).value,
              })}"
          >
          <datalist id="${this.deviceListId}">
            ${this.devices.map(
              (port) => html`<option value="${port.name}">${port.name}</option>`,
            )}
          </datalist>
        </div>
        <div class="va-field">
          <label for="va-backend">Moonshine model</label>
          <select
            id="va-backend"
            class="w-full"
            @change="${(e: Event) =>
              this.editForm({
                moonshine_model: (e.target as HTMLSelectElement).value,
              })}"
          >
            ${(this.meta?.moonshine_models ?? []).map(
              (model) =>
                html`<option
                  value="${model.slug}"
                  ?selected="${model.slug === this.form.moonshine_model}"
                >
                  ${model.label}
                </option>`,
            )}
          </select>
        </div>
        <div class="va-field">
          <label for="va-wake">Wake phrase</label>
          <input
            id="va-wake"
            class="w-full"
            placeholder="e.g. hey computer"
            .value="${this.form.wake_phrase}"
            @input="${(e: Event) =>
              this.editForm({
                wake_phrase: (e.target as HTMLInputElement).value,
              })}"
          >
        </div>
        <div class="va-field">
          <label for="va-timeout">Session timeout (seconds)</label>
          <input
            id="va-timeout"
            type="number"
            class="w-8rem"
            min="${this.meta?.wake_timeout.min ?? 1}"
            max="${this.meta?.wake_timeout.max ?? 60}"
            .value="${this.form.wake_timeout}"
            @input="${(e: Event) =>
              this.editForm({
                wake_timeout: (e.target as HTMLInputElement).value,
              })}"
          >
        </div>
      </section>
    `;
  }

  private renderKeywords(): TemplateResult {
    return html`
      <section class="va-section">
        <h2>Keyword triggers</h2>
        <p class="va-hint">
          A spoken phrase fires its Chandler shortcut while a session is open.
        </p>
        ${this.form.keywords.length === 0
          ? html`<p class="va-empty">No keywords yet.</p>`
          : html`<div class="va-keywords">
              ${this.form.keywords.map((mapping, index) =>
                this.renderKeywordRow(mapping, index),
              )}
            </div>`}
        <div class="va-keyword-row va-keyword-add">
          <input
            class="w-full"
            placeholder="Phrase"
            .value="${this.newKeyword}"
            @input="${(e: Event) =>
              (this.newKeyword = (e.target as HTMLInputElement).value)}"
            @keydown=${(e: KeyboardEvent) => {
              if (e.key === "Enter") {
                this.addKeyword();
              }
            }}
          >
          <span class="va-arrow">→</span>
          <input
            class="w-full"
            placeholder="Shortcut code"
            list="${this.shortcutListId}"
            .value="${this.newShortcut}"
            @input="${(e: Event) =>
              (this.newShortcut = (e.target as HTMLInputElement).value)}"
            @keydown=${(e: KeyboardEvent) => {
              if (e.key === "Enter") {
                this.addKeyword();
              }
            }}
          >
          <button type="button" @click="${() => this.addKeyword()}">
            Add
          </button>
        </div>
        <datalist id="${this.shortcutListId}">
          ${this.shortcuts.map(
            (code) => html`<option value="${code}"></option>`,
          )}
        </datalist>
      </section>
    `;
  }

  private renderKeywordRow(
    mapping: KeywordMapping,
    index: number,
  ): TemplateResult {
    return html`
      <div class="va-keyword-row">
        <input
          class="w-full"
          placeholder="Phrase"
          .value="${mapping.keyword}"
          @input="${(e: Event) =>
            this.editKeyword(index, {
              keyword: (e.target as HTMLInputElement).value,
            })}"
        >
        <span class="va-arrow">→</span>
        <input
          class="w-full"
          placeholder="Shortcut code"
          list="${this.shortcutListId}"
          .value="${mapping.shortcut}"
          @input="${(e: Event) =>
            this.editKeyword(index, {
              shortcut: (e.target as HTMLInputElement).value,
            })}"
        >
        <button
          type="button"
          title="Remove"
          @click="${() => this.removeKeyword(index)}"
        >
          Remove
        </button>
      </div>
    `;
  }

  private renderAgent(): TemplateResult {
    return html`
      <section class="va-section">
        <h2>AI agent</h2>
        <p class="va-hint">
          Utterances that are not keyword triggers go here while a session
          is open. The agent starts fresh each session.
        </p>
        <div class="va-field">
          <label for="va-agent">Agent ID</label>
          <input
            id="va-agent"
            class="w-full"
            .value="${this.form.agent_id}"
            @input="${(e: Event) =>
              this.editForm({
                agent_id: (e.target as HTMLInputElement).value,
              })}"
          >
        </div>
        <div class="va-field">
          <label for="va-tokens">Max output tokens</label>
          <input
            id="va-tokens"
            type="number"
            class="w-8rem"
            min="${this.meta?.output_tokens.min ?? 16}"
            max="${this.meta?.output_tokens.max ?? 4096}"
            .value="${this.form.output_tokens}"
            @input="${(e: Event) =>
              this.editForm({
                output_tokens: (e.target as HTMLInputElement).value,
              })}"
          >
        </div>
      </section>
    `;
  }

  private renderSpeech(): TemplateResult {
    const models: TtsModel[] = this.meta?.tts_models ?? [];
    const current = this.form.tts_model;
    const known = models.some((model) => model.name === current);
    return html`
      <section class="va-section">
        <h2>Speech output</h2>
        <p class="va-hint">
          Agent responses are spoken through the TTS plugin when a model is
          selected.
        </p>
        <div class="va-field">
          <label for="va-tts-model">TTS model</label>
          <select
            id="va-tts-model"
            class="w-full"
            @change="${(e: Event) =>
              this.editForm({
                tts_model: (e.target as HTMLSelectElement).value,
              })}"
          >
            <option value="" ?selected="${!current}">None</option>
            ${current && !known
              ? html`<option value="${current}" selected>${current}</option>`
              : nothing}
            ${models.map((model) => {
              const size = model.size > 0 ? ` ${model.size}MB` : "";
              return html`<option
                value="${model.name}"
                ?selected="${model.name === current}"
              >
                ${model.name}${size}
              </option>`;
            })}
          </select>
        </div>
        <div class="va-field">
          <label for="va-tts-device">Output device</label>
          <input
            id="va-tts-device"
            class="w-full"
            list="${this.outputDeviceListId}"
            placeholder="System default"
            .value="${this.form.tts_device}"
            @input="${(e: Event) =>
              this.editForm({
                tts_device: (e.target as HTMLInputElement).value,
              })}"
          >
          <datalist id="${this.outputDeviceListId}">
            ${this.outputDevices.map(
              (device) =>
                html`<option value="${device.name}">${device.name}</option>`,
            )}
          </datalist>
        </div>
      </section>
    `;
  }

  private renderFeed(): TemplateResult {
    const muted = this.state?.muted ?? false;
    return html`
      <section class="va-section flex-col">
        <div class="flex-row va-feed-head">
          <h2 class="grow">Live feed</h2>
          <label class="va-switch">
            <input
              type="checkbox"
              .checked="${muted}"
              @change="${() => void this.toggleMute()}"
            >
            Disable transcription
          </label>
          <button type="button" @click="${() => (this.logs = [])}">
            Clear
          </button>
        </div>
        <div class="va-log">
          ${this.logs.length === 0
            ? html`<p class="va-empty">No utterances yet.</p>`
            : this.logs.map((entry) => this.renderLogEntry(entry))}
        </div>
        <form class="va-manual-row flex-row" @submit="${this.submitManual}">
          <input
            class="w-full grow"
            placeholder="Type an utterance…"
            .value="${this.manualInput}"
            @input="${(e: Event) =>
              (this.manualInput = (e.target as HTMLInputElement).value)}"
          >
          <button class="va-button-primary" type="submit">
            Send
          </button>
        </form>
      </section>
    `;
  }

  private renderLogEntry(entry: LogEntry): TemplateResult {
    return html`
      <div class="va-log-entry va-${entry.kind}">
        <span class="va-log-time">${formatTime(entry.at)}</span>
        <span class="va-log-label">${entry.label}</span>
        <span class="va-log-text">${entry.text}</span>
      </div>
    `;
  }
}

customElements.define("voice-agent", VoiceAgent);
