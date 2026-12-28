// End-to-end test for the CorePluginVoiceAgent voice_agent resource.
//
// It covers three things the feature has to get right:
//   1. Every parameter can be created and edited through the web UI.
//   2. The values are persisted to the resource YAML on disk.
//   3. The recognizer really works: the Kokoro sample is played with mpv
//      and the Moonshine engine's JACK client (auto-reconnect keeps it
//      connected to the mpv port) produces the expected words.
//
// The test shell (the Playwright container) has no JACK access, so it
// drives the server through the stable /api/exec/python endpoint: that
// runs inside the Kaithem process, where it can inspect JACK ports and
// spawn mpv.

import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';

import { BASE, deleteModule, login, makeModule } from './util';

const MODULE = 'TestVoiceAgent';
const RESOURCE = 'agent1';

// Where testing_server.py keeps the resource YAML.
const DATA_PATH = `/dev/shm/kaithem_test_env/modules/data/${MODULE}/${RESOURCE}.yaml`;
// A transcript recorder the exec code attaches to the runtime.
const EVENTS_PATH = '/dev/shm/kaithem_test_env/voice_events.jsonl';
// The recorder writes the mpv pid here so cleanup can reach it.
const MPV_PID_PATH = '/dev/shm/kaithem_test_env/voice_mpv.pid';

const CREATE_KEYWORDS = [
  { keyword: 'lights on', shortcut: 'test:lights-on' },
  { keyword: 'all off', shortcut: 'test:all-off' }
];

const CREATE_VALUES = {
  title: 'Test Voice Agent',
  moonshine_model: 'tiny-streaming',
  wake_phrase: 'hey test',
  wake_timeout: 7.5,
  agent_id: 'test:agent',
  output_tokens: 123,
  tts_model: 'kokoro-en-v0_19'
};

// The Kokoro sample says: "Friends fell out often because life was
// changing so fast. The easiest thing in the world was to lose touch
// with someone."  Moonshine streaming may segment it into several final
// utterances, so the test accepts the distinctive fragments in any order.
const EXPECTED_FRAGMENTS = [
  'friends fell out often',
  'life was changing so fast',
  'easiest thing in the world',
  'to lose touch with someone'
];

/** POST Python to the stable exec endpoint and return its `result`. */
async function exec(page: Page, code: string): Promise<any> {
  const response = await page.request.post(`${BASE}/api/exec/python`, {
    data: { code }
  });
  const body = await response.json();
  if (response.status() !== 200) {
    throw new Error(
      `exec failed (${response.status()}): ${body.traceback ?? JSON.stringify(body)}`
    );
  }
  return body.result;
}

/** Read the voice agent's persisted `data` dict from its YAML file. */
async function readData(page: Page): Promise<Record<string, any>> {
  return await exec(
    page,
    `
import yaml
with open(${JSON.stringify(DATA_PATH)}) as f:
    result = yaml.safe_load(f)["data"]
`
  );
}

/**
 * Set the JSONEditor that the schema dialog uses for `keywords`.
 *
 * The dialog serializes the editor into the hidden input on submit, so
 * the value has to go through the editor rather than the input.
 */
async function setKeywords(page: Page, keywords: unknown): Promise<void> {
  await page.waitForFunction(() => {
    const editor = (globalThis as any).editor;
    return editor && typeof editor.setValue === 'function';
  });
  await page.evaluate(async value => {
    const editor = (globalThis as any).editor;
    await editor.promise;
    // Let the dialog's own default-value write finish first.
    await new Promise(resolve => setTimeout(resolve, 100));
    editor.setValue(value);
  }, keywords);
}

async function submitDialog(page: Page): Promise<void> {
  await page.getByRole('button', { name: 'Submit' }).click();
}

/** Find the JACK default input device name (for TTS output) via exec. */
async function findJackInput(page: Page): Promise<string> {
  return await exec(
    page,
    `
import sounddevice as sd

hostapis = sd.query_hostapis()
jack = next(h for h in hostapis if "jack" in h["name"].lower())
devices = sd.query_devices()
index = jack["default_input_device"]
if index < 0:
    index = next(
        d["index"] for d in devices
        if d["hostapi"] == jack["index"] and d["max_input_channels"] > 0
    )
result = devices[index]["name"]
`
  );
}

