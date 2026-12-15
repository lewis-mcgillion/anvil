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

const exportRunId = "0199b167-0000-7000-8000-000000000031";
const exportRecordingId = "0199b167-0000-7000-8000-000000000041";
const exportJobId = "0199b167-0000-7000-8000-000000000051";
const archiveBody = "PK\u0003\u0004mocked-anvil-archive";

type SeenRequest = { method: string; path: string; search: URLSearchParams;
  headers: Record<string, string>; body: string | null };
type ExportMock = { post?: { status: number; json: unknown }; jobs?: object[] };

async function exportDashboard(page: Page, mock: ExportMock = {}) {
  const seen: SeenRequest[] = [];
  const jobs = [...(mock.jobs ?? [])];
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
    ], next_cursor: null } });
    if (url.pathname === `/v1/recordings/${exportRecordingId}/exports`) {
      const post = mock.post ?? { status: 202, json: { job_id: exportJobId,
        job_url: `/v1/projects/${first.id}/jobs/${exportJobId}`, status: "queued" } };
      return route.fulfill({ status: post.status, json: post.json });
    }
    if (url.pathname === `/v1/projects/${first.id}/jobs/${exportJobId}`) {
      const job = jobs.length > 1 ? jobs.shift() : jobs[0];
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
