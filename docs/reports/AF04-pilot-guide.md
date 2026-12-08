# AF04 operator verification and proposed AF05 pilot

## Provision the offline verifier

Use the separately reviewed runner checkout. The script lists exact wheel filenames, versions, source URLs and SHA-256 digests from its `uv.lock`. It prompts for the literal `DOWNLOAD` before fetching any missing wheel. It verifies all six selected artifacts, builds with network-disabled instructions and pip hashes, and records the image ID, tool versions, authenticated receipts and Docker cleanup. Use a private state directory because fixture verification keys are retained beside the evidence.

```powershell
Set-Location -LiteralPath $RunnerCheckout
$RunnerSha = Read-Host 'Full independently reviewed runner SHA'
$VerifierState = Join-Path $env:LOCALAPPDATA 'AgentForge/AF04Verifier'
& .\examples\af04\provision-verifier.ps1 -RunnerSha $RunnerSha -State $VerifierState
```

Default `All` runs both phases. Use `-Phase List` to preview without downloading, `-Phase Wheelhouse` to select and verify downloads, and `-Phase Build` for repeated offline builds from verified wheels. The approved base is the locally provisioned AF03 Linux amd64 image `sha256:487991a7179f2430fb303c24ca963a6aa2ab58f789889a0d8d572f18f07c27fc`. Expected results are pytest PASS, pytest FAIL, Ruff PASS, a skipped-test regression that records AF02 ERROR despite pytest exit 0, and a passing containment fixture. Each build gets a new directory under `$VerifierState`. Keep that directory private and archive its signed receipts and lifecycle records through the existing evidence workflow.

## Proposed staged authorization

1. The independent architect reviews a **full external runner SHA** and explicitly authorizes it for this pilot alone. That authorization precedes final AF04 milestone acceptance. The decision must identify the runner SHA, the exact reviewed pilot baseline SHA, and the control and image bindings below.
2. The operator creates a separate target clone or standalone repository from accepted master `894e26e621ef736bed820c1d46e1acc37f660032`. A single reviewed child commit adds only `src/agentforge/pilot_format.py` from the [stub](../../examples/af04/pilot_format_stub.py.example) and `tests/test_af05_pilot_contract.py` from the [test contract](../../examples/af04/test_af05_pilot_contract.py.example). Review the full child SHA and exact bytes before authorizing it. The scheduler creates its own candidate worktree from that committed target.
3. Initialize the separate target runtime with the exact [pilot-only plan](../../examples/af04/pilot-plan.json), revision **1** within that fixture. It contains only the proposed `AF05.01` pilot and has no task dependencies. Its prerequisite is the independent pilot authorization above. The real AgentForge DAG stays on revision **2** and keeps its historical acceptance bindings. No synthetic AF04.05 acceptance is created.
4. Preview the exact local execution request. Stop and obtain separate consent for that model, approved projection, candidate, images and preview digest. Only that consent authorizes starting the pilot. The prepared runner and test contract themselves grant no inference authorization.
5. Authenticate the pilot receipts and both gate decisions, candidate SHA and scope, and reconciled ownership and cleanup. Submit that evidence to the architect before final AF04 milestone acceptance. Integration into the real project and its AF05 decomposition remain separate decisions.

| Authorization field | Proposed binding |
|---|---|
| Runner | Exact full published implementation SHA identified in the independent pilot decision, installed from a separate clean checkout |
| Target | Independently reviewed single child of accepted master, with only the stub and protected test added |
| Task | `AF05.01` in the isolated pilot runtime, implement `format_status(completed, total)` |
| Scope | Read and modify `src/agentforge/pilot_format.py` only. All other paths are protected. |
| Pytest | Required node `tests/test_af05_pilot_contract.py::test_status_format_from_candidate`. The pinned test captures candidate subprocess output and asserts exact results for 2/5, 0/0 and 5/5. |
| Ruff | Required isolated check of `src/agentforge/pilot_format.py` |
| Images | Reviewed AF03 coding image and exact verifier image ID from a passing provisioning run |
| Chain | Local Qwen 3.5 9B for two attributable attempts, then local Qwen 3.6 35B for one attempt with verified capabilities, then human review |

### Prepare the target for review

After the architect authorizes creating the isolated fixture, use a fresh destination outside the runner checkout. This prepares the exact two-file baseline for independent review. It does not initialize the runtime or launch an agent.

```powershell
Set-Location -LiteralPath $RunnerCheckout
if ((git rev-parse HEAD) -cne $RunnerSha -or @(git status --porcelain).Count) { throw 'Unexpected runner checkout.' }
git clone --no-hardlinks --no-checkout -- $RunnerCheckout $TargetRepository
if ($LASTEXITCODE) { throw 'Pilot target clone failed.' }
git -C $TargetRepository switch -c pilot-target 894e26e621ef736bed820c1d46e1acc37f660032
if ($LASTEXITCODE) { throw 'Accepted pilot parent is unavailable.' }
$CopyFixture = @'
from pathlib import Path
import sys
target = Path(sys.argv[1])
for name, path in (
    ("pilot_format_stub.py.example", "src/agentforge/pilot_format.py"),
    ("test_af05_pilot_contract.py.example", "tests/test_af05_pilot_contract.py"),
):
    with (target / path).open("xb") as stream:
        stream.write((Path("examples/af04") / name).read_bytes().replace(b"\r\n", b"\n"))
'@
$CopyFixture | uv run --offline --locked --no-sync python -I - $TargetRepository
if ($LASTEXITCODE) { throw 'Pilot fixture materialization failed.' }
git -C $TargetRepository -c core.autocrlf=false add -- src/agentforge/pilot_format.py tests/test_af05_pilot_contract.py
if ($LASTEXITCODE) { throw 'Pilot fixture staging failed.' }
git -C $TargetRepository diff --cached --stat
git -C $TargetRepository commit -m 'Prepare isolated AF04 pilot baseline'
if ($LASTEXITCODE) { throw 'Pilot baseline commit failed.' }
git -C $TargetRepository rev-parse HEAD
```

