#!/usr/bin/env python3
"""CBETAfetch JSON CLI entry point for AI agents: python cbeta_cli.py list-tools"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
