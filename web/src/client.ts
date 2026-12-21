import createClient from "openapi-fetch";
import type { components, paths } from "./api-types";

export type Project = components["schemas"]["Project"];
export type Deletion = components["schemas"]["Deletion"];

export async function readDeletion(client: ReturnType<typeof dashboardClient>, signal: AbortSignal,
                                   projectId: string, deletionId: string) {
  const { data } = await client.GET("/deletions/{deletion_id}", {
    params: { path: { deletion_id: deletionId }, query: { project_id: projectId } }, signal,
  });
  if (!data || data.id !== deletionId || data.project_id !== projectId || typeof data.status !== "string") {
    throw new Error("Invalid deletion status; no data was accepted.");
  }
  return data;
}

export type Comparison = components["schemas"]["Comparison"];
export type Divergence = components["schemas"]["Divergence"];

export async function readComparison(client: ReturnType<typeof dashboardClient>, signal: AbortSignal,
                                     projectId: string, comparisonId: string) {
  const { data } = await client.GET("/comparisons/{comparison_id}", {
    params: { path: { comparison_id: comparisonId }, query: { project_id: projectId } }, signal,
  });
  if (!data || data.id !== comparisonId || typeof data.status !== "string" || typeof data.deterministic !== "string" ||
      typeof data.judge !== "string" || typeof data.infrastructure !== "string") {
    throw new Error("Invalid comparison summary; no result was accepted.");
  }
  return data;
}

export type Run = components["schemas"]["Run"];
export type Recording = components["schemas"]["Recording"];
export type CaptureEvent = components["schemas"]["Event"];

const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

function validEvent(value: unknown, runId: string): value is CaptureEvent {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const event = value as Record<string, unknown>;
  return event.schema_version === "1" && event.run_id === runId &&
    typeof event.event_id === "string" && uuid.test(event.event_id) &&
    typeof event.stream_id === "string" && uuid.test(event.stream_id) &&
    Number.isSafeInteger(event.sequence) && (event.sequence as number) >= 0 &&
    typeof event.type === "string" && event.type.length > 0 &&
    typeof event.occurred_at === "string" && Number.isFinite(Date.parse(event.occurred_at)) &&
    event.payload !== null && typeof event.payload === "object" && !Array.isArray(event.payload) &&
    (event.parent_event_ids === undefined || (Array.isArray(event.parent_event_ids) &&
      event.parent_event_ids.every((parent) => typeof parent === "string" && uuid.test(parent))));
}

export async function listRunEvents(client: ReturnType<typeof dashboardClient>, signal: AbortSignal,
                                    projectId: string, runId: string, cursor?: string) {
  const { data } = await client.GET("/runs/{run_id}/events", {
    params: { path: { run_id: runId }, query: { project_id: projectId, limit: 500, ...(cursor ? { cursor } : {}) } }, signal,
  });
  if (!data || !Array.isArray(data.items) ||
      !(data.next_cursor === null || (typeof data.next_cursor === "string" && data.next_cursor.length > 0)) ||
      data.items.some((event) => !validEvent(event, runId)) ||
      new Set(data.items.map((event) => event.event_id)).size !== data.items.length) {
    throw new Error("The API returned an invalid run event page.");
  }
  return data;
}

export type CaptureGap = components["schemas"]["CaptureGapEvidence"];

function validGap(value: unknown): value is CaptureGap {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const gap = value as Record<string, unknown>;
  const count = (field: unknown, nullable: boolean) =>
    (nullable && field === null) || (Number.isSafeInteger(field) && (field as number) >= 0);
  return typeof gap.event_id === "string" && uuid.test(gap.event_id) &&
    typeof gap.stream_id === "string" && uuid.test(gap.stream_id) && count(gap.sequence, false) &&
    (gap.reason === null || typeof gap.reason === "string") &&
    (gap.after_sequence === null || Number.isSafeInteger(gap.after_sequence)) &&
    count(gap.expected_count, true) && count(gap.recovery_evidence_events, false);
}

