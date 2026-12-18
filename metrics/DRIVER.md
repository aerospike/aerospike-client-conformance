# Metrics driver contract

Status: **draft, not in effect.** No harness reads this contract yet, and no client has a driver for
it. It is written so the first harness (`metrics/rows.py`) and the first driver (Go, the reference
implementation in the Metrics v3 Test Plan §10) can be built against the same text.

Each client runs the metrics rows through a driver: one executable in the client's repository that
builds a client, applies the metrics configuration it is sent, runs the commands it is sent, and
reports what the client's metrics say as JSON lines. The driver measures and reports; it asserts
nothing. The harness reads the fixture rows, drives the driver and makes every pass/fail decision,
the same way for every client.

The rows and the snapshot shape come from the Metrics v3 Tech Spec: §2.1 flags and tiers, §2.3
sampler, §2.4 histograms, §2.5 snapshot shape, §2.7 configuration keys. Where this contract and the
tech spec disagree, the tech spec wins and this contract is wrong.

Contract version: **1** (draft).

## Packaging

The client's manifest sets:

| Variable         | Runs                                                                                                                      |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `METRICS_SETUP`  | Once, to install the client's toolchain                                                                                   |
| `METRICS_BUILD`  | Once, after setup, to build the client and its driver                                                                     |
| `METRICS_DRIVER` | The driver command. The harness appends the flags below and runs it with `bash -c` from the repository root, once per row |
| `METRICS_IMAGE`  | Optional. Builds the client's conformance container image, for Nexus and for local runs; see Nexus                        |

The driver starts one client per row and closes it when the row ends, so every row starts from a
client that has never enabled metrics.

## Invocation

```text
$METRICS_DRIVER --seed HOST:PORT --namespace NS --set SET --timeout MS [--user USER]
```

| Flag                   | Meaning                                                                                                                         |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `--seed`               | The only seed host                                                                                                              |
| `--namespace`, `--set` | Where `run` writes and reads. The harness passes a set no earlier row or run used, so a key the row has not put holds no record |
| `--timeout`            | Socket and total timeout of every command attempt, in milliseconds                                                              |
| `--user`               | User name; the password is `AEROSPIKE_ADMIN_PASSWORD`. Without it, no authentication                                            |

Set the client's own command retries to zero. A row that counts commands counts one attempt per
call; rows that need retries will say so in a later version of this contract.

## Output

Stdout carries only JSON objects, one per line, each flushed as it is written. Everything else goes
to stderr. Every object has `type` and `t`: milliseconds on a monotonic clock since the driver
started.

### `ready`

Once, when the client is created and has connected to the cluster. Metrics are not enabled yet.

```json
{
	"type": "ready",
	"t": 412,
	"contract": 1,
	"client": "go",
	"clientVersion": "8.3.0",
	"track": "native"
}
```

`track` is `native` (Java SDK, Python SDK, Rust, Go) or `legacy` (legacy Java, C#, legacy Python,
Node.js, C), as the tech spec's §1.3 compliance tracks name them.

### `log`

Each message the client logs at warning level or above.

```json
{ "type": "log", "t": 2210, "level": "WARN", "message": "..." }
```

### Replies

`enabled`, `disabled`, `ran`, `snapshot`, `files` and `error` answer the commands below.

## Commands

Stdin carries one command per line. The harness sends the next command only after the reply to the
previous one, so commands never overlap. End of input means `quit`.

### `enable CONFIG`

`CONFIG` is one line of JSON: the `metrics` block of the client config file (tech spec §2.7), with
the keys and value forms the spec names (`export_interval: "200ms"`). The harness has already
replaced `{report_dir}` with an empty directory of its own. Enable metrics through the client's
**API** (`enableMetrics(policy)` or its equivalent), not a config file: a config file owns the
enable state and makes the API calls no-ops (§2.7), which the dynamic-config rows test on their own.

Map every key to the client's own policy field of the same meaning. A key left out keeps the client's
default. Reply:

```json
{ "type": "enabled", "t": 530, "exportIntervalMs": 200 }
```

`exportIntervalMs` is the export interval in effect. A legacy client whose interval is still a count
of tend intervals (§2.7) sets the count that comes closest to `export_interval` without going under
it, and reports the interval that results, so the harness can wait whole intervals.

