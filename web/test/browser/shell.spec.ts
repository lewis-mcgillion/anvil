import { expect, test, type Page, type Route } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

test("deletion status enforces project scope and confirmation never submits", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const deletionId = "0199b167-0000-7000-8000-000000000021";
  let writes = 0;
  await page.route("**/v1/**", (route) => {
    if (route.request().method() !== "GET") writes++;
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/projects")) return route.fulfill({ json: { items: [project], next_cursor: null } });
    if (url.pathname.match(/\/runs(\?|$)/)) return route.fulfill({ json: { items: [], next_cursor: null } });
    if (url.searchParams.get("project_id") !== project.id) return route.fulfill({ status: 403, json: {} });
    return route.fulfill({ json: { id: deletionId, project_id: project.id, status: "queued" } });
  });
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Deletion ID").fill(deletionId);
  await page.getByRole("button", { name: "Inspect deletion status" }).click();
  await expect(page.getByText("Deletion status: queued")).toBeVisible();
  await page.getByLabel("Target ID").fill(deletionId);
  await page.getByLabel("Exact confirmation").fill(`${project.id}:run:${deletionId}`);
  await expect(page.getByRole("status", { name: "Deletion confirmation" })).toContainText("Confirmed locally");
  await expect(page.getByRole("button", { name: "Deletion submission unavailable" })).toBeDisabled();
  expect(writes).toBe(0);
});

test("10k-event read-only timeline renders a bounded viewport and seeks", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const runId = "0199b167-0000-7000-8000-000000000021";
  let executionCalls = 0;
  await page.route("**/v1/**", (route) => {
    const url = new URL(route.request().url());
    if (route.request().method() !== "GET") executionCalls++;
    if (url.pathname.endsWith("/projects")) return route.fulfill({ json: { items: [project], next_cursor: null } });
    if (url.pathname.match(/\/runs\?/)) return route.fulfill({ json: { items: [], next_cursor: null } });
    if (url.pathname.endsWith(`/runs/${runId}/events`)) return route.fulfill({ json: {
      items: Array.from({ length: 10000 }, (_, index) => ({
        schema_version: "1", event_id: `0199b167-0000-7000-8000-${String(index).padStart(12, "0")}`,
        run_id: runId, stream_id: project.id, sequence: index, type: "llm.token.chunk",
        occurred_at: "2026-01-01T12:00:00Z", payload: { text: `Chunk ${index}` },
      })), next_cursor: null,
    } });
    return route.abort();
  });
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect(page.getByText("10000 events loaded", { exact: false })).toBeVisible();
  await expect(page.locator(".event-row")).toHaveCount(24);
  await page.getByLabel("Show streaming model chunks only").check();
  await expect(page.locator(".event-row")).toHaveCount(0);
  await page.getByLabel("Show streaming model chunks only").uncheck();
  await expect(page.locator(".event-row")).toHaveCount(24);
  await page.getByLabel("Seek to event").fill("9999");
  await expect(page.getByText("Chunk 9998")).toBeVisible();
  expect(executionCalls).toBe(0);
});

test("comparison findings escape injection and keep judge results separate", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const comparisonId = "0199b167-0000-7000-8000-000000000021";
  let writes = 0;
  await page.route("**/v1/**", (route) => {
    if (route.request().method() !== "GET") writes++;
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/projects")) return route.fulfill({ json: { items: [project], next_cursor: null } });
    if (path.match(/\/runs(\?|$)/)) return route.fulfill({ json: { items: [], next_cursor: null } });
    if (path.endsWith("/divergences")) return route.fulfill({ json: { items: [
      { id: project.id, category: "changed_tool_args", summary: "<img src=x onerror=alert(1)>",
        evidence_event_ids: [project.id] },
      { id: comparisonId, category: "ambiguous_alignment", summary: "Missing branch",
        evidence_event_ids: [] },
    ], next_cursor: null } });
    return route.fulfill({ json: { id: comparisonId, status: "succeeded", deterministic: "fail",
      judge: "not_run", infrastructure: "ok", alignment_confidence: "ambiguous" } });
  });
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Comparison ID").fill(comparisonId);
  await page.getByRole("button", { name: "Inspect comparison" }).click();
  await expect(page.getByText("Deterministic: fail")).toBeVisible();
  await expect(page.getByText("Judge: not_run")).toBeVisible();
  await expect(page.getByText("Missing branch")).toBeVisible();
  await expect(page.getByText("<img src=x onerror=alert(1)>")).toBeVisible();
  expect(await page.locator("img").count()).toBe(0);
  expect(writes).toBe(0);
});

test("re-execution preview requires authorization and never submits jobs", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  let submissions = 0;
  await page.route("**/v1/**", (route) => {
    if (route.request().method() !== "GET") submissions++;
    return route.fulfill({ json: { items: [project], next_cursor: null } });
  });
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await expect(page.getByRole("button", { name: "Re-execution unavailable" })).toBeDisabled();
  await page.getByLabel("Pinned agent version").fill("agent-v1");
  await page.getByLabel("Model mode").selectOption("live");
  await expect(page.getByRole("status", { name: "Re-execution validation" })).toContainText("Isolated runner is unavailable");
  await page.getByLabel("I explicitly authorize live model requests").check();
  await expect(page.getByRole("button", { name: "Re-execution unavailable" })).toBeDisabled();
  await expect(page.getByText("Production tools remain mocked", { exact: false })).toBeVisible();
  expect(submissions).toBe(0);
});


test("event inspector rejects malformed event pages without displaying them", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  await page.route("**/v1/projects?*", (route) => route.fulfill({ json: { items: [project], next_cursor: null } }));
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => route.fulfill({ json: {
    items: [{ event_id: project.id, run_id: project.id, stream_id: project.id,
      type: "run.started", sequence: 0 }], next_cursor: null,
  } }));
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill("0199b167-0000-7000-8000-000000000021");
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect(page.getByRole("alert")).toContainText("invalid run event page");
  await expect(page.locator(".event-row")).toHaveCount(0);
});

test("event inspector rejects invalid payloads even with matching run IDs", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const runId = "0199b167-0000-7000-8000-000000000021";
  await page.route("**/v1/projects?*", (route) => route.fulfill({ json: { items: [project], next_cursor: null } }));
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => route.fulfill({ json: {
    items: [{ schema_version: "1", event_id: project.id, run_id: runId, stream_id: project.id,
      type: "run.started", sequence: 0, occurred_at: "2026-01-01T12:00:00Z", payload: null }],
    next_cursor: null,
  } }));
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect(page.getByRole("alert")).toContainText("invalid run event page");
  await expect(page.locator(".event-row")).toHaveCount(0);
});

test("event pagination rejects a repeated cursor", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const runId = "0199b167-0000-7000-8000-000000000021";
  await page.route("**/v1/projects?*", (route) => route.fulfill({ json: { items: [project], next_cursor: null } }));
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => route.fulfill({ json: {
    items: [{ schema_version: "1", event_id: project.id, run_id: runId, stream_id: project.id,
      type: "run.started", sequence: 0, occurred_at: "2026-01-01T12:00:00Z", payload: {} }],
    next_cursor: "repeated",
  } }));
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();
  await page.getByRole("button", { name: "Load more events" }).click();
  await expect(page.getByRole("alert")).toContainText("repeated an event cursor");
});

