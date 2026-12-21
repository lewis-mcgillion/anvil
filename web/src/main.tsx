import React, { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { HashRouter, Link, Navigate, Route, Routes, useLocation, useNavigate, useParams } from "react-router-dom";
import { ApiError, dashboardClient, downloadExportArchive, listProjectRuns, readExportJob, startRecordingExport, listProjects, listRunCaptureGaps, listRunEvents, readComparison, readDeletion, readDivergences, readRecording, runAgentLabel, watchRunEvents, type CaptureEvent, type CaptureGap, type CaptureState, type Comparison, type Deletion, type Divergence, type Project, type Run } from "./client";
import { captureQualityLabel } from "./capture-quality";
import { gapRecovery, gapRecoveryLabel } from "./capture-gaps";
import { confirmProjectDeletion, type DeleteTarget } from "./destructive-confirm";
import { EXPORT_POLL_MS, ExportRetryLimitError, pause, withRetry, type RetryDecision } from "./export-retry";
import { timelineWindow } from "./timeline-window";
import { timelineBranches } from "./timeline-branches";
import { validateReplayConfig, type ReplayConfig } from "./reexecution-config";
import "./style.css";

// Watch frames arrive in bursts when the server replays stored events; refresh
// the run list at most once per interval instead of once per frame.
const WATCH_REFRESH_MS = 1000;

const UUID_PATTERN = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";

class ErrorBoundary extends React.Component<React.PropsWithChildren, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed
      ? <main id="main" tabIndex={-1} role="alert"><h1>Dashboard error</h1><p>The dashboard could not render. Reload to start a new session.</p><button onClick={() => window.location.reload()}>Reload dashboard</button></main>
      : this.props.children;
  }
}

// Which route has already been announced to assistive technology. Module
// scope rather than a ref, because a route whose content swaps (placeholder to
// loaded) remounts `Page`, and a per-instance ref would forget.
let announced: string | null = null;

function Page({ title, children }: React.PropsWithChildren<{ title: string }>) {
  const heading = useRef<HTMLHeadingElement>(null);
  const location = useLocation();
  useEffect(() => {
    document.title = `${title} | Anvil`;
  }, [title]);
  useEffect(() => {
    // Moving focus to the heading is right on navigation, and wrong when a
    // slow fetch resolves afterwards: by then the reader may have tabbed to
    // the project switcher, and yanking focus back loses their place.
    //
    // So claim focus when the route actually changed, or when focus has been
    // lost to the body because the element holding it was unmounted. A reader
    // who has moved focus to something still on the page keeps it.
    const active = document.activeElement;
    const orphaned = !active || active === document.body;
    if (announced === location.pathname && !orphaned) return;
    announced = location.pathname;
    heading.current?.focus();
  }, [title, location.pathname]);
  return <><h1 ref={heading} tabIndex={-1}>{title}</h1>{children}</>;
}

// Read-only: a recovered outage is told apart from real loss, and every gap
// still marks the capture incomplete (issue #514).
function CaptureGaps({ client, projectId, runId }: { client: ReturnType<typeof dashboardClient>; projectId: string; runId: string }) {
  const [gaps, setGaps] = useState<CaptureGap[]>();
  const [more, setMore] = useState(false);
  const [error, setError] = useState<string>();
  useEffect(() => {
    const controller = new AbortController();
    listRunCaptureGaps(client, controller.signal, projectId, runId).then((page) => {
      if (controller.signal.aborted) return;
      setGaps(page.items);
      setMore(page.next_cursor !== null);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "Capture gaps unavailable");
    });
    return () => controller.abort();
  }, [client, projectId, runId]);
  return <section aria-label="Capture gaps">
    <h3>Capture gaps</h3>
    <p role="note">Spool deliveries are evidence of recovery, not proof: a drain renumbers events, so the
      server cannot tell which were the lost ones. The count is per stream, shared by every gap of the
      stream, so it is weighed against all of the stream's outages shown here. A run with any gap stays incomplete.</p>
    {error && <p>Capture gaps unavailable: {error}</p>}
    {gaps && gaps.length === 0 && <p>No capture gaps are stored for this run.</p>}
    {gaps && gaps.length > 0 && <ul>{gaps.map((gap) => <li key={gap.event_id} data-recovery={gapRecovery(gap, gaps, more)}
      className={`capture-gap capture-gap-${gapRecovery(gap, gaps, more)}`}>
      Stream {gap.stream_id}, sequence {gap.sequence}, {gap.reason ?? "unknown reason"}: {gapRecoveryLabel(gap, gaps, more)}
    </li>)}</ul>}
    {more && <p>More capture gaps exist than are shown.</p>}
  </section>;
}

