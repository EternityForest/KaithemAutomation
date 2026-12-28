import { test, expect } from '@playwright/test';
import type { Page } from '@playwright/test';
import { sleep, login, makeModule, deleteModule } from './util';

// Mixer E2E for the Rust engine + Lit UI.
// Signal flow is driven by the built-in test-tone effect (the old
// "ding" test tone does not exist in the new backend).

async function delay(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function faderInput(page: Page, channel: string) {
  return page
    .getByTestId(`channel-box-${channel}`)
    .getByTestId('channel-fader')
    .locator('input[type="range"]');
}

async function setFader(
  page: Page,
  channel: string,
  value: string,
) {
  await faderInput(page, channel).fill(value);
  await sleep(300);
}

async function addEffectBySearch(
  page: Page,
  channel: string,
  search: string,
  buttonText: string,
) {
  await page.getByTestId(`channel-box-${channel}`).getByTestId('show-effects-menu').click();
  const menu = page.getByTestId('effects-menu');
  await menu.getByPlaceholder('Search effects…').fill(search);
  await menu.getByRole('button', { name: new RegExp(buttonText) }).first().click();
  await expect(
    page.getByTestId(`channel-box-${channel}`).getByTestId('channel-status'),
  ).toContainText('running', { timeout: 35_000 });
}

async function routeChannelInput(
  page: Page,
  channel: string,
  portLabel: string,
) {
  await page.getByTestId(`channel-box-${channel}`).getByTestId('channel-input').click();
  const pop = page.locator('.mixer-routing-popover');
  await expect(pop).toBeVisible();
  await pop.getByText(portLabel, { exact: true }).click();
  await pop.getByRole('button', { name: 'Apply' }).click();
  await sleep(500);
}

async function levelText(
  page: Page,
  channel: string,
): Promise<string> {
  return (
    (await page
      .getByTestId(`channel-box-${channel}`)
      .getByTestId('channel-level-value')
      .textContent()) ?? ''
  );
}

test('test', async ({ page }) => {
  test.setTimeout(600_000);
  await page.setDefaultTimeout(100_000);
  await page.setDefaultNavigationTimeout(100_000);

  await login(page);

  await makeModule(page, 'mxer');
  await page.getByTestId('add-resource-button').click();
  await page.getByTestId('add-mixing_board').click();
  await page.getByLabel('Resource Name').click();
  await page.getByLabel('Resource Name').fill('mxr');
  await page.getByRole('button', { name: 'Submit' }).click();
  await page.getByRole('link', { name: '󰀻 Apps' }).click();
  await page.getByRole('link', { name: 'mxr' }).click();

  // --- channel 1 with test tone -------------------------------------------
  await page.getByTestId('new-channel-name').fill('testchannel');
  await page.getByTestId('add-stereo-channel').click();
  await expect(
    page.getByTestId('channel-box-testchannel').getByTestId('channel-status'),
  ).toContainText('running', { timeout: 35_000 });

  await addEffectBySearch(page, 'testchannel', 'Test Tone', 'Test Tone');
  await expect(
    page.getByTestId('channel-box-testchannel').getByText('Test Tone'),
  ).toBeVisible();

  await setFader(page, 'testchannel', '-14.5');

  // --- channel 2 ------------------------------------------------------------
  await page.getByTestId('new-channel-name').fill('testchannel2');
  await page.getByTestId('add-stereo-channel').click();
  await expect(
    page.getByTestId('channel-box-testchannel2').getByTestId('channel-status'),
  ).toContainText('running', { timeout: 35_000 });
  await setFader(page, 'testchannel2', '-8.5');

  // Route ch2 input <- ch1 output; test tone should appear on ch2 meter.
  await routeChannelInput(page, 'testchannel2', 'mxr:testchannel_out:0');
  await expect(async () => {
    expect(await levelText(page, 'testchannel2')).not.toContain('−∞');
    expect(await levelText(page, 'testchannel2')).toContain('dB');
  }).toPass({ intervals: [1000, 2000, 10_000], timeout: 60_000 });

  // Disconnect ch2 input; tone should stop.
  await routeChannelInput(page, 'testchannel2', '(none)');
  await sleep(1000);
  await expect(async () => {
    expect(await levelText(page, 'testchannel2')).toContain('−∞');
  }).toPass({ intervals: [1000, 2000], timeout: 30_000 });

  // --- add zita reverb to ch1, set a param, persists -------------------------
  await addEffectBySearch(page, 'testchannel', 'Zita', 'Zita Reverb');
  await page
    .getByTestId('param-row-t60dc_s')
    .locator('input[type="range"]')
    .fill('0.8');
  await sleep(600);

  await page.getByRole('link', { name: '󰀻 Apps' }).click();
  await page.getByRole('link', { name: 'mxr' }).click();
  await expect(
    page.getByTestId('channel-box-testchannel').getByText('Zita Reverb'),
  ).toBeVisible();

  // Delete the reverb (first delete-effect-button in ch1 is the reverb's?
  // Effects render in chain order: fader is in template? Our chain starts
  // with testtone added after default fader. Find by row proximity:
  // delete via the effect box containing "Zita Reverb".
  const zitaBox = page
    .getByTestId('channel-box-testchannel')
    .locator('.mixer-effect', { hasText: 'Zita Reverb' });
  await zitaBox.getByTestId('delete-effect-button').click();
  await sleep(800);
  await expect(
    page.getByTestId('channel-box-testchannel').getByText('Zita Reverb'),
  ).toBeHidden();
  await expect(
    page.getByTestId('channel-box-testchannel').getByTestId('channel-status'),
  ).toContainText('running', { timeout: 35_000 });

  // --- delete + remake channel 2 ---------------------------------------------
  await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('delete-button')
    .click();
  await expect(page.getByTestId('channel-box-testchannel2')).toBeHidden();
  await sleep(1000);

  await page.getByTestId('new-channel-name').fill('testchannel2');
  await page.getByTestId('add-stereo-channel').click();
  await expect(
    page.getByTestId('channel-box-testchannel2').getByTestId('channel-status'),
  ).toContainText('running', { timeout: 35_000 });

  // --- presets: save / load / delete ------------------------------------------
  await page.getByTestId('new-preset-name').fill('default2');
  await page.getByTestId('save-preset-button').click();
  await sleep(800);
  await expect(
    page.getByTestId('preset-select').locator('option', { hasText: 'default2' }),
  ).toBeVisible();

  // Change something, then load default2 back.
  await setFader(page, 'testchannel', '0');
  await page.getByTestId('preset-select').selectOption('default2');
  await sleep(1500);
  await expect(
    page.getByTestId('channel-box-testchannel').getByTestId('channel-status'),
  ).toContainText('running', { timeout: 35_000 });

  await page.getByTestId('delete-preset-button').click();
  await sleep(800);
  await expect(
    page.getByTestId('preset-select').locator('option', { hasText: 'default2' }),
  ).toHaveCount(0);

  // --- status page: JACK ports -------------------------------------------------
  await page.getByRole('button', { name: 'Status' }).click();
  await expect(
    page.getByRole('cell', { name: /testchannel_in:/ }).first(),
  ).toBeVisible();
  await expect(
    page.getByRole('cell', { name: /testchannel_out:/ }).first(),
  ).toBeVisible();
  await expect(
    page.getByRole('cell', { name: /testchannel2_in:/ }).first(),
  ).toBeVisible();

  // --- board delete + recreate: no leftover ports -------------------------------
  await page.getByRole('link', { name: '󱒕 Modules' }).click();
  await delay(400);
  await page.getByRole('link', { name: 'mxer' }).click();
  await delay(400);
  await page.getByTestId('delete-resource-button').click();
  await delay(400);
  await page.getByRole('button', { name: 'Submit' }).click();
  await delay(400);

  await page.goto('http://localhost:8002/');
  await delay(200);
  await page.getByRole('link', { name: '󱒕 Modules' }).click();
  await delay(200);
  await page.getByRole('link', { name: 'mxer' }).click();
  await delay(200);
  await page.getByTestId('add-resource-button').click();
  await delay(200);
  await page.getByTestId('add-mixing_board').click();
  await page.getByLabel('Resource Name').click();
  await page.getByLabel('Resource Name').fill('mixer2');
  await delay(200);
  await page.getByRole('button', { name: 'Submit' }).click();
  await delay(200);
  await page.getByRole('link', { name: '󰀻 Apps' }).click();
  await sleep(300);
  await expect(page.getByRole('link', { name: 'mxr' })).toBeHidden();
  await page.getByRole('link', { name: 'mixer2' }).click();

  await expect(
    page.getByRole('cell', { name: /testchannel_out:/ }),
  ).toBeHidden();

  // --- param editing + ordering on a fresh mono channel -------------------------
  await page.getByTestId('new-channel-name').click();
  await page.getByTestId('new-channel-name').fill('ch1');
  await page.getByTestId('add-mono-channel').click();
  await expect(
    page.getByTestId('channel-box-ch1').getByTestId('channel-status'),
  ).toContainText('running', { timeout: 35_000 });

  await addEffectBySearch(page, 'ch1', 'Parametric', '3-Band Parametric EQ');
  await expect(
    page.getByTestId('channel-box-ch1').getByText('3-Band Parametric EQ'),
  ).toBeVisible();
  await expect(
    page.getByTestId('channel-box-ch1').getByText('Fader'),
  ).toBeVisible();

  // Chain order: default fader first, EQ added after -> move EQ up.
  const chain = page.getByTestId('channel-box-ch1').getByTestId('effect-chain');
  await expect(chain.locator('.mixer-effect').first()).toContainText('Fader');
  await expect(chain.locator('.mixer-effect').last()).toContainText('3-Band Parametric EQ');

  await chain
    .locator('.mixer-effect', { hasText: '3-Band Parametric EQ' })
    .getByTestId('move-effect-up-button')
    .click();
  await sleep(800);
  await expect(chain.locator('.mixer-effect').first()).toContainText('3-Band Parametric EQ');
  await expect(chain.locator('.mixer-effect').last()).toContainText('Fader');

  // Set params: low_gain=5, mid_gain=3 (range inputs; fill sets value).
  await page
    .getByTestId('param-row-low_gain')
    .locator('input[type="range"]')
    .fill('5');
  await page
    .getByTestId('param-row-mid_gain')
    .locator('input[type="range"]')
    .fill('3');
  await sleep(800);

  // Reload page; params + order persist.
  await page.reload();
  await page.getByRole('link', { name: 'mixer2' }).click().catch(() => undefined);
  await expect(
    page.getByTestId('channel-box-ch1').getByText('3-Band Parametric EQ'),
  ).toBeVisible({ timeout: 35_000 });
  await expect(
    page.getByTestId('param-row-low_gain').getByTestId('param-value'),
  ).toContainText('5');
  await expect(
    page.getByTestId('param-row-mid_gain').getByTestId('param-value'),
  ).toContainText('3');
  await expect(
    page
      .getByTestId('channel-box-ch1')
      .getByTestId('effect-chain')
      .locator('.mixer-effect')
      .first(),
  ).toContainText('3-Band Parametric EQ');

  await deleteModule(page, 'mxer');
});
