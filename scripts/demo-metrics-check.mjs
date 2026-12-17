// Exercise the real signed-out workbench without contacting the API, portfolio, or GA.
import assert from "node:assert/strict";
import { chromium } from "playwright";
import { config } from "./neon-provider-fixture.mjs";

const app = "https://resolvelab-blush.vercel.app";
const portfolio = "https://portfolio-niraj-mohabeys-projects.vercel.app";
const receiver = portfolio + "/demo-metrics.html";
const browser = await chromium.launch(process.env.CHROMIUM_PATH
  ? { executablePath: process.env.CHROMIUM_PATH } : { channel: "chrome" });
try {
  for (const mode of ["included", "excluded", "dnt", "gpc", "preview"]) {
    const context = await browser.newContext({ serviceWorkers: "block" });
    const origin = mode === "preview" ? "https://preview.invalid" : app;
    let frames = 0;
    await context.route("**/*", route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.href === receiver) {
        frames++;
        assert.equal(request.headers().referer, undefined);
        return route.fulfill({ contentType: "text/html", body:
          "<script>window.messages=[];onmessage=e=>messages.push(e.data)</script>" });
      }
      if (url.origin !== origin || request.method() !== "GET") return route.abort();
      if (url.pathname === "/") return route.fulfill({ path: "web/index.html" });
      if (url.pathname.startsWith("/static/")) return route.fulfill({ path: "web/" + url.pathname.slice(8) });
      if (url.pathname === "/v1/auth/config") return route.fulfill({ json: config });
      if (url.pathname === "/auth/get-session") return route.fulfill({ body: "null", contentType: "application/json" });
      return route.abort();
    });
    const page = await context.newPage();
    await page.addInitScript(mode => {
      if (mode === "dnt") Object.defineProperty(navigator, "doNotTrack", { value: "1" });
      if (mode === "gpc") Object.defineProperty(navigator, "globalPrivacyControl", { value: true });
    }, mode);
    await page.goto(origin + "/?private=unused" + (mode === "excluded" ? "#analytics-excluded" : ""),
      { referer: portfolio + "/projects/resolvelab" });
    await page.locator("#loginEmail").waitFor();
    if (mode === "excluded") {
      await page.goto(origin + "/");
      await page.locator("#loginEmail").waitFor();
    }
    if (mode === "included") {
      const frame = page.frame({ url: receiver });
      assert.equal(frames, 1);
      assert.deepEqual(await frame.evaluate(() => [innerWidth, innerHeight]), [1, 1]);
      const [report] = await Promise.all([
        page.waitForEvent("popup"),
        page.getByRole("link", { name: /Saved regression report/ }).click(),
      ]);
      assert.equal(report.url(), app + "/static/reports/workflow-evaluation.html");
      await frame.waitForFunction(() => messages.length >= 2);
      const clientId = await page.evaluate(() => localStorage.getItem("portfolio.demo.client"));
      assert.ok(clientId);
      const channel = "portfolio-demo-v1";
      assert.deepEqual(await frame.evaluate(() => messages), [
        { channel, type: "open", path: "/", clientId, fromPortfolio: true },
        { channel, type: "action", action: "open_report" },
      ]);
    } else {
      assert.equal(frames, 0);
      assert.equal(await page.evaluate(() => localStorage.getItem("portfolio.demo.client")), null);
    }
    await context.close();
    console.log("PASS demo metrics", mode);
  }
} finally {
  await browser.close();
}
