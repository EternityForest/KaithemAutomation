import { Page, expect } from '@playwright/test';
// Tests normally run against the testing_server.py instance. Set
// KAITHEM_BASE_URL to point elsewhere (e.g. a testing server on a non-default port).
export const BASE = process.env.KAITHEM_BASE_URL || 'http://localhost:8002';

function sleep(ms: number) {
    return new Promise(resolve => setTimeout(resolve, ms));
}

async function login(page: Page) {
    await page.goto(`${BASE}/index`);

    // Might already be logged in
    if (await page.getByRole('button', { name: 'Logout(' }).isVisible()) {
        await page.getByRole('button', { name: 'Logout(' }).click();
    }

    // Might already be on the login page
    if (await page.getByRole('link', { name: 'Login' }).isVisible()) {
        await page.getByRole('link', { name: 'Login' }).click();
    }
    await page.getByLabel('Username:').click();
    await page.getByLabel('Username:').fill('admin');
    await page.getByLabel('Username:').press('Tab');
    await page.getByLabel('Password:').fill('test-admin-password');
    await page.getByRole('button', { name: 'Login as Registered User' }).click();
}

async function login_as(page: Page, username: string, password: string) {
    await page.goto(`${BASE}/index`);

    // Might already be logged in
    if (await page.getByRole('button', { name: 'Logout(' }).isVisible()) {
        await page.getByRole('button', { name: 'Logout(' }).click();
    }


    // Might already be on the login page
    if (await page.getByRole('link', { name: 'Login' }).isVisible()) {
        await page.getByRole('link', { name: 'Login' }).click();
    }
    await page.getByLabel('Username:').click();
    await page.getByLabel('Username:').fill(username);
    await page.getByLabel('Username:').press('Tab');
    await page.getByLabel('Password:').fill(password);
    await page.getByRole('button', { name: 'Login as Registered User' }).click();
}


async function logout(page: Page) {
    await page.goto(`${BASE}/index`);

    await page.getByRole('button', { name: 'Logout(' }).click();
}

async function moduleExists(page: Page, name: string) {
  // Ask the server directly; reading this from the rendered page races with
  // the page load and made module setup flaky.
  const resp = await page.request.get(`${BASE}/modules`);
  return (await resp.text()).includes(
    `href="/modules/module/${encodeURIComponent(name)}"`
  );
}

async function deleteModuleIfExist(page: Page, name: string) {
  await page.goto(`${BASE}/index`);

  if (await moduleExists(page, name)) {
    await page.request.post(`${BASE}/modules/deletemoduletarget`, {
      form: { name },
    });
  }
}

async function makeModule(page: Page, name: string) {
    await deleteModuleIfExist(page, name);
    await page.getByRole('link', { name: 'Modules' }).click();

    await page.getByRole('link', { name: 'Add' }).click();

    await page.getByLabel('Name of New Module').click();
    await page.getByLabel('Name of New Module').fill(name);
    await page.getByRole('button', { name: 'Submit' }).click();
}

async function deleteModule(page: Page, name: string) {
  await page.goto(`${BASE}/index`);

  if (await moduleExists(page, name)) {
    await page.request.post(`${BASE}/modules/deletemoduletarget`, {
      form: { name },
    });
  }
}

async function makeTagPoint(page: Page, module: string, name: string) {
    await page.goto(`${BASE}/index`);

    if (name[0] == '/') {
        name = name.slice(1);
    }

    await page.getByRole('link', { name: 'Modules' }).click();
    await page.getByRole('link', { name: module }).click();
    await page.getByTestId('add-resource-button').click();
    await page.getByTestId('add-tagpoint').click();
    await page.getByLabel('Resource Name').click();
    await page.getByLabel('Resource Name').fill(name);
    await page.getByLabel('Tag Point Name').click();
    await page.getByLabel('Tag Point Name').fill(name);
    await page.getByLabel('Default Value').click();
    await page.getByLabel('Default Value').fill('0');
    await page.getByRole('button', { name: 'Submit' }).click();
}

async function chandlerBoardTemplate(page: Page, module: string) {
    //Make module
    await makeModule(page, module);

    // Make chandler board
    await page.getByTestId('add-resource-button').click();

    await page.getByRole('link', { name: 'Chandler Board' }).click();
    await page.getByLabel('Resource Name').click();
    await page.getByLabel('Resource Name').fill('board1');
    await page.getByRole('button', { name: 'Submit' }).click();

    // Go to chandler editor
    await page.getByRole('link', { name: 'Modules' }).click();
    await page.getByRole('link', { name: module }).click();
    await page.getByRole('link', { name: 'Edit' }).click();
 
    // Wait a bit before trying to fill out this so it doesn't get overwritten
    await waitForTasks(page);
    await sleep(500);
    // Create group
  page.once("dialog", (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept("tst1").catch(() => {});
  });
    await page.getByTestId("add-group-button").click();
    await sleep(300);
    await waitForTasks(page);
    await sleep(300);


    await page.getByRole('button', { name: 'tst1' }).click();

    // make cue c2
    await page.getByPlaceholder('New cue name').click();
    await page.getByPlaceholder('New cue name').fill('c2');
    await sleep(100);
    await page.getByRole('button', { name: 'Add Cue' }).click();

    //select cue
    await expect(page.locator('#cuesbox')).toContainText('c2', { timeout: 15_000 });
    await page.locator('#cuesbox').getByText('default', { exact: true }).click();
}

async function waitForTasks(page: Page) {
    await sleep(10);
    await page.evaluate(async () => {
        let safety = 100;
        while (!globalThis.doSerialized) {
            safety-=1;
            if(safety < 0) {
                break;
            }
            await new Promise(resolve => setTimeout(resolve, 50));
        }
        if (globalThis.nextTick) {
            await globalThis.nextTick();
        }
        
        await globalThis.doSerialized(
            async () => {
                const sp = new Promise(resolve => setTimeout(resolve, 5));
                await sp;
            }
        );
    });
}
export { login, login_as, logout, waitForTasks, makeModule, deleteModule, makeTagPoint, sleep, chandlerBoardTemplate };