function EventInspector({ client, projectId, runId }: { client: ReturnType<typeof dashboardClient>; projectId: string; runId: string }) {
  const [events, setEvents] = useState<CaptureEvent[]>([]);
  const [cursor, setCursor] = useState<string>();
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [error, setError] = useState<string>();
  const [loading, setLoading] = useState(false);
  const [scrollTop, setScrollTop] = useState(0);
  const [selected, setSelected] = useState<string>();
  const [streamFilter, setStreamFilter] = useState("");
  const [chunksOnly, setChunksOnly] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const seenCursors = useRef(new Set<string>());
  const viewport = useRef<HTMLDivElement>(null);
  const inspector = useRef<HTMLElement>(null);
  useEffect(() => { inspector.current?.focus(); }, []);
  const rowHeight = 56;
  const streams = [...new Set(events.map((event) => event.stream_id))];
  const branches = timelineBranches(events);
  const filtered = events.filter((event) =>
    (!streamFilter || event.stream_id === streamFilter) && (!chunksOnly || event.type === "model.chunk"));
  const windowed = timelineWindow(filtered.length, scrollTop, rowHeight, 420);
  const seekTo = (eventId: string) => {
    const position = filtered.findIndex((event) => event.event_id === eventId);
    if (position < 0) return;
    viewport.current?.scrollTo({ top: position * rowHeight });
    setScrollTop(position * rowHeight);
    setSelected(eventId);
  };
  // The timeline is one tab stop; arrow keys, Home, End, PageUp and PageDown
  // move the selection and scroll only as far as needed to keep it visible.
  const moveSelection = (key: string) => {
    if (filtered.length === 0) return false;
    const current = filtered.findIndex((event) => event.event_id === selected);
    const page = Math.max(1, Math.floor((viewport.current?.clientHeight ?? 420) / rowHeight));
    const last = filtered.length - 1;
    const targets: Record<string, number> = {
      ArrowDown: current < 0 ? 0 : Math.min(current + 1, last),
      ArrowUp: current < 0 ? 0 : Math.max(current - 1, 0),
      PageDown: current < 0 ? 0 : Math.min(current + page, last),
      PageUp: current < 0 ? 0 : Math.max(current - page, 0),
      Home: 0,
      End: last,
    };
    if (!(key in targets)) return false;
    const position = targets[key];
    const view = viewport.current;
    if (view) {
      const top = position * rowHeight;
      let target = view.scrollTop;
      if (top < target) target = top;
      else if (top + rowHeight > target + view.clientHeight) target = top + rowHeight - view.clientHeight;
      if (target !== view.scrollTop) {
        view.scrollTo({ top: target });
        setScrollTop(target);
      }
    }
    setSelected(filtered[position].event_id);
    return true;
  };
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(undefined);
    listRunEvents(client, controller.signal, projectId, runId, cursor).then((page) => {
      if (controller.signal.aborted) return;
      if (page.next_cursor && (page.next_cursor === cursor || seenCursors.current.has(page.next_cursor))) {
        throw new Error("The API repeated an event cursor; pagination stopped.");
      }
      if (cursor && page.items.some((event) => events.some((item) => item.event_id === event.event_id))) {
        throw new Error("The API repeated an event across pages; pagination stopped.");
      }
      if (cursor) seenCursors.current.add(cursor);
      setEvents((previous) => cursor ? [...previous, ...page.items.filter((event) =>
        !previous.some((item) => item.event_id === event.event_id))] : page.items);
      setNextCursor(page.next_cursor);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "Events unavailable");
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [client, projectId, runId, cursor, attempt]);
  const active = events.find((event) => event.event_id === selected);
  const activePosition = filtered.findIndex((event) => event.event_id === selected);
  return <section ref={inspector} tabIndex={-1} aria-label="Read-only event inspector">
    <p>Events are read-only. Playback and seeking never execute agents, models or tools.</p>
    <CaptureGaps client={client} projectId={projectId} runId={runId} />
    <h3>Observed causal branches</h3>
    <p role="note">Only loaded events are analyzed. Missing parent references may be on unloaded pages;
      this view does not establish capture completeness or replay eligibility.</p>
    <ul>{branches.map((branch) => <li key={branch.streamId}>
      <button onClick={() => { setStreamFilter(branch.streamId); setScrollTop(0); viewport.current?.scrollTo({ top: 0 }); }}>
        Stream {branch.streamId}
      </button>: {branch.events} loaded events; upstream streams: {branch.parentStreams.join(", ") || "none observed"};
      {branch.missingParents ? ` ${branch.missingParents} parent references unavailable in loaded pages` : " all referenced parents loaded"}
    </li>)}</ul>
    <label>Stream <select value={streamFilter} onChange={(event) => {
      setStreamFilter(event.target.value); setScrollTop(0); viewport.current?.scrollTo({ top: 0 });
    }}><option value="">All streams</option>{streams.map((stream) =>
      <option key={stream} value={stream}>{stream}</option>)}</select></label>
    <label><input type="checkbox" checked={chunksOnly} onChange={(event) => {
      setChunksOnly(event.target.checked); setScrollTop(0); viewport.current?.scrollTo({ top: 0 });
    }} /> Show streaming model chunks only</label>
    <label>Seek to event <input type="number" min={1} max={filtered.length} placeholder="Event number"
      onChange={(event) => {
        const position = Number(event.target.value) - 1;
        if (Number.isInteger(position) && position >= 0 && position < filtered.length) seekTo(filtered[position].event_id);
      }} /></label>
    {error && <p role="alert">{error}</p>}
    {error && !cursor && <button onClick={() => setAttempt((value) => value + 1)}>Retry loading events</button>}
    {loading && <p role="status">Loading events...</p>}
    <div ref={viewport} className="event-viewport" tabIndex={0} role="group"
      aria-label="Event timeline. Use the arrow keys, Home and End to select an event."
      onKeyDown={(event) => { if (moveSelection(event.key)) event.preventDefault(); }}
      onScroll={(event) => setScrollTop(event.currentTarget.scrollTop)}>
      <div style={{ height: windowed.paddingTop }} />
      {filtered.slice(windowed.start, windowed.end).map((event) => <button key={event.event_id} tabIndex={-1}
        aria-current={event.event_id === selected ? "true" : undefined}
        className="event-row" style={{ height: rowHeight }} onClick={() => setSelected(event.event_id)}>
        <span>{event.sequence}: {event.type}</span> <small>Stream {event.stream_id}</small>
      </button>)}
      <div style={{ height: windowed.paddingBottom }} />
    </div>
    <p aria-live="polite">{active && activePosition >= 0
      ? `Selected event ${activePosition + 1} of ${filtered.length}: ${active.type}.` : ""}</p>
    <p>{events.length} events loaded{nextCursor ? "; more available" : ""}.</p>
    {nextCursor && <button disabled={loading} onClick={() => {
      setCursor(nextCursor); setAttempt((value) => value + 1);
    }}>Load more events</button>}
    {active && <section><h3>Event payload</h3><p>Event ID: <code>{active.event_id}</code></p>
      <p>Parent events: {active.parent_event_ids?.length ? active.parent_event_ids.map((parent) =>
        <button key={parent} disabled={!filtered.some((event) => event.event_id === parent)}
          onClick={() => seekTo(parent)}>{parent}</button>) : "None"}</p>
      <pre>{JSON.stringify(active.payload, null, 2)}</pre></section>}
  </section>;
}

