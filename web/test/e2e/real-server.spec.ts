import { expect, test } from "@playwright/test";
import fs from "node:fs";
import os from "node:os";
import process from "node:process";

type Seed = { project_id: string; read_key: string; capture_key: string };
let seed: Seed;
const api = "http://127.0.0.1:8080";
const samples = { browser_seek_ms: [] as number[], server_seek_ms: [] as number[] };

function eventId(sequence: number) {
  return `0199b167-0000-7000-8000-${sequence.toString(16).padStart(12, "0")}`;
}

function event(runId: string, sequence: number, streamId: string) {
  return {
    schema_version: "1", event_id: eventId(sequence), run_id: runId,
    stream_id: streamId, sequence,
    type: "model.chunk", occurred_at: "2026-01-01T12:00:00Z",
    payload: { text: `Chunk ${sequence}` },
  };
}

async function postRun(key: string, agentName: string) {
  const response = await fetch(`${api}/v1/projects/${seed.project_id}/runs`, {
    method: "POST",
    headers: { Authorization: "Bearer " + key, "Idempotency-Key": `e2e-${agentName}-${Date.now()}` },
    body: JSON.stringify({ agent_name: agentName, adapter: "e2e",
      adapter_version: "1", started_at: "2026-01-01T12:00:00Z" }),
  });
  expect(response.ok).toBeTruthy();
  return await response.json() as { id: string; stream_id: string };
}

async function postEvents(key: string, runId: string, events: object[]) {
  const response = await fetch(`${api}/v1/projects/${seed.project_id}/runs/${runId}/events:batch`, {
    method: "POST", headers: { Authorization: "Bearer " + key, "Content-Type": "application/json" },
    body: JSON.stringify({ events }),
  });
  expect(response.ok).toBeTruthy();
}

test("real server capture, SSE refresh, and measured 10k timeline", async ({ page }) => {
  seed = JSON.parse(fs.readFileSync(process.env.ANVIL_E2E_SEED ?? "seed.json", "utf8")) as Seed;
  const flow = await postRun(seed.capture_key, "Live agent");
  await postEvents(seed.capture_key, flow.id, [event(flow.id, 0, flow.stream_id)]);
  const measurement = await postRun(seed.capture_key, "Measured agent");
  for (let start = 0; start < 10000; start += 500) {
    await postEvents(seed.capture_key, measurement.id,
      Array.from({ length: 500 }, (_, offset) => event(measurement.id, start + offset, measurement.stream_id)));
  }
  await fetch(`${api}/v1/projects/${seed.project_id}/runs/${measurement.id}:seal`, {
    method: "POST", headers: { Authorization: "Bearer " + seed.capture_key },
  });

  await page.goto("/");
  await page.getByLabel("API key", { exact: true }).fill(seed.read_key);
  await page.getByLabel("Project ID", { exact: true }).fill(seed.project_id);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Live agent", exact: true }).click();
  await expect(page.getByRole("button", { name: "Watch Live agent", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Watch Live agent", exact: true }).click();
  const refreshed = page.waitForResponse((response) =>
    response.url().includes("/v1/runs?") && response.request().method() === "GET");
  await postEvents(seed.capture_key, flow.id, [event(flow.id, 1, flow.stream_id)]);
  await refreshed;
  await expect(page.getByRole("button", { name: "Stop live updates", exact: true })).toBeVisible();

  await page.getByRole("button", { name: "Inspect Measured agent events", exact: true }).click();
  for (let pageNumber = 1; pageNumber < 20; pageNumber++) {
    await page.getByRole("button", { name: "Load more events", exact: true }).click();
  }
  await expect(page.getByText("10000 events loaded", { exact: false })).toBeVisible();
  await expect(page.locator(".event-row")).toHaveCount(24);
  const viewport = page.locator(".event-viewport");
  await viewport.evaluate((element) => element.scrollTo({ top: element.scrollHeight }));
  await expect(page.locator(".event-row")).toHaveCount(24);
  for (const position of Array.from({ length: 50 }, (_, index) => 1 + index * 199)) {
    const started = performance.now();
    await page.getByLabel("Seek to event").fill(String(position));
    await expect(page.locator(".event-row").filter({ hasText: `${position - 1}:` })).toBeVisible();
    samples.browser_seek_ms.push(performance.now() - started);
  }

  const runs = await fetch(`${api}/v1/runs?project_id=${seed.project_id}`, {
    headers: { Authorization: "Bearer " + seed.read_key },
  }).then((response) => response.json()) as { items: Array<{ id: string; recording_id?: string }> };
  const recordingId = runs.items.find((run) => run.id === measurement.id)?.recording_id;
  expect(recordingId).toBeTruthy();
  for (const position of Array.from({ length: 50 }, (_, index) => 1 + index * 199)) {
    const started = performance.now();
    const response = await fetch(`${api}/v1/projects/${seed.project_id}/recordings/${recordingId}/projection?before_event_id=${eventId(position)}`, {
      headers: { Authorization: "Bearer " + seed.read_key },
    });
    expect(response.ok).toBeTruthy();
    samples.server_seek_ms.push(performance.now() - started);
  }
  const percentile = (values: number[], p: number) =>
    values.slice().sort((a, b) => a - b)[Math.ceil(values.length * p) - 1];
  const artifact = {
    os: `${os.platform()} ${os.release()} ${os.arch()}`,
    node: process.version, python: process.env.PYTHON_VERSION ?? "unknown",
    postgres: process.env.POSTGRES_VERSION ?? "postgres:18",
    samples, p50: { browser_seek_ms: percentile(samples.browser_seek_ms, .5),
      server_seek_ms: percentile(samples.server_seek_ms, .5) },
    p95: { browser_seek_ms: percentile(samples.browser_seek_ms, .95),
      server_seek_ms: percentile(samples.server_seek_ms, .95) },
  };
  fs.mkdirSync("test-results", { recursive: true });
  fs.writeFileSync("test-results/dashboard-measurement.json", JSON.stringify(artifact, null, 2));
  expect(artifact.p95.server_seek_ms).toBeLessThan(250);
});