/**
 * Attach a transcript recorder, start looping the sample with mpv, and
 * wait until the Moonshine engine's JACK client is connected to it.
 *
 * No manual jack_connect: the engine was configured with jack_input
 * "kmvoice:out_0" and its reconnect loop hooks mpv up as soon as the
 * port appears.
 */
async function playSample(page: Page): Promise<number> {
  return await exec(
    page,
    `
import json
import os
import subprocess
import time

from kaithem.src.plugins import CorePluginVoiceAgent as voice

runtime = voice._get_runtime(${JSON.stringify(MODULE)}, ${JSON.stringify(RESOURCE)})
if runtime is None:
    raise RuntimeError("voice agent runtime is not loaded")

# Record every transcript the runtime produces so the test can assert
# on it without depending on WebSocket timing.
events_path = ${JSON.stringify(EVENTS_PATH)}
with open(events_path, "w"):
    pass


def _record(event):
    if event.get("type") == "transcript":
        with open(events_path, "a") as f:
            f.write(json.dumps(event) + "\\n")


runtime.add_listener(_record)


candidates = [
    os.path.join(os.getcwd(), "playwright/resources/sample_speech_kokoro.opus"),
    "/workspace/KaithemAutomation/playwright/resources/sample_speech_kokoro.opus",
]
sample = next((path for path in candidates if os.path.exists(path)), None)
if sample is None:
    raise RuntimeError("sample_speech_kokoro.opus not found")

jack_name = "kmvoice"
mpv = subprocess.Popen(
    [
        "mpv", "--no-video", "--really-quiet", "--ao=jack",
        "--jack-connect=no", "--jack-name=" + jack_name,
        "--jack-port=out", "--loop-file=inf", sample,
    ]
)
with open(${JSON.stringify(MPV_PID_PATH)}, "w") as f:
    f.write(str(mpv.pid))


def _connections():
    # jack_lsp -c indents the destinations under each source port line.
    return subprocess.run(
        ["jack_lsp", "-c"], capture_output=True, text=True
    ).stdout


def _engine_connected_to(source):
    # True once jack_lsp -c shows kaithem-voice:input as a destination
    # of the mpv source port.
    current = None
    for line in _connections().splitlines():
        if line and not line[0].isspace():
            current = line.strip()
        elif current == source and "kaithem-voice" in line:
            return True
    return False


mpv_port = jack_name + ":out_0"
connected = False
ports = ""
for _ in range(300):
    ports = _connections()
    if mpv_port in ports and _engine_connected_to(mpv_port):
        connected = True
        break
    time.sleep(0.1)
if not connected:
    mpv.terminate()
    raise RuntimeError(
        "Moonshine engine never connected to " + mpv_port + ": " + ports
    )

result = mpv.pid
`
  );
}

/** Stop the mpv started by playSample, if it is still running. */
async function stopSample(page: Page): Promise<void> {
  await exec(
    page,
    `
import os
import signal

path = ${JSON.stringify(MPV_PID_PATH)}
if os.path.exists(path):
    try:
        os.kill(int(open(path).read()), signal.SIGTERM)
    except ProcessLookupError:
        pass
result = True
`
  );
}

/** The combined transcript text recorded during the recognition step. */
async function transcriptText(page: Page): Promise<string> {
  return await exec(
    page,
    `
import json
import os

path = ${JSON.stringify(EVENTS_PATH)}
text = []
if os.path.exists(path):
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                text.append(json.loads(line).get("text", ""))
result = " ".join(text).lower()
`
  );
}

/**
 * Remove the module if a previous failed run left it behind.
 *
 * `makeModule` also tries to do this through the UI, but a stuck module
 * can survive that (e.g. the module list has not rendered yet), so a
 * direct in-process delete keeps repeated local runs reliable.
 */