// Comparison results are final only once the job has succeeded.
const PENDING_COMPARISON = new Set(["queued", "running", "cancelling"]);

function ComparisonInspector({ client, projectId, comparisonId }: {
  client: ReturnType<typeof dashboardClient>; projectId: string; comparisonId: string;
}) {
  const [comparison, setComparison] = useState<Comparison>();
  const [findings, setFindings] = useState<Divergence[]>([]);
  const [cursor, setCursor] = useState<string>();
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [error, setError] = useState<string>();
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(undefined);
    Promise.all([
      cursor ? Promise.resolve(comparison) : readComparison(client, controller.signal, projectId, comparisonId),
      readDivergences(client, controller.signal, projectId, comparisonId, cursor),
    ]).then(([summary, page]) => {
      if (controller.signal.aborted) return;
      if (summary) setComparison(summary);
      setFindings((previous) => cursor ? [...previous, ...page.items] : page.items);
      setNextCursor(page.next_cursor);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "Comparison unavailable");
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [client, projectId, comparisonId, cursor, attempt]);
  return <section aria-label="Read-only comparison inspector">
    {loading && <p role="status">Loading comparison...</p>}
    {error && <p role="alert">{error}</p>}
    {error && !cursor && <button onClick={() => setAttempt((value) => value + 1)}>Retry loading comparison</button>}
    {comparison && <p>Status: {comparison.status}</p>}
    {comparison && PENDING_COMPARISON.has(comparison.status) &&
      <p role="note">This comparison has not finished; the results below are not final.</p>}
    {comparison && ["failed", "cancelled"].includes(comparison.status) &&
      <p role="note">This comparison did not finish; the values below are not a result.</p>}
    <button disabled={loading} onClick={() => { setCursor(undefined); setAttempt((value) => value + 1); }}>Refresh</button>
    {comparison && <><h3>Independent results</h3>
      <p>Deterministic: {comparison.deterministic}</p>
      <p>Judge: {comparison.judge}</p>
      <p>Infrastructure: {comparison.infrastructure}</p>
      <p>Alignment confidence: {comparison.alignment_confidence}</p></>}
    <h3>Divergences</h3>
    {findings.length === 0 && !loading && !error && <p>No findings returned; absence alone is not a pass.</p>}
    <ul>{findings.map((finding) => <li key={finding.id}>
      <strong>{finding.category}</strong>: {finding.summary}
      <p>Evidence events: {finding.evidence_event_ids.join(", ") || "Missing"}</p>
      <p>Argument-level evidence requires loading the referenced capture events; it is not inferred from this summary.</p>
    </li>)}</ul>
    {nextCursor && <button disabled={loading} onClick={() => {
      setCursor(nextCursor); setAttempt((value) => value + 1);
    }}>Load more findings</button>}
    <p>This inspector never schedules replay or executes production tools.</p>
  </section>;
}

