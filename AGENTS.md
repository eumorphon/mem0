# Integration-only Mem0 fork

This checkout retains only the integrations declared in `fork.json`. Read `integrations/AGENTS.md` before editing integrations, `docs/AGENTS.md` before editing docs, and `.github/AGENTS.md` before editing workflows.

- Never add an agent or model `Co-Authored-By:` commit trailer.
- Keep one fork commit above its upstream base. Do not commit until the coordinating maintainer has reviewed the complete change.
- Follow existing code patterns and preserve platform/embedded behavior. Remote OSS uses Python stdlib HTTP and built-in TypeScript fetch only, with no SaaS fallback or telemetry.
- Native plugin `core/` and `skills/` are generated. Change shared source and regenerate all six bundles; never hand-edit generated runtime files.
- Use pnpm for TypeScript packages; use Bun for OpenCode. Use ESM imports, never TypeScript `require()`.
- Python: ruff line length 120, isort black profile, pytest. Run typechecks, tests, builds, and packed-artifact checks for affected TypeScript packages.
- Run required pre-commit hooks. Never commit API keys, credentials, `.env`, local `_bmad` tooling, `_bmad-output`, or generated `uv.lock`.
- Public behavior changes need matching docs. Keep `docs/docs.json` and `docs/llms.txt` aligned with retained `.mdx` pages.
- Workflow filenames for the four publishers are trusted identities. Changes need maintainer authorization; the approved integration-only fork spec authorizes the initial workflow implementation.
- Do not push remote refs or publish packages during implementation. Prepare executable automation and document external account setup instead.

Use `python scripts/fork.py prune --check` to verify retained boundaries and `python scripts/fork.py verify --install` to run complete offline verification. Replay conflicts must open or reuse a resolution PR on temporary branches. Promote the reviewed merge only after validation as one commit above the exact upstream revision. Stop on moved upstream tags, version mismatch, incomplete validation, or concurrent updates. Never rewrite an existing release tag.
