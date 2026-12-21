import { expect, test } from "@playwright/test";

// Issue #514: a recovered outage looks different from an unrecovered one,
// and both still read as incomplete capture.
test("capture gaps show spool recovery evidence and never read as complete", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const runId = "0199b167-0000-7000-8000-000000000021";
  const recovered = "0199b167-0000-7000-8000-000000000031";
  const lost = "0199b167-0000-7000-8000-000000000032";
  let writes = 0;
  const gapQueries: string[] = [];
  await page.route("**/v1/**", (route) => {
    const url = new URL(route.request().url());
    if (route.request().method() !== "GET") writes++;
    if (url.pathname.endsWith("/projects")) return route.fulfill({ json: { items: [project], next_cursor: null } });
    if (url.pathname.match(/\/runs$/)) return route.fulfill({ json: { items: [], next_cursor: null } });
    if (url.pathname.endsWith(`/runs/${runId}/events`)) return route.fulfill({ json: { items: [], next_cursor: null } });
    if (url.pathname.endsWith(`/runs/${runId}/capture-gaps`)) {
      gapQueries.push(url.search);
      return route.fulfill({ json: { items: [
        { event_id: "0199b167-0000-7000-8000-000000000041", stream_id: recovered, sequence: 5,
          reason: "exporter_failure", after_sequence: 4, expected_count: 3, recovery_evidence_events: 4 },
        { event_id: "0199b167-0000-7000-8000-000000000042", stream_id: lost, sequence: 2,
          reason: "exporter_failure", after_sequence: 1, expected_count: 2, recovery_evidence_events: 0 },
      ], next_cursor: null } });
    }
    return route.abort();
  });
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill(project.id);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();

  const gaps = page.getByRole("region", { name: "Capture gaps" });
  await expect(gaps.getByRole("listitem")).toHaveCount(2);
  const first = gaps.getByRole("listitem").filter({ hasText: recovered });
  const second = gaps.getByRole("listitem").filter({ hasText: lost });
  await expect(first).toHaveAttribute("data-recovery", "recovered");
  await expect(first).toContainText("Outage with recovery evidence (3 reported lost; 4 events");
  await expect(first).toContainText("Still incomplete");
  await expect(second).toHaveAttribute("data-recovery", "unrecovered");
  await expect(second).toContainText("Unrecovered loss (2 reported lost");
  await expect(second).toContainText("Still incomplete");
  await expect(gaps).toContainText("evidence of recovery, not proof");
  // React's development mode may run the effect twice; every request is the same read.
  expect(gapQueries.length).toBeGreaterThan(0);
  expect(new Set(gapQueries)).toEqual(new Set([`?project_id=${project.id}&limit=500`]));
  expect(writes).toBe(0);
});

// Review of #528: the spool count is per stream, so two outages on one stream
// that share a count covering only one of them must not both read as recovered.
test("two outages sharing one stream's spool count need both losses covered", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const runId = "0199b167-0000-7000-8000-000000000021";
  const stream = "0199b167-0000-7000-8000-000000000031";
  await page.route("**/v1/**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/projects")) return route.fulfill({ json: { items: [project], next_cursor: null } });
    if (url.pathname.match(/\/runs$/)) return route.fulfill({ json: { items: [], next_cursor: null } });
    if (url.pathname.endsWith(`/runs/${runId}/events`)) return route.fulfill({ json: { items: [], next_cursor: null } });
    if (url.pathname.endsWith(`/runs/${runId}/capture-gaps`)) {
      return route.fulfill({ json: { items: [
        { event_id: "0199b167-0000-7000-8000-000000000041", stream_id: stream, sequence: 2,
          reason: "exporter_failure", after_sequence: 1, expected_count: 3, recovery_evidence_events: 3 },
        { event_id: "0199b167-0000-7000-8000-000000000042", stream_id: stream, sequence: 9,
          reason: "exporter_failure", after_sequence: 8, expected_count: 3, recovery_evidence_events: 3 },
        { event_id: "0199b167-0000-7000-8000-000000000043", stream_id: stream, sequence: 12,
          reason: "size_limit", after_sequence: 11, expected_count: 1, recovery_evidence_events: 3 },
      ], next_cursor: null } });
    }
    return route.abort();
  });
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill(project.id);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();

  const items = page.getByRole("region", { name: "Capture gaps" }).getByRole("listitem");
  await expect(items).toHaveCount(3);
  for (const index of [0, 1]) {
    await expect(items.nth(index)).toHaveAttribute("data-recovery", "partial");
    await expect(items.nth(index)).toContainText("6 reported lost on this stream; 3 events of this stream");
    await expect(items.nth(index)).toContainText("shared by every gap of this stream");
    await expect(items.nth(index)).toContainText("Still incomplete");
  }
  await expect(items.nth(2)).toHaveAttribute("data-recovery", "unrecovered");
  await expect(items.nth(2)).toContainText("3 events of this stream delivered from a spool");
  await expect(items.nth(2)).not.toContainText("no events");
  await expect(items.nth(2)).toContainText("Still incomplete");
});

// Issue #539: gaps come in stream and sequence order, so when more pages
// exist the last stream listed may have outages on them and cannot read as
// recovered. Streams listed before it are complete.
test("the last stream on a page with more gaps never reads as recovered", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const runId = "0199b167-0000-7000-8000-000000000021";
  const done = "0199b167-0000-7000-8000-000000000031";
  const open = "0199b167-0000-7000-8000-000000000032";
  await page.route("**/v1/**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/projects")) return route.fulfill({ json: { items: [project], next_cursor: null } });
    if (url.pathname.match(/\/runs$/)) return route.fulfill({ json: { items: [], next_cursor: null } });
    if (url.pathname.endsWith(`/runs/${runId}/events`)) return route.fulfill({ json: { items: [], next_cursor: null } });
    if (url.pathname.endsWith(`/runs/${runId}/capture-gaps`)) {
      return route.fulfill({ json: { items: [
        { event_id: "0199b167-0000-7000-8000-000000000041", stream_id: done, sequence: 2,
          reason: "exporter_failure", after_sequence: 1, expected_count: 3, recovery_evidence_events: 4 },
        { event_id: "0199b167-0000-7000-8000-000000000042", stream_id: open, sequence: 5,
          reason: "exporter_failure", after_sequence: 4, expected_count: 10, recovery_evidence_events: 15 },
      ], next_cursor: "more-gaps" } });
    }
    return route.abort();
  });
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill(project.id);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();

  const gaps = page.getByRole("region", { name: "Capture gaps" });
  await expect(gaps.getByRole("listitem")).toHaveCount(2);
  await expect(gaps.getByRole("listitem").filter({ hasText: done })).toHaveAttribute("data-recovery", "recovered");
  const last = gaps.getByRole("listitem").filter({ hasText: open });
  await expect(last).toHaveAttribute("data-recovery", "partial");
  await expect(last).toContainText("more gaps of this stream may be on a page not loaded");
  await expect(last).toContainText("Still incomplete");
  await expect(gaps).toContainText("More capture gaps exist than are shown.");
});
