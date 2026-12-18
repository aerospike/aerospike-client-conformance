# Metrics v3 conformance

Status: **draft.** The rows and the driver contract are written; the harness that runs them
(`metrics/rows.py`) and the first driver are not. Nothing here is part of a client's conformance
report yet: `collect-conformance-report` reads `discovery/` and `tls/` only.

Expectations as data for client metrics v3 (Metrics v3 Tech Spec, Metrics v3 Test Plan), in the same
shape as the discovery fixtures: this repository holds the rows, the schema and the checks; each
client keeps its driver ([DRIVER.md](DRIVER.md)), its manifest and its declarations in its own
repository. Expected values are never adjusted to match a client.

## Layout

```text
metrics/DRIVER.md                         the driver contract every client implements
metrics/collection/off-and-sampling.yaml  Seam A: the three off modes, full-rate sampling, cumulative counters
metrics/collection/missing-key.yaml       Seam A: a missing-key read, counted as a success or as an error
```

Planned, not written: more `collection/` rows (C-6a retries, C-14 usage, C-17 latency scopes, C-18
nodes_departed), `file/` (Seam B), `export/` (Seam D, with O&M's §5.7 snapshot and exposition
fixtures) and `overhead/` (Seam C).

`rows.py` runs the rows against a driver and prints pass, fail or error per row:
`python metrics/rows.py --driver CMD --seed HOST:PORT --namespace NS [--user USER] [--row CASE]`.

## Which cases belong here

A row here runs against a live cluster through the driver, so every client runs it unchanged.
Cases that need a fake exporter, a constructed snapshot, an unwritable path or an API-surface check
stay as each client's own unit tests, as the Test Plan's §3 assigns them: C-4 sampler math, C-11
suspend and retry, C-21 histogram reshape, C-22, C-23, F-2, F-6 and F-8.

## Row format

`kind: metrics-collection`. Besides `case`, `because`, `state` and `blockedBy`, a row has:

| Key             |                                                                                          |
| --------------- | ---------------------------------------------------------------------------------------- |
| `refs`          | Optional. The Test Plan case IDs the row covers, such as `C-1b`                          |
| `config`        | `metrics`: the metrics block of the client config file (Tech Spec §2.7), snake_case keys |
| `input.steps`   | What the harness does, in order                                                          |
| `expect.checks` | What must hold                                                                           |

Steps, one verb each:

| Step                         | Harness does                                                                                                                                                                                                                      |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `enable: {}`                 | Sends `enable` with the row's `config.metrics`, deep-merged with the step's own keys, after replacing `{report_dir}` with an empty directory                                                                                      |
| `disable: {}`                | Sends `disable`                                                                                                                                                                                                                   |
| `run: { op, count, prefix }` | Sends `run`. Any failed call fails the row as an environment error: the counts in the checks assume every call succeeded. For `get-missing`, a call succeeds when it reports no record, either way the API reports it (DRIVER.md) |
| `wait: { exports: N }`       | Sleeps N times the `exportIntervalMs` the last `enabled` reply gave, plus one interval                                                                                                                                            |
| `snapshot: NAME`             | Sends `snapshot` and keeps the reply as observation `NAME`                                                                                                                                                                        |
| `files: NAME`                | Sends `files` and keeps the reply as observation `NAME` (`count`, `bytes`)                                                                                                                                                        |

A check reads one `field` of one observation (`at: NAME`), or the later value minus the earlier of
two snapshots (`delta: [EARLIER, LATER]`), and compares it with exactly one of `equals`, `atLeast`,
`atMost`, `between: [LOW, HIGH]` (inclusive) or `absent: true`.

`field` is a dotted path into the driver's snapshot shape (DRIVER.md):

- `name` steps into an object.
- `list[name]` takes the element of `list` whose `name` is `name`; `{namespace}` is the harness's
  `--namespace`.
- `list[*]` takes every element. A path with `[*]` evaluates to the sum of the numbers it reaches,
  so `nodes[*].namespaces[{namespace}].latency.read.buckets[*]` is every read sample on every node.
- A path that reaches nothing is absent. Absent fails every comparison except `absent: true`, unless
  the check adds `orAbsent: true`, which passes an absent field as well. A delta is absent when
  either side is.

## Presence rule

Decided by the spec owner on 2026-12-18, following the Go client (`node_stats_operational.go` on
`CLIENT-5630_metrics-sampling`); the Tech Spec does not state it yet:

- A namespace has no entry on a node until something operational is recorded for it there: a latency
  sample, bytes, or an error, timeout or split counter. From that moment its entry has every field and
  all four latency types (`read`, `write`, `batch`, `query`), zero where nothing was recorded.
- The cluster latency series (`cluster.latency.{read,write,batch,query}`) are always present while
  operational is on, zero where nothing was recorded.
- The off-to-on edge clears the namespace entries, so a namespace is absent again until it is next
  touched.

So the rows check a namespace nothing touched with `absent: true`, and a latency type nothing recorded
with `equals: 0`. `orAbsent` stays in the format for cases the rule does not cover; no row uses it.

## Missing keys

Decided by the spec owner on 2026-12-18: a read of a key with no record is counted the way the
client's API reports it. Where the API returns no record (legacy Java and the Java SDK return
`null`), the attempt is a success: latency and bytes, no error. Where the API returns an error (Go's
`Get` returns `ErrKeyNotFound`), it is a failed attempt: `namespace.errors`, no latency, no bytes.
Clients are not changed to agree; a dashboard reading `namespace.errors` across languages has to
know which way each one counts.

`missing-key.yaml` has one row for each way. A client passes one and declares the other
`unsupported`, with the reason that its API reports a missing key the other way, as the discovery
declarations do for a translator a client lacks:

```yaml
metrics/collection/missing-key.yaml:
  missing-key-get-counted-as-success:
    result: unsupported
    reason: Get returns ErrKeyNotFound for a missing key, so it is counted as an error (Tech Spec §2.3)
```

A client that passes neither row fails both, so a change in how a client counts shows up as a
declaration that no longer matches.

## Validation

`scripts/validate-fixtures.py` checks the schema, and also that each observation is named once and
before the checks use it, that a `delta` compares two snapshots in step order, that every `get`
prefix was put by an earlier step and no `get-missing` prefix was, that no `enable` leaves a sampler threshold above its range, that
`between` is in order, and that a `files` check reads only `count` or `bytes`.

## Open questions

Each is a place where the rows had to choose because the Tech Spec or the Test Plan does not say.
They should be settled with the spec owner before the rows are released.

1. **Never-recorded series: zero or absent?** Decided: see Presence rule. Today the Java SDK
   (1.1.0, and `CLIENT-6295`) lists every namespace in the partition map plus `""` and leaves out a
   latency type with no samples, and legacy Java creates each counter's namespace on first increment
   and writes to the file only namespaces with a latency sample. Both would fail rows here.
2. **Is a get of a missing key an error?** Decided: see Missing keys. The Tech Spec does not say it
   yet.
3. **Do Tier 0 counters stop when the master is off?** §2.1 says Tier 0 stops updating, but
   `collection-off-freezes-counters-and-keeps-pull` does not yet assert it on `connections.opened`,
   since a client may open no connection after disable anyway. A row would need a forced open.
4. **Legacy export interval.** A legacy interval is a count of tend intervals (§2.7). The driver
   rounds `export_interval` up to whole tends and reports the result; `wait` uses that.
5. **Reports.** Metrics rows need their own report and declarations, not rows in the discovery
   report. `collect-conformance-report` would need a fixture-root input before a client reports
   metrics results.
