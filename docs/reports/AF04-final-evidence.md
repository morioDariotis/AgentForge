# AF04 final independent acceptance evidence

The recursive pilot ran through the AgentForge GUI, as reported by the operator. The desktop runtime independently records the two reviewed attempts and one explicit pilot acceptance. This audit supports independent AF04 milestone closure. It records no milestone acceptance and makes no integration decision.

| Binding | Exact value |
|---|---|
| Approved, clean external runner | `6f497b9bed3a80e697ba16ab37a9d24fa89e7180` |
| Accepted product master | `894e26e621ef736bed820c1d46e1acc37f660032` |
| Isolated pilot runtime | `AF05.01`, pilot plan revision 1, no dependency acceptance events |
| Reviewed pilot baseline | `cd06c284a1e44a0b25d7a4bde3c9e6fc150370f2` |
| Coding image | `sha256:487991a7179f2430fb303c24ca963a6aa2ab58f789889a0d8d572f18f07c27fc` |
| Offline verifier image | `sha256:004072c9e15efd7173f5fb7ca8318972ec52ae3bcc2a9d03ad65077a48a47bab` |
| Verifier toolchain | Python 3.12.16, pytest 9.2.0, Ruff 0.17.6 |
| Local provider | OpenCode 2.4.3, Ollama 0.40.18, `qwen3.5:9b` with digest `56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90` |

The pilot baseline has the accepted master as its sole parent and adds only the proposed source stub and reviewed subprocess test. The pilot runtime plan matches the published pilot-only plan exactly. Attempt 1 is a direct child of the reviewed baseline, and attempt 2 is a direct child of attempt 1. Both candidate diffs from the reviewed baseline modify only `src/agentforge/pilot_format.py`. The test matches its reviewed baseline bytes throughout. AF02 independently observed the two clean owned worktrees, confirmed scope, and checked Git composition. The accepted source blob is `5c1ce4e1679d310f25a0315d0be7669b944949a5`.

The local audit read the approved runner at `C:/projects/AgentForge-runner-AF04`, the target at `C:/projects/AgentForge-pilot-AF05`, pilot control at `%LOCALAPPDATA%/AgentForge/AF04Pilot-cd06c284a1e4`, and the final fixtures at `%LOCALAPPDATA%/AgentForge/AF04Verifier/final-9f7f8fcb319b47058f7109aceeec778a`.

## Live attempt history

| Attempt | Exact candidate | Coding attachment duration | Provider tokens in / out | Relay | Independent gate outcome |
|---|---|---:|---:|---|---|
| `316c29880232401a913643b9a5bcdf1c`, runtime event 4 | `06f16a1c59b8b029cedac07d0392486053547555` | 16.625 s | 2135 / 590 | 5 received, authorized, forwarded and completed, all HTTP 200 | pytest FAIL, Ruff PASS, RETRY_PENDING at event 10 |
| `17b178372d4045cca62b032e802ccccc`, runtime event 12 | `1800cf3f1821700d8a38aa4695ee578bbe8a20cc` | 61.547 s | 3310 / 1157 | 8 received, authorized, forwarded and completed, all HTTP 200 | pytest PASS, Ruff PASS, REVIEW_REQUIRED at event 18 |

Both executions used Step mode with supervised human approvals. The initial task and gate approval reference was `AF04-PILOT-ARCHITECT-20261208-cd06c284a1e4`, recorded by `Local operator`. The gate approval digest is `7ccb861ba0a6eabeb6a7fddf3531c66713783b393545854134450fc9a80709e8`. Coding provider and frontend exits were 0 for both attempts. The reported durations cover the coding attachment and exclude operator interaction. Gate durations are shown separately below.

