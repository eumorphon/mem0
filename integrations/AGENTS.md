# Retained coding-agent integrations

| Directory | Runtime | Build/check/test |
| --- | --- | --- |
| `agent-plugin-core/` | Shared Python and TypeScript | Python bundle builder, ruff/isort, pytest; pnpm typecheck/test |
| `mem0-agent-plugin/` | Portable Agent Plugins v1 | Generated Python core/skills, shared conformance |
| `claude-code-plugin/`, `cursor-plugin/`, `codex-plugin/`, `kimi-plugin/`, `antigravity-plugin/` | Native Python plugins | Generated core/skills, pytest adapter/runtime contracts |
| `opencode-plugin/` | `@eumorphon/opencode-plugin` | Bun install, type-check, test, build |
| `openclaw/` | `@eumorphon/openclaw-mem0` | pnpm install, exec tsc --noEmit, test, build |
| `pi-agent-plugin/` | `@eumorphon/pi-agent-plugin` | pnpm install, typecheck, test, build |
| `deepseek-plugin/` | `@eumorphon/deepseek-plugin` | pnpm install, typecheck, test, build |

Read `agent-plugin-core/README.md` for build/conformance details. Native manifests/adapters belong to each host directory; do not hand-edit generated `core/` or `skills/`. Sidekick belongs only to Claude Code. Change shared source and run `build/build.py <host> --kind native --sync` for all five native hosts and `build/build.py mem0-agent-plugin --kind portable --sync`.

TypeScript integrations import shared source at build time; published artifacts must contain it and must not import monorepo paths. Use ESM imports. Run a typecheck after TypeScript changes and verify packed package entry points. Use pnpm 10+ except OpenCode, which uses Bun. Do not introduce a framework or abstraction unrelated to existing patterns.

Remote OSS behavior lives in `agent-plugin-core/python/memory_core.py` and `agent-plugin-core/typescript/src/remote.ts`. Use Python stdlib HTTP and TypeScript built-in fetch. Preserve host isolation, capture, recall, CRUD, existing platform behavior, and OpenClaw embedded OSS mode. Preserve each integration's upstream precedence for existing configuration settings. New `MEM0_BASE_URL` implies remote OSS unless the backend is explicit. Preserve older OpenClaw `baseUrl` and DeepSeek `host` platform overrides.

OSS uses X-API-Key, flat metadata payload filters, and top-level entity IDs in each search. Fan out hosted nested namespace unions, merge/dedupe results, and post-filter exact scopes. Never make an unscoped list/reset/delete request. Lists are capped at 1000 per entity without paging; refuse scoped bulk deletion when capped or malformed. Confirm Python project/personal extraction separately and preserve queued evidence on failure.

Remote telemetry must stop before account/email/anonymous-ID resolution, without modifying process-global telemetry environment settings. Hosted-only categories/events/entities must return clear capability errors when explicitly requested; automatic hosted category hints are omitted remotely.

For hosted surface attribution, X-Mem0-Source and X-Application are set-once; X-Mem0-Client is append-only. Retain existing host attribution. No secrets or request content in remote errors. Public behavior changes need matching docs in the same change.
