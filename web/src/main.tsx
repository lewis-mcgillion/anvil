import React, { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { HashRouter, Link, Navigate, Route, Routes, useLocation, useNavigate, useParams } from "react-router-dom";
import { ApiError, dashboardClient, downloadExportArchive, listProjectRuns, readExportJob, startRecordingExport, listProjects, listRunEvents, readComparison, readDeletion, readDivergences, readRecording, watchRunEvents, type CaptureEvent, type Comparison, type Deletion, type Divergence, type Project, type Run } from "./client";
import { captureQualityLabel } from "./capture-quality";
import { confirmProjectDeletion, type DeleteTarget } from "./destructive-confirm";
import { timelineWindow } from "./timeline-window";
import { timelineBranches } from "./timeline-branches";
import { validateReplayConfig, type ReplayConfig } from "./reexecution-config";
import "./style.css";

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
  const seenCursors = useRef(new Set<string>());
  const viewport = useRef<HTMLDivElement>(null);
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
  }, [client, projectId, runId, cursor]);
  const active = events.find((event) => event.event_id === selected);
  return <section aria-label="Read-only event inspector">
    <p>Events are read-only. Playback and seeking never execute agents, models or tools.</p>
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
    {loading && <p role="status">Loading events...</p>}
    <div ref={viewport} className="event-viewport" onScroll={(event) => setScrollTop(event.currentTarget.scrollTop)}>
      <div style={{ height: windowed.paddingTop }} />
      {filtered.slice(windowed.start, windowed.end).map((event) => <button key={event.event_id}
        className="event-row" style={{ height: rowHeight }} onClick={() => setSelected(event.event_id)}>
        <span>{event.sequence}: {event.type}</span> <small>Stream {event.stream_id}</small>
      </button>)}
      <div style={{ height: windowed.paddingBottom }} />
    </div>
    <p>{events.length} events loaded{nextCursor ? "; more available" : ""}.</p>
    {nextCursor && <button disabled={loading} onClick={() => setCursor(nextCursor)}>Load more events</button>}
    {active && <section><h3>Event payload</h3><p>Event ID: <code>{active.event_id}</code></p>
      <p>Parent events: {active.parent_event_ids?.length ? active.parent_event_ids.map((parent) =>
        <button key={parent} disabled={!filtered.some((event) => event.event_id === parent)}
          onClick={() => seekTo(parent)}>{parent}</button>) : "None"}</p>
      <pre>{JSON.stringify(active.payload, null, 2)}</pre></section>}
  </section>;
}

function ComparisonInspector({ client, projectId, comparisonId }: {
  client: ReturnType<typeof dashboardClient>; projectId: string; comparisonId: string;
}) {
  const [comparison, setComparison] = useState<Comparison>();
  const [findings, setFindings] = useState<Divergence[]>([]);
  const [cursor, setCursor] = useState<string>();
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [error, setError] = useState<string>();
  const [loading, setLoading] = useState(true);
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
  }, [client, projectId, comparisonId, cursor]);
  return <section aria-label="Read-only comparison inspector">
    {loading && <p role="status">Loading comparison...</p>}
    {error && <p role="alert">{error}</p>}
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
    {nextCursor && <button disabled={loading} onClick={() => setCursor(nextCursor)}>Load more findings</button>}
    <p>This inspector never schedules replay or executes production tools.</p>
  </section>;
}

function pause(milliseconds: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    const timer = setTimeout(resolve, milliseconds);
    signal.addEventListener("abort", () => { clearTimeout(timer); reject(signal.reason); }, { once: true });
  });
}

function exportFailure(error: unknown) {
  if (error instanceof ApiError) {
    return `Export failed (HTTP ${error.status}).${error.requestId ? ` Request ID: ${error.requestId}` : ""}`;
  }
  return `Export failed: ${error instanceof Error ? error.message : "unknown error"}`;
}

