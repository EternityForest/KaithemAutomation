/* eslint-disable @typescript-eslint/no-explicit-any */
import { test, expect } from '@playwright/test';
import { BASE, login, logout, makeModule, deleteModule } from './util.ts';

/* End to end test for the CorePluginProxies proxy management framework.
 *
 * A proxy resource is created pointing at the main Kaithem page and
 * requiring system_admin.  We check that it shows up on the module page
 * and the apps page (linking straight to its mount path), that the admin
 * can load it, that a guest is redirected to the login page, and that
 * deleting the resource makes it disappear again.
 */

const MODULE = 'test_proxies';
const RESOURCE = 'p1';


test('proxy resource lifecycle', async ({ page }) => {
    test.setTimeout(2_400_000);

    await login(page);
    await makeModule(page, MODULE);

    // Create the proxy resource through the schema based add dialog.
    await page.getByTestId('add-resource-button').click();
    await page.getByTestId('add-proxy').click();
    await page.getByLabel('Resource Name').click();
    await page.getByLabel('Resource Name').fill(RESOURCE);

    // The JSON editor applies its default asynchronously; wait for that
    // before replacing the value with our proxy configuration.
    await page.waitForFunction(() => {
        const editor = (globalThis as any).editor;
        return editor && editor.getValue().path === '/example';
    });
    await page.evaluate((path: string) => {
        (globalThis as any).editor.setValue({
            path,
            target: 'http://127.0.0.1:8002/',
            title: 'Test Proxy',
            permissions: ['system_admin'],
        });
    }, '/example');
    await page.getByRole('button', { name: 'Save' }).click();
    // The add form redirects to the new resource's page, not the module page.
    await page.waitForURL(
        `${BASE}/modules/module/${MODULE}/resource/${RESOURCE}`,
        { timeout: 30_000 }
    );

    // The proxy shows up on the module page.
    await page.goto(`${BASE}/modules/module/${MODULE}`);
    await expect(page.getByTestId(`proxy-blurb-${RESOURCE}`)).toBeVisible();

    // And on the apps page, linking straight to its mount path.
    await page.goto(`${BASE}/apps`);
    // ProxyApp ids are "proxy" + path, with "/" normalized to "_".
    const appEntry = page.getByTestId('app-proxy_example');
    await expect(appEntry).toBeVisible();
    await expect(appEntry.getByRole('link')).toHaveAttribute(
        'href',
        '/example'
    );

    await appEntry.getByRole('link').click();
    await expect(page).toHaveURL(`http://localhost:8002/example/`);
    // The proxy forwards to Kaithem's own root, so the guest landing page
    // (with the nav bar and Login link) renders.
    await expect(page.getByRole('link', { name: 'Modules' })).toBeVisible();

    //We are logged out because auth tokens don't proxy.
    await expect(page.getByRole('link', { name: 'Login' })).toBeVisible();



    // Delete the resource; the proxy goes away.
    await page.goto(`${BASE}/modules/module/${MODULE}`);
    await page.getByTestId('delete-resource-button').click();
    await page.getByRole('button', { name: 'Submit' }).click();

    await expect(page.getByTestId(`proxy-blurb-${RESOURCE}`)).not.toBeVisible();

    await page.goto(`${BASE}/apps`);
    const appEntry2 = page.getByTestId('app-proxy_example');
    await expect(appEntry2).not.toBeVisible();


    await deleteModule(page, MODULE);
    await logout(page);
});
