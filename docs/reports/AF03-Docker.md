# AF03 Docker execution follow-up

The operator verified WSL2, the Docker Desktop Linux engine, and GitHub access from desktop PowerShell. These observations describe the desktop session. The managed session used mocked Docker calls. GitHub preflight verified `morioDariotis`, private visibility, remote master at `e221ac075e45680b67a9970ae8fb086d641a69cc`, and the starting remote review branch at `5bb9937fd399e63af02470724b75557daa3d8fcc`, which preserved the eight previous fixes.

## Implemented offline boundary

The lifecycle primitive uses the explicit local engine, a provisioned image ID, disabled image pulls, a disabled container network, a read-only root, a non-root identity, dropped capabilities, and bounded CPU, RAM, processes, output and runtime. It rejects images with declared volumes. Each run records the assigned identity before creation and the full container ID before start. Cleanup checks the ownership label against the run ID and removes the identified container by full ID. Failed or ambiguous cleanup leaves a reconciliation record. The workspace validator covers the bounded single-file export format and returns validated bytes without extracting archive paths onto the host.

## Desktop PowerShell workflow

Run the read-only access check from the repository root.

```powershell
& .\scripts\af03-docker-fixture.ps1 -Action Preflight
```

Expect `linux` and exit 0. For the offline fixture, approve a digest-qualified BusyBox-compatible Linux image containing `/bin/echo`. Enter its exact approved registry reference when prompted. This explicit provisioning downloads that image only. It downloads no models and uses no provider allowance.

```powershell
$afBase = Read-Host 'Approved base image reference including @sha256 digest'
if ($afBase -cnotmatch '^[A-Za-z0-9][A-Za-z0-9./:_-]*@sha256:[0-9a-f]{64}$') { throw 'Expected an approved immutable registry reference' }
docker pull $afBase
if ($LASTEXITCODE) { throw 'Base pull failed' }
docker build --pull=false --network none --build-arg "BASE_IMAGE=$afBase" -f deploy/af03-offline.Dockerfile -t agentforge-af03-offline:fixture deploy
if ($LASTEXITCODE) { throw 'Fixture build failed' }
$afImage = docker image inspect --format '{{.Id}}' agentforge-af03-offline:fixture
if ($LASTEXITCODE) { throw 'Fixture image lookup failed' }
uv sync --locked --extra dev --extra core --python 3.12
if ($LASTEXITCODE) { throw 'Locked sync failed' }
& .\scripts\af03-docker-fixture.ps1 -Action Probe -ImageId $afImage -ConfirmAction
```

The expected result is JSON with `fixture_observed: true`, `exit_code: 0` and `process_state: COMPLETED`. This verifies the offline lifecycle path for a fixed echo command. Records are under `$env:LOCALAPPDATA\AgentForge\AF03DockerFixture`. For an interrupted run, first close or stop the original frontend, then use its exact recorded ID.

```powershell
$afRunId = Read-Host 'Run ID from lifecycle.json'
& .\scripts\af03-docker-fixture.ps1 -Action Recover -RunId $afRunId -ConfirmAction
```

Expect `removed: true` only after owned cleanup. If removal cannot be established, retain the record for reconciliation. To roll back provisioning after cleanup, remove the fixture image tag with `docker image rm agentforge-af03-offline:fixture`. The base image may be shared by other builds.

## Open work

OpenCode inference needs a network-disabled container with a narrow host-managed channel, for example a bounded stdio bridge over Docker exec to a loopback-only relay. That bridge must authorize only the selected model and allowlisted inference operations before forwarding to the existing host Ollama service. Exact container OpenCode toolchain resolution, behavioral egress probes, materialization, transfer to an AF02 worktree, trusted checkpoint and gate verification, and exact request preparation and approval are unfinished. The offline fixture has no provider or network access. No OpenCode live smoke command or inference approval is ready.

