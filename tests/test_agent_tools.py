"""
Tests for the AI-agent tool layer (agent/tools.py): feature parity with the REST API,
tool metadata quality, and end-to-end behaviour of each tool.
"""

import inspect
import os
import typing
import zipfile
from unittest.mock import MagicMock, patch

import pytest
from pydantic.fields import FieldInfo

from agent import tools
from agent.tools import TOOLS, ToolInputError
from core.downloader import BatchSummary
from server import routes

# Routes that are UI plumbing rather than features an agent should call.
NON_FEATURE_ROUTES = {"GET /", "GET /logs", "GET /api/logs/stream"}


def _router_endpoints():
    eps = set()
    for r in routes.router.routes:
        for m in r.methods:
            if m in ("HEAD", "OPTIONS"):
                continue
            eps.add(f"{m} {r.path}")
    return eps


@pytest.fixture
def home(temp_dir, monkeypatch):
    monkeypatch.setenv("CBETAFETCH_HOME", temp_dir)
    tools.JOBS = tools.JobEngine()
    tools._preset_manager = None
    os.makedirs(os.path.join(temp_dir, "complete"), exist_ok=True)
    return temp_dir


# ---------------------------------------------------------------------------
# Parity & metadata
# ---------------------------------------------------------------------------

def test_every_rest_feature_has_an_agent_tool():
    covered = {ep for spec in TOOLS.values() for ep in spec.rest_endpoints}
    missing = _router_endpoints() - NON_FEATURE_ROUTES - covered
    assert not missing, f"REST endpoints without an agent tool: {sorted(missing)}"


def test_tool_rest_mappings_point_at_real_routes():
    real = _router_endpoints()
    for spec in TOOLS.values():
        for ep in spec.rest_endpoints:
            assert ep in real, f"{spec.name} maps to unknown endpoint {ep}"


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_tool_is_documented(name):
    spec = TOOLS[name]
    assert (spec.fn.__doc__ or "").strip(), f"{name} needs a docstring"
    hints = typing.get_type_hints(spec.fn, include_extras=True)
    for pname in inspect.signature(spec.fn).parameters:
        ann = hints[pname]
        assert typing.get_origin(ann) is typing.Annotated, f"{name}.{pname} needs Annotated[..., Field(description=...)]"
        fields = [e for e in typing.get_args(ann)[1:] if isinstance(e, FieldInfo)]
        assert fields and fields[0].description, f"{name}.{pname} needs a description"


def test_long_running_tools_accept_background():
    for spec in TOOLS.values():
        params = inspect.signature(spec.fn).parameters
        assert ("background" in params) == spec.long_running, spec.name


# ---------------------------------------------------------------------------
# Pure tools
# ---------------------------------------------------------------------------

def test_get_config_uses_home(home):
    cfg = tools.get_config()
    assert cfg["home_dir"] == os.path.abspath(home)
    assert cfg["default_complete_dir"] == os.path.join(os.path.abspath(home), "complete")
    assert "txt" in cfg["supported_formats"]


def test_resolve_path(home):
    assert tools.resolve_path("x", "d") == os.path.join(os.path.abspath(home), "x")
    assert tools.resolve_path(None, "d") == os.path.join(os.path.abspath(home), "d")
    assert tools.resolve_path("/abs/p", "d") == "/abs/p"


def test_parse_sutra_ids():
    res = tools.parse_sutra_ids("T1585, T1500-T1502\nJB234")
    assert res["ids"] == ["T1585", "T1500", "T1501", "T1502", "JB234"]
    assert res["canons"]["JB234"] == "JB"


def test_build_download_urls():
    res = tools.build_download_urls("T1585", formats=["txt", "epub"])
    assert res["urls"]["T1585"]["txt"].endswith("/text/T1585.txt.zip")
    assert res["urls"]["T1585"]["epub"].endswith("/epub/T/T1585.epub")
    with pytest.raises(ToolInputError):
        tools.build_download_urls("")


def test_text_tools():
    text = "# CBETA header\n成唯識論卷第一\n內文\n成唯識論卷第二\n內文"
    md = tools.convert_text_to_markdown(text)["content"]
    assert md.startswith("// CBETA header")
    assert "## 成唯識論卷第一" in md
    plain = tools.convert_text_to_markdown(text, auto_heading=False)["content"]
    assert "## " not in plain
    res = tools.format_headings_text("成唯識論卷第一\n內文\n成唯識論卷第二\n內文")
    assert res["modified"] is True and "## 成唯識論卷第二" in res["content"]


def test_self_test_tool(home):
    report = tools.run_self_test()
    assert report["total_tests"] >= 10


