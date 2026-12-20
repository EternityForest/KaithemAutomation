// End-to-end tests for the container apps engine.
//
// Two real projects exercise the full stack:
//
//  * a uv Python command app that is built (its `sync` script run), started
//    from the instance admin page, makes an authenticated REST call back to
//    Kaithem, writes the result to /data, and is then debugged through the
//    text editor's DAP console;
//  * a Bun/Lit static app that is built, served by its dev runtime, and
//    checked in the browser.
//
// The projects are modified directly on disk through the stable
// /api/exec/python endpoint, because the Playwright container cannot see
// the Kaithem server's data directory.

import { test, expect } from '@playwright/test';
import type { Page } from '@playwright/test';

import { BASE, login, makeModule, deleteModule } from './util';

interface CommandSnapshot {
  name: string;
  status: string;
  exit_code: number | null;
  log: string;
  dap_id: string | null;
}

interface ContainerSnapshot {
  status: string;
  dev_url: string;
  commands: CommandSnapshot[];
  fixtures: CommandSnapshot[];
}

const PY_MODULE = 'capp_e2e_py';
const PY_APP = 'pyapp';
const PY_INSTANCE = `${PY_APP}_default`;

const BUN_MODULE = 'capp_e2e_bun';
const BUN_APP = 'bunapp';

const UV_IMAGE = 'docker.io/jfxs/devcontainer-uv:0.13.8-001';
const BUN_IMAGE = 'docker.io/oven/bun:1-slim';

/** The app installed by the Python test, replacing the template's main.py. */
const PY_MAIN = `"""Test app for the container app end-to-end test.

Calls Kaithem's stable /api/users/me endpoint with the ephemeral API key
from the container environment, writes the result to /data, then loops so
the test can watch its output and pause it in the debugger.
"""

import json
import os
import time
import urllib.request


def fetch_user() -> str:
    address = os.environ["KAITHEM_ADDRESS"].rstrip("/")
    key = os.environ["KAITHEM_API_KEY"]
    request = urllib.request.Request(
        address + "/api/users/me",
        headers={"x-kaithem-api-key": key},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)["username"]


def main() -> None:
    username = fetch_user()
    with open("/data/me.json", "w", encoding="utf-8") as handle:
        json.dump({"username": username}, handle)
        handle.write("\\n")
    print("KAITHEM USER: " + username, flush=True)
    while True:
        print("hello world", flush=True)
        time.sleep(1)


if __name__ == "__main__":
    main()
`;

/** POST Python to the stable exec endpoint and return its `result`. */
async function exec<T = unknown>(
  page: Page,
  code: string,
  timeout = 120_000
): Promise<T> {
  const response = await page.request.post(`${BASE}/api/exec/python`, {
    data: { code },
    timeout,
  });
  const body = (await response.json()) as Record<string, unknown>;
  if (response.status() !== 200) {
    throw new Error(
      `exec failed (${response.status()}): ${String(
        body.traceback ?? JSON.stringify(body)
      )}`
    );
  }
  return body.result as T;
}

async function appSnapshot(
  page: Page,
  module: string,
  resource: string
): Promise<ContainerSnapshot> {
  const response = await page.request.get(
    `${BASE}/containerapps/api/app/${encodeURIComponent(module)}/${encodeURIComponent(resource)}`
  );
  expect(response.status()).toBe(200);
  return (await response.json()) as ContainerSnapshot;
}

async function instanceSnapshot(
  page: Page,
  module: string,
  resource: string
): Promise<ContainerSnapshot> {
  const response = await page.request.get(
    `${BASE}/containerapps/api/instance/${encodeURIComponent(module)}/${encodeURIComponent(resource)}`
  );
  expect(response.status()).toBe(200);
  return (await response.json()) as ContainerSnapshot;
}

async function commandStatus(
  page: Page,
  module: string,
  resource: string,
  name: string,
  instance = false
): Promise<string | null> {
  try {
    const snapshot = instance
      ? await instanceSnapshot(page, module, resource)
      : await appSnapshot(page, module, resource);
    return (
      snapshot.commands.find((c) => c.name === name)?.status ??
      snapshot.fixtures.find((c) => c.name === name)?.status ??
      null
    );
  } catch {
    return null;
  }
}

