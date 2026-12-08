# AF04 independent-review follow-up

| Finding | Published implementation | Result |
|---|---|---|
| R02 | `16720372fcd8b31bee1d4ccab7e4fb71c56b338e` | Exact mandatory pytest inventory and structured execution evidence. Locked pytest 9.2.0 reproduced the skip and xfail exits. The offline Docker parent-descriptor denial and containment probes passed. [Verifier evidence](AF04-R02.md). |
| R01 | `33eac58e003e92eedc4346a49936e76457c11390` | Two-phase PowerShell provisioning script. Syntax and lockfile selection confirmed for all six wheel filenames, URLs and SHA-256 digests. The managed Windows PowerShell execution policy rejected invoking the script file. The end-to-end provisioning and live Linux pytest/Ruff fixtures require the operator environment and explicit wheel-download confirmation. |
| R03 | `33eac58e003e92eedc4346a49936e76457c11390` | Proposed isolated pilot runtime revision 1. Its one task has no dependency events. The real portable plan remains on revision 2. |

## Exact pilot authorization proposal

Proposed pinned external runner SHA `33eac58e003e92eedc4346a49936e76457c11390`. The architect reviews and separately authorizes that SHA solely for the isolated pilot before deciding final AF04 acceptance. The target baseline is a fresh, reviewed single child of `894e26e621ef736bed820c1d46e1acc37f660032` with the exact two additions defined in the guide. Record the full target SHA, exact images and independent approval references once the separate fixture has been prepared and reviewed.

| Approved material | SHA-256 of LF bytes |
|---|---|
| Isolated pilot plan | `fdb7629e8922d3c7d89f11e3b8b9844fbfe5cf05d8e9840e504ef68d438f98f9` |
| Source stub | `0cc259ca80f9da3e39565cc3c24744965e842742bd3f0f5bb5d80337bebf1dc8` |
| Protected subprocess test | `de329c92199feec3309b95fdc2e0df4e150a9d696dce8a5ce9ff6f5342b4281b` |

The [operator guide](AF04-pilot-guide.md) contains target preparation, the reviewed one-file scope, exact mandatory node and gate commands, recovery, GUI launch, and the approval pause before any inference. No real pilot, inference, cloud execution or milestone acceptance occurred.

## Review checks

- Fresh locked Windows CPython 3.12.13 with dev, core and GUI extras passed the complete suite with **323 passed and 5 skipped** in 484.95 seconds. The five skipped Docker cases include the containment fixture that passed separately and four toolchain cases pending provisioning.
- The fresh locked dev-only suite passed with **46 passed and 24 skipped** in 11.73 seconds.
- Locked Windows focused verifier and GUI checks passed with 26 tests and 5 optional Docker cases skipped. The Docker containment and same-UID descriptor denial checks passed separately with the approved existing image.
- Ruff, portable plan validation, installed GUI help, offscreen visible-window smoke and Git protected-path checks passed.
