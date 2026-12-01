# CBETAfetch for AI agents

Every CBETAfetch feature is callable by an agent. Pick one interface:

- **MCP server**: `python mcp_server.py` (stdio). Claude Code picks it up from `.mcp.json`.
- **JSON CLI**: `python cbeta_cli.py list-tools` prints every tool with its JSON input schema;
  `python cbeta_cli.py <tool> --<param> ...` or `--args '<json>'` runs one and prints a JSON envelope
  (`{"ok": true, "result": ...}`). Exit codes: 0 ok, 1 operation failed, 2 bad arguments.

Typical flow: `list_presets` or `parse_sutra_ids` → `run_pipeline(id_list=...)` →
`list_library_files` → `read_library_file`. Long-running MCP tools return a `job_id`
(follow with `wait_for_job`, stop with `cancel_job`). `download_complete_canon` fetches the
whole canon (hundreds of MB); only run it when asked.

Relative paths resolve against `$CBETAFETCH_HOME` (default: this repository).

## Adding a feature

Put the logic in `core/operations.py` (shared with the Web API), then register an agent tool in
`agent/tools.py` with `@tool(..., rest=("METHOD /api/path",))`, typed parameters and
`Annotated[..., Field(description=...)]`. The MCP server and CLI pick it up automatically, and
`tests/test_agent_tools.py` fails if any REST endpoint has no matching tool.

Run tests with `./.venv/bin/pytest tests`.
