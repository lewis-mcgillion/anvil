# Audit trail, deletion and privacy

Anvil stores other people's agent transcripts. Two obligations follow: an
operator must be able to say who touched that evidence, and a subject must be
able to have it destroyed. This document describes both, and what they
deliberately do not record.

Implementation: `server/anvil_server/audit.py` and
`server/anvil_server/deletion.py`.

## What is audited

| Kind | Recorded for |
| --- | --- |
| `read` | authenticated access to a stored recording |
| `export` | queueing an archive export, and downloading an archive |
| `replay` | building a playback projection, evaluating a policy replay, and queueing a comparison |
| `delete` | carrying out a deletion request |

`replay` covers re-derivation from a recording. A comparison is audited as
replay even though it executes no production tool: it reconstructs what an
agent did, and that is the thing worth knowing someone asked for. A policy
replay reconstructs every tool call of each run it evaluates, so each request
writes one `replay` row (reason `policy_replayed`) whose `root_ids` name those
runs.

Verified recording imports also run the mandatory capture policy on every
event. If an event would be redacted, the import is rejected with `400` rather
than rewriting the archive, preserving its hashes and preventing unsafe
payloads from being persisted.

Each row is written in the same transaction as the action it describes. An
audit row written afterwards is a row that survives a rolled-back deletion or
is lost to a crash between two commits — in both cases the trail disagrees
with reality, which is worse than having no trail at all.

## What an audit row may contain

Identifiers, counts and a reason. Nothing else.

- `kind` and `reason` both come from closed vocabularies. `reason` is not a
  free-text field, because a free-text field is eventually given a payload.
- `root_ids` and `resource_ids` are parsed as UUIDs rather than pattern
  matched. Anything that is not a UUID is rejected, which is the shape a
  leaked prompt or token would arrive in.
- `bytes` is a non-negative integer measured from the rows actually affected.
  For deletion rows, it is the sum of event payload JSON octets, artifact
  `size_bytes`, recording manifest JSON octets, and non-null archive export
  content octets. Rows without one of these byte-bearing fields contribute
  zero.
- A row holds at most 1000 `root_ids` and 1000 `resource_ids`. A deletion
  that destroys more than 1000 resources writes one `delete` row per 1000,
  all in its transaction and all naming the deletion target in `root_ids`.
  The first row carries the deletion's `bytes`, the rest carry `0`, and the
  deletion request's `audit_event_id` points at the first.

The audit trail is the record of who touched the evidence; it must not become
a second, longer-lived copy of it. `AuditError` messages name the rule that
failed and never quote the input, for the same reason the
[capture policy](capture-policy.md) does not.

There is no API for reading audit rows. The only published surface is
`audit_event_id` on a deletion request, which lets a caller prove their
deletion was carried out. Adding a read endpoint would need its own
authorization story, and the absence of one is not an oversight.

## Deletion

`POST /v1/projects/{id}/deletions` queues a job; the worker
(`python -m anvil_server.worker`) carries it out in `process_deletion`.

Deleting a **run** also destroys its streams, events, artifacts, seal request,
any recording sealed from it, any archive export of that recording, and any
comparison in which it took part. Deleting a **recording** destroys the
recording, its exports and its comparisons, and leaves the run. Deleting a
**suite** destroys its versions, its runs and their case results. The
re-executions those runs queued derive from recordings, so they are deleted
with the recording, which also removes the case results that point at them.

This is cascade-by-construction rather than cascade-by-constraint:
`recordings` references `runs` with `ON DELETE RESTRICT` precisely so that a
careless `DELETE` cannot silently destroy sealed evidence. The worker states
the order explicitly, from derived data back to its source.

### Deleting what is meant to be immutable

Events and recordings are immutable: a database trigger refuses every
`UPDATE` and every `DELETE`, which is what makes a sealed recording evidence
rather than a log someone could edit. A privacy deletion has to destroy that
evidence, so migration `0008_privacy_deletion` narrows the rule to exactly
one exception: a row may be **deleted**, never **updated**, and only inside a
transaction that has declared itself a deletion by setting `anvil.deletion`.

The declaration is `SET LOCAL`, so it ends with the transaction and cannot
leak onto a pooled connection. No API path sets it; the deletion worker sets
it in the same transaction that writes the audit row. An `UPDATE` is refused
even when it is set, because deletion is a reason to destroy history and
never a reason to rewrite it.

### Errors, cancellation and cleanup

- The whole deletion — the graph removal, the audit row, the link from the
  deletion request to that row, and the job's success — happens in one
  transaction. A failure rolls all of it back, the job is marked `failed` with
  an error, and nothing claims the data was destroyed.
- A retried lease on an already-completed request does nothing: the presence
  of `audit_event_id` is the completion marker, so a second run cannot delete
  a second graph or write a second audit row.
- The job's success is fenced by the worker's lease, inside that transaction.
  A job cancelled or reclaimed while the deletion runs fails the fence, so the
  deletion rolls back with it: the graph stays whole, no audit row is written,
  and a cancelled job ends `cancelled` with its lease released.
- Audit rows are immutable. Migration `0010_background_jobs` refuses every
  `UPDATE` and `DELETE` on `audit_events`, and `anvil.deletion` does not
  widen it.
- Nothing is held open across the transaction: the connection is scoped to the
  `project_connection` context manager, which also sets and clears the
  row-level security project.

## Limits

Deletion removes rows from the live database. Backups taken before the
deletion still contain them until those backups expire under their own
retention; the [retention rules](retention.md) govern that, and an operator
honouring a deletion request must account for it.