Send the resulting full SHA and two-file diff to the independent architect. Record the approved SHA as `$AcceptedPilotBaseline` before using the next block.

### Commands after independent pilot authorization

Use a private control directory outside both checkouts. Populate `$TargetRepository`, `$AcceptedPilotBaseline` and `$RunnerSha` from the authorization. Choose the successful provisioning run using its `toolchain.json`.

```powershell
Set-Location -LiteralPath $RunnerCheckout
$env:PYTHONPATH = $null
$env:UV_OFFLINE = '1'
$Docker = (Get-Command docker.exe -CommandType Application).Source
$ApprovedBuild = Read-Host 'Path to the successful verifier build evidence directory'
$Tools = Get-Content -Raw (Join-Path $ApprovedBuild 'toolchain.json') | ConvertFrom-Json
$Operator = Read-Host 'Operator identity'
$ApprovalReference = Read-Host 'Independent pilot authorization reference'
$Control = Join-Path $env:LOCALAPPDATA ('AgentForge/AF04Pilot-' + $AcceptedPilotBaseline.Substring(0,12))
$SchedulerConfig = Join-Path $Control 'scheduler.json'
$PilotArgs = @('--repo',$TargetRepository,'--workspace',$Control,'--docker',$Docker,'--baseline',$AcceptedPilotBaseline,'--runner-sha',$RunnerSha,'--operator',$Operator,'--reference',$ApprovalReference,'--coding-image',$Tools.base,'--verifier-image',$Tools.image,'--python-version',$Tools.actual[0])
uv run --offline --locked --no-sync python -I examples/af04/pilot-config.py @PilotArgs --initialize
if ($LASTEXITCODE) { throw 'The authorized runner, pilot plan or baseline did not match.' }
uv run --offline --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig dry-run
uv run --offline --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig preflight AF05.01
if ($LASTEXITCODE) { throw 'Pilot preflight failed.' }
uv run --offline --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig ready AF05.01 --reviewer $Operator --reference $ApprovalReference --confirm
if ($LASTEXITCODE) { throw 'The pilot task is blocked.' }
$Preview = uv run --offline --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig prepare --mode step --task AF05.01 | ConvertFrom-Json
if ($LASTEXITCODE -or -not $Preview.approval_digest) { throw 'No exact preview is available.' }
$Preview | ConvertTo-Json -Depth 20
```

Stop after Preview and obtain separate consent. The following command is reserved for that later authorization.

```powershell
$ConfirmedDigest = Read-Host 'Paste the exact operator-approved execution digest'
uv run --offline --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig execute $Preview.preview.id --digest $ConfirmedDigest --confirm
uv run --offline --locked --no-sync af --repo $TargetRepository scheduler --config $SchedulerConfig review $Preview.preview.id
```

For recovery, first inspect the exact attempt and lifecycle evidence. Use `recover <run-id> --reviewer <identity> --reference <independent-evidence> --confirm`. Use `--snapshot` only for an independently reviewed, clean orphaned checkpoint. Use `--upstream-stopped` only with independent proof of upstream termination. Resume verification on a reconciled candidate with `reverify`. Any retry of coding requires a fresh preview and consent.

### GUI launch

```powershell
uv sync --offline --locked --extra dev --extra core --extra gui --python 3.12
uv run --offline --locked --no-sync af --repo $TargetRepository gui --config $SchedulerConfig
```

In Tasks, choose **AF05-PILOT** and **AF05.01**. Check Profiles preflight, then use **Dry Run**, **Step**, and **Preview**. Choose **Approve preview** and **Start** only after separate authorization. The Execution tab exposes cancellation, recovery and signed evidence. Use CLI recovery for upstream proofs or unattached checkpoint SHA bindings.

## Verifier trust boundary

The trusted pytest process runs approved baseline tests with exact mandatory node IDs, no candidate import path, no candidate plugin or conftest loading, and a separate child process for the pilot's candidate code. The child receives captured output pipes. Linux procfs and debugger access to the trusted PID 1 are restricted before running pytest. The host checks a complete per-node summary and signs the result and bounded artifacts through AF02.

The child and pytest still share the kernel, container, non-root UID and bounded scratch. Resource exhaustion, signals and kernel-level attacks remain relevant. Arbitrary hostile candidates require a separately isolated candidate execution boundary, such as a separate container or VM with a narrowly defined request/result channel and independent resource controls. Only reviewed baseline tests that keep candidate code out of the trusted test process are supported here.