export async function listRunCaptureGaps(client: ReturnType<typeof dashboardClient>, signal: AbortSignal,
                                         projectId: string, runId: string) {
  const { data } = await client.GET("/runs/{run_id}/capture-gaps", {
    params: { path: { run_id: runId }, query: { project_id: projectId, limit: 500 } }, signal,
  });
  if (!data || !Array.isArray(data.items) || !data.items.every(validGap) ||
      !(data.next_cursor === null || (typeof data.next_cursor === "string" && data.next_cursor.length > 0))) {
    throw new Error("The API returned an invalid capture gap page.");
  }
  return data;
}

export async function readRecording(client: ReturnType<typeof dashboardClient>, signal: AbortSignal,
                                    projectId: string, recordingId: string): Promise<Recording> {
  const { data } = await client.GET("/recordings/{recording_id}", {
    params: { path: { recording_id: recordingId }, query: { project_id: projectId } }, signal,
  });
  if (!data || data.id !== recordingId || data.project_id !== projectId ||
      !["eligible", "ineligible"].includes(data.replay_eligibility ?? "") ||
      !data.manifest_hash?.startsWith("sha256:")) {
    throw new Error("The API returned invalid recording eligibility evidence.");
  }
  return data;
}

export async function readDivergences(client: ReturnType<typeof dashboardClient>, signal: AbortSignal,
                                      projectId: string, comparisonId: string, cursor?: string) {
  const { data } = await client.GET("/comparisons/{comparison_id}/divergences", {
    params: { path: { comparison_id: comparisonId }, query: {
      project_id: projectId, limit: 100, ...(cursor ? { cursor } : {}),
    } }, signal,
  });
  if (!data || !Array.isArray(data.items) ||
      !(data.next_cursor === null || (typeof data.next_cursor === "string" && data.next_cursor.length > 0)) ||
      data.items.some((item) => !item.id || typeof item.summary !== "string" ||
        typeof item.category !== "string" || !Array.isArray(item.evidence_event_ids))) {
    throw new Error("Invalid divergence page; no findings were accepted.");
  }
  return data;
}

export type JobStatus = components["schemas"]["JobStatus"];
const jobStatuses: readonly string[] = ["queued", "running", "cancelling", "cancelled", "succeeded", "failed"];

export async function startRecordingExport(client: ReturnType<typeof dashboardClient>, signal: AbortSignal,
                                           projectId: string, recordingId: string) {
  const { data } = await client.POST("/recordings/{recording_id}/exports", {
    params: { path: { recording_id: recordingId }, query: { project_id: projectId },
      header: { "Idempotency-Key": crypto.randomUUID() } },
    body: { include_artifacts: true }, signal,
  });
  if (!data || typeof data.job_id !== "string" || !uuid.test(data.job_id) ||
      !jobStatuses.includes(data.status)) {
    throw new Error("The API returned an invalid export job.");
  }
  return data;
}

export async function readExportJob(client: ReturnType<typeof dashboardClient>, signal: AbortSignal,
                                    projectId: string, jobId: string) {
  const { data } = await client.GET("/projects/{project_id}/jobs/{job_id}", {
    params: { path: { project_id: projectId, job_id: jobId } }, signal,
  });
  if (!data || !jobStatuses.includes(data.status) ||
      !(data.error === undefined || data.error === null || typeof data.error === "string")) {
    throw new Error("The API returned an invalid export job status.");
  }
  return data;
}

export async function downloadExportArchive(client: ReturnType<typeof dashboardClient>, signal: AbortSignal,
                                            projectId: string, jobId: string): Promise<Blob> {
  const { data } = await client.GET("/projects/{project_id}/exports/{job_id}/archive", {
    params: { path: { project_id: projectId, job_id: jobId } }, parseAs: "blob", signal,
  });
  if (!(data instanceof Blob)) throw new Error("The API returned no export archive.");
  return data;
}

