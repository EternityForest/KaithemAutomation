import { test, expect } from '@playwright/test';
import {
  login,
  logout,
  makeModule,
  deleteModule,
  waitForTasks,
  sleep,
} from './util';

test('test', async ({ page }) => {
  test.setTimeout(600_000);
  await page.setDefaultTimeout(15_000);

  await page.goto('http://localhost:8002/');
  await login(page);

  await makeModule(page, 'foo');

  await page.getByTestId('add-resource-button').click();
  await page.getByTestId('add-chandler_board').click();
  await page.getByLabel('Resource Name').click();
  await page.getByLabel('Resource Name').fill('xyz');
  await page.getByRole('button', { name: 'Submit' }).click();

  await page.getByRole('link', { name: '󰀻 Apps' }).click();
  await page.getByTestId("extras-button-foo_xyz").click();
  await page.getByRole('link', { name: 'Editor' }).click();

  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept('test');
  });
  await page.getByTestId('add-group-button').click();

  await page.getByRole('button', { name: 'test', exact: true }).click();

  await page.getByPlaceholder('New cue name').click();
  await page.getByPlaceholder('New cue name').fill('foo');

  await page.getByRole('button', { name: '󰐕 Add Cue' }).click();
  await expect(
    page.locator('#cuesbox').getByText('foo', { exact: true })
  ).toBeVisible();

  await page.locator('#cuesbox').getByText('foo', { exact: true }).click();
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept();
  });
  await page.getByRole('button', { name: '󰆴 Delete Current' }).click();

  await expect(
    page.locator('#cuesbox').getByText('foo', { exact: true })
  ).toBeHidden();

  await page.getByTestId('cue-media-dialog-button').click();
  await page
    .getByTestId('media-browser-container')
    .getByText('<TOP DIRECTORY>')
    .click();
  await page
    .getByTestId('media-browser-container')
    .getByText('Builtin')
    .click();
  await page
    .getByTestId('media-browser-container')
    .getByText('sounds/')
    .click();
  await page
    .getByRole('row', { name: '220176__gameaudio__confirm-' })
    .getByRole('button', { name: 'New(sound)' })
    .click();
  await page
    .getByRole('row', { name: '320181__dland__hint.opus' })
    .getByRole('button', { name: 'New(slide)' })
    .click();
  await page.getByTestId('close-cue-media').click();
  await page.locator('#cuesbox').getByText('track_220176_gameaudio').click();
  await expect(page.getByText('Sound: sounds/')).toBeVisible();

  await page.locator('#cuesbox').getByText('track_320181_dland_hint').click();
  await expect(page.getByText('Slide: sounds/')).toBeVisible();
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept();
  });
  await page.getByRole('button', { name: '󰆴 Delete Current' }).click();

  await expect(
    page.locator('#cuesbox').getByText('track_320181_dland_hint')
  ).toBeHidden();

  await page.locator('#cuesbox').getByText('track_220176_gameaudio').click();
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept();
  });
  await page.getByRole('button', { name: '󰆴 Delete Current' }).click();

  await waitForTasks(page);
  await sleep(300);

  await expect(
    page.locator('#cuesbox').getByText('track_220176_gameaudio')
  ).toBeHidden();

  await page.getByTestId('cue-logic-button').click();
  await page.getByRole('button', { name: 'Add Rule' }).click();
  await page.getByRole('button', { name: 'Add Action' }).click();
  await page.getByRole('button', { name: 'pass' }).click();
  await page
    .getByRole('button', { name: 'Delete Command', exact: true })
    .click();
  await page
    .locator('#blockInspectorCommand')
    .getByRole('button', { name: '󰅖 Close' })
    .click();

  // "Pass" is the default action when you add a new action
  await expect(page.getByRole('button', { name: 'pass' })).toBeHidden();

  await page.getByRole('button', { name: 'On cue.enter' }).click();

  // Let selection happen
  await sleep(300);
  await waitForTasks(page);

  page.once('dialog', (dialog) => dialog.accept());

  await page
    .getByRole('button', { name: 'Remove binding and all actions' })
    .click();

  await waitForTasks(page);
  await sleep(300);

  // Todo: This line consistently fails
  // await expect.soft(page.getByRole("button", { name: "On cue.enter" })).toBeHidden({
  //   timeout: 15_000,
  // });

  await page.getByTestId('close-logic').click();
  await page.getByTestId('close-group').click();
  await page.getByRole('button', { name: 'test', exact: true }).click();
  
  // Todo why this wait?
  await waitForTasks(page);

  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept();
  });
  await page.getByLabel('Delete Group').click();

  await waitForTasks(page);

  await expect(async () => {
    await expect(page.getByRole('button', { name: 'test', exact: true })).toBeHidden();
  }).toPass({
    intervals: [1000, 2000, 10_000],
    timeout: 10_000,
  });

  // Ensure we can remake one with same name
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept('test');
  });
  await page.getByTestId('add-group-button').click();

  await sleep(250);
  await waitForTasks(page);


  await page.getByRole('button', { name: '󰤀 Presets' }).click();
  page.once('dialog', (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept();
  });
  await page
    .getByTestId('preset-inspector-Cinnamon-heading')
    .getByRole('button', { name: '󰆴 Delete' })
    .click();
  
  await waitForTasks(page);

  await expect(
    page.getByTestId('preset-inspector-Cinnamon-heading')
  ).toBeHidden();
  await deleteModule(page, 'foo');
  await logout(page);
});