async function waitForCommand(
  page: Page,
  module: string,
  resource: string,
  name: string,
  status: string,
  options: { instance?: boolean; timeout?: number } = {}
): Promise<void> {
  await expect
    .poll(
      () =>
        commandStatus(
          page,
          module,
          resource,
          name,
          options.instance ?? false
        ),
      { timeout: options.timeout ?? 600_000 }
    )
    .toBe(status);
}

/** The absolute project folder of a container app, on the server. */
async function projectFolder(
  page: Page,
  module: string,
  resource: string
): Promise<string> {
  return await exec<string>(
    page,
    `
from kaithem.api import modules
result = modules.filename_for_file_resource(
    ${JSON.stringify(module)}, ${JSON.stringify(resource + '.d')}
) + "/app"
`
  );
}

/** Read the instance's /data/me.json file. */
async function readMeFile(
  page: Page,
  module: string,
  instance: string
): Promise<{ username: string }> {
  return await exec<{ username: string }>(
    page,
    `
import json
from kaithem.src.plugins.CorePluginContainerApps import resource_types
inst = resource_types.instance_resource_type.runtime_objects[
    (${JSON.stringify(module)}, ${JSON.stringify(instance)})
]
with open(inst.data_dir + "/me.json", encoding="utf-8") as handle:
    result = json.load(handle)
`
  );
}

/** mtime of the instance's /data/me.json, or null while it does not exist. */
async function meFileMtime(
  page: Page,
  module: string,
  instance: string
): Promise<number | null> {
  try {
    return await exec<number>(
      page,
      `
import os
from kaithem.src.plugins.CorePluginContainerApps import resource_types
inst = resource_types.instance_resource_type.runtime_objects[
    (${JSON.stringify(module)}, ${JSON.stringify(instance)})
]
result = os.stat(inst.data_dir + "/me.json").st_mtime_ns
`
    );
  } catch {
    return null;
  }
}

/** Pull an image through the server's podman before a test needs it. */
async function prePull(page: Page, image: string): Promise<void> {
  await exec(
    page,
    `
from kaithem.src import podman_util
podman_util.get_image_arch(${JSON.stringify(image)})
result = True
`,
    900_000
  );
}

