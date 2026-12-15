# AF05 development packages

Version 1 accepts a local directory with `manifest.toml`, `plan.json`, `gates.json`, `ARCHITECTURE.md`, `ACCEPTANCE.md`, one `tasks/<task-id>.md` per task, and optionally trusted `verification/*.py` inputs. These files are reviewed data. The runner recognizes no package hooks, network destinations, arbitrary commands or installation steps.

The manifest contains integer `schema_version = 1`, `package_id`, `name`, `version`, `repository` (the source repository directory name), `baseline` (full Git SHA-1 commit), `integration = "local-result-branch"`, and a `[files]` table of quoted relative paths and lowercase SHA-256 values. The hash table covers every member except the manifest. The session digest additionally covers the manifest bytes.

`plan.json` uses the portable AgentForge schema. Use a single linear chain of 1–24 required tasks. The first has an empty dependency list, and each later task names only its immediate predecessor. Give each task a unique ID, title, objective, acceptance criteria, exact writable paths, its corresponding specification path, and the gate declarations listed in the gate inventory. Give the worker access to existing dependencies through exact additional read paths.

`gates.json` has an object `tasks` keyed by task ID and a nonempty array `final`. Each task entry has optional `reads` and nonempty `gates`. A file gate has `id`, `kind: "file"`, `path`, and `text`. The latter represents exact UTF-8 bytes, including any explicit `\n`. Its portable declaration is `{"id":"NAME","type":"file"}`. The runner computes the predicate digest from those bytes. A command gate has `id`, `kind` of `pytest` or `ruff`, and exact `inputs` and `targets`. Its portable declaration uses `type: "command"` and `argv: ["pytest"]` or `["ruff"]`. For pytest, targets must be package-supplied trusted Python tests and `required_tests` must enumerate exact pytest node IDs. Do not supply conftest, package initializers, plugins or import roots. Tests must invoke candidate code through the reviewed subprocess contract. A final gate uses the same inventory shape and applies to the complete checkpoint.

Only visible, portable ASCII package paths are supported. The importer rejects links, reparse points, hard-linked files, path collisions, duplicate JSON and TOML keys, unlisted files and oversized packages. Limits are 96 files, 512 KiB total, 64 KiB per member and 2 KiB per required Markdown document. Use UTF-8 and LF so the required context stays byte-exact. The source import supports 512 non-executable regular Git blobs totaling at most 4 MiB. A package can write at most 24 distinct files, and session-generated files are capped at 32 KiB each so later coding and verifier projections remain bounded without enlarging the container limits.

AF06.1a permits an exact root `.gitattributes` with unique literal rules from the following set. The file stays protected and outside coding projections. Nested attributes, local `.git/info/attributes`, custom drivers, filters, encodings and other unreviewed rules fail closed. Use the repository owner's Windows session with Git ownership checks enabled. Import reads canonical source blobs and requires the scratch index to reproduce the original tree, even when a host checkout renders PowerShell files with CRLF.

```gitattributes
* text=auto
*.py text eol=lf
*.json text eol=lf
*.md text eol=lf
*.ps1 text eol=crlf
```

## Authoring for independent review

1. Ask the operator for the clean repository folder's name and exact source commit. Review the intended architecture with the operator and choose one cumulative implementation chain.
2. Write acceptance criteria that are specific to each task. Assign exact paths and list any predecessor source a worker must read. Add a final independent regression for behavior across tasks. Give each trusted subprocess test a deterministic node ID.
3. Keep test design separate from the worker implementation. Review all package verification source before authorizing a session. Include no credentials or private runtime artifacts. Record the expected result and local branch limitations in `ACCEPTANCE.md`.
4. Compute the manifest hashes from the finished files or use the package preparation command. Validate the package and review all material before approving the session. Any changed byte calls for a new preview and authorization.

The Python models `Manifest` and `GateInventory` expose JSON Schema through Pydantic. The portable plan schema remains the existing AgentForge format.

The complete [minimal file-gate example](../examples/af05/minimal/manifest.toml) and [five-task report pipeline](../examples/af05/report-pipeline/manifest.toml) include their exact manifest hashes. [PowerShell setup and authorization](AF05-operator.md)
