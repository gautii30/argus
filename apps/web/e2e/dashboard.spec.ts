import { expect, test, type Page } from "@playwright/test";

const API_KEY = "e2e_project_api_key_change_me";
const ACTOR_TOKEN = "e2e_actor_token_change_me";
const REVIEWER_TOKEN = "e2e_reviewer_token_change_me";

async function enter(page: Page, label: string, value: string) {
  await page.getByLabel(label).fill(value);
}

test("seven-section dashboard end-to-end journey", async ({ page }) => {
  await page.goto("/");
  await page.evaluate(() => localStorage.clear());
  await page.reload();

  await test.step("real overview responses and seven-section navigation", async () => {
    await enter(page, "Project API key", API_KEY);
    await expect(page.getByText("Synthetic events")).toBeVisible();
    await expect(page.getByText("agent_execution").first()).toBeVisible();
  });

  await test.step("overview keeps synthetic, live and benchmark sources apart", async () => {
    // Two scripted SIMULATED decisions: below the minimum sample, so no rate is invented.
    await expect(page.getByRole("heading", { name: "Synthetic test activity", exact: true })).toBeVisible();
    await expect(page.getByText("2 BLOCK / 2", { exact: true })).toBeVisible();
    await expect(page.getByText(/2 of 2 decisions \(needs ≥ 10 to report a rate\)/)).toBeVisible();
    await expect(page.getByText("No live agent traffic has been received", { exact: false })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Official tau2 benchmark runs", exact: true })).toBeVisible();
    await expect(page.getByText(/^\d+(\.\d)?%$/)).toHaveCount(0);
  });

  await test.step("seven-section navigation", async () => {

    const sections: [string, string][] = [
      ["Agents", "Agents in telemetry"],
      ["Trace Explorer", "Events"],
      ["Guardrails", "Guard decisions"],
      ["Evaluation Lab", "Imported tau2 runs"],
      ["Improvement Studio", "Failure patterns"],
      ["Live Demo", "Retail support simulation"],
      ["Overview", "Latest executions"],
    ];
    for (const [navigation, heading] of sections) {
      await page.getByRole("button", { name: navigation, exact: true }).click();
      await expect(page.getByRole("heading", { name: navigation, exact: true })).toBeVisible();
      await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
      if (navigation === "Agents") {
        await expect(page.getByText("scripted-retail-v1", { exact: true })).toBeVisible();
      }
    }
  });

  await test.step("trace drill-down exposes the persisted allowlisted payload", async () => {
    await page.getByRole("button", { name: "Trace Explorer", exact: true }).click();
    const row = page.locator("tbody tr").first();
    await expect(row).toContainText("agent_execution");
    await row.click();
    await expect(page.locator("dt").filter({ hasText: "Event type" })).toBeVisible();
    await expect(page.getByText("cancel_order", { exact: true }).first()).toBeVisible();
    await page.getByText("Stored (allowlisted) payload", { exact: true }).click();
    await expect(page.locator("pre")).toContainText('"simulation": "SIMULATED"');
  });

  await test.step("project, actor, and reviewer authorization failures surface", async () => {
    await page.getByRole("button", { name: "Overview", exact: true }).click();
    await enter(page, "Project API key", "wrong-project-key-value");
    await expect(page.getByRole("alert").first()).toContainText("Invalid API key");

    await enter(page, "Project API key", API_KEY);
    await page.getByRole("button", { name: "Live Demo", exact: true }).click();
    const run = page.getByRole("button", { name: "Run simulation" });
    await expect(run).toBeDisabled();
    await enter(page, "Actor token", "wrong-actor-token-value");
    await run.click();
    await expect(page.getByText("Invalid actor credential", { exact: true })).toBeVisible();

    await page.getByRole("button", { name: "Improvement Studio", exact: true }).click();
    await enter(page, "Reviewer token", "wrong-reviewer-token-value");
    await page.getByRole("button", { name: "Verify", exact: true }).first().click();
    await expect(page.getByText(/REVIEWER_NOT_RECOGNIZED/)).toBeVisible();

    await enter(page, "Reviewer token", REVIEWER_TOKEN);
    await page.getByRole("button", { name: "Verify", exact: true }).first().click();
    await expect(page.getByText("Verify finding: done.", { exact: true })).toBeVisible();
  });

  await test.step("evaluation lab shows the historical external calibration as saved", async () => {
    await page.getByRole("button", { name: "Evaluation Lab", exact: true }).click();
    await expect(page.getByText("HISTORICAL EXTERNAL AGENT TRAJECTORIES.", { exact: true })).toBeVisible();
    // Values from experiments/swe-judge-calibration/results/stage2-analysis-20261030.json.
    for (const value of ["0.894", "0.764", "0.783"]) {
      await expect(page.getByText(value, { exact: true }).first()).toBeVisible();
    }
    await expect(page.getByText("absolute error 0.131", { exact: false })).toBeVisible();
    // The panel opens on the evaluation split, which holds only the invalid output.
    await page.getByRole("button", { name: "judge unjudged", exact: true }).click();
    await expect(page.getByText("INVALID_JUDGE_OUTPUT", { exact: true })).toBeVisible();
    await expect(page.getByText("LEAK_MARKER", { exact: true })).toHaveCount(0);
    await page.getByRole("button", { name: "both splits", exact: true }).click();
    await expect(page.getByText("LEAK_MARKER", { exact: true })).toBeVisible();
    await expect(page.getByText("INVALID_JUDGE_OUTPUT", { exact: true })).toBeVisible();
    // External trajectories never appear among ARGUS executions.
    await page.getByRole("button", { name: "Overview", exact: true }).click();
    await expect(page.getByText("HISTORICAL EXTERNAL", { exact: false })).toHaveCount(0);
  });

  await test.step("authenticated live demo returns the real blocked control response", async () => {
    await enter(page, "Actor token", ACTOR_TOKEN);
    await page.getByRole("button", { name: "Live Demo", exact: true }).click();
    await page.getByRole("button", { name: "Run simulation" }).click();
    await expect(page.locator("pre")).toContainText('"simulation": "SIMULATED"');
    await expect(page.locator("pre")).toContainText("ORDER_NOT_CANCELLABLE");
    await expect(page.locator("pre")).toContainText('"tool_invoked": false');
  });
});