test('runs and debugs a uv python app that calls the REST API', async ({
  page,
}) => {
  test.setTimeout(2_400_000);
  page.setDefaultTimeout(120_000);

  await login(page);
  await makeModule(page, PY_MODULE);
  await prePull(page, UV_IMAGE);

  // Create from the shipped uv-python template.  The admin service user
  // makes the API key prove that Kaithem authenticates the request as
  // the intended user.
  await page.getByTestId('add-resource-button').click();
  await page.getByTestId('add-container_app').click();
  await expect(page).toHaveURL(/mode=create/);
  await page.getByTestId('ca-create-name').fill(PY_APP);
  await page.getByTestId('ca-create-template').selectOption('uv-python');
  await page.getByText('Advanced settings', { exact: true }).click();
  await page.getByTestId('ca-create-service-user').fill('admin');
  await page.getByTestId('ca-create-submit').click();

  await expect(page).toHaveURL(
    new RegExp(`[?&]type=app&module=${PY_MODULE}&resource=${PY_APP}$`)
  );
  await expect(page.getByTestId('ca-title')).toHaveText(PY_APP);
  await expect(page.getByTestId('ca-kind')).toContainText('daemon');

  // The template ships an instance-template, so a default instance was
  // created with boot=true.  It would try to run the app before `sync`
  // has installed dependencies, so stop it before touching the venv.
  await page.goto(`${BASE}/modules/module/${PY_MODULE}`);
  await page.getByTestId('container-app-instance-open').click();
  await expect(page).toHaveURL(/type=instance/);
  await expect(page.getByTestId('ca-app-ref')).toHaveText(
    `${PY_MODULE}:${PY_APP}`
  );
  await page.request.post(
    `${BASE}/containerapps/api/instance/${encodeURIComponent(PY_MODULE)}/${encodeURIComponent(PY_INSTANCE)}/stop`
  );
  await expect
    .poll(
      async () => {
        const snapshot = await instanceSnapshot(page, PY_MODULE, PY_INSTANCE);
        return snapshot.status;
      },
      { timeout: 180_000 }
    )
    .toBe('stopped');
  await waitForCommand(page, PY_MODULE, PY_INSTANCE, 'app', 'stopped', {
    instance: true,
    timeout: 180_000,
  });

  // Replace the project's entry point directly on disk.  The app now
  // calls Kaithem with its ephemeral API key, persists the username to
  // /data, and prints a line the test can watch for.
  const folder = await projectFolder(page, PY_MODULE, PY_APP);
  await exec(
    page,
    `
from pathlib import Path
Path(${JSON.stringify(folder + '/main.py')}).write_text(${JSON.stringify(PY_MAIN)})
result = True
`
  );

  // Build the Python project: the template's `sync` script installs the
  // virtualenv and debugpy into the project folder.
  await page.getByTestId('ca-script-sync').click();
  await waitForCommand(page, PY_MODULE, PY_INSTANCE, 'sync', 'exited', {
    instance: true,
  });
  const afterSync = await instanceSnapshot(page, PY_MODULE, PY_INSTANCE);
  expect(afterSync.commands.find((c) => c.name === 'sync').exit_code).toBe(
    0
  );

  // Start the app from the instance admin page and watch its output.
  await page.getByTestId('ca-start').click();
  await expect
    .poll(
      async () => {
        const snapshot = await instanceSnapshot(page, PY_MODULE, PY_INSTANCE);
        return snapshot.status;
      },
      { timeout: 180_000 }
    )
    .toBe('running');
  await expect
    .poll(
      async () => {
        const snapshot = await instanceSnapshot(page, PY_MODULE, PY_INSTANCE);
        const log =
          snapshot.commands.find((c) => c.name === 'app')?.log ??
          snapshot.fixtures.find((c) => c.name === 'app')?.log;
        return (
          typeof log === 'string' &&
          log.includes('KAITHEM USER: admin') &&
          log.includes('hello world')
        );
      },
      { timeout: 180_000 }
    )
    .toBe(true);

  // The REST call authenticated with the API key and the app wrote its
  // result into the instance's persistent /data directory.
  expect(await readMeFile(page, PY_MODULE, PY_INSTANCE)).toEqual({
    username: 'admin',
  });

  // The stable endpoint also answers the browser session directly.
  const me = await page.request.get(`${BASE}/api/users/me`);
  expect(me.status()).toBe(200);
  expect(await me.json()).toEqual({ username: 'admin' });

  // Stop the app before debugging it.
  await page.getByTestId('ca-stop').click();
  await expect
    .poll(
      async () => {
        const snapshot = await instanceSnapshot(page, PY_MODULE, PY_INSTANCE);
        return snapshot.status;
      },
      { timeout: 180_000 }
    )
    .toBe('stopped');

  // Start the template's debug entry point and attach the text editor.
  const beforeDebug = await meFileMtime(page, PY_MODULE, PY_INSTANCE);
  await page.getByTestId('ca-script-debug').click();
  await waitForCommand(page, PY_MODULE, PY_INSTANCE, 'debug', 'running', {
    instance: true,
  });
  const debugLink = page.getByTestId('ca-console-debug-debug');
  await expect(debugLink).toBeVisible({ timeout: 120_000 });

  const [editor] = await Promise.all([
    page.context().waitForEvent('page'),
    debugLink.click(),
  ]);
  await editor.waitForLoadState();
  const host = editor.locator('text-editor-page');
  await expect(host.getByTestId('debugger')).toBeVisible();
  await expect(host.getByTestId('dap-badge')).toHaveText('connected');

  // Launch the app under debugpy.  A fresh /data write proves the program
  // actually started before we try to pause it.
  await host.getByTestId('dap-run').click();
  await expect
    .poll(() => meFileMtime(page, PY_MODULE, PY_INSTANCE), {
      timeout: 120_000,
    })
    .not.toBe(beforeDebug);

  await host.getByTestId('dap-pause').click();
  await expect(
    host.locator('[data-testid="dap-frame"]').first()
  ).toBeVisible({ timeout: 120_000 });

  // Evaluate a trivial expression in the debug console.
  const consoleInput = host.getByTestId('dap-console-input');
  await consoleInput.fill('123*234');
  await consoleInput.press('Enter');
  await expect(host.getByTestId('dap-console-output')).toContainText('28782');

  // Stop the debug session from the instance admin page.
  await page.getByTestId('ca-console-debug-stop').click();
  await waitForCommand(page, PY_MODULE, PY_INSTANCE, 'debug', 'stopped', {
    instance: true,
  });
  await expect(page.getByTestId('ca-console-debug-debug')).toHaveCount(0);
  await editor.close();

  await deleteModule(page, PY_MODULE);
});