The initial and repair preview approval digests were `d6b21fc6542907deba09d20224ed9f442ee8ab6d4110b9fc8782e7882620de72` and `73aef7d609a62a6a091fd3a670f9b154ff1221bf2b0efec827b719ce1d360fea`, respectively. Both consumed markers matched the exact approvals and preceded expiry. The audit recomputed the request, context, seed, host policy and initial composition bindings for both attempts. Prompt digests were `3a98b59d66e9368be14d2b0d6be84a186c00650f55f66f4a1dec695ba8024029` and `413504652137f0314f209e62752d490eb1e3620e7268b5f96de679eb03048e29`.

The operator approved the exact repair checkpoint under `AF04-PILOT-REPAIR-01`. The second prompt used repair mode. It included the first pytest receipt as an untrusted diagnostic excerpt. The exact excerpt matched the redacted summary and bytes reconstructed from the authenticated failure artifacts, with SHA-256 `7b13aef05afaca0994f741958acfe7e6ddac92b5c1013ff2369156d6df938381` and no truncation.

## Authenticated gate evidence

The AF02 reader authenticated each manifest HMAC and receipt digest and verified every artifact's size and SHA-256. The audit matched each signed context to the attempt, candidate, scope, task revision, independent gate definition and policy, exact Git composition, runtime verification start and next attachment event. It also recomputed the execution digest from the signed context, gate definition, launcher digest and exact projected Git blob hashes. All four signed process states were COMPLETED.

| Attempt and gate | Verification / attachment events | Outcome / exit | Duration | Receipt ID | Receipt digest |
|---|---|---|---:|---|---|
| 1 pytest | 6 / 7 | FAIL / 1 | 3.172 s | `ff4d2b15b4a941d0bdc7ccc0215bd99a` | `3208dd6e79bde773944c205f480ba2e750cccd25ba334f6b3f2631e21801aaf6` |
| 1 Ruff | 8 / 9 | PASS / 0 | 2.781 s | `b60fa4bec90949c69856c70921311b5f` | `683c071bcbc905146ab0fcea4c1951973882bd8b6f80b51995654a4353539312` |
| 2 pytest | 14 / 15 | PASS / 0 | 3.656 s | `da3d274f5644424e87a72c13bd076a5c` | `f9189925d86aedc240313b56f130a2a3abba49cf608a11627550b236228ca6db` |
| 2 Ruff | 16 / 17 | PASS / 0 | 3.422 s | `b43dc3cf2e71420699e6492e57211e51` | `32a4c1f4c4c6508f02a72d3f0ba7c26043d7ffe5f6d203a0a6b75134d83123fc` |

In table order, the bound verifier execution IDs are `44b846b738e595ef4f9d932c95d92553`, `515942edc8f4337cdba1ce180820a347`, `8c41142a9728021d892ad547b7da8297`, and `66003e6f7fbede8ad4a295feb2ab821e`.

| Artifact | Bytes | SHA-256 |
|---|---:|---|
| Attempt 1 pytest stdout | 1536 | `dc39894e492758a44b17d065f6edc82b81fefa9ae8a64985d2a90de0af391296` |
| Attempt 1 pytest stderr | 409 | `dcf9351a1315cf3ca621b1723a7df2045da08cd98a1118d953840868886b77fd` |
| Both Ruff stdout artifacts | 19 each | `82b3e6a6c090a57601d22943bd23fca9218d1031dbe5a7b754092f9a156b4f18` |
| Attempt 2 pytest stdout | 366 | `66fe533b9ac400aff5a7babebc0f445ec16069f22ba8ba8c3abb9a3f7b206e46` |
| Attempt 2 pytest stderr | 409 | `eb6902f6fa56e16be7d1974f419b3d9924f0283f5ad38641969ccf1cffa21abc` |

## Independent pilot acceptance and cleanup

The operator reports that the independent architect approved the final candidate. The runtime has one acceptance event, event 19, recorded by `Local operator` with reference `AF04-PILOT-INDEPENDENT-20261208-1800cf3`. Its candidate and signed gate results match attempt 2. The audit used AF02 to recompute the review ticket against the event-18 REVIEW_REQUIRED snapshot. Its digest `2e75cef1701591e92529b5075af0be62966a7757924a1cb37bef54d87c078eb5` matches the acceptance. The final pilot task state is ACCEPTED with one repair and no outstanding verification.

