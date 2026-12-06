# Architect integration — feasibility research, 2026-12-06

## Architecture contract
Architect is separate from coding worker. Text chat provider supports model discovery, streaming, cancel, health, usage, context manifest and structured Proposal. Proposals contain base revision/commit, rationale, task graph operations and risk; validate and display diff before human approval. Model has no repository write access. Context pack: approved objective, project instructions, selected files and relevant excerpts, DAG revision, Git SHA/status, accepted reports, current gate failures and budget. Preview/redact before external transfer. Avoid feeding full repo by default. Persist chat and decisions in AF local storage, not provider history; do not assume memory from this ChatGPT conversation transfers. Manual bridge: export Markdown/JSON context bundle and import proposal after validation, works with current ChatGPT UI and subscription subject to limits.

## Provider options (not implemented)
1. Ollama native chat on loopback: discover installed models, no marginal hosted model fee; local compute/electricity not zero. Test JSON proposal reliability and context limits. User selects model; qwen3.6:35b and qwen3.5:9b are examples, not mandatory.
2. Codex signed in with ChatGPT: use official CLI noninteractive workflow / SDK / app-server, read-only mode for architecture. Plan allowance applies; may exhaust shared allowance, no automatic credits or API fallback. This is not the same ChatGPT conversation. Probe current version and supported flags; don't assume a particular model or CLI auth state. For coding use approved repo-scoped workspace and sandbox.
3. Official Sign in with ChatGPT: OpenAI published a local/open-source integration guide on Sep 28, 2026. Eligible local personal projects can request plan usage, discover permitted models and call public Responses API via official OAuth. Separate consent for plan use; no ChatGPT history or memory access. Use official devkit and terms, investigate supported Python path or small Node sidecar (official TypeScript SDK); avoid private endpoints and copied tokens. AF07 spike: browser OAuth/PKCE using documented implementation, encrypted OS-backed credential storage, model discovery, one nonempty response on selected profile, account usage confirmation, revoke/logout, cancellation and limit handling. No API key fallback; explicitly verify own account eligibility and supported models. If plan limit reached, pause, offer local or manual mode; purchased credits only after separate authorization. Do not equate signed-in Codex or OAuth model with this exact ChatGPT session. Existing architecture chat can continue via context bridge.
4. OpenAI API key: optional Responses API, separately billed; default disabled, secret in OS vault, explicit opt-in and spend limits, max output and context budget, actual usage telemetry. Never use key as silent fallback. Use only user-approved model from available catalog. Direct API does not include this ChatGPT chat history.

## Example API costs (USD, standard short context, no cache/tools/tax)
GPT-6.2 Sol: $2 per 1M input, $10 per 1M output, including billable reasoning output. For >272k input per request, input rate doubles and output rate is 1.5x for whole request; verify current pricing before use. Cost = input_tokens*2/1e6 + output_tokens*10/1e6. Illustrative scenarios only, not forecasts:

| Request | Input | Output | USD/request | 100 requests |
|---|---:|---:|---:|---:|
| Small task refinement | 10,000 | 2,000 | 0.04 | 4.00 |
| Typical architecture | 40,000 | 5,000 | 0.13 | 13.00 |
| Large decomposition | 100,000 | 10,000 | 0.30 | 30.00 |

Repeated context is billed again unless caching applies; cache pricing separate. Real reasoning usage varies. Enforce budget using conservative reservation before call plus actual reconciliation, stop if usage unknown under hard budget. API not required for AF00–AF04.

## Official sources (checked 2026-12-06)
- https://developers.openai.com/cookbook/articles/sign-in-with-chatgpt — local app OAuth, plan usage, model discovery, example devkit.
- https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites — eligibility, shared allowance, opt-in and controls, no memory access.
- https://help.openai.com/en/articles/20001275-chatgpt-work-and-codex — signed-in Codex vs API billing.
- https://developers.openai.com/blog/codex-as-a-platform — exec, SDK, app-server.
- https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform — separate billing.
- https://developers.openai.com/api/docs/models/gpt-6.2-sol — rate snapshot.
- https://opencode.ai/docs/cli/commands and https://opencode.ai/docs/permissions — CLI and permissions; probe installed version.

Research only: no OAuth login, paid call, or live CLI invocation performed here. User's local environment and eligibility must be verified by AF07.
