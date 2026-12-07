// Typed REST helpers for the container app admin pages.
//
// Two management surfaces share these helpers: the `app` development
// view and the `instance` admin view.  Both are served by
// /containerapps/api.

export interface CommandSnapshot {
  /** Script name, or `app` for the project's own long running command. */
  name: string;
  background: boolean;
  /** `stopped`, `running`, `exited` or `failed` (or an app status). */
  status: string;
  exit_code: number | null;
  /** Raw terminal output, including ANSI escape codes. */
  log: string;
  /** Whether the command has a DAP debug entry point. */
  dap: boolean;
  /** Access id of the running DAP bridge, or null when not running. */
  dap_id: string | null;
}

export interface BaseSnapshot {
  module: string;
  resource: string;
  title: string;
  status: string;
  error: string | null;
  built: boolean;
  kind: string | null;
  /** Whether the app is reachable over the web through a path proxy. */
  web: boolean;
  run_images: string[];
  commands: CommandSnapshot[];
  environment: Record<string, string>;
  env_config: EnvConfigState;
}

/** One editable environment setting declared by `[[env-config]]`. */
export interface EnvConfigEntry {
  title: string;
  /** Environment variable the resolved value lands in. */
  variable: string;
  /** `text`, `serial`, `file`, `bt-device`, `enum`, `portaudio-*`. */
  format: string;
  default: string;
  /** Allowed values for `format = "enum"`; empty otherwise. */
  options: string[];
}

/** A choice offered by a dynamic format such as `serial`. */
export interface EnvOption {
  value: string;
  label: string;
}

/** The editable settings of an app or instance, with inherited values. */
export interface EnvConfigState {
  entries: EnvConfigEntry[];
  /** Values stored on this resource (overrides only). */
  values: Record<string, string>;
  /** Values the app provides; empty for an app, its values for an instance. */
  inherited: Record<string, string>;
  /** The `.d` directory relative `file` paths resolve against. */
  base_dir: string;
  scope: 'app' | 'instance';
}

export interface AppSnapshot extends BaseSnapshot {
  type: 'app';
  dev: boolean;
  dev_url: string;
}

export interface InstanceSnapshot extends BaseSnapshot {
  type: 'instance';
  name: string;
  running: boolean;
  app: string;
  url: string;
}

export type ContainerAppSnapshot = AppSnapshot | InstanceSnapshot;

export type AppAction =
  | 'dev'
  | 'stop-dev'
  | 'reload'
  | 'delete-runtime'
  | 'run-script'
  | 'stop-script'
  | 'stop-app'
  | 'set-env-config';

export type InstanceAction =
  | 'start'
  | 'stop'
  | 'reload'
  | 'delete-runtime'
  | 'run-script'
  | 'stop-script'
  | 'stop-app'
  | 'set-env-config';

export type SurfaceKind = 'app' | 'instance';

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number
  ) {
    super(message);
  }
}

const API_ROOT = '/containerapps/api';

function resourcePath(
  kind: SurfaceKind,
  module: string,
  resource: string
): string {
  return `/${kind}/${encodeURIComponent(module)}/${encodeURIComponent(resource)}`;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_ROOT}${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  });
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    // Leave payload null and report the status below.
  }
  if (!response.ok) {
    const data = payload as { error?: string } | null;
    throw new ApiError(data?.error || response.statusText, response.status);
  }
  return payload as T;
}

export async function getApp(
  module: string,
  resource: string
): Promise<AppSnapshot> {
  return request<AppSnapshot>(resourcePath('app', module, resource));
}

export async function runAppAction(
  module: string,
  resource: string,
  action: AppAction,
  body?: Record<string, unknown>
): Promise<AppSnapshot> {
  return request<AppSnapshot>(
    `${resourcePath('app', module, resource)}/${action}`,
    {
      method: 'POST',
      body: body === undefined ? undefined : JSON.stringify(body),
    }
  );
}

export async function getInstance(
  module: string,
  resource: string
): Promise<InstanceSnapshot> {
  return request<InstanceSnapshot>(resourcePath('instance', module, resource));
}

export async function runInstanceAction(
  module: string,
  resource: string,
  action: InstanceAction,
  body?: Record<string, unknown>
): Promise<InstanceSnapshot> {
  return request<InstanceSnapshot>(
    `${resourcePath('instance', module, resource)}/${action}`,
    {
      method: 'POST',
      body: body === undefined ? undefined : JSON.stringify(body),
    }
  );
}

export function websocketUrl(
  kind: SurfaceKind,
  module: string,
  resource: string
): string {
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return (
    `${protocol}//${location.host}/containerapps/ws` +
    resourcePath(kind, module, resource)
  );
}

/** Websocket URL for a DAP bridge's access id. */
export function dapWebsocketUrl(bridgeId: string): string {
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return (
    `${protocol}//${location.host}/containerapps/dap/` +
    encodeURIComponent(bridgeId)
  );
}

/** How the create page obtains the new project's files. */
export type CreateMode = 'builtin' | 'custom' | 'clone';

export interface CreateAppData {
  title: string;
  permissions: string[];
  service_user: string;
}

export interface CreateAppRequest {
  module: string;
  dir: string;
  name: string;
  mode: CreateMode;
  /** Builtin template name, for mode=builtin. */
  template?: string;
  /** Repository URL or path, for mode=custom or mode=clone. */
  repo?: string;
  /** Optional branch, for mode=custom or mode=clone. */
  branch?: string;
  /** Schema data for the new resource (title, permissions, service user). */
  settings: CreateAppData;
}

export interface CreateAppResult {
  resource: string;
  url: string;
}

/** Names of the builtin starter projects. */
export async function getTemplates(): Promise<string[]> {
  const payload = await request<{ builtin: string[] }>('/templates');
  return payload.builtin;
}

/** Create a container app, provisioning its files on the server. */
export async function createApp(
  body: CreateAppRequest
): Promise<CreateAppResult> {
  return request<CreateAppResult>('/create', {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

/** List the dynamic choices a `[[env-config]]` format offers. */
export async function getEnvOptions(format: string): Promise<EnvOption[]> {
  const payload = await request<{ options: EnvOption[] }>(
    `/env-options/${encodeURIComponent(format)}`
  );
  return payload.options;
}