Coding workspace records `5515117009f370dc83885c5c795da2c2` and `aab4e7eb22c54caa04127ec10d6edcb7` both reported EVIDENCE_PERSISTED, successful workspace probes and removal of resources. The two host writer markers were absent. All 24 saved Docker lifecycle records across pilot and final fixtures reported REMOVED with no transport uncertainty. Read-only Docker inventory confirmed the absence of all 26 corresponding container IDs including the two workspace holders, and of both pilot named volumes. The four approved verifier staging projections were absent.

The product and pinned runner both retain the real portable plan at revision 2. No product runtime database was present at either checkout's configured runtime path. The audited database contained only the isolated pilot task under revision 1. The pilot candidate remains in its separate repository. The audit used the original private evidence in place and published only this report.

## Final desktop fixtures

The operator reported **5 passed, 25 deselected in 25.01 seconds**. The audit authenticated the four saved command fixtures and checked the fifth fixture's containment lifecycle. The expected failing pytest sample, skipped mandatory pytest sample, and isolated Ruff case exercised the reviewed behavior. These are fixture results; FAIL and ERROR below were expected outcomes.

| Fixture | Signed result / exit | Receipt ID | Receipt digest |
|---|---|---|---|
| Passing pytest | PASS / 0 | `5a0c3c78e45643e395c216f46ad7c4d9` | `26881225120f7e478c1777e5e6445c43a1dfc0022cdabca048db04a507825b02` |
| Failing pytest | FAIL / 1 | `d9de1e3e79104ec29209cb7de018d84a` | `41806d1f279e984635ac99075e8f0e30d80bf7284e15a299f1e4bb1cb586bbcb` |
| Ruff mode normalization | PASS / 0 | `45543ff4ea6f48b69666e02718d2ebcc` | `4fb9edc5bcad1167be259876478998e21e325a88d98fe4e902587c24d30b7460` |
| Skipped mandatory test | ERROR / 0 | `02969effc38d428c975848c56f735f21` | `8699c0eb95ed54b70fdaffebb55aee939613922d3035b9277ae032210e0003b9` |

## Closure scope and limitations

The [implementation checkpoints](AF04.md), [independent review fixes](AF04-review-followup.md) and this audit cover the isolated verifier, bounded retries, persistent recovery, desktop control, and the staged real recursive pilot. The live result covers one repair on the same local model. Profile escalation and restart boundaries have controlled fixture evidence. Live escalation and autonomous unattended execution were outside this pilot. The reviewed subprocess contract still shares the container and kernel with candidate code. Supporting arbitrary hostile candidates requires the stronger boundary described in the [pilot guide](AF04-pilot-guide.md). The runtime verifies the exact pilot decision and its recorded operator reference. The independent architect's decision itself is supplied by the operator.

## Final Windows regression

- The full offline locked Windows CPython 3.12.13 run with dev, core and GUI extras passed with **324 passed, 5 skipped** in 443.37 seconds. It used the existing environment after a fresh Qt install hit a Windows PE resource update error. `uv sync --offline --locked --extra dev --extra core --extra gui --python 3.12` checked all 19 packages before `uv run --offline --locked --no-sync pytest -q -p no:cacheprovider`. The five optional Docker fixtures have the separate desktop evidence above.
- The fresh offline locked dev-only installation and regression passed with **46 passed, 24 skipped** in 11.18 seconds.
- The offscreen installed GUI launch created a visible window. Repository-wide Ruff, portable plan validation, protected-path comparison, baseline test comparison and Git whitespace checks passed.

Ready for independent AF04 milestone closure. Master remains at the accepted AF03 checkpoint by the operator's direction.