test("timeline shows observed causal branches and missing parents", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const runId = "0199b167-0000-7000-8000-000000000021";
  const streamB = "0199b167-0000-7000-8000-000000000032";
  const firstEvent = "0199b167-0000-7000-8000-000000000041";
  await page.route("**/v1/projects?*", (route) => route.fulfill({ json: { items: [project], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => route.fulfill({ json: {
    items: [
      { schema_version: "1", event_id: firstEvent, run_id: runId, stream_id: project.id,
        sequence: 0, type: "run.started", occurred_at: "2026-01-01T12:00:00Z", payload: {} },
      { schema_version: "1", event_id: "0199b167-0000-7000-8000-000000000042", run_id: runId,
        stream_id: streamB, sequence: 0, type: "model.chunk", occurred_at: "2026-01-01T12:00:01Z",
        parent_event_ids: [firstEvent, "0199b167-0000-7000-8000-000000000099"], payload: {} },
    ], next_cursor: null,
  } }));
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect(page.getByRole("listitem").filter({ has: page.getByRole("button", { name: `Stream ${streamB}` }) }))
    .toContainText("1 parent references unavailable");
  await page.getByRole("button", { name: `Stream ${streamB}`, exact: true }).click();
  await expect(page.locator(".event-row")).toHaveCount(1);
  await page.getByLabel("Show streaming model chunks only").check();
  await expect(page.locator(".event-row")).toHaveCount(1);
  await page.getByLabel("Show streaming model chunks only").uncheck();
});

test("event inspector accumulates pages without rendering every row", async ({ page }) => {
  const project = { id: "0199b167-0000-7000-8000-000000000011", name: "Alpha",
    retention_days: 30, created_at: "2026-01-01T12:00:00Z" };
  const runId = "0199b167-0000-7000-8000-000000000021";
  await page.route("**/v1/projects?*", (route) => route.fulfill({ json: { items: [project], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => {
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    const start = cursor ? Number(cursor) : 0;
    return route.fulfill({ json: {
      items: Array.from({ length: 500 }, (_, offset) => ({
        schema_version: "1", event_id: `0199b167-0000-7000-8000-${String(start + offset).padStart(12, "0")}`,
        run_id: runId, stream_id: project.id, sequence: start + offset, type: "llm.token.chunk",
        occurred_at: "2026-01-01T12:00:00Z", payload: { chunk: start + offset },
      })), next_cursor: start === 9500 ? null : String(start + 500),
    } });
  });
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();
  for (let pageIndex = 1; pageIndex < 20; pageIndex++) {
    await expect(page.getByText(`${pageIndex * 500} events loaded`, { exact: false })).toBeVisible();
    await page.getByRole("button", { name: "Load more events" }).click();
  }
  await expect(page.getByText("10000 events loaded", { exact: false })).toBeVisible();
  await expect(page.locator(".event-row")).toHaveCount(24);
  await page.getByLabel("Seek to event").fill("10000");
  await expect(page.getByText("Event ID:", { exact: false })).toContainText("000000009999");
});

const first = {
  id: "0199b167-0000-7000-8000-000000000011",
  name: "Alpha",
  retention_days: 30,
  created_at: "2026-01-01T12:00:00Z",
};
const second = { ...first, id: "0199b167-0000-7000-8000-000000000012", name: "Beta" };

async function projects(page: Page, items = [first, second]) {
  await page.route("**/v1/projects?*", (route) =>
    route.fulfill({ json: { items, next_cursor: null } }),
  );
}

async function signIn(page: Page, key = "test-read-key") {
  await page.getByLabel("API key", { exact: true }).fill(key);
  await page.getByLabel("Project ID", { exact: true }).fill("0199b167-0000-7000-8000-000000000011");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
}

test("keyboard-only sign in, project switching, routing, skip link and sign out", async ({ page }) => {
  await projects(page);
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Sign in to Anvil" })).toBeFocused();
  await expect(page.getByLabel("API key", { exact: true })).toHaveAttribute("type", "password");
  await page.keyboard.press("Tab");
  await expect(page.getByLabel("API key", { exact: true })).toBeFocused();
  await page.keyboard.type("test-read-key");
  await page.keyboard.press("Tab");
  await expect(page.getByLabel("Project ID", { exact: true })).toBeFocused();
  await page.keyboard.type("0199b167-0000-7000-8000-000000000011");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeFocused();
  const request = page.waitForRequest("**/v1/projects?*");
  await page.keyboard.press("Enter");
  expect((await request).headers().authorization).toBe("Bearer test-read-key");
  await expect(page.getByRole("heading", { name: "Projects", exact: true })).toBeFocused();
  expect(new URL((await request).url()).searchParams.get("limit")).toBe("100");
  expect(new URL((await request).url()).searchParams.get("project_id")).toBe(first.id);
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "Alpha" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Alpha", exact: true })).toBeFocused();
  await expect(page).toHaveTitle("Alpha | Anvil");
  await page.keyboard.press("Shift+Tab");
  await expect(page.getByLabel("Project", { exact: true })).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Beta", exact: true })).toBeFocused();
  await page.goBack();
  await expect(page.getByRole("heading", { name: "Alpha", exact: true })).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await page.keyboard.press("Shift+Tab");
  await page.keyboard.press("Shift+Tab");
  await page.keyboard.press("Shift+Tab");
  await expect(page.getByRole("link", { name: "Skip to main content" })).toBeFocused();
  const url = page.url();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("main")).toBeFocused();
  expect(page.url()).toBe(url);
  await page.keyboard.press("Shift+Tab");
  await page.keyboard.press("Shift+Tab");
  await expect(page.getByRole("button", { name: "Sign out" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Sign in to Anvil" })).toBeFocused();
});

test("session is memory-only and old project scope cannot leak to a new key", async ({ page }) => {
  let requests = 0;
  await page.route("**/v1/projects?*", (route) => {
    requests++;
    const items = route.request().headers().authorization === "Bearer alpha-key" ? [first] : [second];
    return route.fulfill({ json: { items, next_cursor: null } });
  });
  await page.goto(`/#/projects/${first.id}`);
  expect(requests).toBe(0);
  await signIn(page, "alpha-key");
  await expect(page.getByRole("heading", { name: "Alpha" })).toBeVisible();
  expect(await page.evaluate(() => [localStorage.length, sessionStorage.length])).toEqual([0, 0]);
  expect(await page.context().cookies()).toEqual([]);
  await page.getByRole("button", { name: "Sign out" }).click();
  await signIn(page, "beta-key");
  await expect(page.getByRole("link", { name: "Beta", exact: true })).toBeVisible();
  await page.goto(`/#/projects/${first.id}`);
  await expect(page.getByRole("heading", { name: "Project unavailable" })).toBeVisible();
  await expect(page.getByText("Alpha", { exact: true })).toHaveCount(0);
  const beforeReload = requests;
  await page.reload();
  await expect(page.getByRole("heading", { name: "Sign in to Anvil" })).toBeVisible();
  expect(requests).toBe(beforeReload);
  await expect(page.getByLabel("API key", { exact: true })).toHaveValue("");
});

test("empty, malformed and inaccessible project data never claims complete evidence", async ({ page }) => {
  await projects(page, []);
  await page.goto("/");
  await signIn(page);
  await expect(page.getByText("No projects are visible to this key.", { exact: false })).toBeVisible();
  await page.goto("/#/unknown");
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  await page.goto(`/#/projects/${first.id}`);
  await expect(page.getByRole("heading", { name: "Project unavailable" })).toBeVisible();
});

for (const status of [401, 403, 404, 429, 503]) {
  test(`HTTP ${status} is explicit, including non-JSON upstream errors`, async ({ page }) => {
    await page.route("**/v1/projects?*", (route) => route.fulfill({
      status,
      contentType: "text/html",
      headers: { "X-Request-ID": "request-123", "Retry-After": "30" },
      body: "<h1>untrusted upstream detail</h1>",
    }));
    await page.goto("/");
    await signIn(page);
    if (status === 401) {
      await expect(page.getByRole("heading", { name: "Sign in to Anvil" })).toBeVisible();
      await expect(page.getByRole("alert")).toContainText("invalid or expired");
      await expect(page.getByLabel("API key", { exact: true })).toHaveValue("");
    } else {
      await expect(page.getByRole("alert")).toContainText("Projects could not be loaded");
      await expect(page.getByRole("alert")).toContainText("request-123");
      await expect(page.getByRole("alert")).toContainText("Retry-After: 30");
      await projects(page);
      await page.getByRole("button", { name: "Retry project request" }).click();
      await expect(page.getByRole("heading", { name: "Projects", exact: true })).toBeVisible();
    }
    await expect(page.getByText("untrusted upstream detail")).toHaveCount(0);
  });
}

for (const body of [
  {},
  { items: [null], next_cursor: null },
  { items: [first], next_cursor: "" },
  { items: [{ ...first, id: "../other-project" }], next_cursor: null },
  { items: [first, first], next_cursor: null },
  { items: [{ ...first, retention_days: 0 }], next_cursor: null },
]) {
  test(`rejects invalid project response ${JSON.stringify(body)}`, async ({ page }) => {
    await page.route("**/v1/projects?*", (route) => route.fulfill({ json: body }));
    await page.goto("/");
    await signIn(page);
    await expect(page.getByRole("alert")).toContainText("invalid project page");
    await expect(page.getByRole("link", { name: "Alpha", exact: true })).toHaveCount(0);
  });
}

test("pagination uses opaque cursors, merges projects and rejects cursor cycles", async ({ page }) => {
  const cursor = "opaque+/=&?cursor";
  await page.route("**/v1/projects?*", (route) => {
    const query = new URL(route.request().url()).searchParams;
    return route.fulfill({ json: query.has("cursor")
      ? { items: [second], next_cursor: null }
      : { items: [first], next_cursor: cursor },
    });
  });
  await page.goto("/");
  await signIn(page);
  await expect(page.getByRole("link", { name: "Alpha", exact: true })).toBeVisible();
  const request = page.waitForRequest((request) => new URL(request.url()).searchParams.get("cursor") === cursor);
  await page.getByRole("button", { name: "Load more projects" }).click();
  await request;
  await expect(page.getByRole("link", { name: "Beta", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Alpha", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Load more projects" })).toHaveCount(0);
  await page.getByRole("button", { name: "Sign out" }).click();
  await page.route("**/v1/projects?*", (route) => route.fulfill({ json: {
    items: [first], next_cursor: cursor,
  } }));
  await signIn(page);
  await page.getByRole("button", { name: "Load more projects" }).click();
  await expect(page.getByRole("alert")).toContainText("repeated a pagination cursor");
});

test("loading, network failure, cancellation and stale responses are handled", async ({ page }) => {
  let pending: Route | undefined;
  await page.route("**/v1/projects?*", (route) => { pending = route; });
  await page.goto("/");
  await signIn(page);
  await expect(page.getByRole("status")).toHaveText("Loading projects...");
  await expect.poll(() => Boolean(pending)).toBe(true);
  const oldRequest = pending!;
  await page.getByRole("button", { name: "Sign out" }).click();
  await projects(page, [second]);
  await signIn(page, "second-key");
  await expect(page.getByRole("link", { name: "Beta", exact: true })).toBeVisible();
  await oldRequest.fulfill({ json: { items: [first], next_cursor: null } }).catch(() => {
    // Chromium may have already discarded the aborted request.
  });
  await expect(page.getByRole("link", { name: "Alpha", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Sign out" }).click();
  await page.route("**/v1/projects?*", (route) => route.abort("connectionrefused"));
  await signIn(page);
  await expect(page.getByRole("alert")).toContainText("Projects could not be loaded");
});

test("safe text rendering, no execution requests and automated accessibility", async ({ page }) => {
  const apiRequests: string[] = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname.startsWith("/v1")) {
      apiRequests.push(`${request.method()} ${new URL(request.url()).pathname}`);
    }
  });
  const name = '<img src=x onerror="window.unsafe=true">';
  await projects(page, [{ ...first, name }]);
  await page.goto("/");
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  await signIn(page);
  await page.getByRole("link", { name, exact: true }).click();
  await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
  await expect(page.locator("img")).toHaveCount(0);
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  expect(apiRequests.length).toBeGreaterThan(0);
  expect(apiRequests.every((request) => request.startsWith("GET /v1/"))).toBe(true);
});

test("empty keys do not submit and keys are never sent through redirects", async ({ page }) => {
  let redirected = false;
  await page.route("**/v1/projects?*", (route) =>
    route.fulfill({ status: 302, headers: { Location: "/credential-sink" } }),
  );
  await page.route("**/credential-sink", (route) => {
    redirected = true;
    return route.fulfill({ json: {} });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Sign in to Anvil" })).toBeVisible();
  await page.getByLabel("API key", { exact: true }).fill("   ");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Sign in to Anvil" })).toBeVisible();
  await signIn(page);
  await expect(page.getByRole("alert")).toContainText("Projects could not be loaded");
  expect(redirected).toBe(false);
});

test("a later load does not steal focus from the reader", async ({ page }) => {
  // Regression: the heading claimed focus every time it mounted, so a project
  // page re-rendering after a later page of projects arrived yanked focus back
  // from the control the reader was actually using.
  await page.route("**/v1/projects?*", (route) => {
    const query = new URL(route.request().url()).searchParams;
    return route.fulfill({ json: query.has("cursor")
      ? { items: [second], next_cursor: "second-cursor" }
      : { items: [first], next_cursor: "first-cursor" },
    });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Alpha", exact: true })).toBeFocused();

  const selector = page.getByLabel("Project", { exact: true });
  await selector.focus();
  // Dispatched so the load starts without moving focus itself.
  await page.getByRole("button", { name: "Load more projects" }).dispatchEvent("click");

  // The reader keeps focus once the project page renders again.
  await expect(selector.locator("option")).toHaveCount(3);
  await expect(selector).toBeFocused();
  await expect(page.getByRole("heading", { name: "Alpha", exact: true })).not.toBeFocused();
});

function regexWarnings(page: Page): string[] {
  const warnings: string[] = [];
  page.on("console", (message) => {
    if (message.text().includes("not a valid regular expression")) warnings.push(message.text());
  });
  return warnings;
}

async function patternMismatch(page: Page, label: string, value: string): Promise<boolean> {
  const input = page.getByLabel(label, { exact: true });
  await input.fill(value);
  return input.evaluate((element) => (element as HTMLInputElement).validity.patternMismatch);
}

test("a malformed project ID is refused by the form before any request", async ({ page }) => {
  const warnings = regexWarnings(page);
  const requests: string[] = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname.startsWith("/v1")) requests.push(request.url());
  });
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill("test-read-key");
  expect(await patternMismatch(page, "Project ID", "not-a-uuid")).toBe(true);
  expect(await patternMismatch(page, "Project ID", "0199b167-0000-7000-8000-0000000000111")).toBe(true);
  expect(await patternMismatch(page, "Project ID", "------------------------------------")).toBe(true);
  expect(await patternMismatch(page, "Project ID", "not-a-uuid")).toBe(true);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Sign in to Anvil" })).toBeVisible();
  expect(requests).toEqual([]);
  expect(await patternMismatch(page, "Project ID", "0199B167-0000-7000-8000-00000000001A")).toBe(false);
  expect(warnings).toEqual([]);
});

test("investigation ID inputs validate UUIDs without console errors", async ({ page }) => {
  const warnings = regexWarnings(page);
  await page.route("**/v1/**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/projects")) return route.fulfill({ json: { items: [first], next_cursor: null } });
    return route.fulfill({ json: { items: [], next_cursor: null } });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Alpha", exact: true })).toBeVisible();
  for (const label of ["Deletion ID", "Comparison ID", "Run ID"]) {
    expect(await patternMismatch(page, label, "not-a-uuid"), label).toBe(true);
    expect(await patternMismatch(page, label, first.id), label).toBe(false);
  }
  expect(warnings).toEqual([]);
});

test("the project load failure screen has its own heading and title", async ({ page }) => {
  await page.route("**/v1/projects?*", (route) => route.fulfill({ status: 400, json: {} }));
  await page.goto("/");
  await signIn(page);
  await expect(page.getByRole("heading", { level: 1, name: "Projects could not be loaded" })).toBeVisible();
  await expect(page).toHaveTitle("Projects could not be loaded | Anvil");
  await expect(page.getByRole("alert")).toContainText("HTTP 400");
});

function eventPage(runId: string, start: number, next: string | null) {
  return { items: Array.from({ length: 500 }, (_, offset) => ({
    schema_version: "1", event_id: `0199b167-0000-7000-8000-${String(start + offset).padStart(12, "0")}`,
    run_id: runId, stream_id: first.id, sequence: start + offset, type: "llm.token.chunk",
    occurred_at: "2026-01-01T12:00:00Z", payload: { chunk: start + offset },
  })), next_cursor: next };
}

test("a failed page of events can be requested again", async ({ page }) => {
  const runId = "0199b167-0000-7000-8000-000000000021";
  let secondPageRequests = 0;
  let failing = true;
  await projects(page, [first]);
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => {
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    if (!cursor) return route.fulfill({ json: eventPage(runId, 0, "500") });
    secondPageRequests++;
    if (failing) return route.fulfill({ status: 429, headers: { "Retry-After": "1" }, json: {} });
    return route.fulfill({ json: eventPage(runId, 500, null) });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect(page.getByText("500 events loaded", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: "Load more events" }).click();
  await expect(page.getByText("Too many requests", { exact: false })).toBeVisible();
  const failedRequests = secondPageRequests;
  failing = false;
  await page.getByRole("button", { name: "Load more events" }).click();
  await expect(page.getByText("1000 events loaded", { exact: false })).toBeVisible();
  expect(secondPageRequests).toBe(failedRequests + 1);
});

test("a failed first page of events offers a retry", async ({ page }) => {
  const runId = "0199b167-0000-7000-8000-000000000021";
  let failing = true;
  await projects(page, [first]);
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => {
    if (failing) return route.fulfill({ status: 500, json: {} });
    return route.fulfill({ json: eventPage(runId, 0, null) });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect(page.getByRole("alert")).toBeVisible();
  failing = false;
  await page.getByRole("button", { name: "Retry loading events" }).click();
  await expect(page.getByText("500 events loaded", { exact: false })).toBeVisible();
});

test("a failed run list offers a retry", async ({ page }) => {
  const run = { id: "0199b167-0000-7000-8000-000000000021", project_id: first.id, agent_name: "planner",
    capture_state: "sealed_complete", execution_state: "succeeded", recording_id: null,
    started_at: "2026-01-01T12:00:00Z" };
  let failing = true;
  await projects(page, [first]);
  await page.route("**/v1/runs?*", (route) => {
    if (failing) return route.fulfill({ status: 500, json: {} });
    return route.fulfill({ json: { items: [run], next_cursor: null } });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await expect(page.getByRole("alert")).toBeVisible();
  failing = false;
  await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(page.getByText("planner", { exact: true })).toBeVisible();
});

test("a run without agent metadata is listed as an unknown agent", async ({ page }) => {
  const unnamed = { id: "0199b167-0000-7000-8000-000000000021", project_id: first.id, agent_name: null,
    adapter: null, adapter_version: null, capture_state: "sealed_complete", execution_state: "succeeded",
    recording_id: null, started_at: "2026-01-01T12:00:00Z", ended_at: null };
  const named = { ...unnamed, id: "0199b167-0000-7000-8000-000000000022", agent_name: "planner",
    adapter: "python", adapter_version: "1.0.0" };
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [unnamed, named], next_cursor: null } }));
  await openProject(page);
  await expect(page.getByText("Unknown agent", { exact: true })).toBeVisible();
  await expect(page.getByText("planner", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Inspect Unknown agent events", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Watch Unknown agent", exact: true })).toBeVisible();
  await expect(page.getByText("null", { exact: false })).toHaveCount(0);
  await page.getByLabel("Filter runs by agent or ID").fill("unknown agent");
  await expect(page.getByText("planner", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Unknown agent", { exact: true })).toBeVisible();
  await page.getByLabel("Filter runs by agent or ID").fill("000000000021");
  await expect(page.getByText("Unknown agent", { exact: true })).toBeVisible();
  expect(errors).toEqual([]);
});

test("a run whose agent name is neither a string nor null rejects the run page", async ({ page }) => {
  const run = { id: "0199b167-0000-7000-8000-000000000021", project_id: first.id, agent_name: 7,
    capture_state: "sealed_complete", execution_state: "succeeded", recording_id: null,
    started_at: "2026-01-01T12:00:00Z" };
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [run], next_cursor: null } }));
  await openProject(page);
  await expect(page.getByRole("alert")).toContainText("invalid project run page");
});

test("resubmitting a lookup with the same ID fetches it again", async ({ page }) => {
  const comparisonId = "0199b167-0000-7000-8000-000000000021";
  const deletionId = "0199b167-0000-7000-8000-000000000022";
  const runId = "0199b167-0000-7000-8000-000000000023";
  const counts = { comparison: 0, deletion: 0, events: 0 };
  await projects(page, [first]);
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => {
    counts.events++;
    return route.fulfill({ json: eventPage(runId, 0, null) });
  });
  await page.route("**/v1/comparisons/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/divergences")) return route.fulfill({ json: { items: [], next_cursor: null } });
    counts.comparison++;
    return route.fulfill({ json: { id: comparisonId, status: "succeeded", deterministic: "pass",
      judge: "not_run", infrastructure: "ok", alignment_confidence: "high" } });
  });
  await page.route("**/v1/deletions/**", (route) => {
    counts.deletion++;
    return route.fulfill({ json: { id: deletionId, project_id: first.id, status: "queued" } });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Comparison ID").fill(comparisonId);
  await page.getByRole("button", { name: "Inspect comparison" }).click();
  await expect(page.getByText("Deterministic: pass")).toBeVisible();
  const comparisonBefore = counts.comparison;
  await page.getByRole("button", { name: "Inspect comparison" }).click();
  await expect.poll(() => counts.comparison).toBeGreaterThan(comparisonBefore);
  await page.getByLabel("Deletion ID").fill(deletionId);
  await page.getByRole("button", { name: "Inspect deletion status" }).click();
  await expect(page.getByText("Deletion status: queued")).toBeVisible();
  const deletionBefore = counts.deletion;
  await page.getByRole("button", { name: "Inspect deletion status" }).click();
  await expect.poll(() => counts.deletion).toBeGreaterThan(deletionBefore);
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect(page.getByText("500 events loaded", { exact: false })).toBeVisible();
  const eventsBefore = counts.events;
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect.poll(() => counts.events).toBeGreaterThan(eventsBefore);
});

test("submitting one lookup form leaves the other inspector alone", async ({ page }) => {
  const comparisonId = "0199b167-0000-7000-8000-000000000021";
  const runId = "0199b167-0000-7000-8000-000000000023";
  const counts = { comparison: 0, events: 0 };
  await projects(page, [first]);
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => {
    counts.events++;
    return route.fulfill({ json: eventPage(runId, 0, null) });
  });
  await page.route("**/v1/comparisons/**", (route) => {
    if (new URL(route.request().url()).pathname.endsWith("/divergences")) {
      return route.fulfill({ json: { items: [], next_cursor: null } });
    }
    counts.comparison++;
    return route.fulfill({ json: { id: comparisonId, status: "succeeded", deterministic: "pass",
      judge: "not_run", infrastructure: "ok", alignment_confidence: "high" } });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByLabel("Run ID").fill(runId);
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect(page.getByText("500 events loaded", { exact: false })).toBeVisible();
  await page.getByLabel("Seek to event").fill("10");
  await expect(page.getByText("Event ID:", { exact: false })).toBeVisible();
  const eventsBefore = counts.events;
  await page.getByLabel("Comparison ID").fill(comparisonId);
  await page.getByRole("button", { name: "Inspect comparison" }).click();
  await expect(page.getByText("Deterministic: pass")).toBeVisible();
  const comparisonsBefore = counts.comparison;
  await page.getByRole("button", { name: "Inspect run" }).click();
  await expect.poll(() => counts.events).toBeGreaterThan(eventsBefore);
  await page.waitForTimeout(300);
  expect(counts.comparison).toBe(comparisonsBefore);
});

function runRow(index: number) {
  return { id: `0199b167-0000-7000-8000-${String(1000 + index).padStart(12, "0")}`, project_id: first.id,
    agent_name: `agent-${index}`, capture_state: "sealed_complete", execution_state: "succeeded",
    recording_id: null, started_at: "2026-01-01T12:00:00Z" };
}

async function watchFixture(page: Page, frames: number, rows = 1) {
  const runs = Array.from({ length: rows }, (_, index) => runRow(index));
  const state = { runRequests: 0, release: () => {} };
  const streamClosed = new Promise<void>((resolve) => { state.release = resolve; });
  await projects(page, [first]);
  await page.route("**/v1/runs?*", (route) => {
    state.runRequests++;
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    const start = cursor ? Number(cursor) : 0;
    return route.fulfill({ json: { items: runs.slice(start, start + 100),
      next_cursor: start + 100 < runs.length ? String(start + 100) : null } });
  });
  await page.route("**/v1/projects/*/runs/*/watch", async (route) => {
    await streamClosed;
    return route.fulfill({ status: 200, headers: { "Content-Type": "text/event-stream" },
      body: Array.from({ length: frames }, (_, index) => `data: {"sequence": ${index}}\n\n`).join("") });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await expect(page.getByText("agent-0", { exact: true })).toBeVisible();
  return state;
}

test("a burst of watch frames refreshes the run list a bounded number of times", async ({ page }) => {
  // Deliver 1,000 frames as 40 separate chunks, the way a server replaying
  // stored events flushes them; route.fulfill would send a single chunk.
  await page.addInitScript(() => {
    const original = window.fetch.bind(window);
    window.fetch = (input, init) => {
      if (!String(input).endsWith("/watch")) return original(input, init);
      const encoder = new TextEncoder();
      let sent = 0;
      const body = new ReadableStream<Uint8Array>({
        pull: (controller) => new Promise((resolve) => setTimeout(() => {
          if (sent === 1000) {
            controller.close();
            document.documentElement.dataset.watchDone = "true";
          }
          else for (let batch = 0; batch < 25; batch++) {
            controller.enqueue(encoder.encode(`data: {"sequence": ${sent++}}\n\n`));
          }
          resolve();
        }, 1)),
      });
      return Promise.resolve(new Response(body, { headers: { "Content-Type": "text/event-stream" } }));
    };
  });
  const state = await watchFixture(page, 0);
  const before = state.runRequests;
  await page.getByRole("button", { name: "Watch agent-0" }).click();
  await expect(page.locator("html[data-watch-done]")).toHaveCount(1, { timeout: 15000 });
  await page.waitForTimeout(1500);
  expect(state.runRequests - before).toBeGreaterThan(0);
  expect(state.runRequests - before).toBeLessThanOrEqual(5);
});

test("the watch control returns to idle when the stream ends", async ({ page }) => {
  const state = await watchFixture(page, 1);
  await page.getByRole("button", { name: "Watch agent-0" }).click();
  await expect(page.getByRole("button", { name: "Stop live updates" })).toBeVisible();
  state.release();
  await expect(page.getByRole("button", { name: "Stop live updates" })).toHaveCount(0, { timeout: 1000 });
  await expect(page.getByRole("status").filter({ hasText: "Live updates ended" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Watch agent-0" })).toBeVisible();
});

test("a watch frame keeps every loaded page of runs", async ({ page }) => {
  const state = await watchFixture(page, 1, 116);
  await page.getByRole("button", { name: "Load more runs" }).click();
  const inspectButtons = page.getByRole("button", { name: /^Inspect agent-\d+ events$/ });
  await expect(inspectButtons).toHaveCount(116);
  const before = state.runRequests;
  await page.getByRole("button", { name: "Watch agent-0" }).click();
  state.release();
  await expect.poll(() => state.runRequests).toBeGreaterThan(before);
  await page.waitForTimeout(500);
  await expect(inspectButtons).toHaveCount(116);
});

// Issue #539: a failed refresh leaves the event stream open, so the alert
// must not say live updates stopped, and a later refresh clears it.
test("a failed refresh during a watch says live updates continue until a refresh succeeds", async ({ page }) => {
  // An event stream that stays open and sends a frame when the test asks.
  await page.addInitScript(() => {
    const original = window.fetch.bind(window);
    const streams = new Set<ReadableStreamDefaultController<Uint8Array>>();
    Object.assign(window, {
      watchStreams: () => streams.size,
      watchFrame: () => streams.forEach((stream) => stream.enqueue(new TextEncoder().encode('data: {}\n\n'))),
    });
    window.fetch = (input, init) => {
      if (!String(input).endsWith("/watch")) return original(input, init);
      let opened: ReadableStreamDefaultController<Uint8Array>;
      const body = new ReadableStream<Uint8Array>({
        start: (controller) => { opened = controller; streams.add(controller); },
        cancel: () => { streams.delete(opened); },
      });
      return Promise.resolve(new Response(body, { headers: { "Content-Type": "text/event-stream" } }));
    };
  });
  const state = { failRefresh: false };
  await projects(page, [first]);
  await page.route("**/v1/runs?*", (route) => state.failRefresh
    ? route.fulfill({ status: 503, json: {} })
    : route.fulfill({ json: { items: [runRow(0)], next_cursor: null } }));
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByRole("button", { name: "Watch agent-0" }).click();
  await page.waitForFunction(() => (window as unknown as { watchStreams: () => number }).watchStreams() > 0);
  const frame = () => page.evaluate(() => (window as unknown as { watchFrame: () => void }).watchFrame());

  state.failRefresh = true;
  await frame();
  const alert = page.getByRole("alert").filter({ hasText: "run list" });
  await expect(alert).toHaveText("Live updates continue, but the run list could not be refreshed: " +
    "The API is not ready. Check persistence and authentication configuration.");
  await expect(page.getByText("Live updates stopped")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Stop live updates" })).toBeVisible();

  state.failRefresh = false;
  await frame();
  await expect(alert).toHaveCount(0, { timeout: 3000 });
  await expect(page.getByRole("button", { name: "Stop live updates" })).toBeVisible();
});

async function openTimeline(page: Page) {
  const run = runRow(0);
  await projects(page, [first]);
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [run], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => {
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    return route.fulfill({ json: cursor ? eventPage(run.id, 500, null) : eventPage(run.id, 0, "500") });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await page.getByRole("button", { name: "Inspect agent-0 events" }).click();
  await expect(page.getByText("500 events loaded", { exact: false })).toBeVisible();
}

function eventId(index: number) {
  return `0199b167-0000-7000-8000-${String(index).padStart(12, "0")}`;
}

test("opening the event inspector moves focus into it", async ({ page }) => {
  await openTimeline(page);
  expect(await page.evaluate(() =>
    document.querySelector('[aria-label="Read-only event inspector"]')?.contains(document.activeElement) ?? false)).toBe(true);
});

test("the event timeline is a single tab stop", async ({ page }) => {
  await openTimeline(page);
  await page.getByLabel("Seek to event").focus();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Load more events" })).toBeFocused();
  await page.getByLabel("Seek to event").fill("100");
  await page.getByLabel("Seek to event").focus();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Load more events" })).toBeFocused();
});

test("arrow keys move the selected event in the timeline", async ({ page }) => {
  await openTimeline(page);
  await page.getByLabel("Seek to event").fill("10");
  await page.getByLabel("Seek to event").focus();
  await page.keyboard.press("Tab");
  await page.keyboard.press("ArrowDown");
  await expect(page.getByText("Event ID:", { exact: false })).toContainText(eventId(10));
  await page.keyboard.press("ArrowDown");
  await expect(page.getByText("Event ID:", { exact: false })).toContainText(eventId(11));
  await page.keyboard.press("ArrowUp");
  await expect(page.getByText("Event ID:", { exact: false })).toContainText(eventId(10));
  await page.keyboard.press("End");
  await expect(page.getByText("Event ID:", { exact: false })).toContainText(eventId(499));
  await expect(page.locator('.event-row[aria-current="true"]')).toBeInViewport();
  await page.keyboard.press("Home");
  await expect(page.getByText("Event ID:", { exact: false })).toContainText(eventId(0));
});

test("the sought event is the only current row", async ({ page }) => {
  await openTimeline(page);
  await page.getByLabel("Seek to event").fill("100");
  const current = page.locator('.event-row[aria-current="true"]');
  await expect(current).toHaveCount(1);
  await expect(current).toContainText("99: llm.token.chunk");
  await expect(page.locator(".event-row[aria-current]")).toHaveCount(1);
  const results = await new AxeBuilder({ page }).include('[aria-label="Read-only event inspector"]').analyze();
  expect(results.violations).toEqual([]);
});

async function openProject(page: Page) {
  await projects(page, [first]);
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
}

test("a missing run says it was not found, not that the project list is unavailable", async ({ page }) => {
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/runs/*/events?*", (route) => route.fulfill({ status: 404, json: {} }));
  await openProject(page);
  await page.getByLabel("Run ID").fill("0199b167-0000-7000-8000-000000000099");
  await page.getByRole("button", { name: "Inspect run" }).click();
  const alert = page.getByRole("alert");
  await expect(alert).toContainText("not found");
  await expect(alert).toContainText("run events");
  await expect(alert).not.toContainText("project-list");
});

test("a forbidden deletion lookup names the admin scope", async ({ page }) => {
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/deletions/**", (route) => route.fulfill({ status: 403, json: {} }));
  await openProject(page);
  await page.getByLabel("Deletion ID").fill("0199b167-0000-7000-8000-000000000099");
  await page.getByRole("button", { name: "Inspect deletion status" }).click();
  const alert = page.getByRole("alert");
  await expect(alert).toContainText("admin");
  await expect(alert).not.toContainText("list projects");
});

test("a forbidden comparison names the comparison", async ({ page }) => {
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/comparisons/**", (route) => route.fulfill({ status: 403, json: {} }));
  await openProject(page);
  await page.getByLabel("Comparison ID").fill("0199b167-0000-7000-8000-000000000099");
  await page.getByRole("button", { name: "Inspect comparison" }).click();
  await expect(page.getByRole("alert").first()).toContainText("comparison");
  await expect(page.getByRole("alert").first()).toContainText("runs:read");
});

for (const [name, setup] of [
  ["run list", async (page: Page) => {
    await page.route("**/v1/runs?*", (route) => route.fulfill({ status: 401, json: {} }));
    await openProject(page);
  }],
  ["deletion lookup", async (page: Page) => {
    await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
    await page.route("**/v1/deletions/**", (route) => route.fulfill({ status: 401, json: {} }));
    await openProject(page);
    await page.getByLabel("Deletion ID").fill("0199b167-0000-7000-8000-000000000099");
    await page.getByRole("button", { name: "Inspect deletion status" }).click();
  }],
  ["live updates", async (page: Page) => {
    await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [runRow(0)], next_cursor: null } }));
    await page.route("**/v1/projects/*/runs/*/watch", (route) => route.fulfill({ status: 401, json: {} }));
    await openProject(page);
    await page.getByRole("button", { name: "Watch agent-0" }).click();
  }],
] as const) {
  test(`a 401 from the ${name} returns to the sign-in form`, async ({ page }) => {
    await setup(page);
    await expect(page.getByRole("heading", { name: "Sign in to Anvil" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Sign out" })).toHaveCount(0);
    await expect(page.getByRole("alert")).toContainText("invalid or expired");
  });
}

const exportRunId = "0199b167-0000-7000-8000-000000000031";
const exportRecordingId = "0199b167-0000-7000-8000-000000000041";
const exportJobId = "0199b167-0000-7000-8000-000000000051";
const archiveBody = "PK\u0003\u0004mocked-anvil-archive";

type SeenRequest = { method: string; path: string; search: URLSearchParams;
  headers: Record<string, string>; body: string | null };
// A job entry with `httpStatus` answers that poll with an error response (with
// X-Request-ID `request-<status>` and `retryAfter` as its Retry-After header)
// instead of a job, and one with `networkError` aborts the request. The jobs array is used as given, so a test
// can append to it.
type ExportMock = { post?: { status: number; json: unknown }; jobs?: object[] };

async function exportDashboard(page: Page, mock: ExportMock = {}) {
  const seen: SeenRequest[] = [];
  const jobs = mock.jobs ?? [];
  await page.route("**/v1/**", (route) => {
    const request = route.request();
    const url = new URL(request.url());
    seen.push({ method: request.method(), path: url.pathname, search: url.searchParams,
      headers: request.headers(), body: request.postData() });
    if (url.pathname === "/v1/projects") return route.fulfill({ json: { items: [first], next_cursor: null } });
    if (url.pathname === "/v1/runs") return route.fulfill({ json: { items: [
      { id: exportRunId, project_id: first.id, agent_name: "recorded-agent", capture_state: "sealed_complete",
        execution_state: "succeeded", recording_id: exportRecordingId },
      { id: "0199b167-0000-7000-8000-000000000032", project_id: first.id, agent_name: "unrecorded-agent",
        capture_state: "open", execution_state: "running", recording_id: null },
    ].filter((run) => !url.searchParams.has("capture_state") ||
      run.capture_state === url.searchParams.get("capture_state")), next_cursor: null } });
    if (url.pathname === `/v1/recordings/${exportRecordingId}/exports`) {
      const post = mock.post ?? { status: 202, json: { job_id: exportJobId,
        job_url: `/v1/projects/${first.id}/jobs/${exportJobId}`, status: "queued" } };
      return route.fulfill({ status: post.status, json: post.json });
    }
    if (url.pathname === `/v1/projects/${first.id}/jobs/${exportJobId}`) {
      const job = jobs.length > 1 ? jobs.shift() : jobs[0];
      if (job && "networkError" in job) return route.abort("failed");
      if (job && "httpStatus" in job) {
        const { httpStatus: status, retryAfter } = job as { httpStatus: number; retryAfter?: string };
        const headers: Record<string, string> = { "X-Request-ID": `request-${status}` };
        if (retryAfter) headers["Retry-After"] = retryAfter;
        return route.fulfill({ status, headers, json: { type: "https://anvil.dev/problems/error", title: "Error",
          status, code: "error", request_id: `request-${status}` } });
      }
      return route.fulfill({ json: job });
    }
    if (url.pathname === `/v1/projects/${first.id}/exports/${exportJobId}/archive`) {
      return route.fulfill({ status: 200, contentType: "application/vnd.anvil.archive+zip",
        headers: { "Content-Disposition": `attachment; filename="${exportRecordingId}.anvil"` }, body: archiveBody });
    }
    return route.fulfill({ status: 404, json: {} });
  });
  await page.goto("/");
  await signIn(page);
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await expect(page.getByText("recorded-agent", { exact: true })).toBeVisible();
  return seen;
}

function recordedRun(page: Page) {
  return page.getByRole("listitem").filter({ has: page.getByText("recorded-agent", { exact: true }) });
}

test("export recording posts one job, polls it and downloads the redacted archive", async ({ page }) => {
  const seen = await exportDashboard(page, { jobs: [
    { status: "running" },
    { status: "succeeded", outcome: "succeeded", kind: "export" },
  ] });
  await expect(page.getByRole("listitem").filter({ has: page.getByText("unrecorded-agent", { exact: true }) })
    .getByRole("button", { name: "Export recording" })).toHaveCount(0);
  const download = page.waitForEvent("download");
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  const file = await download;
  expect(file.suggestedFilename()).toBe(`${exportRecordingId}.anvil`);
  const fs = await import("node:fs/promises");
  expect(await fs.readFile(await file.path(), "latin1")).toBe(archiveBody);
  const writes = seen.filter((request) => request.method !== "GET");
  expect(writes).toHaveLength(1);
  expect(writes[0].method).toBe("POST");
  expect(writes[0].path).toBe(`/v1/recordings/${exportRecordingId}/exports`);
  expect(writes[0].search.get("project_id")).toBe(first.id);
  expect(writes[0].headers["idempotency-key"]?.length).toBeGreaterThan(0);
  expect(JSON.parse(writes[0].body ?? "null")).toEqual({ include_artifacts: true });
  const polls = seen.filter((request) => request.path === `/v1/projects/${first.id}/jobs/${exportJobId}`);
  expect(polls.length).toBeGreaterThanOrEqual(2);
  expect(polls.every((request) => request.method === "GET")).toBe(true);
  const archive = seen.filter((request) => request.path === `/v1/projects/${first.id}/exports/${exportJobId}/archive`);
  expect(archive).toHaveLength(1);
  expect(archive[0].method).toBe("GET");
  expect(archive[0].headers.authorization).toBe("Bearer test-read-key");
  await expect(recordedRun(page).getByRole("button", { name: "Export recording" })).toBeEnabled();
});

test("export recording disables the button and shows the job status while it runs", async ({ page }) => {
  await exportDashboard(page, { jobs: [{ status: "running" }] });
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  await expect(recordedRun(page).getByRole("button", { name: "Export recording" })).toBeDisabled();
  await expect(recordedRun(page).getByRole("status")).toContainText("running");
});

for (const [job, text] of [
  [{ status: "failed", outcome: "failed", error: "archive too large" }, "archive too large"],
  [{ status: "cancelled", outcome: "cancelled", error: null }, "cancelled"],
] as const) {
  test(`export recording shows the ${job.status} job error instead of downloading`, async ({ page }) => {
    const seen = await exportDashboard(page, { jobs: [job] });
    await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
    await expect(recordedRun(page).getByRole("alert")).toContainText(text);
    await expect(recordedRun(page).getByRole("button", { name: "Export recording" })).toBeEnabled();
    expect(seen.some((request) => request.path.endsWith("/archive"))).toBe(false);
  });
}

test("export recording shows a rejected export request without polling", async ({ page }) => {
  const seen = await exportDashboard(page, { post: { status: 403, json: {
    type: "https://anvil.dev/problems/forbidden", title: "Forbidden", status: 403, code: "forbidden",
    request_id: "request-403" } } });
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  await expect(recordedRun(page).getByRole("alert")).toContainText("HTTP 403");
  await expect(recordedRun(page).getByRole("button", { name: "Export recording" })).toBeEnabled();
  expect(seen.some((request) => request.path.includes("/jobs/"))).toBe(false);
  expect(seen.some((request) => request.path.endsWith("/archive"))).toBe(false);
});

function jobPolls(seen: SeenRequest[]) {
  return seen.filter((request) => request.path === `/v1/projects/${first.id}/jobs/${exportJobId}`).length;
}

test("changing the capture status filter mid-export keeps polling and downloads", async ({ page }) => {
  const jobs: object[] = [{ status: "running" }];
  const seen = await exportDashboard(page, { jobs });
  const button = () => recordedRun(page).getByRole("button", { name: "Export recording" });
  await button().click();
  await expect(recordedRun(page).getByRole("status")).toContainText("running");
  await page.getByLabel("Capture status").selectOption("sealed_complete");
  await expect(page.getByText("recorded-agent", { exact: true })).toBeVisible();
  await expect(button()).toBeDisabled();
  await expect(recordedRun(page).getByRole("status")).toContainText("running");
  const before = jobPolls(seen);
  await expect.poll(() => jobPolls(seen)).toBeGreaterThan(before + 1);
  await expect(button()).toBeDisabled();
  const download = page.waitForEvent("download");
  jobs.push({ status: "succeeded", outcome: "succeeded", kind: "export" });
  expect((await download).suggestedFilename()).toBe(`${exportRecordingId}.anvil`);
  await expect(button()).toBeEnabled();
  expect(seen.filter((request) => request.method === "POST")).toHaveLength(1);
});

test("an export whose run the text filter hides still finishes and downloads", async ({ page }) => {
  const jobs: object[] = [{ status: "running" }];
  const seen = await exportDashboard(page, { jobs });
  const button = () => recordedRun(page).getByRole("button", { name: "Export recording" });
  await button().click();
  await expect(recordedRun(page).getByRole("status")).toContainText("running");
  const filter = page.getByLabel("Filter runs by agent or ID");
  await filter.fill("unrecorded");
  await expect(page.getByText("recorded-agent", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("status").filter({ hasText: exportRecordingId })).toContainText("running");
  const before = jobPolls(seen);
  await expect.poll(() => jobPolls(seen)).toBeGreaterThan(before + 1);
  await filter.fill("");
  await expect(button()).toBeDisabled();
  await filter.fill("unrecorded");
  const download = page.waitForEvent("download");
  jobs.push({ status: "succeeded", outcome: "succeeded", kind: "export" });
  expect((await download).suggestedFilename()).toBe(`${exportRecordingId}.anvil`);
  await filter.fill("");
  await expect(button()).toBeEnabled();
  expect(seen.filter((request) => request.method === "POST")).toHaveLength(1);
});

test("an export hidden by the text filter reports its failure", async ({ page }) => {
  const jobs: object[] = [{ status: "running" }];
  await exportDashboard(page, { jobs });
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  await expect(recordedRun(page).getByRole("status")).toContainText("running");
  await page.getByLabel("Filter runs by agent or ID").fill("unrecorded");
  jobs.push({ status: "failed", outcome: "failed", error: "archive too large" });
  await expect(page.getByRole("alert").filter({ hasText: exportRecordingId })).toContainText("archive too large");
});

test("a 429 while polling an export is retried and the export still downloads", async ({ page }) => {
  const seen = await exportDashboard(page, { jobs: [
    { status: "running" },
    { httpStatus: 429 },
    { httpStatus: 503 },
    { status: "succeeded", outcome: "succeeded", kind: "export" },
  ] });
  const download = page.waitForEvent("download");
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  await expect(recordedRun(page).getByRole("button", { name: "Export recording" })).toBeDisabled();
  expect((await download).suggestedFilename()).toBe(`${exportRecordingId}.anvil`);
  expect(jobPolls(seen)).toBe(4);
  await expect(recordedRun(page).getByRole("alert")).toHaveCount(0);
  await expect(recordedRun(page).getByRole("button", { name: "Export recording" })).toBeEnabled();
});

// Pauses the page clock, so retry waits pass only when a test advances it.
async function pauseExportClock(page: Page) {
  await page.clock.install();
  await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000));
}

// Advances the paused page clock in steps until the job has been polled `polls`
// times, and returns how far it advanced. Each step leaves real time for the
// request to reach the route, and the end leaves time for the page to handle it.
async function advanceUntilPolls(page: Page, seen: SeenRequest[], polls: number, limitMs = 120_000) {
  let advanced = 0;
  while (jobPolls(seen) < polls) {
    if (advanced >= limitMs) throw new Error(`job polled ${jobPolls(seen)} times after ${advanced} ms`);
    await page.clock.runFor(100);
    advanced += 100;
    await page.waitForTimeout(50);
  }
  await page.waitForTimeout(250);
  return advanced;
}

test("a 429 with Retry-After: 60 while polling an export waits at least 60 s", async ({ page }) => {
  const seen = await exportDashboard(page, { jobs: [
    { status: "running" },
    { httpStatus: 429, retryAfter: "60" },
    { status: "succeeded", outcome: "succeeded", kind: "export" },
  ] });
  await pauseExportClock(page);
  const download = page.waitForEvent("download");
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  await advanceUntilPolls(page, seen, 2);
  await page.clock.runFor(59_000);
  await page.waitForTimeout(250);
  expect(jobPolls(seen)).toBe(2);
  await expect(recordedRun(page).getByRole("alert")).toHaveCount(0);
  await advanceUntilPolls(page, seen, 3, 2_000);
  expect((await download).suggestedFilename()).toBe(`${exportRecordingId}.anvil`);
});

test("a Retry-After beyond the export retry limit ends the export instead of retrying early", async ({ page }) => {
  const seen = await exportDashboard(page, { jobs: [{ status: "running" }, { httpStatus: 429, retryAfter: "3600" }] });
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  const alert = recordedRun(page).getByRole("alert");
  await expect(alert).toContainText("3600 s");
  await expect(alert).toContainText("longer than the dashboard waits (300 s)");
  await expect(alert).toContainText("Request ID: request-429");
  await expect(recordedRun(page).getByRole("button", { name: "Export recording" })).toBeEnabled();
  expect(jobPolls(seen)).toBe(2);
});

test("a network error while polling an export is retried and the export still downloads", async ({ page }) => {
  const seen = await exportDashboard(page, { jobs: [
    { status: "running" },
    { networkError: true },
    { status: "succeeded", outcome: "succeeded", kind: "export" },
  ] });
  const download = page.waitForEvent("download");
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  expect((await download).suggestedFilename()).toBe(`${exportRecordingId}.anvil`);
  expect(jobPolls(seen)).toBe(3);
  await expect(recordedRun(page).getByRole("alert")).toHaveCount(0);
});

test("export retry waits without Retry-After include jitter", async ({ page }) => {
  // With the jitter source fixed at 0.5, attempt n waits 1.5 * 2^n s, where
  // backoff without jitter would wait exactly 2^n s.
  await page.addInitScript(() => { Math.random = () => 0.5; });
  const seen = await exportDashboard(page, { jobs: [
    { status: "running" },
    { httpStatus: 503 },
    { httpStatus: 503 },
    { status: "succeeded", outcome: "succeeded", kind: "export" },
  ] });
  await pauseExportClock(page);
  const download = page.waitForEvent("download");
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  await advanceUntilPolls(page, seen, 2);
  const firstWait = await advanceUntilPolls(page, seen, 3);
  const secondWait = await advanceUntilPolls(page, seen, 4);
  expect(firstWait).toBeGreaterThanOrEqual(1_400);
  expect(firstWait).toBeLessThan(2_000);
  expect(secondWait).toBeGreaterThanOrEqual(2_900);
  expect(secondWait).toBeLessThan(4_000);
  expect((await download).suggestedFilename()).toBe(`${exportRecordingId}.anvil`);
});

test("export polling gives up after repeated 429s and reports it", async ({ page }) => {
  const seen = await exportDashboard(page, { jobs: [{ status: "running" }, { httpStatus: 429 }] });
  await page.clock.install();
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  for (let step = 0; step < 12 && !(await recordedRun(page).getByRole("alert").count()); step++) {
    await page.clock.runFor(30_000);
  }
  await expect(recordedRun(page).getByRole("alert")).toContainText("HTTP 429");
  await expect(recordedRun(page).getByRole("button", { name: "Export recording" })).toBeEnabled();
  const polls = jobPolls(seen);
  await page.clock.runFor(60_000);
  expect(jobPolls(seen)).toBe(polls);
});

test("a 401 while polling an export returns to the sign-in form", async ({ page }) => {
  const seen = await exportDashboard(page, { jobs: [{ status: "running" }, { httpStatus: 401 }] });
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  await expect(page.getByRole("heading", { name: "Sign in to Anvil" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign out" })).toHaveCount(0);
  await expect(page.getByRole("alert")).toContainText("invalid or expired");
  const polls = jobPolls(seen);
  await page.waitForTimeout(1500);
  expect(jobPolls(seen)).toBe(polls);
});

test("leaving the project mid-export stops polling", async ({ page }) => {
  const seen = await exportDashboard(page, { jobs: [{ status: "running" }] });
  await recordedRun(page).getByRole("button", { name: "Export recording" }).click();
  await expect(recordedRun(page).getByRole("status")).toContainText("running");
  await page.getByRole("link", { name: "Anvil projects" }).click();
  await expect(page.getByRole("heading", { name: "Projects", exact: true })).toBeVisible();
  const polls = jobPolls(seen);
  await page.waitForTimeout(1500);
  expect(jobPolls(seen)).toBe(polls);
});

test("moving between projects and home keeps the loaded project list", async ({ page }) => {
  const finished: string[] = [];
  page.on("requestfinished", (request) => {
    const path = new URL(request.url()).pathname;
    if (path === "/v1/projects" || path === "/v1/runs") finished.push(path);
  });
  await projects(page);
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.goto("/");
  await signIn(page);
  await expect(page.getByRole("link", { name: "Alpha", exact: true })).toBeVisible();
  await page.evaluate(() => {
    new MutationObserver(() => {
      if (document.body.textContent?.includes("Loading projects...")) document.documentElement.dataset.flashed = "true";
    }).observe(document.body, { childList: true, subtree: true, characterData: true });
  });
  const before = finished.filter((path) => path === "/v1/projects").length;
  finished.length = 0;
  await page.getByRole("link", { name: "Alpha", exact: true }).click();
  await expect(page.getByText("No recorded runs in this project.")).toBeVisible();
  await page.waitForTimeout(300);
  expect(before).toBeGreaterThan(0);
  expect(finished.filter((path) => path === "/v1/projects")).toHaveLength(0);
  expect(finished.filter((path) => path === "/v1/runs")).toHaveLength(1);
  await page.goBack();
  await expect(page.getByRole("heading", { name: "Projects", exact: true })).toBeVisible();
  await page.goForward();
  await expect(page.getByRole("heading", { name: "Alpha", exact: true })).toBeVisible();
  await page.getByLabel("Project", { exact: true }).selectOption({ label: "Beta" });
  await expect(page.getByRole("heading", { name: "Beta", exact: true })).toBeVisible();
  await expect(page.locator("html[data-flashed]")).toHaveCount(0);
  expect(finished.filter((path) => path === "/v1/projects")).toHaveLength(0);
});

async function filterFixture(page: Page) {
  const runs = Array.from({ length: 116 }, (_, index) => ({ ...runRow(index),
    capture_state: index === 110 ? "sealed_complete" : "open" }));
  const queries: URLSearchParams[] = [];
  await page.route("**/v1/runs?*", (route) => {
    const query = new URL(route.request().url()).searchParams;
    queries.push(query);
    const capture = query.get("capture_state");
    const matching = runs.filter((run) => !capture || run.capture_state === capture);
    const start = query.get("cursor") ? Number(query.get("cursor")) : 0;
    return route.fulfill({ json: { items: matching.slice(start, start + 100),
      next_cursor: start + 100 < matching.length ? String(start + 100) : null } });
  });
  await openProject(page);
  await expect(page.getByText("agent-0", { exact: true })).toBeVisible();
  return queries;
}

test("the capture status filter is applied by the server", async ({ page }) => {
  const queries = await filterFixture(page);
  await page.getByLabel("Capture status").selectOption("sealed_complete");
  await expect(page.getByText("agent-110", { exact: true })).toBeVisible();
  expect(queries.some((query) => query.get("capture_state") === "sealed_complete" && !query.get("cursor"))).toBe(true);
  await expect(page.getByText("agent-0", { exact: true })).toHaveCount(0);
  await page.getByLabel("Capture status").selectOption("all");
  await expect(page.getByText("agent-0", { exact: true })).toBeVisible();
  expect(queries.at(-1)?.has("capture_state")).toBe(false);
});

test("an empty text filter says more runs can be loaded", async ({ page }) => {
  await filterFixture(page);
  await page.getByLabel("Filter runs by agent or ID").fill("agent-115");
  await expect(page.getByText("Load more runs to search them", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: "Load more runs" }).click();
  await expect(page.getByText("agent-115", { exact: true })).toBeVisible();
});

test("the capture status filter offers every capture state", async ({ page }) => {
  await filterFixture(page);
  const options = await page.getByLabel("Capture status").locator("option").evaluateAll((items) =>
    items.map((item) => (item as HTMLOptionElement).value));
  expect(options).toEqual(["all", "open", "sealing", "sealed_complete", "sealed_incomplete"]);
});

async function comparisonFixture(page: Page, statuses: string[]) {
  const comparisonId = "0199b167-0000-7000-8000-000000000031";
  const state = { reads: 0 };
  await page.route("**/v1/runs?*", (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.route("**/v1/comparisons/**", (route) => {
    if (new URL(route.request().url()).pathname.endsWith("/divergences")) {
      return route.fulfill({ json: { items: [], next_cursor: null } });
    }
    const status = statuses[Math.min(state.reads, statuses.length - 1)];
    state.reads++;
    return route.fulfill({ json: { id: comparisonId, status,
      deterministic: status === "succeeded" ? "pass" : "inconclusive", judge: "not_run",
      infrastructure: "ok", alignment_confidence: "partial" } });
  });
  await openProject(page);
  await page.getByLabel("Comparison ID").fill(comparisonId);
  await page.getByRole("button", { name: "Inspect comparison" }).click();
  return state;
}

test("a queued comparison says its results are not final and can be refreshed", async ({ page }) => {
  const state = await comparisonFixture(page, ["queued", "queued", "succeeded"]);
  const inspector = page.getByRole("region", { name: "Read-only comparison inspector" });
  await expect(inspector).toContainText("Status: queued");
  await expect(inspector).toContainText("not final");
  const before = state.reads;
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect.poll(() => state.reads).toBeGreaterThan(before);
  await expect(inspector).toContainText("Status: succeeded");
  await expect(inspector).toContainText("Deterministic: pass");
  await expect(inspector).not.toContainText("not final");
});

test("a succeeded comparison is not marked provisional", async ({ page }) => {
  await comparisonFixture(page, ["succeeded"]);
  const inspector = page.getByRole("region", { name: "Read-only comparison inspector" });
  await expect(inspector).toContainText("Status: succeeded");
  await expect(inspector).not.toContainText("not final");
});

test("a failed comparison is not presented as a result", async ({ page }) => {
  await comparisonFixture(page, ["failed"]);
  const inspector = page.getByRole("region", { name: "Read-only comparison inspector" });
  await expect(inspector).toContainText("Status: failed");
  await expect(inspector).toContainText("did not finish");
});
