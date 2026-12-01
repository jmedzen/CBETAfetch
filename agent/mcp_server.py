"""
CBETAfetch 2.0 - MCP (Model Context Protocol) Server
====================================================

Exposes every CBETAfetch feature in ``agent.tools.TOOLS`` as an MCP tool, so
Claude Code, Claude Desktop and other MCP-capable agents can call them.

Run (stdio transport, the default for local agents)::

    python mcp_server.py
    python mcp_server.py --transport streamable-http --port 10068

Works with the ``mcp`` Python SDK 2.x (``MCPServer``) and 1.x (``FastMCP``).
"""

import argparse
import functools
import os
import sys
from typing import Any, Callable

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore

from mcp.types import ToolAnnotations

from agent.tools import TOOLS, ToolInputError, ToolSpec

SERVER_NAME = "cbetafetch"

INSTRUCTIONS = """\
CBETAfetch downloads and organises Chinese Buddhist scriptures from CBETA (DILA).

Typical flow:
1. list_presets / parse_sutra_ids to pick sutra IDs (e.g. T1585, T0235, JB234, ranges like T1500-T1505).
2. run_pipeline(id_list=...) downloads, merges volumes and produces Markdown with H2 headings in one call.
   Finer-grained steps: download_sutras -> process_downloads -> convert_to_markdown / format_headings.
3. list_library_files / read_library_file to read the finished sutras.

Long-running tools return a job_id when background=true (the default). Follow it with
wait_for_job (repeat while status is "running") or get_job, and stop it with cancel_job.
download_complete_canon fetches the entire canon (hundreds of MB): only use it when asked.
Relative paths are resolved against the CBETAfetch home directory (see get_config).
"""


def _wrap(spec: ToolSpec) -> Callable[..., Any]:
    """Turn any exception into a ToolError so the agent sees a readable message."""

    @functools.wraps(spec.fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return spec.fn(*args, **kwargs)
        except ToolError:
            raise
        except ToolInputError as e:
            raise ToolError(str(e)) from e
        except Exception as e:  # noqa: BLE001 - surfaced to the agent as a tool error
            raise ToolError(f"{type(e).__name__}: {e}") from e

    return wrapper


def _title(name: str) -> str:
    return name.replace("_", " ").capitalize()


def build_server(**kwargs: Any) -> Any:
    server = _Server(SERVER_NAME, instructions=INSTRUCTIONS, **kwargs)
    for spec in TOOLS.values():
        server.add_tool(
            _wrap(spec),
            name=spec.name,
            title=_title(spec.name),
            description=(spec.fn.__doc__ or "").strip(),
            annotations=ToolAnnotations(
                title=_title(spec.name),
                readOnlyHint=spec.read_only,
                destructiveHint=spec.destructive,
                idempotentHint=spec.read_only,
                openWorldHint=spec.open_world,
            ),
        )
    return server


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="CBETAfetch MCP server for AI agents")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="Host for HTTP transports")
    parser.add_argument("--port", type=int, default=10068, help="Port for HTTP transports")
    parser.add_argument("--home", default=None, help="CBETAfetch home directory (overrides $CBETAFETCH_HOME)")
    args = parser.parse_args(argv)

    if args.home:
        os.environ["CBETAFETCH_HOME"] = os.path.abspath(os.path.expanduser(args.home))

    server = build_server()
    if args.transport == "stdio":
        server.run("stdio")
    else:
        try:
            server.run(args.transport, host=args.host, port=args.port)
        except TypeError:  # mcp 1.x takes host/port on the constructor
            server = build_server(host=args.host, port=args.port)
            server.run(args.transport)


if __name__ == "__main__":
    sys.exit(main())
