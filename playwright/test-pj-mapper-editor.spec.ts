import { test, expect, Page } from "@playwright/test";
import { login, logout, makeModule, deleteModule, makeTagPoint } from "./util";

/* Test suite for Projection Mapper Editor
 * Tests data-testid attributes, source properties, and real-time sync
 */

function sleep(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitForTasks(_page: Page) {
  await sleep(10);
   
}

/**
 * Click save and wait for the editor to reload itself.
 *
 * Saving posts refresh_page to every connected client, including this
 * one, so the editor page reloads on its own. Calling page.reload()
 * after a fixed sleep races that navigation and fails with
 * "Not attached to an active page".
 */
async function saveAndWaitForRefresh(page: Page) {
  await Promise.all([
    page
      .waitForNavigation({ waitUntil: "load", timeout: 15_000 })
      .catch(() => {}),
    page.getByTestId("save-btn").click(),
  ]);
  await sleep(300);
  await waitForTasks(page);
}

/**
 * Create a projection mapper resource
 */
async function createProjectionMapper(
  page: Page,
  _module: string,
  name: string
) {
  await page.goto("http://localhost:8002/modules/module/TestProjectionMapper");
  await page.getByTestId("add-resource-button").click();
  await page.getByTestId("add-projection_mapper").click();
  await page.getByRole("textbox", { name: "Resource Name" }).click();
  await page.getByRole("textbox", { name: "Resource Name" }).fill(name);
  await page.getByRole("button", { name: "Submit" }).click();
}

/**
 * Open the projection mapper editor
 */
async function openProjectionMapperEditor(
  page: Page,
  module: string,
  mapperName: string
) {
  await page.goto("http://localhost:8002/modules/module/" + module);
  await page
    .getByTestId("pjm-blurb-" + mapperName)
    .getByTestId("edit-pj-map")
    .click();
  // Wait for editor to load
  await sleep(500);
  await waitForTasks(page);
}

/**
 * Create a new source of the given type
 */
async function createSource(
  page: Page,
  sourceType: string,
  sourceName: string
) {
  await page.getByTestId("add-source-btn").click();
  await sleep(100);


  const typeSelect = page.getByTestId('source-type-select');
  await typeSelect.selectOption(sourceType);

  // Dialog should appear
  page.once("dialog", (dialog) => {
    dialog.accept(sourceName).catch(() => {});
  });

  await page.getByRole("button", { name: "Next" }).click();


  await sleep(100);
}

/**
 * Test common source properties: opacity, blend mode, rotation, corners
 */
async function testCommonSourceProperties(page: Page, sourceName: string) {
  // Select the source
  await page.getByTestId(`source-item-${sourceName}`).click();
  await waitForTasks(page);

  // Test opacity
  const opacityInput = page.getByTestId("opacity");
  
  await opacityInput.click();
  await opacityInput.fill("0.5");
  await waitForTasks(page);
  await opacityInput.blur();

  await expect(opacityInput).toHaveValue("0.5");

  // Test blend mode
  const blendMode = page.getByTestId("blend-mode");
  await blendMode.selectOption("multiply");
  await waitForTasks(page);
  await expect(blendMode).toHaveValue("multiply");

  // Test rotation
  const rotation = page.getByTestId("rotation");
  await rotation.click();
  await rotation.fill("45");
  await rotation.press("Enter");
  await rotation.blur();
  await waitForTasks(page);
  await expect(rotation).toHaveValue("45");

  // Test corner positions. Set all four corners explicitly: the
  // default corners are snapshotted from the 1920x1080 default config
  // at source creation (getDefaultConfig/getDefaultCorners), not from
  // the 1280x720 window size fillIframeConfig sets afterwards, so
  // only moving tl would leave the other corners at 1920x1080.
  const cornerXTl = page.getByTestId("corner-x-tl");
  const cornerYTl = page.getByTestId("corner-y-tl");

  const expectedCorners: Record<CornerName, Point> = {
    tl: { x: 100, y: 150 },
    tr: { x: 1400, y: 100 },
    bl: { x: 0, y: 750 },
    br: { x: 1450, y: 800 },
  };
  await setAllCorners(page, expectedCorners);

  await expect(cornerXTl).toHaveValue("100");
  await expect(cornerYTl).toHaveValue("150");

  await sleep(150);

  // The applied element transform is what actually renders the source.
  // Element is positioned at tl, so corners are checked relative to it.
  await expectSourceTransformMapsCorners(
    page,
    sourceName,
    1280,
    720,
    expectedCorners,
    []
  );

  // Save and verify persistence (saving reloads the editor itself)
  await saveAndWaitForRefresh(page);

  // Verify after refresh
  await page.getByTestId(`source-item-${sourceName}`).click();
  await waitForTasks(page);

  await expect(page.getByTestId("opacity")).toHaveValue("0.5");
  await expect(page.getByTestId("blend-mode")).toHaveValue("multiply");
  await expect(page.getByTestId("rotation")).toHaveValue("45");
  await expect(page.getByTestId("corner-x-tl")).toHaveValue("100");
  await expect(page.getByTestId("corner-y-tl")).toHaveValue("150");

  // Editor reloaded from saved data: transform must still map correctly,
  // not fall back to identity.
  await expectSourceTransformMapsCorners(
    page,
    sourceName,
    1280,
    720,
    expectedCorners,
    []
  );
}

/**
 * Fill iframe source configuration
 */
async function fillIframeConfig(page: Page, url: string) {
  const urlInput = page.getByTestId("iframe-url");
  await urlInput.fill(url);
  await urlInput.press("Enter");
  await waitForTasks(page);

  const windowWidth = page.getByTestId("iframe-window-width");
  await windowWidth.fill("1280");
  await windowWidth.press("Enter");
  await waitForTasks(page);

  const windowHeight = page.getByTestId("iframe-window-height");
  await windowHeight.fill("720");
  await windowHeight.press("Enter");
  await waitForTasks(page);

  const renderWidth = page.getByTestId("iframe-render-width");
  await renderWidth.fill("1920");
  await renderWidth.press("Enter");
  await waitForTasks(page);

  const renderHeight = page.getByTestId("iframe-render-height");
  await renderHeight.fill("1080");
  await renderHeight.press("Enter");
  await waitForTasks(page);

  const cropX = page.getByTestId("iframe-crop-x");
  await cropX.fill("320");
  await cropX.press("Enter");
  await waitForTasks(page);

  const cropY = page.getByTestId("iframe-crop-y");
  await cropY.fill("180");
  await cropY.press("Enter");
  await waitForTasks(page);
}

type CornerName = "tl" | "tr" | "bl" | "br";
type Point = { x: number; y: number };

/**
 * Set one corner position via its sidebar inputs. The editor listens on
 * `change`, which Playwright's fill+Enter (blur) triggers.
 */
async function setCorner(page: Page, corner: CornerName, x: number, y: number) {
  const xInput = page.getByTestId(`corner-x-${corner}`);
  await xInput.fill(String(x));
  await xInput.press("Enter");
  await xInput.blur();
  await waitForTasks(page);

  const yInput = page.getByTestId(`corner-y-${corner}`);
  await yInput.fill(String(y));
  await yInput.press("Enter");
  await yInput.blur();
  await waitForTasks(page);
}

async function setAllCorners(
  page: Page,
  corners: Record<CornerName, Point>
) {
  for (const corner of ["tl", "tr", "bl", "br"] as CornerName[]) {
    await setCorner(page, corner, corners[corner].x, corners[corner].y);
  }
}

/**
 * Read the inline `transform` style of the source preview window.
 * getByTestId pierces the projection-editor shadow DOM.
 * Returns null until the editor has applied a transform.
 */
async function getSourceWindowTransform(
  page: Page,
  sourceName: string
): Promise<string | null> {
  return page
    .getByTestId(`source-window-${sourceName}`)
    .evaluate((el) => (el as HTMLElement).style.transform || null);
}

/**
 * Parse a CSS matrix3d(...) value (column-major, 16 numbers) and map a
 * point through it with the homogeneous divide.
 */
function applyMatrix3d(matrix: number[], x: number, y: number): Point {
  const w = matrix[3] * x + matrix[7] * y + matrix[15];
  return {
    x: (matrix[0] * x + matrix[4] * y + matrix[12]) / w,
    y: (matrix[1] * x + matrix[5] * y + matrix[13]) / w,
  };
}

/**
 * Assert the element's applied transform actually maps the source window
 * rectangle onto the destination corners (relative to the tl corner,
 * which is handled by the element's left/top position).
 *
 * This is the check that would have caught the numeric.js failure: when
 * PerspT threw, getNormalizationCoefficients caught the error and silently
 * fell back to the identity matrix, while every input-value assertion
 * in this suite still passed.
 */
async function expectSourceTransformMapsCorners(
  page: Page,
  sourceName: string,
  windowWidth: number,
  windowHeight: number,
  corners: Record<CornerName, Point>,
  consoleErrors: string[]
) {
  // Retry until the editor has (re)applied the transform after the
  // last corner change / reload.
  await expect(async () => {
    const transform = await getSourceWindowTransform(page, sourceName);
    expect(transform, "source window has no transform applied").toBeTruthy();
    expect(transform).toMatch(/^matrix3d\(/);

    const matrix = transform!
      .slice("matrix3d(".length, -1)
      .split(",")
      .map((value) => Number.parseFloat(value));
    expect(matrix).toHaveLength(16);
    for (const value of matrix) {
      expect(Number.isFinite(value)).toBe(true);
    }

    // Identity means the perspective computation fell back (see above).
    const identity = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
    expect(matrix).not.toEqual(identity);

    const sources: Record<CornerName, Point> = {
      tl: { x: 0, y: 0 },
      tr: { x: windowWidth, y: 0 },
      bl: { x: 0, y: windowHeight },
      br: { x: windowWidth, y: windowHeight },
    };
    for (const corner of ["tl", "tr", "bl", "br"] as CornerName[]) {
      const mapped = applyMatrix3d(
        matrix,
        sources[corner].x,
        sources[corner].y
      );
      const expected = {
        x: corners[corner].x - corners.tl.x,
        y: corners[corner].y - corners.tl.y,
      };
      expect(
        Math.abs(mapped.x - expected.x),
        `${corner}.x: mapped ${mapped.x}, expected ${expected.x} (transform: ${transform})`
      ).toBeLessThanOrEqual(2);
      expect(
        Math.abs(mapped.y - expected.y),
        `${corner}.y: mapped ${mapped.y}, expected ${expected.y} (transform: ${transform})`
      ).toBeLessThanOrEqual(2);
    }
  }).toPass({ intervals: [100, 250, 500], timeout: 10_000 });

  const perspectiveErrors = consoleErrors.filter((message) =>
    /Perspective transform error|numeric is not defined/i.test(message)
  );
  expect(
    perspectiveErrors,
    `perspective transform failed in console: ${perspectiveErrors.join(" | ")}`
  ).toEqual([]);
}

/**
 * Attach a console listener collecting error messages. Call before
 * navigating to the editor; detach with the returned function.
 */
function collectConsoleErrors(page: Page): {
  errors: string[];
  stop: () => void;
} {
  const errors: string[] = [];
  const handler = (msg: { type(): string; text(): string }) => {
    if (msg.type() === "error") errors.push(msg.text());
  };
  page.on("console", handler);
  return {
    errors,
    stop: () => page.off("console", handler),
  };
}

/**
 * Fill clock source configuration
 */
async function fillClockConfig(page: Page) {
  const clockFormat = page.getByTestId("clock-format");
  await clockFormat.fill("%H:%M");
  await clockFormat.press("Enter");
  await waitForTasks(page);

  // Text widget controls
  const textSize = page.getByTestId("text-size");
  await textSize.fill("120");
  await textSize.press("Enter");
  await waitForTasks(page);

  const textColor = page.getByTestId("text-color");
  await textColor.fill("#ff0000");
  await waitForTasks(page);

  // Window dimensions are now auto-computed from corner positions
  // No manual input needed for text-window-width and text-window-height
}

/**
 * Fill tag source configuration
 */
async function fillTagConfig(page: Page, tagName: string) {
  const tagInput = page.getByTestId("tag-name");
  await tagInput.fill(tagName);
  await tagInput.press("Enter");
  await waitForTasks(page);

  const formatString = page.getByTestId("tag-format-string");
  await formatString.fill("%.2f");
  await formatString.press("Enter");
  await waitForTasks(page);

  // Text widget controls
  const textSize = page.getByTestId("text-size");
  await textSize.fill("100");
  await textSize.press("Enter");
  await waitForTasks(page);

  const textColor = page.getByTestId("text-color");
  await textColor.fill("#00ff00");
  await waitForTasks(page);
}

test.describe("Projection Mapper Editor", () => {
  test.beforeAll(async ({ browser }) => {
    // Create test context and setup
    const context = await browser.newContext();
    const page = await context.newPage();
    await login(page);
    await makeModule(page, "TestProjectionMapper");
    await logout(page);
    await context.close();
  });

  test.afterAll(async ({ browser }) => {
    // Cleanup
    const context = await browser.newContext();
    const page = await context.newPage();
    await login(page);
    await deleteModule(page, "TestProjectionMapper");
    await logout(page);
    await context.close();
  });

  test("Create mapper and verify editor loads", async ({ page }) => {
    test.setTimeout(30_000);

    await login(page);
    await createProjectionMapper(page, "TestProjectionMapper", "testmapper1");
    await openProjectionMapperEditor(
      page,
      "TestProjectionMapper",
      "testmapper1"
    );

    // Verify save button exists
    await expect(page.getByTestId("save-btn")).toBeVisible();
    await expect(page.getByTestId("add-source-btn")).toBeVisible();

    await logout(page);
  });

  test("Test common source properties with save/refresh", async ({ page }) => {
    test.setTimeout(60_000);

    await login(page);
    await createProjectionMapper(page, "TestProjectionMapper", "testmapper1");
    await openProjectionMapperEditor(
      page,
      "TestProjectionMapper",
      "testmapper1"
    );

    // Create iframe source
    await createSource(page, "iframe", "TestSource");
    await sleep(300);

    // Fill basic config
    await fillIframeConfig(
      page,
      "http://localhost:8002/static/img/16x9/kaithem-tavern.avif"
    );

    // Test common properties
    await testCommonSourceProperties(page, "TestSource");

    await logout(page);
  });

  test("Test iframe source specific properties", async ({ page }) => {
    test.setTimeout(60_000);

    // The bug this guards against surfaces only as a console error with
    // a silently-identity transform; collect errors from the start.
    const consoleErrors = collectConsoleErrors(page);

    await login(page);
    await createProjectionMapper(page, "TestProjectionMapper", "testmapper1");
    await openProjectionMapperEditor(
      page,
      "TestProjectionMapper",
      "testmapper1"
    );

    // Create iframe source
    await createSource(page, "iframe", "IframeTestSource");
    await sleep(300);

    // Fill iframe config
    await fillIframeConfig(
      page,
      "http://localhost:8002/static/img/16x9/kaithem-tavern.avif/iframe"
    );

    // Select source to show inputs
    await page.getByTestId("source-item-IframeTestSource").click();
    await waitForTasks(page);

    // Verify values are set
    await expect(page.getByTestId("iframe-url")).toHaveValue(
      "http://localhost:8002/static/img/16x9/kaithem-tavern.avif/iframe"
    );
    await expect(page.getByTestId("iframe-window-width")).toHaveValue("1280");
    await expect(page.getByTestId("iframe-window-height")).toHaveValue("720");
    await expect(page.getByTestId("iframe-render-width")).toHaveValue("1920");
    await expect(page.getByTestId("iframe-render-height")).toHaveValue("1080");
    await expect(page.getByTestId("iframe-crop-x")).toHaveValue("320");
    await expect(page.getByTestId("iframe-crop-y")).toHaveValue("180");

    // Known trapezoid: the applied matrix3d on the source window must
    // map the 1280x720 window corners onto these (relative to tl).
    const trapezoid: Record<CornerName, Point> = {
      tl: { x: 200, y: 100 },
      tr: { x: 1100, y: 100 },
      bl: { x: 0, y: 700 },
      br: { x: 1300, y: 650 },
    };
    await setAllCorners(page, trapezoid);
    await expectSourceTransformMapsCorners(
      page,
      "IframeTestSource",
      1280,
      720,
      trapezoid,
      consoleErrors.errors
    );

    // Moving one corner must change the applied transform accordingly.
    const moved: Record<CornerName, Point> = {
      ...trapezoid,
      br: { x: 1200, y: 700 },
    };
    await setCorner(page, "br", moved.br.x, moved.br.y);
    await expectSourceTransformMapsCorners(
      page,
      "IframeTestSource",
      1280,
      720,
      moved,
      consoleErrors.errors
    );

    // Save and refresh (saving reloads the editor itself)
    await saveAndWaitForRefresh(page);

    // Verify after refresh
    await page.getByTestId("source-item-IframeTestSource").click();
    await waitForTasks(page);

    await expect(page.getByTestId("iframe-url")).toHaveValue(
      "http://localhost:8002/static/img/16x9/kaithem-tavern.avif/iframe"
    );
    await expect(page.getByTestId("iframe-window-width")).toHaveValue("1280");

    // Transform must survive reload-from-saved-data, not just live edits.
    await expectSourceTransformMapsCorners(
      page,
      "IframeTestSource",
      1280,
      720,
      moved,
      consoleErrors.errors
    );

    consoleErrors.stop();
    await logout(page);
  });

  test("Test clock source properties", async ({ page }) => {
    test.setTimeout(60_000);

    await login(page);
    await createProjectionMapper(page, "TestProjectionMapper", "testmapper1");
    await openProjectionMapperEditor(
      page,
      "TestProjectionMapper",
      "testmapper1"
    );

    // Create clock source
    await createSource(page, "clock", "ClockTestSource");
    await sleep(300);

    // Fill clock config
    await fillClockConfig(page);

    // Select and verify
    await page.getByTestId("source-item-ClockTestSource").click();
    await waitForTasks(page);

    await expect(page.getByTestId("clock-format")).toHaveValue("%H:%M");
    await expect(page.getByTestId("text-size")).toHaveValue("120");

    // Save and refresh (saving reloads the editor itself)
    await saveAndWaitForRefresh(page);

    // Verify after refresh
    await page.getByTestId("source-item-ClockTestSource").click();
    await waitForTasks(page);

    await expect(page.getByTestId("clock-format")).toHaveValue("%H:%M");
    await expect(page.getByTestId("text-size")).toHaveValue("120");

    await logout(page);
  });

  test("Test tag source with tag point", async ({ page }) => {
    test.setTimeout(120_000);

    await login(page);

    // Create tag point
    await makeTagPoint(page, "TestProjectionMapper", "test_value");
    await sleep(300);

    await createProjectionMapper(page, "TestProjectionMapper", "testmapper1");
    await openProjectionMapperEditor(
      page,
      "TestProjectionMapper",
      "testmapper1"
    );

    // Create tag source
    await createSource(page, "tag", "TagTestSource");
    await sleep(300);

    // Fill tag config
    await fillTagConfig(page, "/test_value");

    // Select and verify
    await page.getByTestId("source-item-TagTestSource").click();
    await waitForTasks(page);

    await expect(page.getByTestId("tag-name")).toHaveValue("/test_value");
    await expect(page.getByTestId("tag-format-string")).toHaveValue("%.2f");

    // Save and refresh (saving reloads the editor itself)
    await saveAndWaitForRefresh(page);

    // Verify after refresh
    await page.getByTestId("source-item-TagTestSource").click();
    await waitForTasks(page);

    await expect(page.getByTestId("tag-name")).toHaveValue("/test_value");
    await expect(page.getByTestId("tag-format-string")).toHaveValue("%.2f");

    await logout(page);
  });

  test("Test real-time sync between two windows on corner position changes", async ({
    browser,
  }) => {
    test.setTimeout(120_000);


    // Create two contexts
    const context1 = await browser.newContext();
    const page1 = await context1.newPage();
    await login(page1);
    await createProjectionMapper(page1, "TestProjectionMapper", "testmapper_sync");


    const context2 = await browser.newContext();
    const page2 = await context2.newPage();

    // page2 must be logged in too: the sync WebSocket endpoint requires
    // system_admin, unlike api/data (unauthenticated). A guest page2 loads
    // the editor and inputs fine but its socket is rejected, so it never
    // receives transform sync and corner inputs stay at defaults.
    await login(page2);

    


    // Open editor in both pages
    const mapperUrl =
      "http://localhost:8002/static/vite/kaithem/src/plugins/CorePluginProjectionMapper/html/editor.html?module=TestProjectionMapper&resource=testmapper_sync&edit=true";

    await page1.goto(mapperUrl);
    await sleep(500);

    await page2.goto(mapperUrl);
    await sleep(500);

    // Create a source in page1
    await createSource(page1, "iframe", "SyncTestSource");
    await sleep(300);
    await fillIframeConfig(
      page1,
      "http://localhost:8002/static/img/16x9/kaithem-tavern.avif"
    );

    await page1.getByTestId("save-btn").click();
    await sleep(500);
    await waitForTasks(page1);
    

    // Select source in both pages
    await page1.getByTestId("source-item-SyncTestSource").click();
    await waitForTasks(page1);

    await page2.getByTestId("source-item-SyncTestSource").click();
    await waitForTasks(page2);

    // Change corner in page1
    const cornerXTl1 = page1.getByTestId("corner-x-tl");
    await cornerXTl1.fill("250");
    await cornerXTl1.press("Enter");
    // Editor listens on `change`; blur guarantees it fires (as in setCorner).
    await cornerXTl1.blur();
    await waitForTasks(page1);

    // Verify sync in page2 with retry for websocket latency
    await expect(async () => {
      const value = await page2.getByTestId("corner-x-tl").inputValue();
      expect(value).toBe("250");
    }).toPass({ intervals: [100, 250, 500], timeout: 5000 });

    // Synced corners must also reach page2's preview element transform,
    // not just its sidebar inputs. Page1 only moved tl; tr/bl/br are still
    // the 1920x1080 creation defaults, window is 1280x720 (fillIframeConfig).
    await expectSourceTransformMapsCorners(
      page2,
      "SyncTestSource",
      1280,
      720,
      {
        tl: { x: 250, y: 0 },
        tr: { x: 1920, y: 0 },
        bl: { x: 0, y: 1080 },
        br: { x: 1920, y: 1080 },
      },
      []
    );


    await context1.close();
    await context2.close();
  });

  test("Test multiple sources with different types", async ({ page }) => {
    test.setTimeout(120_000);

    await login(page);
    await createProjectionMapper(page, "TestProjectionMapper", "testmapper_sync");

    await openProjectionMapperEditor(
      page,
      "TestProjectionMapper",
      "testmapper_sync"
    );

    // Create multiple sources
    await createSource(page, "iframe", "MultiSource1");
    await sleep(200);
    await fillIframeConfig(page, "http://example1.com");

    await createSource(page, "clock", "MultiSource2");
    await sleep(200);
    await fillClockConfig(page);

    // Verify both appear in source list
    await expect(page.getByTestId("source-item-MultiSource1")).toBeVisible();
    await expect(page.getByTestId("source-item-MultiSource2")).toBeVisible();

    // Select and verify each independently
    await page.getByTestId("source-item-MultiSource1").click();
    await waitForTasks(page);
    await expect(page.getByTestId("iframe-url")).toBeVisible();

    await page.getByTestId("source-item-MultiSource2").click();
    await waitForTasks(page);
    await expect(page.getByTestId("clock-format")).toBeVisible();

    // Save (saving reloads the editor itself)
    await saveAndWaitForRefresh(page);

    // Verify both saved

    await expect(page.getByTestId("source-item-MultiSource1")).toBeVisible();
    await expect(page.getByTestId("source-item-MultiSource2")).toBeVisible();

    await logout(page);
  });
});