// Export jobs are polled every EXPORT_POLL_MS. Reading the job or its archive
// is retried by withRetry (web/src/export-retry.ts): a 429, 5xx or network drop
// is retried with jittered exponential backoff, never sooner than Retry-After,
// up to EXPORT_RETRIES times in a row and within EXPORT_RETRY_BUDGET_MS.
function exportRetryDecision(signal: AbortSignal) {
  return (failure: unknown): RetryDecision => {
    if (failure instanceof ApiError) {
      return failure.status === 429 || failure.status >= 500 ? { retryAfter: failure.retryAfter } : null;
    }
    // fetch rejects with a TypeError when the network drops; an abort is not one.
    return failure instanceof TypeError && !signal.aborted ? { retryAfter: null } : null;
  };
}

function exportFailure(error: unknown) {
  if (error instanceof ExportRetryLimitError) {
    const requestId = error.cause instanceof ApiError ? error.cause.requestId : null;
    return `Export failed: ${error.message}${requestId ? ` Request ID: ${requestId}` : ""}`;
  }
  if (error instanceof ApiError) {
    return `Export failed (HTTP ${error.status}).${error.requestId ? ` Request ID: ${error.requestId}` : ""}`;
  }
  return `Export failed: ${error instanceof Error ? error.message : "unknown error"}`;
}

type ExportState = { recordingId: string; status?: string; error?: string };

// In-flight exports belong to the project overview, keyed by run ID, not to
// the run row: filtering or reloading the run list unmounts rows, and must not
// abandon a job the server is still running. Leaving the overview aborts them.
function useRecordingExports(client: ReturnType<typeof dashboardClient>, projectId: string | undefined) {
  const [exports, setExports] = useState<Record<string, ExportState>>({});
  const running = useRef(new Map<string, AbortController>());
  useEffect(() => {
    const controllers = running.current;
    return () => {
      controllers.forEach((controller) => controller.abort());
      controllers.clear();
    };
  }, []);
  const update = (runId: string, state: ExportState | undefined) => setExports((previous) => {
    const next = { ...previous };
    if (state) next[runId] = state;
    else delete next[runId];
    return next;
  });
  const start = async (runId: string, recordingId: string) => {
    if (!projectId || running.current.has(runId)) return;
    const controller = new AbortController();
    running.current.set(runId, controller);
    const { signal } = controller;
    update(runId, { recordingId, status: "starting" });
    try {
      const accepted = await startRecordingExport(client, signal, projectId, recordingId);
      let job: { status: string; error?: string | null } = accepted;
      update(runId, { recordingId, status: job.status });
      while (!["succeeded", "failed", "cancelled"].includes(job.status)) {
        await pause(EXPORT_POLL_MS, signal);
        job = await withRetry(signal, () => readExportJob(client, signal, projectId, accepted.job_id),
          exportRetryDecision(signal));
        update(runId, { recordingId, status: job.status });
      }
      if (job.status !== "succeeded") {
        throw new Error(job.error || `the export job was ${job.status}.`);
      }
      const archive = await withRetry(signal, () => downloadExportArchive(client, signal, projectId, accepted.job_id),
        exportRetryDecision(signal));
      const url = URL.createObjectURL(archive);
      const link = document.createElement("a");
      link.href = url;
      link.download = `${recordingId}.anvil`;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      update(runId, undefined);
    } catch (failure: unknown) {
      // A 401 has already ended the session through the client.
      if (!signal.aborted) update(runId, { recordingId, error: exportFailure(failure) });
    } finally {
      if (running.current.get(runId) === controller) running.current.delete(runId);
    }
  };
  return { exports, start };
}

function RecordingExport({ state, onStart }: { state?: ExportState; onStart: () => void }) {
  return <span>
    <button disabled={state?.status !== undefined} onClick={onStart}>Export recording</button>
    {state?.status && <span role="status"> Export {state.status}</span>}
    {state?.error && <span role="alert"> {state.error}</span>}
  </span>;
}

type SessionProps = { projects: Project[]; client: ReturnType<typeof dashboardClient>; token: string;
  onSignOut: (message?: string) => void };

function ProjectOverview(props: SessionProps) {
  const { projectId } = useParams();
  return <ProjectOverviewContent key={projectId} projectId={projectId} {...props} />;
}

