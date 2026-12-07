// End-to-end test for the container apps engine.
//
// Creates a container app through the module UI using the interactive
// create page, then checks the promises of the code/instance split:
// a template that ships an instance-template seeds a default instance,
// and both the app (dev) and instance (admin) pages render.  Nothing is
// built or run here, so the test does not need any podman images.

import { test, expect } from '@playwright/test';

import { BASE, login, makeModule, deleteModule } from './util';

const MODULE = 'capp_e2e';
const APP = 'demo';

test('creates an app from a template and opens both admin pages', async ({
  page,
}) => {
  test.setTimeout(2_400_000);

  await login(page);
  await makeModule(page, MODULE);

  // Creating an app now opens the Lit create page instead of a schema
  // dialog.  Pick a builtin template and submit.
  await page.getByTestId('add-resource-button').click();
  await page.getByTestId('add-container_app').click();
  await expect(page).toHaveURL(/mode=create/);
  await page.getByTestId('ca-create-name').fill(APP);
  await expect(page.getByTestId('ca-create-template')).toContainText(
    'bun-lit-static'
  );
  await page.getByTestId('ca-create-submit').click();

  // Creation lands on the new app's admin page with the template config.
  // The friendly /containerapps/app/<module>/<resource> URL redirects to
  // the Vite page, so the final URL carries the admin query params.
  await expect(page).toHaveURL(
    new RegExp(`[?&]type=app&module=${MODULE}&resource=${APP}$`)
  );
  await expect(page.getByTestId('ca-title')).toHaveText(APP);
  await expect(page.getByTestId('ca-kind')).toContainText('staticfiles');

  // The module page lists both the app and the default instance seeded
  // from the template's instance-template folder.
  await page.goto(`${BASE}/modules/module/${MODULE}`);
  await expect(page.getByTestId('container-app-status')).toBeVisible();
  await expect(page.getByTestId('container-app-instance-status')).toBeVisible();
  await expect(page.getByTestId('container-app-instance-app')).toContainText(
    `${MODULE}:${APP}`
  );

  // The instance admin page loads and points back at its app.
  await page.getByTestId('container-app-instance-open').click();
  await expect(page).toHaveURL(/type=instance/);
  await expect(page.getByTestId('ca-app-ref')).toHaveText(`${MODULE}:${APP}`);

  await deleteModule(page, MODULE);
});