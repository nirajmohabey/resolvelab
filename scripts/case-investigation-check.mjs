/** Real browser; default tests intercept APIs. --live exercises a seeded local server. */
import assert from "node:assert/strict";
import path from "node:path";
import {mkdir} from "node:fs/promises";
import { chromium } from "playwright";
import { A, B, ROOT, cases, finishHarness, scenario, startHarness, within } from "./ui-race-check.mjs";

const endpoint = `/v1/cases/${A}/investigation`;
const investigationTab = page => page.getByRole("tab", {name: "Order investigation"});
const first = page => page.getByRole("button", {name: "Can this order be cancelled?"});
const followup = page => page.getByRole("button", {name: "Which policy clause applies?"});
const prepare = ({setReply}) => setReply("GET", `/v1/cases/${A}`, () => ({
  body: {...cases[0], investigation_available: true},
}));
const reference = {
  mode: "reference", order_ref: "A-100", order_status: "pending", order_version: 1,
  as_of: "2026-11-23T12:00:00Z", continuation: "first-turn-bound-to-case", question: "eligibility",
  answer: "Cancellation can be proposed for this order.", agent_answer: null,
  citations: [{title: "Cancellation policy", locator: "eligibility", text: "The order must be pending."}],
};

async function checkLive() {
  const base = new URL(process.env.BASE_URL || "http://127.0.0.1:8000");
  assert.ok(["localhost", "127.0.0.1", "[::1]"].includes(base.hostname), "Use a seeded loopback ResolveLab service");
  const browser = await chromium.launch({channel: process.env.BROWSER_CHANNEL || "chrome"});
  try {
    const page = await browser.newPage();
    await page.goto(base.href);
    await page.locator(".case-row").filter({hasText: "Please cancel my order."}).filter({hasText: "A-100"}).first().click();
    await investigationTab(page).click();
    for (const [question, button] of [["eligibility", first(page)], ["policy", followup(page)]]) {
      const [response] = await Promise.all([
        page.waitForResponse(reply => new URL(reply.url()).pathname.endsWith("/investigation") && reply.request().method() === "POST"),
        button.click(),
      ]);
      assert.equal(response.status(), 200);
      const result = await response.json();
      assert.equal(result.question, question);
      assert.equal(result.order_ref, "A-100");
      assert.ok(result.citations.some(item => item.locator.includes("eligibility")));
      const card = page.locator("#investigationTurns article").nth(question === "eligibility" ? 0 : 1);
      await card.waitFor();
      assert.ok((await card.textContent()).includes(result.answer));
      assert.ok((await card.textContent()).includes(result.as_of));
      console.log(`PASS ${question} via ${result.mode}, order ${result.order_ref} v${result.order_version}`);
    }
    const output = path.join(ROOT, "artifacts/browser");
    await mkdir(output, {recursive: true});
    await page.locator("#detail").screenshot({path: path.join(output, "case-investigation-live.png")});
  } finally {
    await browser.close();
  }
}

if (process.argv.includes("--live")) {
  await checkLive();
} else {
  await startHarness();
  try {
    await scenario("two turns retain local facts, labeled Snowflake snapshot and citation", "fixture", async ({page, setReply, waitBody}) => {
      setReply("POST", endpoint, request => {
        const params = request.postDataJSON();
        if (params.question === "eligibility") assert.deepEqual(params, {question: "eligibility"});
        else assert.deepEqual(params, {question: "policy", continuation: reference.continuation});
        return {body: {...reference, question: params.question, mode: "snowflake", agent_as_of: reference.as_of, agent_answer: "A <tag> from Snowflake"}};
      });
      await investigationTab(page).click();
      await first(page).click();
      await followup(page).click();
      await waitBody("Policy evidence loaded.");
      assert.equal(await page.locator("#investigationTurns article").count(), 2);
      assert.match(await page.locator("#investigationTurns").textContent(), /Current order \(PostgreSQL\).*v1/);
      await page.locator("#investigationTurns summary").first().click();
      assert.ok(await page.getByText("A <tag> from Snowflake", {exact: true}).first().isVisible());
      assert.equal(await page.locator("#investigationTurns tag").count(), 0);
      assert.match(await page.locator("#investigationTurns blockquote").first().textContent(), /Cancellation policy · eligibility/);
    }, {prepare});
    await scenario("stale follow-up clears the old decision and offers a fresh check", "fixture", async ({page, setReply, waitBody}) => {
      setReply("POST", endpoint, request => request.postDataJSON().question === "eligibility" ? {body: reference} :
        {status: 409, body: {error: {code: "stale_investigation", message: "The order changed. Start again."}}});
      await investigationTab(page).click();
      await first(page).click();
      await waitBody("Local reference");
      await followup(page).click();
      await waitBody("The order changed. Start again.");
      assert.equal(await page.locator("#investigationTurns article").count(), 0);
      await page.getByRole("button", {name: "Check eligibility again"}).click();
      await followup(page).waitFor();
    }, {prepare});
    await scenario("a late investigation cannot appear on another case", "fixture", async ({page, hold, release, waitHeader}) => {
      const pending = hold("POST", endpoint, {body: reference});
      await investigationTab(page).click();
      await first(page).click();
      await within(pending.observed.promise, "investigation request");
      await page.locator(`[data-case="${B}"]`).click();
      await waitHeader("B");
      await release(pending);
      assert.equal(await investigationTab(page).count(), 0);
      assert.equal(await page.locator("#investigationTurns").count(), 0);
    }, {prepare});
  } finally {
    await finishHarness(path.join(ROOT, "artifacts/browser/case-investigation-results.json"), 3);
  }
}
