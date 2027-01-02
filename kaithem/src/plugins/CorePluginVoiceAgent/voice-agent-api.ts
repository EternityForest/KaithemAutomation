// REST and WebSocket client for the VoiceAgent plugin.

export interface AudioDevice {
  index: string;
  name: string;
  default_samplerate: string;
}

/** One JACK source audio port the Moonshine engine can auto-connect to. */
export interface JackPort {
  name: string;
}

/** One Moonshine streaming model offered by the server. */
export interface MoonshineModel {
  slug: string;
  label: string;
}

/** One text to speech model offered by the TTS plugin. */
export interface TtsModel {
  name: string;
  size?: number | string;
}

export interface KeywordMapping {
  keyword: string;
  shortcut: string;
}

/** What the speech recognition engine is doing. */
export type SttStatus = "starting" | "running" | "failed";

export interface VoiceState {
  title: string;
  jack_input: string;
  moonshine_model: string;
  wake_phrase: string;
  wake_timeout: number;
  agent_id: string;
  output_tokens: number;
  tts_model: string;
  tts_device: string;
  keywords: KeywordMapping[];
  muted: boolean;
  session_active: boolean;
  stt_status: SttStatus;
  stt_message: string;
}

export type VoiceConfigPatch = Partial<{
  title: string;
  jack_input: string;
  moonshine_model: string;
  wake_phrase: string;
  wake_timeout: number | string;
  agent_id: string;
  output_tokens: number | string;
  tts_model: string;
  tts_device: string;
  keywords: KeywordMapping[];
}>;

/** A numeric setting's bounds and default, from the server. */
export interface NumericLimit {
  min: number;
  max: number;
  default: number;
}

/** Moonshine models and numeric limits, so the console has one source of truth. */
export interface VoiceMeta {
  moonshine_models: MoonshineModel[];
  wake_timeout: NumericLimit;
  output_tokens: NumericLimit;
  tts_models: TtsModel[];
}

export interface TranscriptEvent {
  type: "transcript";
  text: string;
  source: "stt" | "manual";
  time: number;
}

export interface KeywordEvent {
  type: "keyword";
  keyword: string;
  shortcut: string;
  time: number;
}

export interface AgentResponseEvent {
  type: "agent_response";
  text: string;
  time: number;
}

export interface ErrorEvent {
  type: "error";
  text: string;
  time: number;
}

export interface SessionEvent {
  type: "session";
  active: boolean;
  time: number;
}

export interface MuteEvent {
  type: "mute";
  muted: boolean;
  time: number;
}

export interface SttStatusEvent {
  type: "stt_status";
  status: SttStatus;
  text: string;
  time: number;
}

export interface ConfigEvent {
  type: "config";
  state: VoiceState;
  time: number;
}

export interface StateEvent {
  type: "state";
  state: VoiceState;
  time: number;
}

export interface PongEvent {
  type: "pong";
}

export type VoiceAgentEvent =
  | TranscriptEvent
  | KeywordEvent
  | AgentResponseEvent
  | ErrorEvent
  | SessionEvent
  | MuteEvent
  | SttStatusEvent
  | ConfigEvent
  | StateEvent
  | PongEvent;

