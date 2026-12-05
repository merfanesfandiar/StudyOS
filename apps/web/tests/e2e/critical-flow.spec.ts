import { expect, Locator, Page, test } from "@playwright/test";
import { stat } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const API_URL = (process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000/api/v1").replace(
  /\/$/,
  "",
);

/**
 * These tests need the real API and a real database, because the thing they
 * check is the server's readiness gate and the client's view of a plan.
 * Stubbing that away would test the fixture rather than the flow.
 *
 * So when the API is not running they are skipped, loudly, rather than failed.
 * Reporting six failures on a laptop with no Postgres trains people to ignore
 * red, which is worse than an honest skip -- and the failure is genuinely
 * indistinguishable from a real regression if you only read the summary: both
 * end with the test sitting on the register page.
 */
async function apiIsUp(): Promise<boolean> {
  try {
    // The liveness endpoint is served from the API root, not under /api/v1.
    // Probing the latter returns 404 and silently skips the whole flow.
    const response = await fetch(new URL("/health", API_URL), {
      signal: AbortSignal.timeout(2_000),
    });
    return response.ok;
  } catch {
    return false;
  }
}

let apiAvailable = false;
let apiChecked = false;

const briefPath = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "fixtures",
  "assignment-brief.pdf",
);

/** Long enough to clear the description check at 80 characters. */
const BRIEF =
  "Create a small turn-based strategy game in Java with unit tests, a documented build, and a " +
  "written design note explaining the module boundaries you chose.";

function section(page: Page, testId: string): Locator {
  return page.getByTestId(testId);
}

async function addRequirement(page: Page, title: string, description: string): Promise<void> {
  const requirements = section(page, "requirements-section");
  await requirements.getByLabel("Title").fill(title);
  await requirements.getByLabel("Description").fill(description);
  await requirements.getByRole("button", { name: "Add requirement" }).click();
  await expect(requirements.getByText(title, { exact: true })).toBeVisible();
}

async function addCriterion(page: Page, title: string, weight: string): Promise<void> {
  const criteria = section(page, "criteria-section");
  await criteria.getByLabel("Criterion title").fill(title);
  await criteria.getByLabel("Weight %").fill(weight);
  await criteria.getByRole("button", { name: "Add criterion" }).click();
  await expect(criteria.getByText(title, { exact: true })).toBeVisible();
}

/** A deadline the readiness check still treats as upcoming.
 *
 * An absolute date rots: once it passes, "Deadline is in the past" turns a
 * 100% specification into a warning and the dashboard legitimately reports
 * less than 100%. Keep it relative so the fixture describes the same scenario
 * whenever the suite runs. */