async function resetModule(page: Page): Promise<void> {
  await exec(
    page,
    `
from kaithem.src import modules, modules_state

name = ${JSON.stringify(MODULE)}
if name in modules_state.ActiveModules:
    modules.rmModule(name, "playwright voice agent test reset")
result = True
`
  );
}

test.describe('voice agent', () => {
  let mpvPid: number | undefined;

  test.afterEach(async ({ page }) => {
    if (mpvPid !== undefined) {
      await stopSample(page);
      mpvPid = undefined;
    }
  });

  test('create, edit, persist, and recognize', async ({ page }) => {
    test.setTimeout(240_000);

    await login(page);
    await resetModule(page);
    await makeModule(page, MODULE);

    const jackDevice = await findJackInput(page);
    expect(jackDevice).toBeTruthy();

    // The engine auto-connects to this JACK source port. It does not
    // exist yet (mpv has not started); the reconnect loop picks it up.
    const jackInput = 'kmvoice:out_0';

    // -- Create through the schema dialog ------------------------------
    await page.goto(`${BASE}/modules/module/${MODULE}`);
    await page.getByTestId('add-resource-button').click();
    await page.getByTestId('add-voice_agent').click();

    await page.getByLabel('Resource Name').fill(RESOURCE);
    await page.getByLabel('Display Name').fill(CREATE_VALUES.title);
    await page.getByLabel('JACK Audio Source').fill(jackInput);
    await page.getByLabel('Moonshine Model').selectOption(
      CREATE_VALUES.moonshine_model
    );
    await page.getByLabel('Wake Phrase').fill(CREATE_VALUES.wake_phrase);
    await page
      .getByLabel('Session Timeout (seconds)')
      .fill(String(CREATE_VALUES.wake_timeout));
    await page.getByLabel('AI Agent ID').fill(CREATE_VALUES.agent_id);
    await page
      .getByLabel('Max Output Tokens')
      .fill(String(CREATE_VALUES.output_tokens));
    await page.getByLabel('TTS Model').fill(CREATE_VALUES.tts_model);
    await page.getByLabel('TTS Output Device').fill(jackDevice);
    await setKeywords(page, CREATE_KEYWORDS);
    await submitDialog(page);

    await expect(page).toHaveURL(
      new RegExp(`/modules/module/${MODULE}/resource/${RESOURCE}$`)
    );

    // -- Persisted exactly as submitted -------------------------------
    expect(await readData(page)).toEqual({
      ...CREATE_VALUES,
      jack_input: jackInput,
      tts_device: jackDevice,
      keywords: CREATE_KEYWORDS
    });

    // -- The live console reflects the saved settings -----------------
    await page.goto(`${BASE}/voice-agent/${MODULE}/${RESOURCE}`);
    await expect(
      page.locator('.va-pill', { hasText: 'Connected' })
    ).toBeVisible({ timeout: 30_000 });
    await expect(page.locator('.va-title')).toHaveText(CREATE_VALUES.title);
    await expect(page.locator('#va-device')).toHaveValue(jackInput);
    await expect(page.locator('#va-backend')).toHaveValue(
      CREATE_VALUES.moonshine_model
    );
    await expect(page.locator('#va-wake')).toHaveValue(
      CREATE_VALUES.wake_phrase
    );
    await expect(page.locator('#va-timeout')).toHaveValue(
      String(CREATE_VALUES.wake_timeout)
    );
    await expect(page.locator('#va-agent')).toHaveValue(
      CREATE_VALUES.agent_id
    );
    await expect(page.locator('#va-tokens')).toHaveValue(
      String(CREATE_VALUES.output_tokens)
    );
    await expect(page.locator('#va-tts-model')).toHaveValue(
      CREATE_VALUES.tts_model
    );
    await expect(page.locator('#va-tts-device')).toHaveValue(jackDevice);
    await expect(page.locator('.va-keywords .va-keyword-row')).toHaveCount(2);

    // -- Recognition: play the Kokoro sample into the JACK port -------
    mpvPid = await playSample(page);

    // The UI shows the live transcript...
    await expect(page.locator('.va-log')).toContainText(
      /friends fell out often/i,
      { timeout: 120_000 }
    );

    // ...and the same words were recognized by the runtime.
    await expect
      .poll(
        async () => {
          const text = await transcriptText(page);
          return EXPECTED_FRAGMENTS.every(fragment =>
            text.includes(fragment)
          );
        },
        { timeout: 120_000, intervals: [500, 1000, 2000] }
      )
      .toBe(true);

    await stopSample(page);
    mpvPid = undefined;

    // -- Edit through the live console ---------------------------------
    await page.locator('#va-wake').fill('hey console');
    await page.locator('#va-timeout').fill('6');
    await page.locator('#va-agent').fill('console:agent');
    await page.locator('#va-tokens').fill('77');
    await page
      .locator('#va-tts-model')
      .selectOption('kokoro-multi-lang-v1_0');
    await page.locator('#va-tts-device').fill('Console Output');

    const keywordRows = page.locator('.va-keywords .va-keyword-row');
    await keywordRows.nth(0).getByPlaceholder('Phrase').fill('console on');
    await keywordRows
      .nth(0)
      .getByPlaceholder('Shortcut code')
      .fill('test:console-on');
    await keywordRows.nth(1).getByRole('button', { name: 'Remove' }).click();

    await page.getByRole('button', { name: 'Save' }).click();
    await expect(page.locator('.va-notice')).toHaveText('Settings saved.');

    expect(await readData(page)).toEqual({
      title: CREATE_VALUES.title,
      jack_input: jackInput,
      moonshine_model: CREATE_VALUES.moonshine_model,
      wake_phrase: 'hey console',
      wake_timeout: 6,
      agent_id: 'console:agent',
      output_tokens: 77,
      tts_model: 'kokoro-multi-lang-v1_0',
      tts_device: 'Console Output',
      keywords: [{ keyword: 'console on', shortcut: 'test:console-on' }]
    });

    // -- Edit every parameter through the resource page ---------------
    // Change the values and clear some, to prove empties persist.
    await page.goto(`${BASE}/modules/module/${MODULE}/resource/${RESOURCE}`);
    await page.getByLabel('Display Name').fill('Edited Agent');
    await page.getByLabel('JACK Audio Source').fill('');
    await page.getByLabel('Wake Phrase').fill('');
    await page.getByLabel('Session Timeout (seconds)').fill('2.5');
    await page.getByLabel('AI Agent ID').fill('');
    await page.getByLabel('Max Output Tokens').fill('42');
    await page.getByLabel('TTS Model').fill('');
    await page.getByLabel('TTS Output Device').fill('');
    await setKeywords(page, []);
    await submitDialog(page);

    expect(await readData(page)).toEqual({
      title: 'Edited Agent',
      jack_input: '',
      moonshine_model: CREATE_VALUES.moonshine_model,
      wake_phrase: '',
      wake_timeout: 2.5,
      agent_id: '',
      output_tokens: 42,
      tts_model: '',
      tts_device: '',
      keywords: []
    });

    // -- Reopen the console and confirm it picked up the edit ---------
    await page.goto(`${BASE}/voice-agent/${MODULE}/${RESOURCE}`);
    await expect(
      page.locator('.va-pill', { hasText: 'Connected' })
    ).toBeVisible({ timeout: 30_000 });
    await expect(page.locator('.va-title')).toHaveText('Edited Agent');
    await expect(page.locator('#va-device')).toHaveValue('');
    await expect(page.locator('#va-wake')).toHaveValue('');
    await expect(page.locator('#va-timeout')).toHaveValue('2.5');
    await expect(page.locator('#va-agent')).toHaveValue('');
    await expect(page.locator('#va-tokens')).toHaveValue('42');
    await expect(page.locator('#va-tts-device')).toHaveValue('');
    await expect(page.getByText('No keywords yet.')).toBeVisible();

    await deleteModule(page, MODULE);
  });
});
