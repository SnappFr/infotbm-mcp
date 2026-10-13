# Codex instructions

## Shared project guidance

Read [CLAUDE.md](CLAUDE.md) before working in this repository. It is the
canonical project guide for all coding agents, including Codex. Apply its
instructions even where the introduction names Claude Code. Keep shared
project rules there; this file contains only navigation and Codex adaptations.

If a guide uses `@` imports, read those files explicitly: Codex does not expand
Claude's import syntax. Resolve each import relative to its containing file,
expanding `~` when present.

Use these sections of the shared guide:

- [Commands](CLAUDE.md#commands): `uv`, lint, offline tests and optional
  PostgreSQL/MySQL checks.
- [Architecture](CLAUDE.md#architecture): FastMCP tools, source adapters,
  SQLAlchemy Core, lazy GTFS refresh and trip planning.
- [Traps](CLAUDE.md#traps): service days, DST, upstream identifiers, source
  quality, credentials and the stdio protocol.
- [Conventions](CLAUDE.md#conventions): Python, docstrings and formatting.
- [Versioning and releases](CLAUDE.md#versioning-and-releases): tag-derived
  versions, public API compatibility and container publishing.

## Codex adaptations

- Use Codex's available tools and skills for Claude tool names or slash
  commands. Claude hooks, RTK rewriting and OMC execution modes are not
  assumed to be active in Codex.
- Use the direct local terminal and SSH for shell work, network diagnostics
  and remote operations, rather than Desktop Commander.
- Delegate only substantial, independent work that benefits from parallel
  execution, subject to the active Codex runtime rules. Do not delegate only
  to verify your own work. Report the model and reasoning effort when
  delegating.
- In the Codex app, use managed worktree tools and their returned paths.
  Preserve applicable shared approval and checkout-lock requirements.
- Follow Codex sandbox and approval rules. Claude filesystem grants and hook
  permissions do not grant Codex access. If dependency installation or a
  database check is blocked, report the limitation and any skipped checks;
  keep the project's tests offline.
- Use Codex's memory mechanism instead of Claude's `<remember>` tags. Update
  persistent memory only when the user explicitly requests it.
