#!/usr/bin/env python3
"""CBETAfetch MCP server entry point: python mcp_server.py [--transport stdio|streamable-http|sse]"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent.mcp_server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
