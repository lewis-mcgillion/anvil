import { expect, test, type Page } from "@playwright/test";
import { randomBytes, randomInt } from "node:crypto";
import fs from "node:fs";
import os from "node:os";

// Runs against a real uvicorn API on 8080 and PostgreSQL; see
// .github/workflows/dashboard-e2e.yml. No request is intercepted.
const api = "http://127.0.0.1:8080/v1";
const seedPath = process.env.ANVIL_E2E_SEED;
if (!seedPath) throw new Error("Set ANVIL_E2E_SEED to the JSON file printed by web/test/e2e/seed.py.");
const seed = JSON.parse(fs.readFileSync(seedPath, "utf8")) as {
  project_id: string; read_key: string; capture_key: string;
};
const SEEK_P95_TARGET_MS = 250;
// Unique agent names keep reruns against one database unambiguous.
const tag = randomBytes(3).toString("hex");

type Run = { id: string; stream_id: string };
type CaptureEvent = { event_id: string; sequence: number; type: string };

function uuidv7() {
  const bytes = randomBytes(16);
  bytes.writeUIntBE(Date.now(), 0, 6);
  bytes[6] = (bytes[6] & 0x0f) | 0x70;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = bytes.toString("hex");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

async function call<T>(method: string, path: string, key: string, body?: object): Promise<T> {
  const response = await fetch(api + path, {
    method,
    headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json",
      ...(path.endsWith("/runs") ? { "Idempotency-Key": uuidv7() } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  if (!response.ok) throw new Error(`${method} ${path}: HTTP ${response.status} ${await response.text()}`);
  return await response.json() as T;
}

function openRun(agentName: string) {
  return call<Run>("POST", `/projects/${seed.project_id}/runs`, seed.capture_key,
    { agent_name: agentName, adapter: "e2e", adapter_version: "1" });
}

function captureEvents(run: Run, events: CaptureEvent[]) {
  return call("POST", `/runs/${run.id}/events:batch?project_id=${seed.project_id}`, seed.capture_key, {
    events: events.map((event) => ({
      schema_version: "1", run_id: run.id, stream_id: run.stream_id,
      occurred_at: new Date().toISOString(), payload: { text: `event ${event.sequence}` }, ...event,
    })),
  });
}

async function signIn(page: Page) {
  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill(seed.read_key);
  await page.getByLabel("Project ID", { exact: true }).fill(seed.project_id);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Dashboard E2E", exact: true }).click();
}

function eventRow(page: Page, sequence: number) {
  return page.locator(".event-row", { hasText: new RegExp(`^${sequence}: `) });
}

function sample(count: number, max: number) {
  const picked = new Set<number>();
  while (picked.size < count) picked.add(randomInt(1, max + 1));
  return [...picked];
}

function summarize(values: number[]) {
  const sorted = values.slice().sort((a, b) => a - b);
  const rank = (p: number) => sorted[Math.ceil(sorted.length * p) - 1];
  return { samples: values, p50: rank(0.5), p95: rank(0.95) };
}

test("lists, inspects and live-refreshes a run captured by the real server", async ({ page }) => {
  const live = await openRun(`Live agent ${tag}`);
  await captureEvents(live, [{ event_id: uuidv7(), sequence: 0, type: "run.started" }]);

  await signIn(page);
  const watch = page.getByRole("button", { name: `Watch Live agent ${tag}`, exact: true });
  await expect(watch).toBeVisible();
  // Watching replays the stored event first, which refreshes the run list once.
  const replayed = page.waitForResponse((response) => new URL(response.url()).pathname === "/v1/runs");
  await watch.click();
  await replayed;
  await expect(page.getByRole("button", { name: "Stop live updates", exact: true })).toBeVisible();

  // Nothing but an SSE frame refreshes the list, so the late run appears only
  // after the watched run receives a new event.
  await openRun(`Late agent ${tag}`);
  await expect(page.getByRole("button", { name: `Watch Late agent ${tag}`, exact: true })).toHaveCount(0);
  await captureEvents(live, [{ event_id: uuidv7(), sequence: 1, type: "model.chunk" }]);
  await expect(page.getByRole("button", { name: `Watch Late agent ${tag}`, exact: true })).toBeVisible();

  await page.getByRole("button", { name: `Inspect Live agent ${tag} events`, exact: true }).click();
  await expect(eventRow(page, 0)).toContainText("run.started");
  await expect(eventRow(page, 1)).toContainText("model.chunk");
  await expect(page.getByText("2 events loaded.", { exact: true })).toBeVisible();
});

test("scrolls and seeks a 10,000-event run in the dashboard within the seek target", async ({ page, browser }, testInfo) => {
  test.setTimeout(600_000);
  const total = 10_000;
  const run = await openRun(`Measured agent ${tag}`);
  const ids: string[] = [];
  for (let start = 0; start < total; start += 500) {
    const batch = Array.from({ length: 500 }, (_, offset): CaptureEvent => {
      const sequence = start + offset;
      const type = sequence === 0 ? "run.started" : sequence === total - 1 ? "run.completed" : "model.chunk";
      return { event_id: uuidv7(), sequence, type };
    });
    ids.push(...batch.map((event) => event.event_id));
    await captureEvents(run, batch);
  }
  await call("POST", `/runs/${run.id}:seal?project_id=${seed.project_id}`, seed.capture_key);
  await expect.poll(async () => (await call<{ items: Array<{ id: string; capture_state: string }> }>(
    "GET", `/runs?project_id=${seed.project_id}`, seed.read_key,
  )).items.find((item) => item.id === run.id)?.capture_state, { timeout: 60_000 }).toBe("sealed_complete");

  await signIn(page);
  await page.getByRole("button", { name: `Inspect Measured agent ${tag} events`, exact: true }).click();
  for (let loaded = 500; loaded < total; loaded += 500) {
    await expect(page.getByText(`${loaded} events loaded; more available.`, { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Load more events", exact: true }).click();
  }
  await expect(page.getByText(`${total} events loaded.`, { exact: true })).toBeVisible();

  const viewport = page.locator(".event-viewport");
  const rows = page.locator(".event-row");
  await viewport.scrollIntoViewIfNeeded();
  const renderedRows: number[] = [];
  for (const sequence of [0, 2_500, 5_000, 7_500, total - 1]) {
    await viewport.evaluate((element, top) => element.scrollTo({ top }), sequence * 56);
    await expect(eventRow(page, sequence)).toBeInViewport();
    renderedRows.push(await rows.count());
  }
  expect(Math.max(...renderedRows)).toBeLessThanOrEqual(24);
  await expect(eventRow(page, total - 1)).toContainText("run.completed");

  const browserSeek: number[] = [];
  const seek = page.getByLabel("Seek to event");
  for (const position of sample(50, total)) {
    const started = performance.now();
    await seek.fill(String(position));
    await expect(eventRow(page, position - 1)).toBeInViewport();
    browserSeek.push(performance.now() - started);
  }

  const serverSeek: number[] = [];
  for (const position of sample(50, total)) {
    const started = performance.now();
    const projection = await call<{ position: number; event_count: number }>("GET",
      `/projects/${seed.project_id}/runs/${run.id}/projection?cursor=${ids[position - 1]}`, seed.read_key);
    serverSeek.push(performance.now() - started);
    expect(projection).toMatchObject({ position, event_count: total });
  }

  const measurement = {
    events: total,
    environment: {
      os: `${os.type()} ${os.release()} ${os.arch()}`,
      cpu: `${os.cpus()[0]?.model ?? "unknown"} x${os.cpus().length}`,
      node: process.version,
      python: process.env.ANVIL_E2E_PYTHON_VERSION ?? "unknown",
      postgres: process.env.ANVIL_E2E_POSTGRES_VERSION ?? "unknown",
      chromium: browser.version(),
    },
    rendered_rows_while_scrolling: renderedRows,
    // Timed from the test process: each sample includes Playwright's command round trip.
    browser_seek_ms: summarize(browserSeek),
    // Timed from the test process over loopback HTTP to uvicorn. The first
    // sample reads and orders the sealed run; later samples reuse that index.
    server_projection_seek_ms: summarize(serverSeek),
  };
  const output = process.env.ANVIL_E2E_MEASUREMENT ?? testInfo.outputPath("dashboard-measurement.json");
  fs.writeFileSync(output, JSON.stringify(measurement, null, 2));
  await testInfo.attach("dashboard-measurement", { path: output, contentType: "application/json" });
  expect(measurement.browser_seek_ms.p95).toBeLessThan(SEEK_P95_TARGET_MS);
  expect(measurement.server_projection_seek_ms.p95).toBeLessThan(SEEK_P95_TARGET_MS);
});