def test_check_remote_updates_tool(home):
    with patch("agent.tools.get_all_remote_updates", return_value={"zip_pack": {}, "git_repo": {}}) as m:
        assert tools.check_remote_updates() == {"zip_pack": {}, "git_repo": {}}
        assert m.call_args.kwargs["local_xml_dir"] == os.path.join(os.path.abspath(home), "downloads-xml")


# ---------------------------------------------------------------------------
# Presets & library
# ---------------------------------------------------------------------------

def test_preset_crud(home):
    ids = [p["id"] for p in tools.list_presets()]
    assert "weishi" in ids
    assert tools.get_preset("weishi")["default_ids"]

    saved = tools.save_preset("my-set", "My set", "T1585, T0235")
    assert saved["preset"]["default_ids"] == "T1585\nT0235"
    assert tools.get_preset("my-set")["title"] == "My set"

    assert tools.delete_preset("my-set")["status"] == "deleted"
    with pytest.raises(ToolInputError):
        tools.get_preset("my-set")
    with pytest.raises(ToolInputError):
        tools.delete_preset("my-set")

    tools.delete_preset("weishi")
    reset = tools.reset_presets()
    assert any(p["id"] == "weishi" for p in reset["presets"])


def test_library_list_and_chunked_read(home):
    path = os.path.join(home, "complete", "T1585《成唯識論》.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("一二三四五六七八九十")
    with open(os.path.join(home, "complete", "T1.pdf"), "wb") as f:
        f.write(b"%PDF")

    files = tools.list_library_files()
    assert {f["filename"] for f in files} == {"T1585《成唯識論》.md", "T1.pdf"}

    part = tools.read_library_file("T1585《成唯識論》.md", max_chars=4)
    assert part["content"] == "一二三四" and part["truncated"] and part["next_offset"] == 4
    rest = tools.read_library_file("T1585《成唯識論》.md", offset=4, max_chars=0)
    assert rest["content"] == "五六七八九十" and not rest["truncated"] and rest["next_offset"] is None

    pdf = tools.read_library_file("T1.pdf")
    assert pdf["is_binary"] and pdf["content"] is None and os.path.isfile(pdf["path"])

    with pytest.raises(ToolInputError):
        tools.read_library_file("missing.md")
    with pytest.raises(ToolInputError):
        tools.read_library_file("..")
    # Path traversal is reduced to a basename inside the library
    with pytest.raises(ToolInputError):
        tools.read_library_file("../../etc/passwd")


# ---------------------------------------------------------------------------
# Long-running jobs
# ---------------------------------------------------------------------------

def _make_txt_zip(dest_dir):
    os.makedirs(dest_dir, exist_ok=True)
    zpath = os.path.join(dest_dir, "T1585.txt.zip")
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr("T1585/T1585_001.txt", "# No. 1585 成唯識論\n成唯識論卷第一\n第一卷內文\n")
        z.writestr("T1585/T1585_002.txt", "# No. 1585 成唯識論\n成唯識論卷第二\n第二卷內文\n")
    return zpath


def test_process_then_convert_then_format_sync(home):
    _make_txt_zip(os.path.join(home, "downloads"))

    res = tools.process_downloads(background=False)
    assert res["status"] == "completed", res
    assert res["result"]["count"] == 1
    assert any("Processed 1 scripture" in line for line in res["logs_tail"])

    conv = tools.convert_to_markdown(background=False)
    assert conv["status"] == "completed" and conv["result"]["converted"] == 1
    md = [f for f in tools.list_library_files() if f["type"] == "markdown"]
    assert len(md) == 1
    content = tools.read_library_file(md[0]["filename"])["content"]
    assert "## 成唯識論卷第二" in content

    fmt = tools.format_headings(background=False)
    assert fmt["status"] == "completed" and "modified" in fmt["result"]


def test_missing_dirs_are_input_errors(home):
    with pytest.raises(ToolInputError):
        tools.process_downloads(project_dir="nope", background=False)
    with pytest.raises(ToolInputError):
        tools.convert_to_markdown(target_dir="nope", background=False)
    with pytest.raises(ToolInputError):
        tools.format_headings(target="nope", background=False)
    with pytest.raises(ToolInputError):
        tools.convert_xml_to_obsidian(xml_dir="nope", background=False)
    with pytest.raises(ToolInputError):
        tools.download_sutras(id_list="", background=False)


def test_download_background_and_job_tools(home):
    with patch("core.downloader.SutraDownloader.download_from_ids", return_value=BatchSummary(total=2, succeeded=2)) as m:
        started = tools.download_sutras(
            "T1585,T0235", formats=["txt", "epub"],
            base_url="https://mirror.example/stable/download/text/", background=True,
        )
        assert started["status"] == "started"
        job_id = started["job_id"]
        done = tools.wait_for_job(job_id, timeout_s=10)
    assert done["timed_out"] is False
    assert done["status"] == "completed"
    assert done["result"]["succeeded"] == 2
    assert m.call_args.kwargs["ids"] == ["T1585", "T0235"]
    assert m.call_args.kwargs["formats"] == ["txt", "epub"]
    assert m.call_args.kwargs["base_url"] == "https://mirror.example/stable/download/"
    assert "_finished" not in done["metadata"]

    assert tools.get_job(job_id, log_tail=0)["logs_tail"] == []
    assert tools.list_jobs()[0]["job_id"] == job_id
    assert tools.get_status()["status"] == "ready"
    assert tools.cancel_job(job_id)["status"] == "cancelled"
    with pytest.raises(ToolInputError):
        tools.get_job("nope")
    with pytest.raises(ToolInputError):
        tools.wait_for_job("nope")
    with pytest.raises(ToolInputError):
        tools.cancel_job("nope")


def test_wait_for_job_timeout_and_cancel(home):
    import threading
    release = threading.Event()

    def slow(*args, **kwargs):
        release.wait(5)
        return BatchSummary(total=1, succeeded=1)

    with patch("core.downloader.SutraDownloader.download_from_ids", side_effect=slow):
        job_id = tools.download_sutras("T1585")["job_id"]
        res = tools.wait_for_job(job_id, timeout_s=0.2)
        assert res["timed_out"] is True and res["status"] == "running"
        assert tools.get_status()["status"] == "busy"
        tools.cancel_job(job_id)
        release.set()
        final = tools.wait_for_job(job_id, timeout_s=5)
    assert final["timed_out"] is False
    assert final["status"] == "cancelled"
    assert final["result"]["cancelled"] is True


def test_failed_job_reports_error(home):
    with patch("core.downloader.SutraDownloader.download_from_ids", side_effect=RuntimeError("boom")):
        res = tools.download_sutras("T1585", background=False)
    assert res["status"] == "failed"
    assert "boom" in res["error"]


def test_run_pipeline_sync(home):
    def fake_download(self, ids, formats=None, **kwargs):
        _make_txt_zip(self.download_dir)
        return BatchSummary(total=1, succeeded=1)

    with patch("core.downloader.SutraDownloader.download_from_ids", fake_download):
        res = tools.run_pipeline("T1585", background=False)
    assert res["status"] == "completed", res
    assert res["progress_percent"] == 100.0
    assert res["result"]["markdown_converted"] == 1
    assert any(f["type"] == "markdown" for f in tools.list_library_files())


def test_run_pipeline_ebook_formats(home):
    with patch("core.downloader.SutraDownloader.download_from_ids", return_value=BatchSummary(total=1, succeeded=1)), \
            patch("core.processor.organize_downloaded_artifacts", return_value=["T1585.pdf"]):
        res = tools.run_pipeline("T1585", formats=["pdf"], background=False)
    assert res["status"] == "completed"
    assert res["result"]["artifacts"] == ["T1585.pdf"]
    assert res["result"]["merged_files"] == []


def test_xml_tools(home):
    ok = MagicMock(success=True, action="clone", message="ok", commit_hash="abc1234")
    with patch("core.xml_repo.clone_or_update_xml_repo", return_value=ok) as m:
        res = tools.sync_xml_repo(branch="main", background=False)
        assert res["result"]["commit_hash"] == "abc1234"
        assert m.call_args.kwargs["branch"] == "main"
        assert m.call_args.kwargs["target_dir"] == os.path.join(os.path.abspath(home), "downloads-xml")

        res = tools.download_complete_canon(edition="xml", background=False)
        assert res["job_type"] == "xml_sync" and res["result"]["success"]

    info = tools.get_xml_repo_info()
    assert info["exists"] is False

    os.makedirs(os.path.join(home, "downloads-xml"))
    with patch("core.xml_to_obsidian.convert_xml_directory_to_obsidian", return_value=3):
        res = tools.convert_xml_to_obsidian(include_page_marks=True, background=False)
    assert res["result"]["converted"] == 3


def test_download_complete_canon_txt(home):
    from core.downloader import DownloadResult
    fake = DownloadResult(url="u", filename="cbeta-text.zip", filepath="/tmp/x.zip", success=True)
    with patch("core.downloader.SutraDownloader.download_file", return_value=fake), \
            patch("core.processor.process_cbeta_text_pack", return_value=["a.md", "b.md"]) as proc:
        res = tools.download_complete_canon(edition="txt", convert_md=False, background=False)
    assert res["status"] == "completed"
    assert res["result"]["count"] == 2
    assert proc.call_args.kwargs["convert_md"] is False

    failed = DownloadResult(url="u", filename="", success=False, error="404")
    with patch("core.downloader.SutraDownloader.download_file", return_value=failed):
        res = tools.download_complete_canon(background=False)
    assert res["result"]["success"] is False and res["result"]["error"] == "404"