function RecordingExport({ client, projectId, recordingId }: {
  client: ReturnType<typeof dashboardClient>; projectId: string; recordingId: string;
}) {
  const [status, setStatus] = useState<string>();
  const [error, setError] = useState<string>();
  const running = useRef<AbortController | null>(null);
  useEffect(() => () => running.current?.abort(), []);
  const start = async () => {
    const controller = new AbortController();
    running.current = controller;
    const { signal } = controller;
    setError(undefined);
    setStatus("starting");
    try {
      const accepted = await startRecordingExport(client, signal, projectId, recordingId);
      let job: { status: string; error?: string | null } = accepted;
      setStatus(job.status);
      while (!["succeeded", "failed", "cancelled"].includes(job.status)) {
        await pause(500, signal);
        job = await readExportJob(client, signal, projectId, accepted.job_id);
        setStatus(job.status);
      }
      if (job.status !== "succeeded") {
        throw new Error(job.error || `the export job was ${job.status}.`);
      }
      const archive = await downloadExportArchive(client, signal, projectId, accepted.job_id);
      const url = URL.createObjectURL(archive);
      const link = document.createElement("a");
      link.href = url;
      link.download = `${recordingId}.anvil`;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (failure: unknown) {
      if (!signal.aborted) setError(exportFailure(failure));
    } finally {
      if (!signal.aborted) setStatus(undefined);
    }
  };
  return <span>
    <button disabled={status !== undefined} onClick={() => { void start(); }}>Export recording</button>
    {status && <span role="status"> Export {status}</span>}
    {error && <span role="alert"> {error}</span>}
  </span>;
}

function ProjectOverview({ projects, client, token }: { projects: Project[]; client: ReturnType<typeof dashboardClient>; token: string }) {
  const { projectId } = useParams();
  return <ProjectOverviewContent key={projectId} projectId={projectId} projects={projects} client={client} token={token} />;
}

function ProjectOverviewContent({ projectId, projects, client, token }: {
  projectId?: string; projects: Project[]; client: ReturnType<typeof dashboardClient>; token: string;
}) {
  const project = projects.find((item) => item.id === projectId);
  const [deletionId, setDeletionId] = useState("");
  const [selectedDeletion, setSelectedDeletion] = useState("");
  const [deletion, setDeletion] = useState<Deletion>();
  const [deletionError, setDeletionError] = useState<string>();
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
  }, [client, project?.id, selectedDeletion]);
  const [runId, setRunId] = useState("");
  const [selectedRun, setSelectedRun] = useState("");
  const [comparisonId, setComparisonId] = useState("");
  const [selected, setSelected] = useState("");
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
  const [runQuery, setRunQuery] = useState("");
  const [captureFilter, setCaptureFilter] = useState("all");
  const [watchedRun, setWatchedRun] = useState<string>();
  const [watchError, setWatchError] = useState<string>();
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
    watchRunEvents(token, project.id, watchedRun, controller.signal, () => {
      setCursor(undefined);
      setRevision((value) => value + 1);
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setWatchError(error instanceof Error ? error.message : "Live updates unavailable");
    });
    return () => controller.abort();
  }, [token, project?.id, watchedRun]);
  const visibleRuns = runs.filter((run) =>
    (captureFilter === "all" || run.capture_state === captureFilter) &&
    (`${run.agent_name} ${run.id}`.toLowerCase().includes(runQuery.toLowerCase())));
  useEffect(() => {
    if (!project) return;
    const controller = new AbortController();
    setLoadingRuns(true);
    setRunError(undefined);
    listProjectRuns(client, controller.signal, project.id, cursor).then((page) => {
      if (controller.signal.aborted) return;
      setRuns((previous) => cursor ? [...previous, ...page.items.filter((run) =>
        !previous.some((item) => item.id === run.id))] : page.items);
      setNextCursor(page.next_cursor);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setRunError(failure instanceof Error ? failure.message : "Unable to load runs");
    }).finally(() => { if (!controller.signal.aborted) setLoadingRuns(false); });
    return () => controller.abort();
  }, [client, project?.id, cursor, revision]);
  if (!project) {
    return <Page title="Project unavailable"><p>This project is not in the loaded authorized project list. Load additional projects or choose a visible project.</p><Link to="/">Choose a project</Link></Page>;
  }
  return <Page title={project.name}>
    <p>Project ID: <code>{project.id}</code></p>
    <p>Retention: {project.retention_days} days</p>
    <h2>Runs</h2>
    <label>Filter runs by agent or ID <input value={runQuery} onChange={(event) => setRunQuery(event.target.value)} /></label>
    <label>Capture status <select value={captureFilter} onChange={(event) => setCaptureFilter(event.target.value)}>
      <option value="all">All captures</option>
      <option value="open">Open</option>
      <option value="sealed_complete">Sealed complete</option>
      <option value="sealed_incomplete">Sealed incomplete</option>
    </select></label>
    {loadingRuns && <p role="status">Loading runs...</p>}
    {runError && <p role="alert">{runError}</p>}
    {!loadingRuns && !runError && runs.length === 0 && <p>No recorded runs in this project.</p>}
    {!loadingRuns && !runError && runs.length > 0 && visibleRuns.length === 0 && <p>No runs match these filters.</p>}
    {watchError && <p role="alert">Live updates stopped: {watchError}</p>}
    <ul>{visibleRuns.map((run) => <li key={run.id}><strong>{run.agent_name}</strong> <code>{run.id}</code>
      <span> — {run.capture_state}; {run.execution_state}; {captureQualityLabel({
        capture_status: run.capture_state, execution_outcome: run.execution_state,
      })}</span> {run.recording_id && <span>Recording: <code>{run.recording_id}</code>
        <button onClick={() => setVerifiedRecording(run.recording_id ?? undefined)}>Check recording eligibility</button>
        {eligibilityScope === `${project.id}:${run.recording_id}` && recordingEligibility &&
          <span> Manifest replay eligibility: {recordingEligibility}</span>}
        {verifiedRecording === run.recording_id && recordingError && <span role="alert">{recordingError}</span>}
        <RecordingExport client={client} projectId={project.id} recordingId={run.recording_id} />
      </span>}
      <button onClick={() => setSelectedRun(selectedRun === run.id ? "" : run.id)}>
        {selectedRun === run.id ? "Close event inspector" : `Inspect ${run.agent_name} events`}
      </button>
      <button onClick={() => setWatchedRun(watchedRun === run.id ? undefined : run.id)}>
        {watchedRun === run.id ? "Stop live updates" : `Watch ${run.agent_name}`}
      </button></li>)}</ul>
    {nextCursor && <button disabled={loadingRuns} onClick={() => setCursor(nextCursor)}>Load more runs</button>}
    <h2>Investigation capabilities</h2>
    <h3>Deletion status (read only)</h3>
    <form onSubmit={(event) => { event.preventDefault(); setSelectedDeletion(deletionId); }}>
      <label>Deletion ID <input required pattern="[0-9a-fA-F-]{36}" value={deletionId}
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
    <form onSubmit={(event) => { event.preventDefault(); setSelected(comparisonId); }}>
      <label>Comparison ID <input required pattern="[0-9a-fA-F-]{36}" value={comparisonId}
        onChange={(event) => setComparisonId(event.target.value)} /></label>
      <button type="submit">Inspect comparison</button>
    </form>
    {selected && <ComparisonInspector key={selected} client={client} projectId={project.id} comparisonId={selected} />}
    <p role="note">Replay eligibility is not verified by run summaries. A sealed recording manifest is required before any run can be considered replay-eligible. This dashboard never executes agent code.</p>
    <form onSubmit={(event) => { event.preventDefault(); setSelectedRun(runId); }}>
      <label>Run ID <input required pattern="[0-9a-fA-F-]{36}" value={runId}
        onChange={(event) => setRunId(event.target.value)} /></label>
      <button type="submit">Inspect run</button>
    </form>
    {selectedRun && <EventInspector key={selectedRun} client={client} projectId={project.id} runId={selectedRun} />}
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
  const client = useMemo(() => dashboardClient(token), [token]);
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
      {error && <section role="alert">
        <h2>Projects could not be loaded</h2><p>{error.message}</p>
        {error instanceof ApiError && error.requestId && <p>Request ID: <code>{error.requestId}</code></p>}
        {error instanceof ApiError && error.retryAfter && <p>Retry-After: {error.retryAfter}</p>}
        <button onClick={() => setAttempt((value) => value + 1)}>Retry project request</button>
      </section>}
      {!loading && !error && <Routes>
        <Route path="/" element={<Page title="Projects">
          {projects.length === 0 ? <p>No projects are visible to this key. Ask an administrator for a project grant.</p> : <ul>{projects.map((project) => <li key={project.id}><Link to={`/projects/${project.id}`}>{project.name}</Link></li>)}</ul>}
        </Page>} />
        <Route path="/projects/:projectId" element={<ProjectOverview projects={projects} client={client} token={token} />} />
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
  const navigate = useNavigate();
  const signOut = React.useCallback((message = "") => {
    setToken("");
    setProjectId("");
    setNotice(message);
    navigate("/login", { replace: true });
  }, [navigate]);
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
      <input id="project_id" name="project_id" required pattern="[0-9a-fA-F-]{36}" title="Enter a project UUID." />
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
