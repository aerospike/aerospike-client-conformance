# Metrics v3 conformance: handoff (2026-12-18)

Ticket: CLIENT-6325. State of the Metrics v3 conformance work at the start of the holidays, for
whoever picks it up. Spec owner: Shannon Klaus. Spec: Confluence "Metrics v3 Tech Spec" (CLIENTS
5798625285); test plan: "Metrics v3 Test Plan" (CLIENTS 5819039745).

## Where it stands

- **Rows and runner work end to end against a real client.** Eight rows (`collection/`), the driver
  contract (`DRIVER.md`) and the runner (`rows.py`) ran against the Go client on a local cluster,
  on Windows, in WSL, and in the Go conformance container image run as Nexus runs it. Go: 7 pass, 1
  declared unsupported, exit 0.
- **Nexus can run it.** Nexus Benchmark 0.7.14 runs custom clients from JFrog images. The Go image
  is built and tested locally on x86 only, **not pushed** (Nexus clients are arm64), and no Nexus
  scenario exists yet.
- **Only Go has a driver.** Legacy Java, Java SDK, C#, C, legacy Python, Python SDK, Node and Rust
  have none.

## Decisions made (2026-12-18, spec owner)

All four are in the Tech Spec except where noted.

| Decision                                                                                                                                                                                                                                                               | Spec                                                       | Rows                                                                            |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- | ------------------------------------------------------------------------------- |
| **Presence**: a namespace has no entry on a node until something operational is recorded for it; then every field and all four latency types, zero-filled. Cluster latency types always present while operational is on. Re-enable clears namespaces. (Go's behavior.) | §2.5, Decision 38                                          | `off-and-sampling.yaml`                                                         |
| **Missing key**: counted the way the client's API reports it. Success (latency, bytes) where the API returns no record (legacy Java, Java SDK); failed attempt (`namespace.errors`) where it returns an error (Go). Clients are not changed to agree.                  | §2.3, Decision 39                                          | `missing-key.yaml`, one row per way; each client declares the other unsupported |
| **Waiting for a pooled connection is not an attempt**: no failure, no retry; a call whose deadline passes during the wait records one client timeout.                                                                                                                  | §2.3 definition of attempt: **check the spec text landed** | covered by every row's `command_retries == 0`                                   |
| **An exhausted pool (at its connection limit) is a failed attempt, once per call**, however long the call waits; `node.connections.pool.exhausted` still counts every refusal.                                                                                         | same §2.3 definition: **check**                            | Go unit test only                                                               |

## Findings to act on

| Client                                     | Finding                                                                                                                                                                                                                                                                                                                                  | Status                                                                                                  |
| ------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| Go                                         | First commands on a new client recorded timeouts, errors and retries (with `MaxRetries = 0`) while the pool opened a connection; exhausted pools counted every 1 ms loop. Also `ErrConnectionPoolEmpty` and `ErrConnectionPoolExhausted` share a result code and `errors.Is` matched both, so `pool.exhausted` counted empty-pool waits. | **Fixed** in `command.go` on Go branch `CLIENT-5630_metrics-sampling`, with `metrics_conn_wait_test.go` |
| Go                                         | `ExitFastOnExhaustedConnectionPool` also exits on an empty pool (same `errors.Is` match), as on `stage`. Left alone: changing it changes routing, not metrics.                                                                                                                                                                           | Open; decide separately                                                                                 |
| Go                                         | `stats_metrics_disabled_test.go` "must count transaction errors and retries" fails on a fast local cluster (no 20 µs timeout ever fires), with or without the fix.                                                                                                                                                                       | Test assumption; open                                                                                   |
| Java SDK (1.1.0 and Brian's `CLIENT-6295`) | Lists every partition-map namespace plus `""`; omits latency types with no samples; counts bytes on failed attempts; sampler gates latency only, not bytes and errors. All four disagree with the spec.                                                                                                                                  | Not started; raise with Brian                                                                           |
| Legacy Java                                | Creates a namespace per counter on first increment; the file writes only namespaces with a latency sample; counts bytes on failed attempts.                                                                                                                                                                                              | Not started                                                                                             |
| Windows (Go)                               | Go's clock on Windows ticks ~0.5 ms, so microsecond buckets read 0 or ~600 µs. Rows only sum buckets, so nothing fails; don't read Windows histograms as latencies.                                                                                                                                                                      | Note                                                                                                    |

## Where everything is

**aerospike-client-conformance**, branch `metrics-v3-conformance-draft` (off `origin/main`):

- `metrics/README.md`: row format, check semantics, presence rule, missing keys, open questions.
- `metrics/DRIVER.md`: driver contract 1, including the Nexus image section.
- `metrics/collection/off-and-sampling.yaml`, `metrics/collection/missing-key.yaml`: the eight rows.
- `metrics/rows.py`: the runner, with `--declarations`.
- `schema/fixture.schema.json`, `scripts/validate-fixtures.py`: kind `metrics-collection`.
- `README.md`: layout lines. `collect-conformance-report` is deliberately not changed (open question 5).

**aerospike-client-go**, branch
[`CLIENT-5630_metrics-sampling`](https://github.com/aerospike/aerospike-client-go/tree/CLIENT-5630_metrics-sampling)
(CLIENT-5630, the Go metrics v3 work):

- `command.go`, `metrics_conn_wait_test.go`: the pool-wait fix and its tests.
- `tools/metricsdriver/`: `main.go` (the driver), `Dockerfile`, `build-image.sh`,
  `conformance-declarations.yaml`.

## How to run

Validate fixtures (any Python with `jsonschema`, `PyYAML`): `python scripts/validate-fixtures.py`.

Rows against the Go driver, on a local cluster:

```text
cd aerospike-client-go && go build -o metricsdriver ./tools/metricsdriver
cd ../aerospike-client-conformance && AEROSPIKE_ADMIN_PASSWORD=admin python3 metrics/rows.py \
  --driver "../aerospike-client-go/metricsdriver --services-alternate" \
  --declarations ../aerospike-client-go/tools/metricsdriver/conformance-declarations.yaml \
  --seed 127.0.0.1:3101 --namespace test --user admin
```

`--services-alternate` is a Go driver extension for aerolab clusters, not in the contract.
`METRICSDRIVER_DEBUG=1` prints the client's debug log to stderr; `--keep` keeps transcripts.

The image, then run it as Nexus will:

```text
cd aerospike-client-go && tools/metricsdriver/build-image.sh ../aerospike-client-conformance
docker run --rm --network host --cap-drop ALL -e AEROSPIKE_ADMIN_PASSWORD=admin \
  aerospike-go-metrics-conformance:dev sh -c 'python3 /conformance/metrics/rows.py \
  --driver "/usr/local/bin/metricsdriver --services-alternate" \
  --declarations /conformance/DECLARATIONS.yaml --seed 127.0.0.1:3101 --namespace test --user admin'
```

Go tests, in WSL or Linux:
`go test -run TestAerospike . -args -h 127.0.0.1 -p 3101 -U admin -P admin -use-services-alternate -ginkgo.focus='connection-pool waits'`.

## Next steps, in order

1. **Open a PR for this branch** (`metrics-v3-conformance-draft`, CLIENT-6325) when the rows are ready
   for review.
2. **Check the §2.3 spec text** for the attempt definition (pool waits, exhausted once per call) and
   add a What's new row.
3. **Images for Nexus.** Nothing is pushed to JFrog yet. Nexus runs the clients on **Graviton
   (arm64)**, so every image needs an arm64 build; the Go image has only been built and run on x86
   so far, and arm64 is untested. Push from CI rather than a laptop: the conformance workflows
   already log in to `aerospike.jfrog.io` through JFrog OIDC (`l2-proxy.yaml`), and a client's CI
   can build and push its image the same way to `clients-container-dev-local` (the one allowed
   repository today; Art Anderson adds others). By hand, for Go:
   `build-image.sh ../aerospike-client-conformance aerospike.jfrog.io/clients-container-dev-local/aerospike-go-metrics-conformance:<tag> --platform linux/arm64,linux/amd64 --push`.
4. **Nexus scenario**: one server node, one Graviton client, `driver: custom`, the image block from
   `get_client_image`, the command line in `DRIVER.md` "Nexus". `check_spec` it; launch only when
   someone owns the run.
5. **Drivers for the other clients**, each in its own repo. The Go driver (`tools/metricsdriver/` on
   `CLIENT-5630_metrics-sampling`) is the reference: the contract in `DRIVER.md`, a Dockerfile and build script, and a
   declarations file. Java SDK and legacy Java first (they show the findings above), then the rest.
   Each new driver can be checked locally against any cluster with `rows.py` before it has an image.
6. **Rows still to write** (README "Planned"): C-6a retries, C-14 usage, C-17 latency scopes, C-18
   nodes_departed, Seam B file rows, Seam D export rows (with O&M's §5.7 fixtures), Seam C overhead
   workload for Nexus.
7. **Test Plan**: add a conformance section, the new cases (absent vs zero, missing key, pool waits,
   errors-only namespace) and replace §9 (Nexus "unlikely in time") with the image route.
8. **Reports**: `collect-conformance-report` needs a metrics fixture root before clients report
   metrics results (README open question 5).
