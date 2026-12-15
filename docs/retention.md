# Retention, deletion and storage

Each project keeps data for `retention_days`, 30 by default and settable from
1 to 365 through `PATCH /v1/projects/{id}`.

The worker enforces it. On every tick, `sweep_retention` finds the project's
sealed runs whose seal time (`finished_at`, else `created_at`) is older than
the window, and queues a deletion for each one with reason `retention`. It
skips:

- runs that are not sealed yet: an open or sealing run is never expired;
- runs with `retention_hold` set: the hold covers the run and the recording
  sealed from it;
- runs that already have a deletion request, so repeated sweeps queue nothing
  new.

The deletion worker locks the run and checks `retention_hold` again before
executing a queued retention deletion. Setting the hold after the sweep has
queued the deletion therefore preserves the run and its recording and
completes the deletion job without deleting data.

The deletion job is the same one a user request queues, so retention has no
second way to destroy data. It removes the run's graph, as described in
[audit and deletion](audit-and-deletion.md), and writes an audit row with
reason `retention`. One project's window never selects another project's
runs: the sweep and the deletion both run under that project's row-level
security.

The hold applies only to retention. An explicit user deletion of a held run
continues to proceed.

A retention deletion that is cancelled, or that fails until it runs out of
attempts, is not queued again. Its request stays as the record, and the run
stays until a user deletes it.

A target has one deletion request. When an admin requests a deletion of a
target that still exists:

- if the request's job is `queued` or `running`, that job is returned with its
  current status and no new job is created. A queued job now carries reason
  `user_request`, so a retention hold no longer stops it;
- otherwise the earlier job ended without deleting: it was cancelled, failed,
  or completed without deleting because of `retention_hold`. A new job is
  queued, the request is pointed at it with reason `user_request`, and the
  deletion goes ahead whether or not the run is held.

The request row still exists afterwards, so the retention sweep queues nothing
further for the run. A target that has already been deleted returns
`404 not_found`.

Backups are outside this sweep. Data removed from the live database remains
in earlier backups until those backups expire under the operator's backup
policy.