Codex remains a separate backend. The desktop operator can check the extension CLI by running the documented MXC harmless command from a disposable directory and check managed login with `codex login status`. Return the CLI version, exit status, and redacted login mode only. A successful harmless command would establish startup, with filesystem, network and lifecycle probes still required. Usage & Billing observations and enforceable subscription-only behavior are still required before preparing exact consent for a synthetic inference request. No cloud inference was authorized or attempted. [Codex Windows sandbox documentation](https://learn.chatgpt.com/docs/windows/windows-sandbox) · [OpenAI credit behavior](https://help.openai.com/en/articles/12642688-using-credits-for-flexible-usage-in-chatgpt-personal-plans).

```powershell
codex --version
codex login status
$afCodexProbe = (New-Item -ItemType Directory -Path (Join-Path $env:TEMP ('af03-mxc-' + [guid]::NewGuid().ToString('N')))).FullName
Push-Location -LiteralPath $afCodexProbe
try {
    codex -c windows.sandbox=mxc sandbox --include-managed-config --permission-profile :workspace -- cmd.exe /d /c echo MXC_OK
    $afMxcExit = $LASTEXITCODE
} finally {
    Pop-Location
}
"MXC exit: $afMxcExit"
```

## Automated evidence

Fresh locked Windows Python 3.12.13 environments with cleared PYTHONPATH. Dev+core sync, `af doctor`, `af validate` and `af agents smoke --provider fake --confirm` exited 0. The fake fixture produced six events, FAIL then PASS gate evidence and persisted fixture acceptance. The final dev+core run of `python -m pytest -q -p no:cacheprovider` exited 0 with 209 passed in 153.02 seconds. The Docker and archive tests accounted for 11 passing cases. The separate locked dev-only regression exited 0 with 34 passed and 13 skipped in 9.29 seconds. Repository-wide Ruff, PowerShell syntax parsing, Git whitespace and protected-path checks passed.

## Operator offline fixture evidence and local relay work

On 2026-12-08, the operator reported a successful desktop PowerShell run of candidate `84a7e3159e6fbd04de833b1ea7b9d45d79388aa8` on Windows 11 with the Docker Desktop Linux engine, WSL2 and locked Python 3.12.13 dev+core dependencies in `.venv-operator`. The image was `sha256:16457f79427b3ec54ad8f6032047074920ee41f342877ecb3ca33775059bcbde`. The probe exited 0 and returned:

```json
{"fixture_observed": true, "status": "EXITED", "exit_code": 0, "process_state": "COMPLETED", "detail": ""}
```

This is operator-observed execution and cleanup of the fixed offline command. Effective provider containment and inference remain unverified.

The host relay policy now accepts only `POST /v1/chat/completions` for one configured model at a literal Ollama loopback address. It uses no HTTP proxy, redirects or user-provided headers and rejects management paths, other models, URL parameters, duplicate keys and media input. It applies per-call request, response, timeout and completion token bounds and streams response bytes through trusted callbacks. A cancellation watcher shuts down an active upstream socket. Completion, cleanup and evidence for the entire agent attempt still need orchestration across the container transport.

The relay currently has no container-side caller. The proposed transport uses a single attached bidirectional Docker stream with bounded frames. A container process would serve HTTP on container loopback and send only fixed chat frames to the Windows host. The host would invoke the relay policy and return streaming response frames. Host stdin/stdout handling, container receiver, OpenCode toolchain verification, exact request approval, behavioral probes and the AF02 transfer and verification workflow remain implementation work. The accepted master, offline fixture image and Ollama configuration require no changes for this update. No additional image provisioning, inference approval or desktop rerun is requested until there is an executable local smoke.

Codex remains independently blocked pending native containment, enforceable subscription-only billing and consent for exact cloud context. No Codex research or cloud inference was performed in this iteration.

The fresh locked Windows dev+core run passed 217 tests in 164.56 seconds. The focused relay run passed 8 tests in 0.16 seconds. The fresh dev-only run passed 34 tests with 14 skipped in 9.09 seconds. Both installs used CPython 3.12.13 and cleared PYTHONPATH. Repository-wide Ruff, doctor, plan validation, the fake smoke, PowerShell syntax, Git whitespace and protected-path checks passed.

## End-to-end closure iteration

Status **IMPLEMENTATION_INCOMPLETE**. The previously reported offline fixture evidence still applies to its exact candidate and image.

| Stage | Result |
|---|---|
| 1. Bidirectional transport | A standalone bridge listens on container loopback and exchanges length-bounded, sequenced frames with the host dispatcher. A Windows test launches a real bridge child process, uses a real synthetic loopback HTTP upstream and verifies streamed delivery and management-route denial. Docker attachment and supervising blocked reads and writes remain open. |
| 2. OpenCode image | Open. OpenCode documents an explicitly configured custom OpenAI-compatible provider and a single-model map. A pinned Linux build and verification of its executable and runtime package remain open. [OpenCode provider configuration](https://opencode.ai/docs/providers/) |
| 3. Relay hardening | Single-flight dispatch, 12 requests and 8 MiB cumulative payload per attempt are enforced. The dispatcher checks the deadline between operations and the relay rejects fixed-length truncation. A supervisor must cut off blocked I/O and preserve uncertainty on termination. Model digest and local execution verification remain open. |
| 4. Prepared smoke | Open. Exact approvals, expiry and durable consumption need to be bound to the implemented launcher and model identity. |
| 5. AF02 integration | Open. The container run needs owned workspace input and complete output validation after confirmed termination before trusted transfer, checkpoint and gates. |
| 6. End-to-end tests | The subprocess transport is exercised. Prepare/Execute, recovery and real containment probes remain open. |
| 7. Operator workflow | The existing offline fixture script remains available. There is no executable provisioning, approval or live smoke workflow for the OpenCode image in this iteration. |
| 8. Regression and publication | Scope is restricted to the review branch. Codex remains independently blocked and untouched. |

The immediate technical gap is a Docker-attached process supervisor that can terminate both ends of a blocked exchange, reconcile the owned container and determine when workspace bytes are safe to read. The new bridge expects that outer boundary. No local or cloud inference was invoked. There are no new provisioning or live smoke commands for the operator.

Locked Windows CPython 3.12.13 gates passed with cleared PYTHONPATH. Dev+core pytest exited 0 with 219 passed in 159.55 seconds. Dev-only pytest exited 0 with 34 passed and 15 skipped in 8.92 seconds. The focused relay and transport run passed 10 tests. Ruff, doctor, plan validation, the fake smoke, PowerShell syntax, Git whitespace and protected-path checks passed.
