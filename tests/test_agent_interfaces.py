"""
Tests for the agent-facing interfaces: the MCP server (agent/mcp_server.py)
and the non-interactive JSON CLI (agent/cli.py / cbeta_cli.py).
"""

import asyncio
import contextlib
import json
import os
import subprocess
import sys

import pytest

from agent import cli, tools
from agent.tools import TOOLS

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

mcp = pytest.importorskip("mcp")


@pytest.fixture
def home(temp_dir, monkeypatch):
    monkeypatch.setenv("CBETAFETCH_HOME", temp_dir)
    tools.JOBS = tools.JobEngine()
    tools._preset_manager = None
    os.makedirs(os.path.join(temp_dir, "complete"), exist_ok=True)
    return temp_dir


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

@contextlib.asynccontextmanager
async def _connect(target):
    """Open an MCP client session on an in-process server or StdioServerParameters (mcp 1.x and 2.x)."""
    try:  # mcp >= 2
        from mcp import Client
    except ImportError:  # mcp 1.x
        from mcp import ClientSession, StdioServerParameters
        if isinstance(target, StdioServerParameters):
            from mcp.client.stdio import stdio_client
            async with stdio_client(target) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session
        else:
            from mcp.shared.memory import create_connected_server_and_client_session
            async with create_connected_server_and_client_session(target._mcp_server) as session:
                yield session
        return
    async with Client(target) as client:
        yield client


def _mcp_session(fn):
    from agent.mcp_server import build_server

    async def runner():
        async with _connect(build_server()) as client:
            return await fn(client)

    return asyncio.run(runner())


def _attr(obj, *names):
    for n in names:  # mcp 2.x uses snake_case, 1.x camelCase
        if hasattr(obj, n):
            return getattr(obj, n)
    raise AttributeError(names)


def test_mcp_lists_every_tool_with_schema_and_annotations(home):
    async def go(client):
        return (await client.list_tools()).tools

    listed = {t.name: t for t in _mcp_session(go)}
    assert set(listed) == set(TOOLS)
    for name, spec in TOOLS.items():
        t = listed[name]
        assert t.description
        schema = _attr(t, "input_schema", "inputSchema")
        assert schema["type"] == "object"
        assert _attr(t.annotations, "read_only_hint", "readOnlyHint") == spec.read_only
        assert _attr(t.annotations, "destructive_hint", "destructiveHint") == spec.destructive
    pipeline = _attr(listed["run_pipeline"], "input_schema", "inputSchema")
    assert pipeline["required"] == ["id_list"]
    assert "epub" in pipeline["properties"]["formats"]["items"]["enum"]


def test_mcp_call_tool_success_and_errors(home):
    async def go(client):
        ok = await client.call_tool("parse_sutra_ids", {"id_list": "T1585, T1500-T1501"})
        missing = await client.call_tool("get_preset", {"preset_id": "does-not-exist"})
        bad_ids = await client.call_tool("run_pipeline", {"id_list": "   "})
        bad_type = await client.call_tool("read_library_file", {"filename": "x.md", "max_chars": "lots"})
        return ok, missing, bad_ids, bad_type

    ok, missing, bad_ids, bad_type = _mcp_session(go)
    assert not _attr(ok, "is_error", "isError")
    assert json.loads(ok.content[0].text)["ids"] == ["T1585", "T1500", "T1501"]
    assert _attr(missing, "is_error", "isError")
    assert "Preset not found: does-not-exist" in missing.content[0].text
    assert _attr(bad_ids, "is_error", "isError")
    assert "No valid CBETA sutra IDs" in bad_ids.content[0].text
    assert _attr(bad_type, "is_error", "isError")


def test_mcp_background_job_roundtrip(home):
    from unittest.mock import patch
    from core.downloader import BatchSummary

    async def go(client):
        started = json.loads((await client.call_tool("download_sutras", {"id_list": "T1585"})).content[0].text)
        waited = json.loads((await client.call_tool("wait_for_job", {"job_id": started["job_id"], "timeout_s": 10})).content[0].text)
        return started, waited

    with patch("core.downloader.SutraDownloader.download_from_ids", return_value=BatchSummary(total=1, succeeded=1)):
        started, waited = _mcp_session(go)
    assert started["status"] == "started"
    assert waited["status"] == "completed" and waited["result"]["succeeded"] == 1