function ProjectOverviewContent({ projectId, projects, client, token, onSignOut }: SessionProps & { projectId?: string }) {
  const project = projects.find((item) => item.id === projectId);
  const recordingExports = useRecordingExports(client, project?.id);
  const [deletionId, setDeletionId] = useState("");
  const [selectedDeletion, setSelectedDeletion] = useState("");
  const [deletion, setDeletion] = useState<Deletion>();
  const [deletionError, setDeletionError] = useState<string>();
  const [deletionRequest, setDeletionRequest] = useState(0);
  const [targetKind, setTargetKind] = useState<DeleteTarget["targetKind"]>("run");
  const [targetId, setTargetId] = useState("");
  const [confirmation, setConfirmation] = useState("");
  let confirmationStatus = "Exact target confirmation required";
  if (project) {
    try {
      confirmProjectDeletion({ projectId: project.id, targetId, targetKind }, project.id, confirmation);
      confirmationStatus = "Confirmed locally; destructive API submission is disabled";
    } catch (error) { confirmationStatus = error instanceof Error ? error.message : "Confirmation rejected"; }
  }
  useEffect(() => {
    if (!project || !selectedDeletion) return;
    const controller = new AbortController();
    setDeletion(undefined);
    setDeletionError(undefined);
    readDeletion(client, controller.signal, project.id, selectedDeletion).then((value) => {
      if (!controller.signal.aborted) setDeletion(value);
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setDeletionError(error instanceof Error ? error.message : "Status unavailable");
    });
    return () => controller.abort();
  }, [client, project?.id, selectedDeletion, deletionRequest]);
  const [runId, setRunId] = useState("");
  const [selectedRun, setSelectedRun] = useState("");
  const [comparisonId, setComparisonId] = useState("");
  const [selected, setSelected] = useState("");
  // Each lookup form has its own counter, so resubmitting one form refetches
  // its own inspector without remounting the other.
  const [comparisonLookup, setComparisonLookup] = useState(0);
  const [runLookup, setRunLookup] = useState(0);
  const [agentVersion, setAgentVersion] = useState("");
  const [mode, setMode] = useState<ReplayConfig["mode"]>("recorded");
  const [maxModelCalls, setMaxModelCalls] = useState(20);
  const [liveAuthorized, setLiveAuthorized] = useState(false);
  const configuration: ReplayConfig = { agentVersion, mode, maxModelCalls, liveAuthorized,
    runnerReady: false, brokerReady: false };
  let validation: string;
  try { validation = validateReplayConfig(configuration); }
  catch (error) { validation = error instanceof Error ? error.message : "Invalid configuration"; }
  const [runs, setRuns] = useState<Run[]>([]);
  const [cursor, setCursor] = useState<string>();
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [runError, setRunError] = useState<string>();
  const [loadingRuns, setLoadingRuns] = useState(true);
  const [runAttempt, setRunAttempt] = useState(0);
  const [runQuery, setRunQuery] = useState("");
  const [captureFilter, setCaptureFilter] = useState<CaptureState | "all">("all");
  const captureState = captureFilter === "all" ? undefined : captureFilter;
  const [watchedRun, setWatchedRun] = useState<string>();
  const [watchError, setWatchError] = useState<string>();
  const [refreshError, setRefreshError] = useState<string>();
  const [watchStatus, setWatchStatus] = useState<string>();
  const [verifiedRecording, setVerifiedRecording] = useState<string>();
  const [recordingEligibility, setRecordingEligibility] = useState<string>();
  const [recordingError, setRecordingError] = useState<string>();
  const [eligibilityScope, setEligibilityScope] = useState<string>();
  useEffect(() => {
    if (!project || !verifiedRecording) return;
    const controller = new AbortController();
    setRecordingEligibility(undefined);
    setRecordingError(undefined);
    readRecording(client, controller.signal, project.id, verifiedRecording).then((recording) => {
      if (!controller.signal.aborted) {
        setRecordingEligibility(recording.replay_eligibility);
        setEligibilityScope(`${project.id}:${recording.id}`);
      }
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setRecordingError(error instanceof Error ? error.message : "Recording unavailable");
    });
    return () => controller.abort();
  }, [client, project?.id, verifiedRecording]);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!project || !watchedRun) return;
    const controller = new AbortController();
    setWatchError(undefined);
    setRefreshError(undefined);
    setWatchStatus(undefined);
    let timer: number | undefined;
    let lastRefresh = 0;
    const refresh = () => {
      timer = undefined;
      lastRefresh = Date.now();
      setRevision((value) => value + 1);
    };
    watchRunEvents(token, project.id, watchedRun, controller.signal, () => {
      if (timer === undefined) timer = window.setTimeout(refresh, Math.max(0, lastRefresh + WATCH_REFRESH_MS - Date.now()));
    }).then(() => {
      if (controller.signal.aborted) return;
      if (timer !== undefined) {
        window.clearTimeout(timer);
        refresh();
      }
      setWatchedRun(undefined);
      setWatchStatus("Live updates ended.");
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) onSignOut(error.message);
      else setWatchError(error instanceof Error ? error.message : "Live updates unavailable");
    });
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [token, project?.id, watchedRun, onSignOut]);
  // The capture status is filtered by the server; the text filter only
  // searches the pages loaded so far, and says so when it finds nothing.
  const visibleRuns = runs.filter((run) =>
    `${runAgentLabel(run)} ${run.id}`.toLowerCase().includes(runQuery.toLowerCase()));
  useEffect(() => {
    if (!project) return;
    const controller = new AbortController();
    setLoadingRuns(true);
    setRunError(undefined);
    listProjectRuns(client, controller.signal, project.id, cursor, captureState).then((page) => {
      if (controller.signal.aborted) return;
      setRuns((previous) => cursor ? [...previous, ...page.items.filter((run) =>
        !previous.some((item) => item.id === run.id))] : page.items);
      setNextCursor(page.next_cursor);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setRunError(failure instanceof Error ? failure.message : "Unable to load runs");
    }).finally(() => { if (!controller.signal.aborted) setLoadingRuns(false); });
    return () => controller.abort();
  }, [client, project?.id, cursor, runAttempt, captureState]);
  useEffect(() => {
    // A watch frame refreshes the first page in place: runs already loaded
    // from later pages stay listed, and the pagination cursor is kept.
    if (!project || revision === 0) return;
    const controller = new AbortController();
    listProjectRuns(client, controller.signal, project.id, undefined, captureState).then((page) => {
      if (controller.signal.aborted) return;
      setRefreshError(undefined);
      setRuns((previous) => {
        const fresh = new Map(page.items.map((run) => [run.id, run]));
        const known = new Set(previous.map((run) => run.id));
        return [...page.items.filter((run) => !known.has(run.id)), ...previous.map((run) => fresh.get(run.id) ?? run)];
      });
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setRefreshError(failure instanceof Error ? failure.message : "Unable to refresh runs");
    });
    return () => controller.abort();
    // captureState is left out of the dependencies: changing the filter
    // reloads the list through the effect above, not through a refresh.
  }, [client, project?.id, revision]);
  // Exports keep running when the filters hide their run; they are reported
  // here until the run is listed again.
  const hiddenExports = Object.entries(recordingExports.exports)
    .filter(([runId]) => !visibleRuns.some((run) => run.id === runId));
  if (!project) {
    return <Page title="Project unavailable"><p>This project is not in the loaded authorized project list. Load additional projects or choose a visible project.</p><Link to="/">Choose a project</Link></Page>;
  }
  return <Page title={project.name}>
    <p>Project ID: <code>{project.id}</code></p>
    <p>Retention: {project.retention_days} days</p>
    <h2>Runs</h2>
    <label>Filter runs by agent or ID <input value={runQuery} onChange={(event) => setRunQuery(event.target.value)} /></label>
    <label>Capture status <select value={captureFilter} onChange={(event) => {
      setCaptureFilter(event.target.value as CaptureState | "all");
      setCursor(undefined);
      setRuns([]);
      setNextCursor(null);
    }}>
      <option value="all">All captures</option>
      <option value="open">Open</option>
      <option value="sealing">Sealing</option>
      <option value="sealed_complete">Sealed complete</option>
      <option value="sealed_incomplete">Sealed incomplete</option>
    </select></label>
    {loadingRuns && <p role="status">Loading runs...</p>}
    {runError && <p role="alert">{runError}</p>}
    {runError && <button onClick={() => setRunAttempt((value) => value + 1)}>Retry</button>}
    {!loadingRuns && !runError && runs.length === 0 && <p>{captureState
      ? "No runs in this project have this capture status." : "No recorded runs in this project."}</p>}
    {!loadingRuns && !runError && runs.length > 0 && visibleRuns.length === 0 && <p>{nextCursor
      ? "No loaded runs match this filter. More runs exist: Load more runs to search them."
      : "No runs match these filters."}</p>}
    {watchError && <p role="alert">Live updates stopped: {watchError}</p>}
    {watchedRun && !watchError && refreshError &&
      <p role="alert">Live updates continue, but the run list could not be refreshed: {refreshError}</p>}
    {watchStatus && <p role="status">{watchStatus}</p>}
    <ul>{visibleRuns.map((run) => <li key={run.id}><strong>{runAgentLabel(run)}</strong> <code>{run.id}</code>
      <span> — {run.capture_state}; {run.execution_state}; {captureQualityLabel({
        capture_status: run.capture_state, execution_outcome: run.execution_state,
      })}</span> {run.recording_id && <span>Recording: <code>{run.recording_id}</code>
        <button onClick={() => setVerifiedRecording(run.recording_id ?? undefined)}>Check recording eligibility</button>
        {eligibilityScope === `${project.id}:${run.recording_id}` && recordingEligibility &&
          <span> Manifest replay eligibility: {recordingEligibility}</span>}
        {verifiedRecording === run.recording_id && recordingError && <span role="alert">{recordingError}</span>}
        <RecordingExport state={recordingExports.exports[run.id]} onStart={() => {
          if (run.recording_id) void recordingExports.start(run.id, run.recording_id);
        }} />
      </span>}
      <button onClick={() => setSelectedRun(selectedRun === run.id ? "" : run.id)}>
        {selectedRun === run.id ? "Close event inspector" : `Inspect ${runAgentLabel(run)} events`}
      </button>
      <button onClick={() => setWatchedRun(watchedRun === run.id ? undefined : run.id)}>
        {watchedRun === run.id ? "Stop live updates" : `Watch ${runAgentLabel(run)}`}
      </button></li>)}</ul>
    {nextCursor && <button disabled={loadingRuns} onClick={() => {
      setCursor(nextCursor); setRunAttempt((value) => value + 1);
    }}>Load more runs</button>}
    {hiddenExports.length > 0 && <section aria-label="Exports of runs not shown">
      <h3>Exports of runs not shown</h3>
      <ul>{hiddenExports.map(([runId, state]) => <li key={runId}>
        {state.status && <span role="status">Export of recording <code>{state.recordingId}</code>: {state.status}</span>}
        {state.error && <span role="alert">Export of recording <code>{state.recordingId}</code>: {state.error}</span>}
      </li>)}</ul>
    </section>}
    <h2>Investigation capabilities</h2>
    <h3>Deletion status (read only)</h3>
    <form onSubmit={(event) => { event.preventDefault(); setSelectedDeletion(deletionId); setDeletionRequest((value) => value + 1); }}>
      <label>Deletion ID <input required pattern={UUID_PATTERN} value={deletionId}
        onChange={(event) => setDeletionId(event.target.value)} /></label>
      <button type="submit">Inspect deletion status</button>
    </form>
    {deletionError && <p role="alert">{deletionError}</p>}
    {deletion && <p>Deletion status: {deletion.status}</p>}
    <h3>Destructive confirmation preview</h3>
    <label>Target type <select value={targetKind} onChange={(event) => setTargetKind(event.target.value as DeleteTarget["targetKind"])}>
      <option value="run">Run</option><option value="recording">Recording</option>
    </select></label>
    <label>Target ID <input value={targetId} onChange={(event) => setTargetId(event.target.value)} /></label>
    <p>Type <code>{project.id}:{targetKind}:{targetId || "target-id"}</code> to confirm.</p>
    <label>Exact confirmation <input value={confirmation} onChange={(event) => setConfirmation(event.target.value)} /></label>
    <p role="status" aria-label="Deletion confirmation">{confirmationStatus}</p>
    <button disabled>Deletion submission unavailable</button>
    <h3>Comparison evidence</h3>
    <form onSubmit={(event) => { event.preventDefault(); setSelected(comparisonId); setComparisonLookup((value) => value + 1); }}>
      <label>Comparison ID <input required pattern={UUID_PATTERN} value={comparisonId}
        onChange={(event) => setComparisonId(event.target.value)} /></label>
      <button type="submit">Inspect comparison</button>
    </form>
    {selected && <ComparisonInspector key={`${selected}:${comparisonLookup}`} client={client} projectId={project.id} comparisonId={selected} />}
    <p role="note">Replay eligibility is not verified by run summaries. A sealed recording manifest is required before any run can be considered replay-eligible. This dashboard never executes agent code.</p>
    <form onSubmit={(event) => { event.preventDefault(); setSelectedRun(runId); setRunLookup((value) => value + 1); }}>
      <label>Run ID <input required pattern={UUID_PATTERN} value={runId}
        onChange={(event) => setRunId(event.target.value)} /></label>
      <button type="submit">Inspect run</button>
    </form>
    {selectedRun && <EventInspector key={`${selectedRun}:${runLookup}`} client={client} projectId={project.id} runId={selectedRun} />}
    <p>No capture completeness, execution outcome or replay eligibility is inferred from missing evidence. This page never schedules execution.</p>
    <section aria-label="Re-execution configuration">
      <h3>Re-execution configuration (preview)</h3>
      <label>Pinned agent version <input value={agentVersion} onChange={(event) => setAgentVersion(event.target.value)} /></label>
      <label>Model mode <select value={mode} onChange={(event) => {
        setMode(event.target.value as ReplayConfig["mode"]); setLiveAuthorized(false);
      }}><option value="recorded">Recorded fixtures</option><option value="live">Live models (restricted)</option></select></label>
      <label>Maximum model calls <input type="number" min={1} max={20} value={maxModelCalls}
        onChange={(event) => setMaxModelCalls(Number(event.target.value))} /></label>
      {mode === "live" && <label><input type="checkbox" checked={liveAuthorized}
        onChange={(event) => setLiveAuthorized(event.target.checked)} /> I explicitly authorize live model requests</label>}
      <p role="status" aria-label="Re-execution validation">{validation}</p>
      <p>Production tools remain mocked in both modes. No job can start until the isolated runner,
        approved broker and authenticated re-execution API are verified.</p>
      <button type="button" disabled>Re-execution unavailable</button>
    </section>
  </Page>;
}