export async function watchRunEvents(token: string, projectId: string, runId: string,
                                     signal: AbortSignal, onEvent: () => void): Promise<void> {
  const response = await fetch(`/v1/projects/${encodeURIComponent(projectId)}/runs/${encodeURIComponent(runId)}/watch`, {
    headers: { Authorization: `Bearer ${token}`, Accept: "text/event-stream" },
    credentials: "omit", redirect: "error", signal,
  });
  if (!response.ok) {
    await response.body?.cancel();
    throw new ApiError(response.status, response.headers.get("X-Request-ID"), response.headers.get("Retry-After"),
      apiResource(response.url));
  }
  if (!response.body) throw new Error("The event stream has no body.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let pendingCarriageReturn = false;
  try {
    while (!signal.aborted) {
      const { done, value } = await reader.read();
      if (done) break;
      let chunk = decoder.decode(value, { stream: true });
      if (pendingCarriageReturn) chunk = "\r" + chunk;
      pendingCarriageReturn = chunk.endsWith("\r");
      if (pendingCarriageReturn) chunk = chunk.slice(0, -1);
      buffer += chunk.replace(/\r\n?/g, "\n");
      let boundary = buffer.indexOf("\n\n");
      while (boundary !== -1) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        if (frame.length > 1024 * 1024) throw new Error("The event stream exceeded its frame limit.");
        const data = frame.split("\n").filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).trimStart()).join("\n");
        if (data && !signal.aborted) {
          try {
            const payload: unknown = JSON.parse(data);
            if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
              throw new Error("Invalid event payload");
            }
          }
          catch { throw new Error("The event stream contained invalid JSON evidence."); }
          onEvent();
        }
        boundary = buffer.indexOf("\n\n");
      }
      if (buffer.length > 1024 * 1024) throw new Error("The event stream exceeded its frame limit.");
    }
  } finally {
    await reader.cancel().catch(() => undefined);
  }
}

// What a failed request was reading and the key scope its route needs, so an
// error names the resource instead of assuming the project list.
export type ApiResource = { noun: string; scope: string };

const PROJECT_LIST: ApiResource = { noun: "project list", scope: "runs:read" };

export function apiResource(url: string): ApiResource {
  const path = new URL(url, "http://dashboard.invalid").pathname.replace(/^\/v1/, "");
  if (/^\/projects\/[^/]+\/runs\/[^/]+\/watch$/.test(path) || /^\/runs\/[^/]+\/watch$/.test(path)) {
    return { noun: "live updates", scope: "runs:read" };
  }
  if (/^\/runs\/[^/]+\/events$/.test(path)) return { noun: "run events", scope: "runs:read" };
  if (/^(?:\/projects\/[^/]+)?\/runs\/[^/]+\/capture-gaps$/.test(path)) {
    return { noun: "capture gap list", scope: "runs:read" };
  }
  if (path === "/runs") return { noun: "run list", scope: "runs:read" };
  // The dashboard reads only export jobs, which need runs:read like their archive.
  if (/^\/projects\/[^/]+\/jobs\/[^/]+$/.test(path)) return { noun: "export job", scope: "runs:read" };
  if (/^\/projects\/[^/]+\/exports\/[^/]+\/archive$/.test(path)) return { noun: "export archive", scope: "runs:read" };
  if (/^\/comparisons\/[^/]+\/divergences$/.test(path)) return { noun: "comparison findings", scope: "runs:read" };
  if (path.startsWith("/comparisons/")) return { noun: "comparison", scope: "runs:read" };
  if (path.startsWith("/deletions/")) return { noun: "deletion status", scope: "admin" };
  if (path.startsWith("/recordings/")) return { noun: "recording", scope: "runs:read" };
  return PROJECT_LIST;
}

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly requestId: string | null,
    public readonly retryAfter: string | null,
    public readonly resource: ApiResource = PROJECT_LIST,
  ) {
    const projectList = resource === PROJECT_LIST;
    const messages: Record<number, string> = {
      401: "Your session is invalid or expired. Sign in again.",
      403: projectList
        ? "Your key does not have permission to list projects (runs:read required)."
        : `Your key does not have permission to read the ${resource.noun} (${resource.scope} required).`,
      404: projectList
        ? "The project-list API is unavailable on this server."
        : `The ${resource.noun} was not found in this project.`,
      429: "Too many requests. Wait before retrying.",
      503: "The API is not ready. Check persistence and authentication configuration.",
    };
    super(messages[status] ?? `The API request failed (HTTP ${status}).`);
  }
}

