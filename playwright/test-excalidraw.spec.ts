// End-to-end test for the Excalidraw integration.
//
// Flow under test: create a drawing through the module plugin dialog,
// draw on the canvas, save with the editor's "Save to Server" menu
// item, reload the page and confirm the drawing comes back (the file
// round-trips through /excalidraw-plugin/quick_save and the
// load_file URL).  A second test opens an existing .excalidraw.png
// file resource via its Edit link.

import { test, expect } from '@playwright/test';
import type { Page } from '@playwright/test';

import { BASE, login, logout, makeModule, deleteModule, sleep } from './util';

const MODULE = 'test_excalidraw';
const DRAWING = 'sketch.excalidraw.png';

/** Wait until the Excalidraw canvas is mounted and interactive. */
async function openEditor(page: Page, url: string): Promise<void> {
  await page.goto(url);
  await expect(page.locator('#app .excalidraw')).toBeVisible({
    timeout: 60_000,
  });
  // The canvas only accepts drawing once Excalidraw has initialized.
  await sleep(1000);
}

/** Draw a short freehand stroke in the middle of the canvas. */
async function drawStroke(page: Page): Promise<void> {
  const box = await page.locator('#app canvas').first().boundingBox();
  expect(box).not.toBeNull();
  const x = box!.x + box!.width / 2;
  const y = box!.y + box!.height / 2;
  await page.mouse.move(x - 80, y);
  await page.keyboard.down('Shift');
  await page.mouse.down();
  await page.mouse.move(x + 80, y, { steps: 12 });
  await page.mouse.up();
  await page.keyboard.up('Shift');
  await sleep(500);
}

/** Is there any non-background ink on the canvas? */
async function canvasHasInk(page: Page): Promise<boolean> {
  return page.evaluate(() => {
    const canvas = document.querySelector<HTMLCanvasElement>(
      '#app canvas'
    );
    if (!canvas) {
      return false;
    }
    const ctx = canvas.getContext('2d');
    if (!ctx) {
      return false;
    }
    const { data } = ctx.getImageData(
      0,
      0,
      canvas.width,
      canvas.height
    );
    const colors = new Set<string>();
    for (let i = 0; i < data.length; i += 40) {
      colors.add(
        `${data[i]},${data[i + 1]},${data[i + 2]},${data[i + 3]}`
      );
      if (colors.size > 3) {
        return true;
      }
    }
    return colors.size > 3;
  });
}

/** Use the editor's main menu "Save to Server" item. */
async function saveToServer(page: Page): Promise<void> {
  await page.getByRole('button', { name: 'Main menu' }).click();
  await page.getByRole('menuitem', { name: 'Save to Server' }).click();
  // quick_save is a fire-and-forget fetch; give the round-trip a moment.
  await sleep(1500);
}

test('excalidraw draw, save and reload', async ({ page }) => {
  test.setTimeout(2_400_000);

  await login(page);
  await makeModule(page, MODULE);

  // Create the drawing through the module plugin dialog.
  await page.getByTestId('add-resource-button').click();
  await page.getByRole('link', { name: 'Excalidraw', exact: true }).click();
  await page.getByLabel('Resource').fill(DRAWING);
  await page.getByRole('button', { name: 'Create' }).click();

  // The dialog submits to /excalidraw-plugin/edit, which redirects to
  // the editor page.  This is a brand-new drawing, so there is
  // nothing to load yet.
  await expect(page.locator('#app .excalidraw')).toBeVisible({
    timeout: 60_000,
  });
  await sleep(1000);

  await drawStroke(page);
  expect(await canvasHasInk(page)).toBe(true);

  await saveToServer(page);

  // The saved file is now a module file resource.
  await page.goto(`${BASE}/modules/module/${MODULE}`);
  await expect(page.getByRole('term')).toContainText(DRAWING, {
    timeout: 30_000,
  });

  // Reopen through the file resource's Edit link: the drawing must
  // be loaded back onto the canvas.
  await page
    .getByRole('link', { name: 'Edit' })
    .first()
    .click();
  await expect(page.locator('#app .excalidraw')).toBeVisible({
    timeout: 60_000,
  });
  await sleep(2000);
  expect(await canvasHasInk(page)).toBe(true);

  await deleteModule(page, MODULE);
  await logout(page);
});

test('excalidraw edit page loads an existing file', async ({ page }) => {
  test.setTimeout(2_400_000);

  await login(page);
  await makeModule(page, MODULE);

  // Upload a drawing file, then open it in the editor directly.
  await page.getByTestId('add-resource-button').click();
  await page.getByTestId('add-file').click();
  await page.locator('#upload').setInputFiles('badges/linux.png');
  await page.getByTestId('filename').fill(DRAWING);
  await page.getByRole('button', { name: 'Upload' }).click();
  await expect(page.getByRole('term')).toContainText(DRAWING, {
    timeout: 30_000,
  });

  const editUrl =
    `${BASE}/excalidraw-plugin/edit` +
    `?module=${encodeURIComponent(MODULE)}` +
    `&resource=${encodeURIComponent(DRAWING)}`;
  await openEditor(page, editUrl);
  expect(page.url()).toContain('load_file=');

  await deleteModule(page, MODULE);
  await logout(page);
});
