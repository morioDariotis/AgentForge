# AF03 local provider closure

Starting checkpoint `4f833859e1dba66af0027c3655cedc21e229ebe8`. Accepted master `e221ac075e45680b67a9970ae8fb086d641a69cc`.

- [x] Supervise the attached transport and reconcile the owned container. Non-TTY frontend deadline and malformed input exercised through subprocess tests. Docker timeout and unresolved inference are retained conservatively. Export still needs the stopped-workspace workflow below.
- [ ] Provision the pinned Linux toolchain and verify custom provider configuration.
- [ ] Bind local model identity and verify attempt budgets and streaming failure behavior. The host now checks the trusted daemon inventory digest, size, local GGUF metadata and tool support, and revalidates the identity before each attached request. The daemon remains trusted and its mutable tag API does not provide an atomic compare-and-infer operation. Complete failure-mode verification remains open.
- [ ] Prepare exact disposable requests and consume approvals durably. The typed exact approval now rejects changed and expired requests and reserves the run ID with an exclusive durable record. CLI preparation and execution wiring remain open.
- [ ] Transfer the stopped workspace and verify it through AF02. The trusted export verifier now validates archive bytes, rejects unreconciled observations, checkpoints only the permitted file and persists AF02 evidence. Both PASS and FAIL were exercised. Docker stopped-workspace acquisition remains open.
- [ ] Exercise the complete workflow and containment probes.
- [ ] Deliver the desktop PowerShell workflow and evidence commands.
- [ ] Run locked gates and publish the completed review branch.

The current attached backend removes the coding container in its cleanup block. A complete workflow needs a separate owned workspace that survives that cleanup, an export path that only runs after confirmed agent-container termination, and ownership-checked workspace removal. A disappearing tmpfs cannot provide that export. The AF02 verification entry point consumes only a complete validated archive supplied by the trusted backend. The desktop script must wire provisioning, preparation, exact approval, execution and recovery together before an operator smoke is ready.

Locked Windows CPython 3.12.13 gates passed with cleared PYTHONPATH. Dev+core passed 226 tests in 176.72 seconds before the final recovery regression was added. The final focused run covered the recovery change and passed 21 tests in 8.17 seconds. Dev-only passed 34 tests with 18 skipped. Ruff, doctor, validation, fake integration, PowerShell syntax and protected-path comparison passed. No provider inference ran. Status remains IMPLEMENTATION_INCOMPLETE, with the checkpoints kept local until the execution workflow is complete.