export function dashboardClient(token: string, onUnauthorized?: (error: ApiError) => void) {
  // A relative base URL keeps credentials on the dashboard origin.
  const client = createClient<paths>({
    baseUrl: "/v1",
    headers: { Authorization: `Bearer ${token}` },
    credentials: "omit",
    redirect: "error",
  });
  client.use({
    async onResponse({ response }) {
      if (!response.ok) {
        await response.body?.cancel();
        const error = new ApiError(
          response.status,
          response.headers.get("X-Request-ID"),
          response.headers.get("Retry-After"),
          apiResource(response.url),
        );
        // Any 401 means the key is no longer accepted: end the session.
        if (error.status === 401) onUnauthorized?.(error);
        throw error;
      }
    },
  });
  return client;
}

export async function listProjects(
  client: ReturnType<typeof dashboardClient>,
  signal: AbortSignal,
  projectId: string,
  cursor?: string,
) {
  const { data } = await client.GET("/projects", {
    params: { query: { project_id: projectId, limit: 100, ...(cursor ? { cursor } : {}) } },
    signal,
  });
  if (
    !data ||
    !Array.isArray(data.items) ||
    !(data.next_cursor === null || (typeof data.next_cursor === "string" && data.next_cursor.length > 0)) ||
    data.items.some((project) =>
      !project ||
      typeof project.id !== "string" ||
      !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(project.id) ||
      typeof project.name !== "string" ||
      project.name.length === 0 ||
      project.name.length > 128 ||
      !Number.isInteger(project.retention_days) ||
      project.retention_days < 1 ||
      project.retention_days > 365 ||
      typeof project.created_at !== "string" ||
      !Number.isFinite(Date.parse(project.created_at)),
    ) ||
    new Set(data.items.map((project) => project.id)).size !== data.items.length
  ) {
    throw new Error("The API returned an invalid project page. No project data was accepted.");
  }
  return data;
}

export type CaptureState = Run["capture_state"];

/** The label a run is shown under: its agent name, or "Unknown agent" when the
 * run carries no agent metadata (`agent_name` is `null`). */
export function runAgentLabel(run: Pick<Run, "agent_name">): string {
  return run.agent_name ?? "Unknown agent";
}

export async function listProjectRuns(client: ReturnType<typeof dashboardClient>,
                                      signal: AbortSignal, projectId: string, cursor?: string,
                                      captureState?: CaptureState) {
  const { data } = await client.GET("/runs", {
    params: { query: { project_id: projectId, limit: 100, ...(cursor ? { cursor } : {}),
      ...(captureState ? { capture_state: captureState } : {}) } },
    signal,
  });
  if (!data || !Array.isArray(data.items) ||
      !(data.next_cursor === null || (typeof data.next_cursor === "string" && data.next_cursor.length > 0)) ||
      data.items.some((run) => !run || run.project_id !== projectId || typeof run.id !== "string" ||
        (captureState !== undefined && run.capture_state !== captureState) ||
        typeof run.capture_state !== "string" || typeof run.execution_state !== "string" ||
        !(run.agent_name === null || typeof run.agent_name === "string")) ||
      new Set(data.items.map((run) => run.id)).size !== data.items.length) {
    throw new Error("The API returned an invalid project run page.");
  }
  return data;
}