When the client has no way to apply a key as given, for example a sampler on a client that has none
yet, do not enable anything; reply `error` with `kind: unsupported-config` and the key in `message`.
The harness reports the row `unsupported` with that message, and the client's declaration says why.

### `disable`

Disable metrics through the client's API (`disableMetrics()` or its equivalent). Reply
`{"type":"disabled","t":...}`.

### `run OP COUNT PREFIX`

Run `COUNT` single-key commands, one at a time, in order, on keys `PREFIX-0` to `PREFIX-<COUNT-1>`
in `--namespace` and `--set`:

| `OP`          | Command                                                                     |
| ------------- | --------------------------------------------------------------------------- |
| `put`         | Put bin `v` with the integer key index; one blocking call                   |
| `get`         | Get the record, all bins; one blocking call                                 |
| `get-missing` | The same get, on keys that hold no record; the server answers KEY_NOT_FOUND |

Use the client's blocking API, so each call is one public call and one RPC. Reply when every call
has returned:

```json
{
	"type": "ran",
	"t": 1840,
	"op": "get",
	"count": 100,
	"succeeded": 100,
	"failed": 0,
	"firstFailure": null,
	"elapsedMs": 61
}
```

For `put` and `get`, `succeeded` counts calls that returned without error and a record (for `get`),
and anything else is `failed`. Rows put a prefix before they get it.

