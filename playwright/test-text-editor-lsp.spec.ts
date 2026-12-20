import { test, expect, Page } from '@playwright/test';
import { BASE, login, makeModule, deleteModule } from './util.ts';

// True end-to-end LSP test: a small Python workspace whose file really
// drives the `ty` language server in its podman container.  The image
// comes from the persistent test podman storage (.kaithem-podman-storage,
// wired up in testing_server.py), so it is pulled once on the first run
// and reused (no network) afterwards.  The test fails loudly if the
// editor's websocket handshake is refused, if the badge never reaches
// "connected", or if no diagnostics arrive.

const MOD = 'test_text_editor_lsp';

const PYTHON_SRC = [
  'def greet(name: str) -> str:',
  '    return "hello " + name',
  '',
  'message: str = greet("world")',
  'bad: int = "not a number"',
  '',
].join('\n');

async function uploadFileResource(
  page: Page,
  module: string,
  dir: string,
  name: string,
  content: string
) {
  return page.evaluate(
    async ({ module, dir, name, content }) => {
      const fd = new FormData();
      fd.append('dir', dir);
      fd.append('name', name);
      fd.append('file', new File([content], name, { type: 'text/plain' }));
      const r = await fetch(
        '/modules/module/' +
          encodeURIComponent(module) +
          '/uploadfileresourcetarget',
        { method: 'POST', body: fd }
      );
      return { status: r.status, text: await r.text() };
    },
    { module, dir, name, content }
  );
}

async function openEditor(page: Page, module: string, resource: string) {
  await page.goto(
    `${BASE}/text-editor-plugin/edit?module=` +
      encodeURIComponent(module) +
      '&resource=' +
      encodeURIComponent(resource)
  );
}

test.describe('Text editor LSP (real python language server)', () => {
  test.beforeEach(async ({ page }) => {
    test.setTimeout(300_000);
    await login(page);
    await makeModule(page, MOD);
    await page.goto(`${BASE}/index`);
    await uploadFileResource(page, MOD, 'files', 'app.py', PYTHON_SRC);
  });

  test.afterEach(async ({ page }) => {
    await deleteModule(page, MOD);
  });

  test('editor connects to the python LSP and shows diagnostics', async ({
    page,
  }) => {
    const consoleErrors: string[] = [];
    const pageErrors: string[] = [];
    const lspFrames: string[] = [];
    page.on('console', (msg) => {
      if (msg.type() === 'error') consoleErrors.push(msg.text());
    });
    page.on('pageerror', (err) => pageErrors.push(String(err)));
    page.on('websocket', (ws) => {
      if (!ws.url().includes('lsp-ws')) return;
      ws.on('framereceived', (f) =>
        lspFrames.push(String(f.payload))
      );
    });

    await openEditor(page, MOD, 'files/app.py');

    // The file must actually open in the editor.
    const host = page.locator('text-editor-page');
    await expect(host.locator('[data-testid="cm-app.py"]')).toBeVisible({
      timeout: 30_000,
    });

    // The LSP badge must reach "connected" (the websocket accepted and
    // the initialize handshake completed) well within the container
    // start + possible first-pull budget.
    const badge = host.locator('[data-testid="lsp-badge"]');
    await expect(badge).toContainText('LSP connected', { timeout: 180_000 });

    // A real diagnostic for the type error must arrive from ty and be
    // rendered.  The wire frame is the ground truth; the DOM mark is
    // what the user sees.  Poll for the rendered mark.
    await expect
      .poll(
        async () =>
          page.evaluate(() => {
            const el = document.querySelector(
              '[data-testid="cm-app.py"]'
            ) as HTMLElement | null;
            return el
              ? el.querySelectorAll('.cm-lintRange').length
              : 0;
          }),
        { timeout: 120_000 }
      )
      .toBeGreaterThan(0);

    const publish = lspFrames.find((f) =>
      f.includes('textDocument/publishDiagnostics')
    );
    expect(publish).toBeTruthy();
    expect(publish).toContain('not assignable');

    // The handshake regression this test guards against: a refused
    // websocket surfaces as a browser console error.  None are allowed.
    const wsErrors = consoleErrors.filter((t) =>
      /WebSocket connection to|text-editor failed|failed.*403/i.test(t)
    );
    expect(wsErrors).toEqual([]);
    expect(pageErrors).toEqual([]);
  });
});