function Workspace({ token, projectId, onSignOut }: { token: string; projectId: string; onSignOut: (message?: string) => void }) {
  const client = useMemo(() => dashboardClient(token, (error) => onSignOut(error.message)), [token, onSignOut]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [cursor, setCursor] = useState<string>();
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<Error>();
  const [attempt, setAttempt] = useState(0);
  const seenCursors = useRef(new Set<string>());
  const navigate = useNavigate();
  const location = useLocation();
  const selected = /^\/projects\/([^/]+)$/.exec(location.pathname)?.[1] ?? "";

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(undefined);
    listProjects(client, controller.signal, projectId, cursor).then((page) => {
      if (controller.signal.aborted) return;
      if (page.next_cursor && (page.next_cursor === cursor || seenCursors.current.has(page.next_cursor))) {
        throw new Error("The API repeated a pagination cursor. Project loading stopped.");
      }
      if (cursor) seenCursors.current.add(cursor);
      setProjects((previous) => {
        const merged = new Map((cursor ? previous : []).map((project) => [project.id, project]));
        page.items.forEach((project) => merged.set(project.id, project));
        return [...merged.values()];
      });
      setNextCursor(page.next_cursor);
    }).catch((failure: unknown) => {
      if (controller.signal.aborted) return;
      if (failure instanceof ApiError && failure.status === 401) {
        onSignOut(failure.message);
        return;
      }
      setError(failure instanceof Error ? failure : new Error("The API request failed."));
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [client, projectId, cursor, attempt, onSignOut]);

  return <>
    <header>
      <nav aria-label="Main"><Link to="/">Anvil projects</Link></nav>
      <button onClick={() => onSignOut()}>Sign out</button>
    </header>
    <nav className="project-switcher" aria-label="Project selection">
      <label htmlFor="project">Project</label>
      <select id="project" value={projects.some((project) => project.id === selected) ? selected : ""} onChange={(event) => navigate(event.target.value ? `/projects/${event.target.value}` : "/")}>
        <option value="">Choose a project</option>
        {projects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
      </select>
      {nextCursor && <button disabled={loading} onClick={() => setCursor(nextCursor)}>Load more projects</button>}
    </nav>
    <main id="main" tabIndex={-1}>
      {loading && <p role="status">Loading projects...</p>}
      {error && <section role="alert"><Page title="Projects could not be loaded">
        <p>{error.message}</p>
        {error instanceof ApiError && error.requestId && <p>Request ID: <code>{error.requestId}</code></p>}
        {error instanceof ApiError && error.retryAfter && <p>Retry-After: {error.retryAfter}</p>}
        <button onClick={() => setAttempt((value) => value + 1)}>Retry project request</button>
      </Page></section>}
      {!loading && !error && <Routes>
        <Route path="/" element={<Page title="Projects">
          {projects.length === 0 ? <p>No projects are visible to this key. Ask an administrator for a project grant.</p> : <ul>{projects.map((project) => <li key={project.id}><Link to={`/projects/${project.id}`}>{project.name}</Link></li>)}</ul>}
        </Page>} />
        <Route path="/projects/:projectId" element={<ProjectOverview projects={projects} client={client} token={token} onSignOut={onSignOut} />} />
        <Route path="/login" element={<Navigate to="/" replace />} />
        <Route path="*" element={<Page title="Page not found"><Link to="/">Return to projects</Link></Page>} />
      </Routes>}
    </main>
  </>;
}

function App() {
  const [token, setToken] = useState("");
  const [projectId, setProjectId] = useState("");
  const [notice, setNotice] = useState("");
  // HashRouter gives navigate a new identity on every route change. signOut
  // must stay stable: the workspace's client and project fetch depend on it,
  // and a new identity refetched the project list on every navigation.
  const navigate = useNavigate();
  const navigateRef = useRef(navigate);
  navigateRef.current = navigate;
  const signOut = React.useCallback((message = "") => {
    setToken("");
    setProjectId("");
    setNotice(message);
    navigateRef.current("/login", { replace: true });
  }, []);
  if (token) return <ErrorBoundary><Workspace token={token} projectId={projectId} onSignOut={signOut} /></ErrorBoundary>;
  return <main id="main" tabIndex={-1}><Page title="Sign in to Anvil">
    {notice && <p role="alert">{notice}</p>}
    <p>Use a scoped API key with runs:read permission and the ID of the project it belongs to. The key stays in memory and is cleared on sign out or reload.</p>
    <form onSubmit={(event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const data = new FormData(form);
      const value = data.get("key");
      const selectedProjectId = data.get("project_id");
      if (typeof value === "string" && value.trim() &&
          typeof selectedProjectId === "string" && selectedProjectId.trim()) {
        form.reset();
        setNotice("");
        setProjectId(selectedProjectId.trim());
        setToken(value.trim());
      }
    }}>
      <label htmlFor="key">API key</label>
      <input id="key" name="key" type="password" autoComplete="off" required pattern={String.raw`\S+`} title="Enter an API key without whitespace." />
      <label htmlFor="project_id">Project ID</label>
      <input id="project_id" name="project_id" required pattern={UUID_PATTERN} title="Enter a project UUID." />
      <button type="submit">Sign in</button>
    </form>
  </Page></main>;
}

createRoot(document.getElementById("root")!).render(
  <React.StrictMode><HashRouter><a className="skip-link" href="#main" onClick={(event) => {
    event.preventDefault();
    document.getElementById("main")?.focus();
  }}>Skip to main content</a><ErrorBoundary><App /></ErrorBoundary></HashRouter></React.StrictMode>,
);