def test_mcp_server_stdio_subprocess(home):
    """Launch `python mcp_server.py` exactly as an MCP client would and handshake over stdio."""
    from mcp import StdioServerParameters

    params = StdioServerParameters(
        command=sys.executable,
        args=[os.path.join(BASE_DIR, "mcp_server.py"), "--home", home],
        cwd="/",
    )

    async def runner():
        async with _connect(params) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            cfg = json.loads((await client.call_tool("get_config", {})).content[0].text)
            return names, cfg

    names, cfg = asyncio.run(asyncio.wait_for(runner(), timeout=60))
    assert "run_pipeline" in names
    assert cfg["home_dir"] == os.path.abspath(home)


# ---------------------------------------------------------------------------
# JSON CLI
# ---------------------------------------------------------------------------

def _run_cli(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, json.loads(out.out), out.err


def test_cli_list_tools(capsys, home):
    code, payload, _ = _run_cli(capsys, "list-tools", "--compact")
    assert code == 0 and payload["ok"]
    names = {t["name"] for t in payload["result"]}
    assert names == set(TOOLS) - cli.CLI_EXCLUDED
    pipeline = next(t for t in payload["result"] if t["name"] == "run_pipeline")
    assert "background" not in pipeline["input_schema"]["properties"]
    assert pipeline["long_running"] and pipeline["network"]


def test_cli_flags_json_args_and_errors(capsys, home):
    code, payload, _ = _run_cli(capsys, "build_download_urls", "--id-list", "T1585", "--formats", "txt", "pdf")
    assert code == 0
    assert set(payload["result"]["urls"]["T1585"]) == {"txt", "pdf"}

    code, payload, _ = _run_cli(capsys, "save_preset", "--args", json.dumps({"preset_id": "p1", "title": "T", "default_ids": "T0235"}))
    assert code == 0 and payload["result"]["preset"]["id"] == "p1"

    # flags override --args
    code, payload, _ = _run_cli(capsys, "get_preset", "--args", '{"preset_id": "nope"}', "--preset-id", "p1")
    assert code == 0 and payload["result"]["title"] == "T"

    code, payload, _ = _run_cli(capsys, "get_preset", "--preset-id", "nope")
    assert code == 2 and not payload["ok"] and "Preset not found" in payload["error"]

    code, payload, _ = _run_cli(capsys, "get_preset")
    assert code == 2 and "Invalid arguments" in payload["error"]

    code, payload, _ = _run_cli(capsys, "get_preset", "--args", "{oops")
    assert code == 2 and "not valid JSON" in payload["error"]

    code, payload, _ = _run_cli(capsys, "get_preset", "--args", "[1]")
    assert code == 2 and "JSON object" in payload["error"]

    code, payload, _ = _run_cli(capsys, "no_such_tool")
    assert code == 2 and "invalid choice" in payload["error"]

    code, payload, _ = _run_cli(capsys, "build_download_urls", "--id-list", "T1", "--formats", "exe")
    assert code == 2 and not payload["ok"]


def test_cli_runs_long_jobs_synchronously_and_streams_logs(capsys, home):
    src = os.path.join(home, "complete", "T0001.txt")
    with open(src, "w", encoding="utf-8") as f:
        f.write("# header\n長阿含經卷第一\n內文\n長阿含經卷第二\n內文\n")

    code, payload, err = _run_cli(capsys, "convert_to_markdown", "--no-remove-source")
    assert code == 0, payload
    assert payload["result"]["status"] == "completed"
    assert payload["result"]["result"]["converted"] == 1
    assert "Markdown conversion completed" in err
    assert os.path.exists(src)  # --no-remove-source honoured

    code, payload, err = _run_cli(capsys, "--quiet", "format_headings")
    assert code == 0 and err == ""


def test_cli_failed_job_exit_code(capsys, home):
    from unittest.mock import patch
    with patch("core.downloader.SutraDownloader.download_from_ids", side_effect=RuntimeError("network down")):
        code, payload, _ = _run_cli(capsys, "download_sutras", "--id-list", "T1585")
    assert code == 1 and not payload["ok"] and "network down" in payload["error"]


def test_cli_entry_script_subprocess(home):
    res = subprocess.run(
        [sys.executable, os.path.join(BASE_DIR, "cbeta_cli.py"), "--home", home, "parse_sutra_ids", "--id-list", "T1585"],
        capture_output=True, text=True, cwd="/",
    )
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["result"]["ids"] == ["T1585"]
