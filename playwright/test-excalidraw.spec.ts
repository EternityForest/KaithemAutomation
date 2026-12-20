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

/** The topmost (interactive) Excalidraw canvas. */
function drawingCanvas(page: Page) {
  // Excalidraw stacks a static canvas below an interactive one; the
  // interactive canvas intercepts pointer events aimed at the static
  // one, so element clicks must target it (or use raw mouse coords).
  return page.locator('#app canvas.interactive');
}

/** Draw a rectangle in the middle of the canvas. */
async function drawShape(page: Page): Promise<void> {
  // The default tool is selection, which draws nothing on an empty
  // canvas.  Toolbar tools are radio inputs whose visible label is
  // the click target (the input itself may be visually hidden);
  // the snapshot advertises the shortcut "Rectangle — R or 2", so
  // focus the canvas and use it, falling back to clicking the label.
  const box = await drawingCanvas(page).boundingBox();
  expect(box).not.toBeNull();
  const x = box!.x + box!.width / 2;
  const y = box!.y + box!.height / 2;

  await page.mouse.click(x, y);
  await page.keyboard.press('2');
  const rectangle = page.getByRole('radio', { name: 'Rectangle' });
  if (!(await rectangle.isChecked())) {
    await page.getByText('Rectangle', { exact: true }).click();
  }
  expect(await rectangle.isChecked()).toBe(true);

  await page.mouse.move(x - 100, y - 60);
  await page.mouse.down();
  await page.mouse.move(x + 100, y + 60, { steps: 12 });
  await page.mouse.up();
  await sleep(500);
}

/** Is there any non-background ink on either Excalidraw canvas? */
async function canvasHasInk(page: Page): Promise<boolean> {
  return page.evaluate(() => {
    // Committed elements render on the static canvas; in-progress
    // drawing/selection overlays render on the interactive one.
    // A loaded scene may only paint the static canvas, so check both.
    const canvases = document.querySelectorAll<HTMLCanvasElement>(
      '#app canvas'
    );
    for (const canvas of canvases) {
      const ctx = canvas.getContext('2d');
      if (!ctx) {
        continue;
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
    }
    return false;
  });
}

/** Use the editor's main menu "Save to Server" item. */
async function saveToServer(page: Page): Promise<void> {
  // Bound every step so a wrong selector fails in seconds, not at
  // the 3-minute test timeout.  The main-menu button is icon-only
  // with no accessible name in this build (first button in the
  // editor chrome); fall back to its text if a future build labels it.
  const menuButton = page
    .locator('.excalidraw button')
    .first();
  if ((await menuButton.textContent())?.trim()) {
    await page
      .getByRole('button', { name: 'Main menu' })
      .click({ timeout: 15_000 });
  } else {
    await menuButton.click({ timeout: 15_000 });
  }
  await page
    .getByRole('button', { name: 'Save to Server' })
    .click({ timeout: 15_000 });
  // quick_save is a fire-and-forget fetch; give the round-trip a moment.
  await sleep(1500);
}

test('excalidraw draw, save and reload', async ({ page }) => {
  test.setTimeout(180_000);

  await login(page);
  await makeModule(page, MODULE);

  // Create the drawing through the module plugin dialog.
  await page.getByTestId('add-resource-button').click();
  await page
    .locator('a[href^="/excalidraw-plugin/module_plugin"]')
    .click();
  await page.getByLabel('Resource').fill(DRAWING);
  await page.getByRole('button', { name: 'Submit' }).click();

  // The dialog submits to /excalidraw-plugin/edit, which redirects to
  // the editor page.  This is a brand-new drawing, so there is
  // nothing to load yet.
  await expect(page.locator('#app .excalidraw')).toBeVisible({
    timeout: 60_000,
  });
  await expect(drawingCanvas(page)).toBeVisible({
    timeout: 60_000,
  });
  await sleep(1000);

  await drawShape(page);
  await expect
    .poll(() => canvasHasInk(page), { timeout: 10_000 })
    .toBe(true);

  await saveToServer(page);

  // The saved file is now a module file resource.
  await page.goto(`${BASE}/modules/module/${MODULE}`);
  await expect(page.getByText(DRAWING).first()).toBeVisible({
    timeout: 30_000,
  });

  // Reopen through the file resource's Edit link: the drawing must
  // be loaded back onto the canvas.
  await page
    .getByRole('link', { name: 'Edit' })
    .first()
    .click({ timeout: 15_000 });
  await expect(page.locator('#app .excalidraw')).toBeVisible({
    timeout: 60_000,
  });
  await sleep(2000);
  await expect
    .poll(() => canvasHasInk(page), { timeout: 10_000 })
    .toBe(true);

  await deleteModule(page, MODULE);
  await logout(page);
});

test('excalidraw edit page loads an existing file', async ({ page }) => {
  test.setTimeout(180_000);

  await login(page);
  await makeModule(page, MODULE);

  // Upload a drawing file, then open it in the editor directly.
  await page.getByTestId('add-resource-button').click();
  await page.getByTestId('add-file').click();
  await page.locator('#upload').setInputFiles('badges/linux.png');
  await page.getByTestId('filename').fill(DRAWING);
  await page.getByRole('button', { name: 'Upload' }).click();
  await expect(page.getByText(DRAWING).first()).toBeVisible({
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