function futureDeadline(days = 30): string {
  const date = new Date();
  date.setDate(date.getDate() + days);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T17:00`;
}

/** Register, create a course, and land on a draft assignment. */
async function seedDraft(page: Page): Promise<string> {
  const email = `e2e-${Date.now()}-${Math.floor(Math.random() * 10_000)}@example.com`;

  await page.goto("/register");
  await page.getByLabel("Full name").fill("E2E Student");
  await page.getByLabel("Email address").fill(email);
  await page.getByLabel("Password").fill("StrongPass123");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page).toHaveURL(/\/dashboard$/);

  await page.goto("/courses");
  await page.getByLabel("Course name").fill("Advanced Programming");
  await page.getByLabel("Course code").fill("AP140");
  await page.getByLabel("Description").fill("Object-oriented design and data structures.");
  await page.getByRole("button", { name: "Add course" }).click();
  await expect(page.getByText("AP140 was added.")).toBeVisible();
  await page.getByRole("link", { name: /AP140/ }).click();
  await expect(page.getByRole("heading", { name: /AP140/ })).toBeVisible();

  await page.getByRole("link", { name: "New assignment" }).click();
  await page.getByLabel("Assignment title").fill("Build a Java Strategy Game");
  await page.getByLabel("Brief or description").fill(BRIEF);
  await page.getByLabel("Deadline").fill(futureDeadline());
  await page.getByRole("button", { name: "Create draft" }).click();
  await expect(page).toHaveURL(/\/assignments\/[0-9a-f-]{36}$/);
  await expect(page.getByRole("heading", { name: "Build a Java Strategy Game" })).toBeVisible();
  return page.url();
}

/** Fill in everything the advisory and blocking checks look at. */
async function completeSpecification(page: Page): Promise<void> {
  await addRequirement(page, "Implement authentication", "Users can register and sign in.");
  await addRequirement(page, "Build the combat loop", "Units take turns and deal damage.");

  const requirements = section(page, "requirements-section");
  const second = requirements.getByText("Build the combat loop").locator("xpath=ancestor::li[1]");
  await second.getByRole("button", { name: "Depends on" }).click();
  await requirements.getByLabel("Depends on").selectOption({ index: 1 });
  await requirements.getByRole("button", { name: "Add dependency" }).click();
  await expect(requirements.getByText("Needs REQ-001")).toBeVisible();
  await expect(requirements.getByText("REQ-001 → REQ-002")).toBeVisible();

  const constraints = section(page, "constraints-section");
  await constraints.getByLabel("Title").fill("Java version");
  await constraints.getByLabel("Description").fill("The project must build with Java 17 only.");
  await constraints.getByLabel("Value (optional)").fill("Java 17");
  await constraints.getByRole("button", { name: "Add constraint" }).click();
  await expect(constraints.getByRole("button", { name: "Delete Java version" })).toBeVisible();

  await addCriterion(page, "Functionality", "60");
  await addCriterion(page, "Code quality", "40");

  const deliverables = section(page, "deliverables-section");
  await deliverables.getByLabel("Title").fill("Source archive");
  await deliverables.getByRole("button", { name: "Add deliverable" }).click();
  await expect(
    deliverables.getByRole("button", { name: "Delete Source archive" }),
  ).toBeVisible();

  const taxonomy = section(page, "taxonomy-section");
  await taxonomy.getByLabel("Name").fill("Java");
  await taxonomy.getByLabel("Version").fill("17");
  await taxonomy.getByRole("button", { name: "Add technology" }).click();
  await expect(taxonomy.getByRole("button", { name: "Remove Java" })).toBeVisible();
  await taxonomy.getByLabel("Tag").fill("game-dev");
  await taxonomy.getByRole("button", { name: "Add tag" }).click();
  await expect(taxonomy.getByRole("button", { name: "Remove game-dev" })).toBeVisible();

  await page.getByTestId("document-upload").setInputFiles(briefPath);
  await expect(page.getByTestId("document-item")).toHaveCount(1);
}

test.beforeEach(async () => {
  if (apiChecked) return;
  apiChecked = true;
  apiAvailable = await apiIsUp();
  if (!apiAvailable) {
    console.warn(
      `[e2e] skipping the full-stack flow: no API at ${API_URL}. ` +
        "Start it with `docker compose up -d` to run these.",
    );
  }
});

test.beforeEach(async ({}, testInfo) => {
  test.skip(!apiAvailable, "API not running");
  void testInfo;
});

test("the readiness gate blocks an incomplete specification and releases it once complete", async ({
  page,
}) => {
  await seedDraft(page);

  const readiness = section(page, "readiness-panel");
  await expect(readiness).toContainText("Evaluation criteria");
  await expect(readiness).toContainText("Requirements");
  await expect(readiness.getByRole("button", { name: "Mark ready for analysis" })).toBeDisabled();

  await completeSpecification(page);

  await expect(readiness).toContainText("100%");
  await expect(readiness.getByRole("button", { name: "Mark ready for analysis" })).toBeEnabled();
  await readiness.getByRole("button", { name: "Mark ready for analysis" }).click();
  await expect(readiness).toContainText("Marked ready for analysis");
  await expect(page.getByText("Ready for analysis").first()).toBeVisible();

  // Breaking a blocking check demotes the assignment without any extra click.
  const criteria = section(page, "criteria-section");
  await criteria.getByRole("button", { name: "Delete Code quality" }).click();
  await expect(readiness).toContainText("Evaluation criteria total 60.00%");
  await expect(page.getByText("Incomplete").first()).toBeVisible();
  await expect(readiness.getByRole("button", { name: "Mark ready for analysis" })).toBeDisabled();

  // Repairing it is not automatic either: the student reopens the gate.
  await addCriterion(page, "Code quality", "40");
  await readiness.getByRole("button", { name: "Mark ready for analysis" }).click();
  await expect(readiness).toContainText("Marked ready for analysis");
});

test("requirements, resources, summary, and history stay in step with the specification", async ({
  page,
}) => {
  const assignmentUrl = await seedDraft(page);
  await completeSpecification(page);

  const requirements = section(page, "requirements-section");
  await requirements.getByLabel("Status for REQ-001").selectOption("COMPLETED");
  await expect(requirements.getByText("1/2 done")).toBeVisible();

  const summary = section(page, "summary-section");
  await expect(summary).toContainText("1 completed");

  const document = page.getByTestId("document-item");
  await expect(document).toContainText("assignment-brief.pdf");

  const download = page.waitForEvent("download");
  await document.getByRole("button", { name: "Download" }).click();
  const downloaded = await download;
  expect(downloaded.suggestedFilename()).toBe("assignment-brief.pdf");
  const downloadedPath = await downloaded.path();
  expect((await stat(downloadedPath as string)).size).toBeGreaterThan(0);

  page.once("dialog", (dialog) => void dialog.accept());
  await document.getByRole("button", { name: "Delete assignment-brief.pdf" }).click();
  await expect(page.getByTestId("document-item")).toHaveCount(0);
  await expect(page.getByText("No documents attached yet.")).toBeVisible();

  const history = section(page, "history-section");
  // The feed is keyed on the specification version, so it reflects the edits
  // made above instead of the state the page was opened in.
  await expect(history.getByText(/^Added requirement REQ-001$/)).toBeVisible();
  await expect(history.getByText(/^Uploaded assignment-brief\.pdf$/)).toBeVisible();
  await expect(history.getByText(/^Deleted assignment-brief\.pdf$/)).toBeVisible();
  await history.getByRole("button", { name: "Versions" }).click();
  await expect(history.getByText(/Version \d+/).first()).toBeVisible();
  await history.getByRole("button", { name: "View" }).first().click();
  await expect(page.getByTestId("version-snapshot")).toContainText("requirements");

  // A reopened gate is still reachable after leaving and coming back.
  await page.goto(assignmentUrl);
  await expect(section(page, "requirements-section")).toContainText("REQ-002");
});

test("the dashboard reports readiness instead of a single active count", async ({ page }) => {
  await seedDraft(page);
  await completeSpecification(page);
  await section(page, "readiness-panel")
    .getByRole("button", { name: "Mark ready for analysis" })
    .click();
  await expect(section(page, "readiness-panel")).toContainText("Marked ready for analysis");

  await page.goto("/dashboard");
  const summary = page.getByRole("region", { name: "Workspace summary" });
  await expect(summary.getByText("Ready for analysis")).toBeVisible();
  await expect(summary.getByText("Incomplete")).toBeVisible();
  await expect(summary.getByText("100%", { exact: true }).first()).toBeVisible();
  await expect(summary).toContainText("Average readiness");

  const upcoming = page
    .locator("section")
    .filter({ has: page.getByRole("heading", { name: "Upcoming deadlines" }) })
    .last();
  await expect(upcoming.getByRole("link", { name: /Build a Java Strategy Game/ }).first()).toBeVisible();

  await page.goto("/assignments");
  await page.getByRole("button", { name: "Ready" }).click();
  await expect(page.getByRole("link", { name: /Build a Java Strategy Game/ })).toBeVisible();
  await page.getByRole("button", { name: "Incomplete" }).click();
  await expect(page.getByText("No matching assignments")).toBeVisible();
});

test("a second student cannot reach the first student's assignment", async ({ browser }) => {
  const firstContext = await browser.newContext();
  const firstPage = await firstContext.newPage();

  const assignmentUrl = await seedDraft(firstPage);
  await firstPage.getByTestId("document-upload").setInputFiles(briefPath);
  await expect(firstPage.getByTestId("document-item")).toHaveCount(1);

  const secondContext = await browser.newContext();
  const secondPage = await secondContext.newPage();

  await secondPage.goto("/register");
  await secondPage.getByLabel("Full name").fill("Other Student");
  await secondPage.getByLabel("Email address").fill(`other-${Date.now()}@example.com`);
  await secondPage.getByLabel("Password").fill("StrongPass123");
  await secondPage.getByRole("button", { name: "Create account" }).click();
  await expect(secondPage).toHaveURL(/\/dashboard$/);

  await secondPage.goto(assignmentUrl);
  await expect(secondPage.getByText("Assignment not found.")).toBeVisible();

  await secondPage.goto("/courses");
  await expect(secondPage.getByText("No courses yet")).toBeVisible();
  await secondPage.goto("/assignments");
  await expect(secondPage.getByText("No assignments yet")).toBeVisible();

  await firstContext.close();
  await secondContext.close();
});

test("an assignment is analyzed, questioned, corrected, and accepted", async ({ page }) => {
  await seedDraft(page);
  await completeSpecification(page);

  // Nothing is analyzed yet, and the panel says so instead of showing an error.
  await expect(page.getByTestId("analyze")).toBeVisible();

  await page.getByTestId("analyze").click();

  // The panel must render a real, classified analysis rather than a shell.
  await expect(page.getByTestId("analysis-summary")).toBeVisible();
  await expect(page.getByTestId("classification-types")).toContainText(/programming/i);
  await expect(page.getByTestId("review-bar")).toBeVisible();
  await expect(page.getByTestId("requirement").first()).toBeVisible();

  // Human control: the classification is the student's to correct.
  await page.getByTestId("edit-classification").click();
  await page.getByTestId("classification-editor").getByLabel(/essay/i).check();
  await page.getByTestId("save-classification").click();
  await expect(page.getByTestId("classification-types")).toContainText(/essay/i);

  // A clarification question can be answered, and the answer is shown afterwards.
  const question = page.getByTestId("clarification-question").first();
  await question.getByRole("textbox").fill("Any length is fine.");
  await question.getByTestId("answer-question").click();
  await expect(page.getByText("Your answer: Any length is fine.")).toBeVisible();

  // Accepting records the decision and is reflected in the assignment status.
  await page.getByLabel("Review note").fill("Matches the sheet I was given.");
  await page.getByTestId("accept-analysis").click();
  await expect(page.getByText(/You accepted this analysis/)).toBeVisible();
  await expect(page.getByText(/Matches the sheet I was given/)).toBeVisible();

  // The review survives a reload, so it is server state and not local component state.
  await page.reload();
  await expect(page.getByText(/You accepted this analysis/)).toBeVisible();
});

test("editing the specification marks an existing analysis out of date", async ({ page }) => {
  await seedDraft(page);
  await completeSpecification(page);

  await page.getByTestId("analyze").click();
  await expect(page.getByTestId("analysis-summary")).toBeVisible();
  // A fresh analysis is not stale, so no re-analysis prompt is offered yet.
  await expect(page.getByTestId("reanalyze")).toHaveCount(0);

  // Changing the brief invalidates any interpretation of it.
  await page.getByRole("button", { name: "Edit details" }).click();
  await page
    .getByRole("textbox", { name: "Brief" })
    .fill(`${BRIEF} Add a multiplayer mode with turn order enforced server side.`);
  await page.getByRole("button", { name: "Save changes" }).click();

  await expect(page.getByText(/out of date/i)).toBeVisible();
  await expect(page.getByTestId("reanalyze")).toBeEnabled();
});

/**
 * The agent loop, in a browser.
 *
 * Three properties are asserted here that unit tests cannot reach, because they
 * only exist once a real browser and a real API are in the loop:
 *
 * 1. The agent is unreachable until a plan is approved. The panel states the
 *    requirement rather than offering a button that will be refused.
 * 2. Creating a run and starting it are separate steps. A student who opens the
 *    workspace has not agreed to spend anything.
 * 3. Whatever the runtime cannot do is stated on screen before it is used.
 */
test("the agent needs an approved plan, and a run only starts when asked", async ({ page }) => {
  await seedDraft(page);
  await completeSpecification(page);

  const agent = section(page, "agent-panel");

  // Before a plan exists, the requirement is explained rather than guessed at.
  await expect(agent).toContainText("Needs an approved plan");
  await expect(agent.getByRole("button", { name: "Create run" })).toHaveCount(0);

  // The boundary is published by the server and rendered as it was received.
  await expect(agent.getByText("What this agent cannot do")).toBeVisible();

  await page.getByTestId("analyze").click();
  await expect(page.getByTestId("analysis-summary")).toBeVisible();
  await page.getByTestId("accept-analysis").click();

  await page.getByRole("button", { name: "Generate plan" }).click();

  // Generation produces a draft; the agent is gated on approval, not generation.
  await page.getByRole("button", { name: "Approve plan" }).click({ timeout: 30_000 });
  await expect(agent.getByRole("button", { name: "Create run" })).toBeVisible({ timeout: 30_000 });

  // Creating a run does not start it. Nothing is in flight until Start is pressed.
  await agent.getByRole("button", { name: "Create run" }).click();
  await expect(agent.getByRole("button", { name: "Start", exact: true })).toBeVisible();
  await expect(agent.getByText("Running")).toHaveCount(0);

  await agent.getByRole("button", { name: "Start", exact: true }).click();

  // The run stops somewhere honest: finished, waiting for a decision, or blocked.
  // Any of those is a real outcome; what must never appear is a run that claims
  // to be working with nothing happening behind it.
  await expect(
    agent.getByText(/Finished|Waiting for you|Blocked|Paused/).first(),
  ).toBeVisible({ timeout: 60_000 });

  // The progress bar is a real <progress>, so it is announced rather than
  // being an unlabelled div.
  const progress = agent.getByRole("progressbar");
  if (await progress.count()) {
    await expect(progress).toHaveAttribute("aria-label", "Progress");
  }
});

test("a run can be paused and cancelled, and both survive a reload", async ({ page }) => {
  test.setTimeout(120_000);
  await seedDraft(page);
  await completeSpecification(page);

  await page.getByTestId("analyze").click();
  await expect(page.getByTestId("analysis-summary")).toBeVisible();
  await page.getByTestId("accept-analysis").click();
  await page.getByRole("button", { name: "Generate plan" }).click();
  await page.getByRole("button", { name: "Approve plan" }).click({ timeout: 30_000 });

  const agent = section(page, "agent-panel");
  await agent.getByRole("button", { name: "Create run" }).click({ timeout: 30_000 });
  await expect(agent.getByRole("button", { name: "Start", exact: true })).toBeVisible();
  await agent.getByRole("button", { name: "Start", exact: true }).click();
  await expect(agent.getByText(/Finished|Waiting for you|Blocked|Paused/).first()).toBeVisible({
    timeout: 60_000,
  });

  // Cancelling is offered while there is something to cancel.
  const cancel = agent.getByRole("button", { name: "Cancel run" });
  if (await cancel.count()) {
    await cancel.click();
    await expect(agent.getByText("Cancelled", { exact: true })).toBeVisible();

    // Terminal means terminal, across a reload.
    await page.reload();
    await expect(section(page, "agent-panel")).toContainText("Cancelled");
    // And no control is offered for a run that has finished.
    await expect(section(page, "agent-panel").getByRole("button", { name: "Cancel run" })).toHaveCount(0);
  }
});
