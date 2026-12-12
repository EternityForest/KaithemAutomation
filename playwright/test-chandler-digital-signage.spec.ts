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
  
  await page.getByRole("button", { name: "Set(slide)" }).first().click();

  await page.getByTestId("close-cue-media").click();
  await page.getByTestId("close-group").click();

  //Use the slideshow preview window
  await expect(page.getByRole("article")).toContainText("(slideshow)");
  await page.locator("summary").filter({ hasText: "(slideshow)" }).click();
  await expect(
    page.frameLocator("article iframe").getByRole("img")
  ).toBeVisible();

  // TODO: Make sure the slide actually changes

  await deleteModule(page, "test_digital_signage");

  await logout(page);
});
