# Contributing to the integration fork

Read [AGENTS.md](AGENTS.md). This repository retains coding-agent integrations and tracks upstream through one replayable fork commit. SDK/server work belongs in [upstream Mem0](https://github.com/mem0ai/mem0).

Run `python integrations/agent-plugin-core/conformance/run.py --install --report .fork-artifacts/conformance.json`, `python -m pytest scripts/test_fork.py -q`, and `python scripts/fork.py prune --check`. Run ruff/isort and install/run the root pre-commit hooks. Use pnpm except for OpenCode, which uses Bun. Regenerate all six native/portable bundles after shared Python or skill-template changes.

Contributions must preserve legacy hosted/embedded behavior, remote scoping, credential redaction, and disabled remote telemetry. Include useful regression tests and matching documentation. Keep release tags immutable and never publish a version whose archive differs from an existing version. Do not commit credentials or local implementation tooling. Use Conventional Commits without agent attribution trailers.

Changes submitted to upstream must follow upstream's own accepted-issue, CLA, and contribution requirements.

Expected upstream conflicts are resolved in automated PRs between temporary `fork-sync/*` branches. Use GitHub's conflict editor or local Git, then merge into the PR's temporary base. A later sync validates and promotes the result as one fork commit; do not retarget the PR to main or rewrite release tags.
