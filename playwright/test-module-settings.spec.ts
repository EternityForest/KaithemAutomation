import { test, expect, Page } from '@playwright/test';
import { BASE, login,makeModule } from "./util";

// Delete a module if it exists, leaving us on the Modules list.
async function deleteModuleIfPresent(page: Page, name: string) {
  await page.goto(`${BASE}/index`);
  await page.getByRole('link', { name: 'Modules' }).click();
  if (await page.getByRole('link', { name, exact: true }).isVisible()) {
    await page.getByLabel('Delete').click();
    await page.getByLabel('Name').click();
    await page.getByLabel('Name').fill(name);
    await page.getByRole('button', { name: 'Submit' }).click();
  }
}

// An earlier run leaves the external module directory behind, and while it
// exists the module counts as an existing external module and cannot be
// created again. Remove it with the file manager.
async function deleteExtModuleDirIfPresent(page: Page) {
  await page.goto(`${BASE}/settings/files/dev/shm`);
  const dirLink = page.getByRole('link', { name: 'test_ext_module_location/' });
  if (!(await dirLink.isVisible())) {
    return;
  }
  const row = page.getByRole('row').filter({ has: dirLink });
  await row.getByRole('link', { name: 'Delete' }).click();
  await page.getByRole('button', { name: 'Confirm(Cannot be undone)' }).click();
  await expect(dirLink).toBeHidden();
}

test('test', async ({ page }) => {
    test.setTimeout(120_000);
    await login(page);
    
  // Start from a clean slate even after an earlier failed run.
  await deleteModuleIfPresent(page, 'test_module_settings2');
  await deleteModuleIfPresent(page, 'test_module_settings');
  await deleteExtModuleDirIfPresent(page);

  await page.getByRole('link', { name: '󱒕 Modules' }).click();
    await makeModule(page, 'test_module_settings');
    await page.getByTestId('add-resource-button').click();
    await page.getByTestId('add-page').click();
    await page.getByLabel('Name').click();
    await page.getByLabel('Name').fill('test');
    await page.getByRole('button', { name: 'Submit' }).click();
    await page.getByRole('link', { name: '󱒕 Modules' }).click();


    // Move to an ext location
    await page.getByRole('link', { name: 'test_module_settings' }).click();
    await page.getByTestId("module-save-location").fill('/dev/shm/test_ext_module_location');
    await page.getByRole('button', { name: 'Save Changes' }).click();

    await expect(page.getByRole('heading', { name: 'Module test_module_settings' })).toBeVisible();
    await expect( page.getByTestId("module-save-location")).toHaveValue('/dev/shm/test_ext_module_location');
    await expect(page.getByRole('main')).not.toContainText('ERRORHASHINGMODULE');

   // Rename and set some metadata
    await page.locator('input[name="name"]').fill('test_module_settings2');
    await page.getByRole('button', { name: 'Save Changes' }).click();

    await expect(page.getByRole('main')).not.toContainText('ERRORHASHINGMODULE');
    await expect( page.getByTestId("module-save-location")).not.toBeEmpty();
   
    await page.locator('textarea[name="description"]').click();
    await page.locator('textarea[name="description"]').fill('test');
    await page.getByRole('button', { name: 'Save Changes' }).click();
    await expect(page.locator('textarea[name="description"]')).toHaveValue('test');

    // Use the file manager page to see if it saved where we think
    await page.getByRole('link', { name: '󰢻 Tools' }).click();
    await page.getByRole('link', { name: 'File Manager', exact: true }).click();
    await page.getByRole('link', { name: 'dev/' }).click();
    await page.getByRole('link', { name: 'shm/' }).click();
    await page.getByRole('link', { name: 'test_ext_module_location/' }).click();
    await expect(page.getByRole('link', { name: 'test.html' })).toBeVisible();

    await page.getByRole('link', { name: '󱒕 Modules' }).click();
    await page.getByLabel('Delete').click();
    await page.getByLabel('Name').click();
    await page.getByLabel('Name').fill('test_module_settings2');
    await page.getByRole('button', { name: 'Submit' }).click();

    await expect(page.getByRole('link', { name: 'test_module_settings2' })).toBeHidden();
});

// Cleanup even if the test above fails partway, so a stray module at an
// external location cannot leak into later specs.
test.afterAll(async ({ browser }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    await login(page);
    await deleteModuleIfPresent(page, 'test_module_settings2');
    await deleteModuleIfPresent(page, 'test_module_settings');
    await context.close();
});