test('builds and serves the bun static app', async ({ page }) => {
  test.setTimeout(2_400_000);
  page.setDefaultTimeout(120_000);

  await login(page);
  await makeModule(page, BUN_MODULE);
  await prePull(page, BUN_IMAGE);

  // Create the default Bun/Lit static app.
  await page.getByTestId('add-resource-button').click();
  await page.getByTestId('add-container_app').click();
  await expect(page).toHaveURL(/mode=create/);
  await page.getByTestId('ca-create-name').fill(BUN_APP);
  await expect(page.getByTestId('ca-create-template')).toContainText(
    'bun-lit-static'
  );
  await page.getByTestId('ca-create-submit').click();

  await expect(page).toHaveURL(
    new RegExp(`[?&]type=app&module=${BUN_MODULE}&resource=${BUN_APP}$`)
  );
  await expect(page.getByTestId('ca-title')).toHaveText(BUN_APP);
  await expect(page.getByTestId('ca-kind')).toContainText('staticfiles');
  await expect(page.getByTestId('ca-built')).toHaveText('Not built');

  // The template seeds a default instance; a static app is not usable
  // until it is built, so the instance stays stopped for now.
  await page.goto(`${BASE}/modules/module/${BUN_MODULE}`);
  await expect(page.getByTestId('container-app-status')).toBeVisible();
  await expect(page.getByTestId('container-app-instance-status')).toBeVisible();
  await expect(page.getByTestId('container-app-instance-app')).toContainText(
    `${BUN_MODULE}:${BUN_APP}`
  );
  await page.getByTestId('container-app-instance-open').click();
  await expect(page).toHaveURL(/type=instance/);
  await expect(page.getByTestId('ca-app-ref')).toHaveText(
    `${BUN_MODULE}:${BUN_APP}`
  );

  // Build the static site from the app admin page.
  await page.goto(`${BASE}/containerapps/app/${BUN_MODULE}/${BUN_APP}`);
  await expect(page.getByTestId('ca-title')).toHaveText(BUN_APP);
  await page.getByTestId('ca-script-build').click();
  await waitForCommand(page, BUN_MODULE, BUN_APP, 'build', 'exited');
  const afterBuild = await appSnapshot(page, BUN_MODULE, BUN_APP);
  expect(
    afterBuild.commands.find((c) => c.name === 'build').exit_code
  ).toBe(0);

  await page.getByTestId('ca-refresh').click();
  await expect(page.getByTestId('ca-built')).toHaveText('Built');
  await expect(page.getByTestId('ca-dev-mode')).toBeEnabled();

  // Serve the built files from the dev runtime and check the page.
  await page.getByTestId('ca-dev-mode').click();
  await expect(page.getByTestId('ca-status')).toHaveText('dev running', {
    timeout: 60_000,
  });
  const devSnapshot = await appSnapshot(page, BUN_MODULE, BUN_APP);
  await page.goto(`${BASE}${devSnapshot.dev_url}/`);
  await expect(
    page.getByRole('heading', { name: 'Container App' })
  ).toBeVisible();
  await expect(page.getByText('Edit src/main.ts')).toBeVisible();

  // Stop the dev runtime and remove the module.
  await page.goto(`${BASE}/containerapps/app/${BUN_MODULE}/${BUN_APP}`);
  await expect(page.getByTestId('ca-title')).toHaveText(BUN_APP);
  await page.getByTestId('ca-stop-dev').click();
  await expect(page.getByTestId('ca-status')).toHaveText('stopped', {
    timeout: 60_000,
  });

  await deleteModule(page, BUN_MODULE);
});