export class ApiError extends Error {
  constructor(
    message: string,
    public status?: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

async function checkedJson<T>(resp: Response): Promise<T> {
  if (!resp.ok) {
    let message = resp.statusText;
    try {
      const body = (await resp.json()) as { message?: string; error?: string };
      message = body.message || body.error || message;
    } catch {
      // Not JSON; keep the status text.
    }
    throw new ApiError(message, resp.status);
  }
  return (await resp.json()) as T;
}

function apiBase(module: string, resource: string): string {
  const m = encodeURIComponent(module);
  const r = encodeURIComponent(resource);
  return `/voice-agent/api/${m}/${r}`;
}

export async function listDevices(): Promise<JackPort[]> {
  const resp = await fetch("/voice-agent/api/devices");
  const data = await checkedJson<{ devices: JackPort[] }>(resp);
  return data.devices;
}

export async function listOutputDevices(): Promise<AudioDevice[]> {
  const resp = await fetch("/voice-agent/api/output-devices");
  const data = await checkedJson<{ devices: AudioDevice[] }>(resp);
  return data.devices;
}

export async function listShortcuts(): Promise<string[]> {
  const resp = await fetch("/voice-agent/api/shortcuts");
  const data = await checkedJson<{ shortcuts: string[] }>(resp);
  return data.shortcuts;
}

export async function getMeta(): Promise<VoiceMeta> {
  const resp = await fetch("/voice-agent/api/meta");
  return await checkedJson<VoiceMeta>(resp);
}

export async function getState(
  module: string,
  resource: string,
): Promise<VoiceState> {
  const resp = await fetch(`${apiBase(module, resource)}/state`);
  const data = await checkedJson<{ state: VoiceState }>(resp);
  return data.state;
}

export async function setConfig(
  module: string,
  resource: string,
  patch: VoiceConfigPatch,
): Promise<VoiceState> {
  const resp = await fetch(`${apiBase(module, resource)}/config`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  const data = await checkedJson<{ state: VoiceState }>(resp);
  return data.state;
}

export async function setMute(
  module: string,
  resource: string,
  muted: boolean,
): Promise<VoiceState> {
  const resp = await fetch(`${apiBase(module, resource)}/mute`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ muted }),
  });
  const data = await checkedJson<{ state: VoiceState }>(resp);
  return data.state;
}

export async function sendTranscript(
  module: string,
  resource: string,
  text: string,
): Promise<void> {
  const resp = await fetch(`${apiBase(module, resource)}/transcript`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
  });
  await checkedJson(resp);
}

type Handler = (event: VoiceAgentEvent) => void;

export class VoiceAgentSocket {
  private ws: WebSocket | null = null;
  private handlers = new Map<string, Set<Handler>>();
  private autoReconnect = true;
  private reconnectDelay = 1000;

  /** Called whenever the connection opens or closes. */
  onStatusChange: ((connected: boolean) => void) | null = null;

  constructor(
    private module: string,
    private resource: string,
  ) {}

  connect(): Promise<void> {
    return new Promise((resolve, reject) => {
      const protocol = globalThis.location.protocol === "https:" ? "wss:" : "ws:";
      const host = globalThis.location.host;
      const m = encodeURIComponent(this.module);
      const r = encodeURIComponent(this.resource);
      const url = `${protocol}//${host}/voice-agent/ws/${m}/${r}`;

      this.ws = new WebSocket(url);

      this.ws.addEventListener('open', () => {
        this.autoReconnect = true;
        this.onStatusChange?.(true);
        resolve();
      });

      this.ws.addEventListener('close', (event) => {
        this.onStatusChange?.(false);
        if (this.autoReconnect && event.code !== 1008) {
          globalThis.setTimeout(
            () => void this.connect().catch(() => {}),
            this.reconnectDelay,
          );
        }
      });

      this.ws.onerror = () => {
        reject(new Error("WebSocket error"));
      };

      this.ws.onmessage = (event) => {
        try {
          this.dispatch(JSON.parse(event.data) as VoiceAgentEvent);
        } catch {
          // Ignore malformed frames.
        }
      };
    });
  }

  disconnect(): void {
    this.autoReconnect = false;
    if (this.ws) {
      this.ws.close();
      this.ws = null;
    }
  }

  send(message: object): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(message));
    }
  }

  sendTranscript(text: string): void {
    this.send({ type: "transcript", text });
  }

  on(eventType: string, handler: Handler): () => void {
    let handlers = this.handlers.get(eventType);
    if (!handlers) {
      handlers = new Set();
      this.handlers.set(eventType, handlers);
    }
    handlers.add(handler);
    return () => handlers.delete(handler);
  }

  private dispatch(event: VoiceAgentEvent): void {
    this.handlers.get(event.type)?.forEach((handler) => handler(event));
  }
}
