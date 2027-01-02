import { test, expect } from '@playwright/test';
import {
  login,
  logout,
  makeModule,
  deleteModule,
  sleep,
  waitForTasks,
} from './util';

async function delay(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

test('test', async ({ page }) => {
  test.setTimeout(2_400_000);
  await page.setDefaultTimeout(20_000);

  await login(page);

  await makeModule(page, 'testcue');

  await page.getByTestId('add-resource-button').click();

  await page.getByTestId('add-chandler_board').click();
  await page.getByLabel('Resource Name').click();
  await page.getByLabel('Resource Name').fill('testcue');
  await page.getByRole('button', { name: 'Submit' }).click();

  await page.getByRole('link', { name: '󱒕 Modules' }).click();
  await page.getByRole('link', { name: 'testcue' }).click();
  await page.getByRole('link', { name: '󰏬 Edit' }).click();

  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept('tst').catch(() => {});
  });
  await page.getByTestId('add-group-button').click();

  await sleep(250);
  await waitForTasks(page);

  await page.getByRole('button', { name: 'tst' }).click();
  await page.getByTestId('cue-media-dialog-button').click();

  await waitForTasks(page);

  await expect(page.getByTestId('media-commands-empty')).toBeVisible();

  const browser = page.getByTestId('media-browser-container');
  const openFolder = async (...names: string[]) => {
    for (const name of ['<TOP DIRECTORY>', 'Builtin', ...names]) {
      await browser.getByText(name, { exact: true }).click();
    }
  };
  const fileRow = (name: string) =>
    browser.locator('tr').filter({ hasText: name });

  await expect(page.getByLabel('Length after all media ends')).not.toBeChecked();
  await page.getByLabel('Length after all media ends').check();
  await waitForTasks(page);

  await openFolder('img/', '16x9/');
  await fileRow('apples-display.avif')
    .getByRole('button', { name: 'Set Label' })
    .click();
  await waitForTasks(page);

  const commands = page.getByTestId('media-command-row');

  await openFolder('sounds/');
  await fileRow('tang.opus')
    .getByRole('button', { name: 'Add play', exact: true })
    .click();
  await expect(commands).toHaveCount(1);

  await fileRow('320181__dland__hint.opus')
    .getByRole('button', { name: 'Add play (screen)' })
    .click();
  await expect(commands).toHaveCount(2);

  // Every optional parameter of the first play command
  const fields: [string, string][] = [
    ['Offset', '0.5'],
    ['Channel', 'music'],
    ['Output', 'web:'],
    ['Crossfade', '0.7'],
    ['Volume', '0.8'],
    ['Start position', '1'],
    ['Speed', '1.2'],
    ['Wind up', '0.1'],
    ['Wind down', '0.3'],
    ['Loops', '8'],
  ];
  const editor = page.getByTestId('media-command-popover').first();

  await commands.first().getByTestId('edit-media-command').click();
  for (const [label, value] of fields) {
    await editor.getByLabel(new RegExp(`^\\s*${label}`)).fill(value);
    await editor.getByLabel(new RegExp(`^\\s*${label}`)).blur();
    await waitForTasks(page);
  }
  await editor.getByRole('button', { name: 'Close' }).click();

  const checkCue = async () => {
    await expect(page.getByTestId('cue-label-image-control')).toHaveValue(
      'img/16x9/apples-display.avif'
    );
    await expect(page.getByLabel('Length after all media ends')).toBeChecked();

    await expect(commands).toHaveCount(2);
    await expect(commands.nth(1)).toContainText('320181__dland__hint.opus');
    await expect(commands.nth(1)).toContainText('screen:');

    await commands.first().getByTestId('edit-media-command').click();
    // Relative, so the show still works on another computer
    await expect(editor.getByLabel('File or URL')).toHaveValue(
      'sounds/tang.opus'
    );
    for (const [label, value] of fields) {
      await expect(editor.getByLabel(new RegExp(`^\\s*${label}`))).toHaveValue(value);
    }
    await editor.getByRole('button', { name: 'Close' }).click();
  };

  await checkCue();

  await page.getByTestId('close-cue-media').click();
  await page.getByTestId('close-group').click();

  await waitForTasks(page);
  await sleep(250);

  // Check that it all comes back from the server
  await page.getByRole('link', { name: '󱒕 Modules' }).click();
  await page.getByRole('link', { name: 'testcue' }).click();
  await page.getByRole('link', { name: '󰏬 Edit' }).click();
  await page.getByRole('button', { name: 'tst' }).click();
  await page.getByTestId('cue-media-dialog-button').click();
  await waitForTasks(page);
  await checkCue();

  // Removing one command leaves the other alone
  await commands.first().getByTestId('edit-media-command').click();
  await editor.getByTestId('delete-media-command').click();
  await expect(commands).toHaveCount(1);
  await expect(commands.first()).toContainText('320181__dland__hint.opus');

  await page.getByTestId('close-cue-media').click();
  await page.getByTestId('close-group').click();

  await delay(100);
  await deleteModule(page, 'testcue');
  await logout(page);
});