For `get-missing`, `succeeded` counts calls that reported no record, whichever way the client's API
reports it: a null or empty result, or a key-not-found error (Go's `ErrKeyNotFound`). Anything else,
including a record, is `failed`. The reply adds `notFoundAsError`, how many of the succeeded calls the
API reported as an error, for the row's log; the checks read the metrics, not this count.

Never catch a key-not-found error in a way that changes what the client records: the rows test
what the client's own command path counts.

### `snapshot NAME`

Take an on-demand snapshot (`getMetricsSnapshot()`, `MetricsSnapshot()` or `metricsSnapshot()`;
`getClusterStats` / `Stats` on a legacy client that has nothing newer), and reply with it converted to
the shape below:

```json
{ "type": "snapshot", "t": 1902, "name": "s1", "snapshot": { "...": "..." } }
```

### `files NAME`

List the files under the `report_dir` of the configuration last enabled, recursively. Reply:

```json
{
	"type": "files",
	"t": 2410,
	"name": "f1",
	"count": 1,
	"bytes": 2380,
	"paths": ["metrics-20261217120000.log"]
}
```

With no `report_dir`, or one that does not exist, reply with `count` 0, `bytes` 0 and `paths` empty.

### `quit`

Close the client and exit 0.

### `error`

```json
{
	"type": "error",
	"t": 3001,
	"kind": "unsupported-config",
	"message": "extended.operational.sampler: no sampler in this client"
}
```

`kind` is `unsupported-config`, `bad-command` or `client`. An `error` reply ends the row; the harness
sends `quit`.

## Snapshot shape

The driver converts the client's snapshot to one neutral JSON shape, so the rows can name fields
once for every client. It is the structured shape of tech spec §2.5, with snake_case names, whatever
the client calls them in its own language or writes in its file:

```json
{
	"timestamp": "2026-12-17T12:00:00Z",
	"client_type": "go",
	"client_version": "8.3.0",
	"cluster_name": "",
	"app_id": "not-set",
	"labels": {},
	"metrics_enabled": true,
	"operational_metrics_enabled": true,
	"usage_metrics_enabled": false,
	"latency_unit": "microseconds",
	"latency_columns": 18,
	"latency_shift": 1,
	"cluster": {
		"command_count": 200,
		"command_retries": 0,
		"latency": {
			"read": {
				"buckets": [0, 0, 0, 0, 0, 0, 0, 12, 80, 8, 0, 0, 0, 0, 0, 0, 0, 0],
				"sum": 31200,
				"count": 100,
				"min": 180,
				"max": 920
			},
			"write": { "buckets": ["..."], "sum": 0 }
		}
	},
	"nodes": [
		{
			"name": "BB9020011AC4202",
			"address": "10.0.1.12",
			"port": 3000,
			"connections": { "in_use": 0, "in_pool": 1, "opened": 1, "closed": 0 },
			"latency": { "conn": { "buckets": ["..."], "sum": 410 } },
			"namespaces": [
				{
					"name": "test",
					"errors": 0,
					"timeouts": 0,
					"key_busy": 0,
					"bytes_in": 5200,
					"bytes_out": 4100,
					"latency": {
						"read": { "buckets": ["..."], "sum": 29800 },
						"write": { "buckets": ["..."], "sum": 30100 }
					}
				}
			]
		}
	],
	"nodes_departed": []
}
```

Rules:

- Every latency series is an object with `buckets` and `sum` (MUST), and `count`, `min`, `max` when
  the client has them (SHOULD). Never a bare bucket array, even where the tech spec's example
  abbreviates one. `batch` and `query` appear beside `read` and `write` when the client has them.
- Leave out a field the client does not have. Never send a placeholder or a computed stand-in: a
  missing `count` stays missing, it is not the sum of the buckets. The rows distinguish absent from
  zero.
- The tier flags `metrics_enabled`, `operational_metrics_enabled` and `usage_metrics_enabled` are
  always present.
- Operational blocks (`cluster.command_count`, `cluster.command_retries`, `cluster.latency`, a node's
  `namespaces`) appear when the client has them in the snapshot, which the tech spec ties to
  operational being on (§2.5). Usage appears as `usage.feature.api.blocking` and so on.
- Report a node's namespaces exactly as the client holds them, with no namespace added or dropped
  and no latency type added or dropped: the rows check the presence rule in [README.md](README.md),
  so the driver must not fill gaps in either direction.
- `nodes_departed` holds node objects of the same shape.
- Language-only fields (async pools, event loops, fine-grained histograms) are left out.

## Exit status

| Status | When                                                                        |
| ------ | --------------------------------------------------------------------------- |
| 0      | After `quit` or end of input                                                |
| 2      | Bad flags; the reason on stderr                                             |
| 3      | The client could not be created; an `error` line, then the reason on stderr |

## Nexus

Nexus Benchmark (0.7.14 and later) runs a custom client from a container image on JFrog. Each client
builds one image holding its driver, this repository's `metrics/` at the commit the client pins, its
declarations file, and Python 3 with PyYAML. `METRICS_IMAGE` builds it; the Go client's is
`tools/metricsdriver/Dockerfile` and `build-image.sh`, the reference for the others.

The image must:

- have a build for the client instance type's architecture (x86 or Graviton): build multi-arch;
- run as a non-root user, with every Linux capability dropped, and need only a writable `/tmp`;
- be under 10 GiB compressed, and be pushed to a JFrog repository Nexus allows (today
  `clients-container-dev-local`).

The scenario's workload has `driver: custom`, cites the image under `driver_options.custom.image`
(`repository`, `name`, `tag`, `digest`; `get_client_image` gives the block) and runs one client,
with the command line:

```text
python3 /conformance/metrics/rows.py --driver /usr/local/bin/metricsdriver \
  --declarations /conformance/DECLARATIONS.yaml \
  --seed {seed_host}:{seed_port} --namespace {namespace} --json
```

Nexus sends the output to the client's log and fails the step when `rows.py` exits non-zero, which it
does on any `fail` or `error` row, or a declared row that passes. The rows and the contract are the
same as everywhere else; only the packaging differs. The overhead workload of Seam C is not written
yet.

Before pushing, run the image as Nexus will:

```text
docker run --rm --network host --cap-drop ALL IMAGE sh -c 'python3 /conformance/metrics/rows.py \
  --driver /usr/local/bin/metricsdriver --declarations ... --seed HOST:PORT --namespace test'
```

## Checking a driver locally

Against a single Aerospike server on `127.0.0.1:3000`:

```text
printf '%s\n' \
  'enable {"enabled":true,"exporter":"none","extended":{"operational":{"enabled":true,"latency_unit":"microseconds","latency_columns":18,"latency_shift":1}}}' \
  'run put 100 smoke' 'run get 100 smoke' 'snapshot s1' 'quit' | \
  $METRICS_DRIVER --seed 127.0.0.1:3000 --namespace test --set smoke --timeout 1000
```

Expect `ready`, `enabled`, two `ran` replies with 100 succeeded each, and a `snapshot` whose
`cluster.command_count` is 200; then exit status 0.
