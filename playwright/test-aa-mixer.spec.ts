import { test, expect, defineConfig } from '@playwright/test';
import { sleep, login, makeModule, deleteModule } from './util';

export default defineConfig({
  expect: {
    timeout: 15_000,
  },
});

async function delay(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms));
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
  await page.getByTestId('new-channel-name').fill('testchannel');

  await page.getByTestId('add-stereo-channel').click();

  await expect(
    page.getByTestId('channel-box-testchannel').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  await page
    .getByTestId('channel-box-testchannel')
    .getByTestId('channel-fader')
    .fill('-14.5');
  await sleep(100);

  // Make new channel, turn it up
  await page.getByTestId('new-channel-name').fill('testchannel2');
  await page.getByTestId('add-stereo-channel').click();
  // Give it extra loading time

  await expect(
    page.getByTestId('channel-box-testchannel2').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('channel-fader')
    .fill('-8.5');
  await sleep(100);

  await page.getByTestId('channel-box-testchannel2').getByText('Setup').click();

  // Set second channel inut to first channel output
  await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('channel-input')
    .fill('testchannel_out');

  await expect(async () => {
    // Ding channel 1, expect there to be sound in the meter for channel 2
    await page
      .getByTestId('channel-box-testchannel')
      .getByTestId('ding-button')
      .click();
    await sleep(300);
    await expect(
      page.getByTestId('channel-box-testchannel2').locator('footer')
    ).not.toContainText('-99db');
  }).toPass({
    intervals: [1000, 2000, 10_000],
    timeout: 60_000,
  });

  // Now expect it to eventually go back to -99db
  await expect(
    page.getByTestId('channel-box-testchannel2').locator('footer')
  ).toContainText('-99db');

  // Set second channel input to nothing
  await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('channel-input')
    .fill('');

  await page
    .getByTestId('channel-box-testchannel')
    .getByTestId('ding-button')
    .click();

  // expect there to be no sound because we disconnected the input
  await sleep(200);

  let level = await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('channel-level-value');
  await expect(level).toContainText('-99db');

  await sleep(500);

  level = await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('channel-level-value');
  await expect(level).toContainText('-99db');

  // Now try it in reverse, set the output of channel 1 to channel 2
  await page.getByTestId('channel-box-testchannel').getByText('Setup').click();

  await page
    .getByTestId('channel-box-testchannel')
    .getByTestId('channel-output')
    .click();

  await page
    .getByTestId('channel-box-testchannel')
    .getByTestId('channel-output')
    .fill('testchannel2_in');

  await expect(async () => {
    await page
      .getByTestId('channel-box-testchannel')
      .getByTestId('ding-button')
      .click();

    await expect(
      page.getByTestId('channel-box-testchannel2').locator('footer')
    ).not.toContainText('-99db');
  }).toPass({
    intervals: [1000, 2000, 10_000],
    timeout: 60_000,
  });

  // Now add a reverb to channel 1
  await page.getByTestId('show-effects-menu').click();
  await page
    .getByTestId('channel-box-testchannel')
    .getByTestId('add-effect-plateReverb')
    .click();

  // Make it not just see the already running previous one and
  // think the new iteration with the reverb has loaded.
  await sleep(500);

  // Give it extra loading time
  await expect(
    page.getByTestId('channel-box-testchannel').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  // Expand that effect
  await page
    .getByTestId('channel-box-testchannel')
    .getByTestId('effect-box-plateReverb')
    .getByText('Plate Reverb')
    .click();

  // Set it to full blend
  await page.getByTestId('param-row-blend').getByRole('slider').fill('1');

  // Actually let it send!
  await sleep(4000);

  // Leave the page and make sure it's still there
  await page.getByRole('link', { name: '󰀻 Apps' }).click();
  await page.getByRole('link', { name: 'mxr' }).click();
  await page.getByTestId('channel-box-testchannel').getByText('Setup').click();
  await expect(
    page.getByTestId('param-row-blend').getByTestId('param-value')
  ).toHaveText('1');

  await expect(async () => {
    await page
      .getByTestId('channel-box-testchannel')
      .getByTestId('ding-button')
      .click();

    await sleep(200);
    level = await page
      .getByTestId('channel-box-testchannel2')
      .getByTestId('channel-level-value');
    await expect(level).not.toContainText('-99db');
  }).toPass({
    intervals: [1000, 2000, 10_000],
    timeout: 60_000,
  });

  await expect(
    page
      .getByTestId('channel-box-testchannel')
      .getByTestId('effect-box-plateReverb')
      .getByText('Plate Reverb')
  ).toBeVisible();

  await page
    .getByTestId('channel-box-testchannel')
    .getByTestId('delete-effect-button')
    .click();

  // Give it extra loading time
  await expect(
    page.getByTestId('channel-box-testchannel').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  await expect(
    page
      .getByTestId('channel-box-testchannel')
      .getByTestId('effect-box-plateReverb')
      .getByText('Plate Reverb')
  ).toBeHidden();

  await expect(async () => {
    await page
      .getByTestId('channel-box-testchannel')
      .getByTestId('ding-button')
      .click();

    await sleep(500);

    level = await page
      .getByTestId('channel-box-testchannel2')
      .getByTestId('channel-level-value');
    await expect(level).not.toContainText('-99db');
  }).toPass({
    intervals: [1000, 2000, 10_000],
    timeout: 60_000,
  });

  // Ensure it actually stops
  await sleep(3000);

  level = await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('channel-level-value');
  await expect(level).toContainText('-99db');

  // Delete channel 2
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept().catch(() => {});
  });
  await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('delete-button')
    .click();

  await expect(page.getByTestId('channel-box-testchannel2')).toBeHidden();

  // Let backend stuff fully finish because audio stuff can be fussy
  await sleep(3000);

  // Remake it
  await page.getByTestId('new-channel-name').dblclick();
  await page.getByTestId('new-channel-name').fill('testchannel2');
  await page.getByTestId('add-stereo-channel').click();

  // Give it extra loading time
  await expect(
    page.getByTestId('channel-box-testchannel2').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  // Ensure it reconnects to channel 1
  await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('channel-fader')
    .fill('-5');

  // May take a while to reconnect
  await sleep(8000);

  await expect(async () => {
    await page
      .getByTestId('channel-box-testchannel')
      .getByTestId('ding-button')
      .click();

    await expect(
      page
        .getByTestId('channel-box-testchannel2')
        .getByTestId('channel-level-value')
    ).not.toContainText('-99db');
  }).toPass({
    intervals: [1000, 2000, 5000],
    timeout: 60_000,
  });

  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept().catch(() => {});
  });

  // Save a preset
  await page.getByRole('button', { name: 'Save' }).click();

  await page.getByPlaceholder('Preset name').click();
  await page.getByPlaceholder('Preset name').fill('default2');

  // save another!
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept().catch(() => {});
  });
  await page.getByRole('button', { name: 'Save' }).click();

  await page.getByRole('button', { name: 'Presets/Defaults' }).click();
  await expect(
    page.getByRole('cell', { name: 'default', exact: true })
  ).toBeVisible();
  await expect(page.getByRole('cell', { name: 'default2' })).toBeVisible();

  // Deletion
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept().catch(() => {});
  });
  await page
    .getByRole('row', { name: 'default2' })
    .getByRole('button', { name: 'Delete' })
    .click();

  await expect(page.getByRole('cell', { name: 'default2' })).toBeHidden();

  await page.getByRole('button', { name: 'Mixer (mxr)' }).click();

  // Delete channel
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept().catch(() => {});
  });
  await page
    .getByTestId('channel-box-testchannel')
    .getByTestId('delete-button')
    .click();

  // Expand details box if needed
  // Todo refactor this to a utility
  await sleep(300);

  if (
    !(await page
      .getByTestId('channel-box-testchannel2')
      .getByTestId('channel-output')
      .isVisible())
  ) {
    await page
      .getByTestId('channel-box-testchannel2')
      .getByText('Setup')
      .click();
  }

  await page.getByTestId('show-effects-menu').click();

  // Add noise gen
  await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('add-effect-audiotestsrc')
    .click();

  await expect(
    page.getByTestId('channel-box-testchannel2').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  await page.getByTestId('new-channel-name').fill('testchannel3');
  await page.getByTestId('add-stereo-channel').click();
  // There is a bug where if there's no output,
  // the noise gen doesn't show up in the level display

  // wait till running or else what we set may be overwritten by server update
  // ui race condition?
  await expect(
    page.getByTestId('channel-box-testchannel2').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  // Expand details box if needed
  if (
    !(await page
      .getByTestId('channel-box-testchannel2')
      .getByTestId('channel-output')
      .isVisible())
  ) {
    await page
      .getByTestId('channel-box-testchannel2')
      .getByText('Setup')
      .click();
  }

  await page
    .getByTestId('channel-box-testchannel2')
    .getByTestId('channel-output')
    .fill('testchannel3_in');

  // Click away so it saves
  await page.getByRole('heading', { name: 'testchannel2(2)' }).click();

  // The noise gen should show up but noise gens don't work
  // without connected auio output for some reason
  // await expect(
  //   page
  //     .getByTestId("channel-box-testchannel2")
  //     .getByTestId("channel-level-value")
  // ).not.toContainText("-99db", { timeout: 45_000 });

  await sleep(300);
  // Expand details box if needed
  if (
    !(await page
      .getByTestId('channel-box-testchannel2')
      .getByTestId('channel-output')
      .isVisible())
  ) {
    await page
      .getByTestId('channel-box-testchannel2')
      .getByText('Setup')
      .click();
  }

  await expect(
    page
      .getByTestId('channel-box-testchannel2')
      .getByTestId('effect-box-audiotestsrc')
      .getByText('Noise generator')
  ).toBeVisible();

  // Load preset
  await page.getByRole('button', { name: 'Presets/Defaults' }).click();
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept().catch(() => {});
  });
  await page.getByRole('button', { name: 'Load' }).first().click();
  await page.getByRole('button', { name: 'Mixer (mxr)' }).click();

  // Test channel 1 is back
  await expect(
    page.getByTestId('channel-box-testchannel').locator('header')
  ).toContainText('running', { timeout: 40_000 });
  // Noise gen is gone
  await expect(
    page
      .getByTestId('channel-box-testchannel2')
      .getByTestId('channel-level-value')
  ).toContainText('-99db');

  await page
    .getByTestId('channel-box-testchannel')
    .getByTestId('ding-button')
    .click();
  await expect(
    page
      .getByTestId('channel-box-testchannel2')
      .getByTestId('channel-level-value')
  ).toContainText('-99db');
  await page.getByRole('button', { name: 'Status' }).click();
  await expect(
    page.getByRole('cell', { name: 'testchannel_in:' }).first()
  ).toBeVisible();
  await expect(
    page.getByRole('cell', { name: 'testchannel2_in:' }).first()
  ).toBeVisible();
  await expect(
    page.getByRole('cell', { name: 'testchannel_out:' }).first()
  ).toBeVisible();
  await expect(
    page.getByRole('cell', { name: 'testchannel2_out:' }).first()
  ).toBeVisible();

  // Deleted stuff (stereo: both _out ports must be gone, not just one)
  await expect(
    page.getByRole('cell', { name: 'testchannel3_out:' })
  ).toHaveCount(0, { timeout: 20_000 });

  await page.getByRole('link', { name: '󱒕 Modules' }).click();

  // flakiness prevention?
  await delay(400);

  await page.getByRole('link', { name: 'mxer' }).click();
  await delay(400);

  await page.getByTestId('delete-resource-button').click();
  await delay(400);

  await page.getByRole('button', { name: 'Submit' }).click();

  // TODO: there's a bad file descriptor  in the hashing of the module here
  // but it still works
  await delay(200);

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

  // Old mixer should have disappeared from the apps page
  await expect(page.getByRole('link', { name: 'mxr' })).toBeHidden();
  await delay(200);

  await page.getByRole('link', { name: 'mixer2' }).click();

  await page.getByRole('button', { name: 'Presets/Defaults' }).click();
  await expect(page.getByRole('heading', { name: 'Presets' })).toBeVisible();

  // Should be no leftovers from the old mixer
  await expect(
    page.getByRole('cell', { name: 'testchannel_out:' })
  ).toBeHidden();
  await expect(
    page.getByRole('cell', { name: 'testchannel2_out:' })
  ).toBeHidden();
  await expect(
    page.getByRole('cell', { name: 'testchannel3_out:' })
  ).toBeHidden();
  await expect(
    page.getByRole('cell', { name: 'testchannel_in:' })
  ).toBeHidden();
  await expect(
    page.getByRole('cell', { name: 'testchannel2_in:' })
  ).toBeHidden();
  await expect(
    page.getByRole('cell', { name: 'testchannel2_in:' })
  ).toBeHidden();

  // Test of editing the params
  await page.getByRole('button', { name: 'Mixer (mixer2)' }).click();
  await page.getByTestId('new-channel-name').click();
  await page.getByTestId('new-channel-name').fill('ch1');
  await page.getByTestId('add-mono-channel').click();

  await expect(
    page.getByTestId('channel-box-ch1').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  await page.getByText('Setup').click();
  await page.getByTestId('show-effects-menu').click();
  await page.getByTestId('add-effect-3beq').click();
  await page.getByRole('button', { name: 'Hide' }).click();

  await expect(
    page.getByTestId('channel-box-ch1').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  await expect(
    page.getByTestId('effect-box-fader').getByText('Fader')
  ).toBeVisible();
  await expect(page.getByText('3 Band EQ')).toBeVisible();

  // Might need time to stabilize
  await sleep(500);
  await expect(
    page.getByTestId('effect-chain').locator('div').first()
  ).toContainText('Fader');
  await expect(
    page.getByTestId('effect-chain').locator('div').last()
  ).toContainText('3 Band EQ');

  // Move it up by one, confirm the ordering works
  await page
    .getByTestId('effect-box-3beq')
    .getByTestId('move-effect-up-button')
    .click();

  await sleep(500);

  await expect(
    page.getByTestId('effect-chain').locator('div').first()
  ).toContainText('3 Band EQ');
  await expect(
    page.getByTestId('effect-chain').locator('div').last()
  ).toContainText('Fader');

  await expect(
    page.getByTestId('channel-box-ch1').getByTestId('channel-status')
  ).toContainText('running', { timeout: 35_000 });

  await expect(page.getByText('3 Band EQ')).toBeVisible();
  await expect(
    page.getByTestId('effect-box-fader').getByText('Fader')
  ).toBeVisible();
  await page
    .getByTestId('effect-box-3beq')
    .getByTestId('effect-title-id')
    .click();

  await page.getByTestId('param-row-0:gain').getByRole('slider').fill('5');
  await page.getByTestId('param-row-1:gain').getByRole('slider').fill('3');
  await page.getByRole('checkbox').check();
  await delay(200);

  // Reload the page
  await page.getByRole('link', { name: '󰀻 Apps' }).click();
  await page
    .getByTestId('app-mxer_mixer2')
    .locator('div')
    .filter({ hasText: 'mixer2' })
    .first()
    .click();
  await delay(200);

  await page.getByRole('link', { name: 'mixer2' }).click();

  await page.getByText('Setup').click();
  await expect(page.getByText('3 Band EQ')).toBeVisible();

  await sleep(500);
  // Recheck ordering
  await expect(
    page.getByTestId('effect-chain').locator('div').first()
  ).toContainText('3 Band EQ');
  await expect(
    page.getByTestId('effect-chain').locator('div').last()
  ).toContainText('Fader');

  await expect(
    page.getByTestId('effect-box-fader').getByText('Fader')
  ).toBeVisible();
  await page.getByText('3 Band EQ').click();
  await expect(page.getByRole('checkbox')).toBeChecked();
  await expect(
    page.getByTestId('param-row-0:gain').getByRole('slider')
  ).toHaveValue('5');
  await expect(
    page.getByTestId('param-row-1:gain').getByRole('slider')
  ).toHaveValue('3');
  await expect(
    page.getByTestId('param-row-2:gain').getByRole('slider')
  ).toHaveValue('0');

  // The refresh button
  await page.getByRole('button', { name: '󰑐' }).click();
  await expect(page.getByTestId('channel-status')).toBeVisible();
  //await expect(page.locator('p').filter({ hasText: 'loading' })).toBeVisible();
  await expect(page.locator('p').filter({ hasText: 'running' })).toBeVisible({
    timeout: 20_000,
  });
  await delay(200);

  await deleteModule(page, 'mxer');
});
