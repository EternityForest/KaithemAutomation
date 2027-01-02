import { test, expect } from "@playwright/test";
import { login, logout, makeModule, deleteModule, sleep, waitForTasks } from "./util";

test("test", async ({ page }) => {
  test.setTimeout(120_000);

  await login(page);

  await page.getByRole("link", { name: "󱒕 Modules" }).click();

  //Make a media folder and put a png there

  await makeModule(page, "test_digital_signage");

  await page.getByTestId("add-resource-button").click();
  await page.getByTestId("add-folder").click();
  await page.getByLabel("Name").click();
  await page.getByLabel("Name").fill("media");
  await page.getByRole("button", { name: "Submit" }).click();
  await page.getByRole("link", { name: "media" }).click();
  await page.getByTestId("add-resource-button").click();

  await page.getByTestId("add-file").click();
  await page.locator("#upload").setInputFiles("badges/linux.png");
  await page.getByTestId('filename').fill("linux.png")
  await page.getByRole("button", { name: "Upload" }).click();

  await page.getByRole("link", { name: "test_digital_signage" }).click();
  await page.getByTestId("add-resource-button").click();

  await page.getByTestId("add-chandler_board").click();
  await page.getByLabel("Resource Name").click();
  await page.getByLabel("Resource Name").fill("board1");
  await page.getByRole("button", { name: "Submit" }).click();

  await page.getByRole("link", { name: "󱒕 Modules" }).click();
  await page.getByRole("link", { name: "test_digital_signage" }).click();
  await page.getByRole("link", { name: "󰏬 Edit" }).click();

  page.once("dialog", (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept("signage").catch(() => {});
  });
  
  await page.getByTestId("add-group-button").click();

  await sleep(250);
  await waitForTasks(page);

  //Set the slide for the cue
  await page.getByRole("button", { name: "signage" }).click();
  await page.getByRole("button", { name: "Media" }).click();
  await page.locator("#cueMediaDialog").getByText("<TOP DIRECTORY>").click();
   await page
    .getByTestId("media-browser-container")
    .getByText("Builtin", { exact: true })
     .click();
     await page
    .getByTestId("media-browser-container")
    .getByText("img/", { exact: true })
       .click();
  
  await page
    .getByTestId("media-browser-container")
    .locator("tr")
    .filter({ hasText: "banner.avif" })
    .getByRole("button", { name: "Add play (screen)" })
    .click();

  await page.getByTestId("close-cue-media").click();
  await page.getByTestId("close-group").click();

  // Media commands only run when a cue is entered, so restart the group
  const card = page.getByRole("article");
  page.once("dialog", (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept().catch(() => {});
  });
  await card.getByRole("button", { name: "Stop" }).click();
  await expect(card.locator("button.success")).toHaveCount(0);
  await card.getByRole("button", { name: "Go!" }).click();
  await expect(card.locator("button.success")).toHaveCount(1);

  //Use the slideshow preview window
  await expect(card).toContainText("(slideshow)");
  await page.locator("summary").filter({ hasText: "(slideshow)" }).click();
  const slide = page.frameLocator("article iframe").locator("img");
  await expect(slide).toBeVisible();
  // Check that the file really loaded, not just that there is an element
  await expect
    .poll(() => slide.evaluate((e: HTMLImageElement) => e.naturalWidth))
    .toBeGreaterThan(1);

  // TODO: Make sure the slide actually changes

  await deleteModule(page, "test_digital_signage");

  await logout(page);
});
