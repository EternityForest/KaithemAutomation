import { test, expect } from "@playwright/test";
import { login, makeModule, deleteModule, sleep , waitForTasks } from "./util";

test("test", async ({ page }) => {
  test.setTimeout(2_400_000);

  await login(page);
  // Make a module to put the device in

  await makeModule(page, "devmodule");

  // Make a device
  await page.getByTestId("add-resource-button").click();
  await page.getByTestId("add-device").click();
  await page.getByLabel("Target Resource Name:").click();
  await page.getByLabel("Target Resource Name:").fill("testdevice");
  await page.getByText("Target Module: Target").click();
  await page.getByPlaceholder("Click for dropdown").click();
  await page.getByPlaceholder("Click for dropdown").selectOption("DemoDevice");
  await page.getByRole("button", { name: "Create" }).click();

  // Should be on devices page now, make sure it exists and works
  await expect(page.locator("section")).toContainText("testdevice");
  await expect(page.locator("section")).toContainText("random");

  // Go to the page for that specific device
  await page.getByRole("link", { name: "testdevice", exact: true }).click();

  await page.locator("b").filter({ hasText: "Settings" }).locator("i").click();
  await sleep(1000);
  await page
    .getByRole("textbox", { name: "root[device][fixed_number_multiplier]" })
    .fill("2");
  await sleep(1000);
  await page.getByRole("button", { name: "Save settings" }).click();

  // Back on index page

  await page.locator("article")
    .filter({ hasText: "Testdevice add_a_subdevice" })
    .getByLabel("useless_toggle")
    .click();
  
  await page.getByRole("button", { name: "Confirm" }).click();

  await page.getByTestId("device_manage_link_testdevice").click();
  await page.getByText("Settings", { exact: true }).click();
  await expect(
    page.getByRole("textbox", { name: "root[device][fixed_number_multiplier]" })
  ).toHaveValue("2");


  await sleep(1000);
  
  await expect(
    page.getByRole("link", { name: "random", exact: true })
  ).toBeVisible();
  page.once("dialog", (dialog) => {
    console.log(`Dialog message: ${dialog.message()}`);
    dialog.accept("12.0").catch(() => {});
  });
  await page.getByTestId("set-val-button-/devices/testdevice.random").click();

  await expect(page.getByTestId("val-span-/devices/testdevice.useless_toggle")).toContainText(
    "1.0"
  );

  await expect(async () => {
     await expect(page.getByTestId("val-span-/devices/testdevice.random")).toContainText("12.0");
  }).toPass({
    intervals: [1000, 2000, 10_000],
    timeout: 60_000,
  });

  await deleteModule(page, "devmodule");
});
