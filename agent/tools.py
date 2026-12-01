"""
CBETAfetch 2.0 - AI Agent Tool Layer
====================================

The single source of truth for every feature an AI agent can call.

Each tool is a plain, typed Python function (parameter descriptions live in
``Annotated[..., Field(description=...)]``) that returns JSON-serializable data.
The same functions are exposed through:

- ``agent/mcp_server.py`` — a Model Context Protocol (MCP) server (``python mcp_server.py``)
- ``agent/cli.py``        — a non-interactive JSON CLI (``python cbeta_cli.py <tool> ...``)

Relative paths are resolved against the project home directory
(``$CBETAFETCH_HOME`` or the repository root), never against the caller's
working directory, so agents launched from anywhere land in the same folders
as the Web UI.

Long-running tools (downloads, merges, conversions, git sync, pipeline) run as
jobs. With ``background=True`` they return a ``job_id`` immediately; poll it
with ``get_job`` / ``wait_for_job`` and stop it with ``cancel_job``. With
``background=False`` they block until finished and return the job result.
"""

import os
import time
from dataclasses import dataclass
from typing import Annotated, Any, Callable, Dict, List, Literal, Optional

from pydantic import Field

from core import operations as ops
from core.converter import sanitize_txt_for_markdown
from core.diagnostics import SystemDiagnostics
from core.downloader import DEFAULT_BASE_URL, DEFAULT_TEXT_PACK_URL, build_download_url
from core.headings import format_headings_in_text
from core.id_parser import extract_canon, parse_id_list
from core.job_engine import JobEngine, JobInfo, JobStatus
from core.preset_manager import DEFAULT_BUDDHIST_PRESETS, PresetManager
from core.update_checker import get_all_remote_updates
from core.xml_repo import DEFAULT_XML_P5_REPO, get_xml_repo_status

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

Format = Literal["txt", "text-with-notes", "html", "epub", "mobi", "pdf", "docx", "odt", "docusky"]
TERMINAL_STATUSES = (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)


class ToolInputError(ValueError):
    """Raised when a tool is called with invalid arguments."""


# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------

JOBS = JobEngine()
_preset_manager: Optional[PresetManager] = None


def home_dir() -> str:
    return os.path.abspath(os.path.expanduser(os.environ.get("CBETAFETCH_HOME") or REPO_ROOT))


def resolve_path(path: Optional[str], default: str) -> str:
    """Resolve a user path against the project home directory."""
    p = os.path.expanduser(path or default)
    if not os.path.isabs(p):
        p = os.path.join(home_dir(), p)
    return os.path.normpath(p)


def presets() -> PresetManager:
    global _preset_manager
    storage = os.path.join(home_dir(), "data", "presets")
    if _preset_manager is None or _preset_manager.storage_dir != os.path.abspath(storage):
        _preset_manager = PresetManager(storage_dir=storage)
    return _preset_manager


def _parse_ids(id_list: str) -> List[str]:
    ids = parse_id_list(id_list or "")
    if not ids:
        raise ToolInputError(
            "No valid CBETA sutra IDs found. Use IDs like 'T1585', 'JB234' or ranges like 'T1500-T1505'."
        )
    return ids


def job_view(job: JobInfo, log_tail: int = 30) -> Dict[str, Any]:
    data = job.to_dict()
    meta = dict(data.get("metadata") or {})
    data["result"] = meta.pop("result", None)
    meta.pop("_finished", None)
    data["metadata"] = meta
    data["logs_tail"] = list(job.logs[-log_tail:]) if log_tail > 0 else []
    return data


def _is_finished(job: JobInfo) -> bool:
    # A cancelled job is flagged CANCELLED at once, so also wait for its worker to return.
    return bool(
        job.metadata.get("_finished")
        and job.status in TERMINAL_STATUSES
        and job.completed_at is not None
    )


def _wait(job: JobInfo, timeout_s: Optional[float]) -> bool:
    """Block until the job finishes. Returns False on timeout."""
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    while not _is_finished(job):
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _run_job(
    job_type: str,
    work: Callable[[JobInfo, Callable[[str], None]], Dict[str, Any]],
    metadata: Dict[str, Any],
    background: bool,
) -> Dict[str, Any]:
    def task(job: JobInfo, log: Callable[[str], None]) -> None:
        try:
            job.metadata["result"] = work(job, log)
        finally:
            job.metadata["_finished"] = True

    job = JOBS.submit_task(job_type, task, metadata=metadata)
    if background:
        return {
            "status": "started",
            "job_id": job.job_id,
            "job_type": job_type,
            "next": "Call wait_for_job or get_job with this job_id to follow progress; cancel_job to stop it.",
        }
    _wait(job, None)
    return job_view(job)


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------

@dataclass
class ToolSpec:
    fn: Callable[..., Any]
    name: str
    read_only: bool
    destructive: bool
    long_running: bool
    open_world: bool
    rest_endpoints: tuple


TOOLS: Dict[str, ToolSpec] = {}


def tool(
    read_only: bool = False,
    destructive: bool = False,
    long_running: bool = False,
    open_world: bool = False,
    rest: tuple = (),
):
    """Register a function as an agent tool."""

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        TOOLS[fn.__name__] = ToolSpec(
            fn=fn,
            name=fn.__name__,
            read_only=read_only,
            destructive=destructive,
            long_running=long_running,
            open_world=open_world,
            rest_endpoints=rest,
        )
        return fn

    return deco


Background = Annotated[
    bool,
    Field(description="True: start as a background job and return its job_id immediately. "
                      "False: block until the job finishes and return its result."),
]


# ---------------------------------------------------------------------------
# System & configuration
# ---------------------------------------------------------------------------

@tool(read_only=True, rest=("GET /api/config",))
def get_config() -> Dict[str, Any]:
    """Show where CBETAfetch reads and writes files (home, download, output, XML dirs) and the default DILA source URLs."""
    home = home_dir()
    return {
        "home_dir": home,
        "default_download_dir": os.path.join(home, "downloads"),
        "default_complete_dir": os.path.join(home, "complete"),
        "default_xml_dir": os.path.join(home, "downloads-xml"),
        "presets_dir": os.path.join(home, "data", "presets"),
        "default_base_url": DEFAULT_BASE_URL,
        "default_pack_url": DEFAULT_TEXT_PACK_URL,
        "default_xml_repo_url": DEFAULT_XML_P5_REPO,
        "supported_formats": list(Format.__args__),
    }


@tool(read_only=True, rest=("GET /api/status",))
def get_status() -> Dict[str, Any]:
    """Report whether a job is currently running in this agent session and how many jobs exist."""
    active = JOBS.get_active_job()
    return {
        "status": "busy" if active else "ready",
        "active_job": job_view(active, log_tail=10) if active else None,
        "total_jobs": len(JOBS.jobs),
    }


@tool(read_only=True, rest=("GET /api/system/self-test",))
def run_self_test() -> Dict[str, Any]:
    """Run the 13-point CBETAfetch self-diagnostic (environment, parsers, heading engine, git, DILA connectivity)."""
    return SystemDiagnostics.run_all_checks(base_dir=home_dir(), job_engine=JobEngine()).to_dict()


@tool(read_only=True, open_world=True, rest=("GET /api/remote/updates",))
def check_remote_updates(
    zip_url: Annotated[str, Field(description="URL of the CBETA full-text zip pack")] = DEFAULT_TEXT_PACK_URL,
    git_url: Annotated[str, Field(description="Git URL of the CBETA TEI P5 XML repository")] = DEFAULT_XML_P5_REPO,
    local_xml_dir: Annotated[Optional[str], Field(description="Local XML checkout to compare against")] = "downloads-xml",
) -> Dict[str, Any]:
    """Check when the remote CBETA text pack and XML repository were last updated (network call)."""
    return get_all_remote_updates(
        zip_url=zip_url, git_url=git_url, local_xml_dir=resolve_path(local_xml_dir, "downloads-xml")
    )


# ---------------------------------------------------------------------------
# Sutra IDs & text utilities (pure, no side effects)
# ---------------------------------------------------------------------------

@tool(read_only=True)
def parse_sutra_ids(
    id_list: Annotated[str, Field(description="IDs separated by newlines, commas or spaces; ranges like 'T1500-T1505' are expanded")],
) -> Dict[str, Any]:
    """Validate and expand a list of CBETA sutra IDs (e.g. 'T1585, T1500-T1503, JB234') without downloading anything."""
    ids = parse_id_list(id_list or "")
    return {"count": len(ids), "ids": ids, "canons": {i: extract_canon(i) for i in ids}}


@tool(read_only=True)
def build_download_urls(
    id_list: Annotated[str, Field(description="Sutra IDs or ranges, e.g. 'T1585, T1500-T1502'")],
    formats: Annotated[List[Format], Field(description="Formats to build URLs for")] = ["txt"],
    base_url: Annotated[Optional[str], Field(description="Optional mirror base URL ending in /download/")] = None,
) -> Dict[str, Any]:
    """Show the exact DILA download URLs CBETAfetch would fetch for the given IDs and formats."""
    ids = _parse_ids(id_list)
    urls = {i: {f: build_download_url(i, f, base_url=base_url) for f in formats} for i in ids}
    return {"count": len(ids), "urls": urls}


@tool(read_only=True)
def format_headings_text(
    content: Annotated[str, Field(description="Sutra text or Markdown to format")],
) -> Dict[str, Any]:
    """Apply CBETAfetch's H2 heading rules (卷/品/地, with 卷首卷尾 de-duplication) to a text string and return the result."""
    formatted, modified = format_headings_in_text(content)
    return {"modified": modified, "content": formatted}


@tool(read_only=True)
def convert_text_to_markdown(
    content: Annotated[str, Field(description="Plain CBETA text to convert")],
    auto_heading: Annotated[bool, Field(description="Also apply H2 卷/品/地 headings")] = True,
) -> Dict[str, Any]:
    """Convert a CBETA plain-text string to Markdown in memory ('#' comments become '//', optional H2 headings)."""
    md = sanitize_txt_for_markdown(content)
    if auto_heading:
        md, _ = format_headings_in_text(md)
    return {"content": md}


# ---------------------------------------------------------------------------
# Long-running feature jobs
# ---------------------------------------------------------------------------

@tool(long_running=True, open_world=True, rest=("POST /api/download", "POST /download"))
def download_sutras(
    id_list: Annotated[str, Field(description="Sutra IDs or ranges, e.g. 'T1585\\nT1500-T1505'")],
    formats: Annotated[List[Format], Field(description="Formats to download")] = ["txt"],
    dest_dir: Annotated[str, Field(description="Download directory (relative to CBETAfetch home)")] = "downloads",
    base_url: Annotated[Optional[str], Field(description="Optional mirror base URL, e.g. https://mirror/stable/download/")] = None,
    format_urls: Annotated[Optional[Dict[str, str]], Field(description="Optional per-format base URL overrides, keyed by format")] = None,
    background: Background = True,
) -> Dict[str, Any]:
    """Batch-download CBETA sutras from DILA in one or more formats (txt zips, html, epub, mobi, pdf, docx, odt, docusky, text-with-notes)."""
    ids = _parse_ids(id_list)
    dest = resolve_path(dest_dir, "downloads")
    if base_url and "/download/" in base_url:
        base_url = base_url.split("/download/")[0] + "/download/"
    return _run_job(
        "download",
        lambda job, log: ops.download_sutras(
            ids=ids, dest_dir=dest, formats=list(formats), base_url=base_url,
            format_urls=format_urls, log=log, cancel_event=job._cancel_event,
        ),
        {"ids_count": len(ids), "formats": list(formats), "dest_dir": dest},
        background,
    )


@tool(long_running=True, rest=("POST /api/process", "POST /process"))
def process_downloads(
    project_dir: Annotated[str, Field(description="Directory with downloaded .txt.zip files or extracted folders")] = "downloads",
    output_dir: Annotated[Optional[str], Field(description="Where merged sutras go (default: 'complete')")] = "complete",
    remove_zip: Annotated[bool, Field(description="Delete the zip files after extraction")] = False,
    background: Background = True,
) -> Dict[str, Any]:
    """Extract downloaded zips, sort volumes naturally (TOC last) and merge each sutra into one clean text file."""
    project = resolve_path(project_dir, "downloads")
    if not os.path.exists(project):
        raise ToolInputError(f"Project directory not found: {project}")
    out = resolve_path(output_dir, "complete")
    return _run_job(
        "process",
        lambda job, log: ops.process_downloads(project, output_dir=out, remove_zip=remove_zip, log=log),
        {"project_dir": project, "output_dir": out},
        background,
    )


@tool(long_running=True, rest=("POST /api/convert_md", "POST /convert_md"))
def convert_to_markdown(
    target_dir: Annotated[str, Field(description="Directory whose .txt files will be converted")] = "complete",
    auto_heading: Annotated[bool, Field(description="Apply H2 卷/品/地 headings")] = True,
    remove_source: Annotated[bool, Field(description="Delete each .txt after converting it")] = True,
    background: Background = True,
) -> Dict[str, Any]:
    """Convert every .txt file in a directory to Markdown, optionally applying H2 headings."""
    target = resolve_path(target_dir, "complete")
    if not os.path.exists(target):
        raise ToolInputError(f"Target directory not found: {target}")
    return _run_job(
        "convert_md",
        lambda job, log: ops.convert_to_markdown(target, auto_heading=auto_heading, remove_source=remove_source, log=log),
        {"target_dir": target},
        background,
    )


@tool(long_running=True, rest=("POST /api/format_headings", "POST /format_headings"))
def format_headings(
    target: Annotated[str, Field(description="A .md file or a directory of .md files (searched recursively)")] = "complete",
    background: Background = True,
) -> Dict[str, Any]:
    """Apply H2 卷/品/地 headings in place to Markdown files on disk."""
    path = resolve_path(target, "complete")
    if not os.path.exists(path):
        raise ToolInputError(f"Path not found: {path}")
    return _run_job(
        "format_headings",
        lambda job, log: ops.format_headings(path, log=log),
        {"target": path},
        background,
    )


@tool(long_running=True, open_world=True, rest=("POST /api/pipeline/run",))
def run_pipeline(
    id_list: Annotated[str, Field(description="Sutra IDs or ranges, e.g. 'T1585, T0235'")],
    formats: Annotated[List[Format], Field(description="Formats to download")] = ["txt"],
    dest_dir: Annotated[str, Field(description="Download cache directory")] = "downloads",
    output_dir: Annotated[str, Field(description="Final library directory")] = "complete",
    remove_zip: Annotated[bool, Field(description="Delete zip archives after processing")] = True,
    auto_heading: Annotated[bool, Field(description="Apply H2 headings to Markdown")] = True,
    background: Background = True,
) -> Dict[str, Any]:
    """One-shot pipeline: download -> unzip & merge volumes -> Markdown with H2 headings (text formats), and file e-books/docs into the library."""
    ids = _parse_ids(id_list)
    dest = resolve_path(dest_dir, "downloads")
    out = resolve_path(output_dir, "complete")

    def work(job: JobInfo, log: Callable[[str], None]) -> Dict[str, Any]:
        return ops.run_pipeline(
            ids=ids, dest_dir=dest, output_dir=out, formats=list(formats),
            remove_zip=remove_zip, auto_heading=auto_heading, log=log,
            cancel_event=job._cancel_event,
            progress=lambda pct, msg: JOBS.update_progress(job.job_id, pct, msg),
        )

    return _run_job("pipeline", work, {"ids_count": len(ids), "formats": list(formats)}, background)


@tool(long_running=True, open_world=True, rest=("POST /api/complete_process", "POST /complete_process"))
def download_complete_canon(
    edition: Annotated[Literal["txt", "xml"], Field(description="'txt': full plain-text zip pack, merged to Markdown. 'xml': git clone/pull of the TEI P5 XML repo")] = "txt",
    dest_dir: Annotated[Optional[str], Field(description="Download directory (default 'downloads' for txt, 'downloads-xml' for xml)")] = None,
    output_dir: Annotated[Optional[str], Field(description="Output library for the txt edition (default 'complete')")] = None,
    pack_url: Annotated[str, Field(description="URL of cbeta-text.zip (txt edition)")] = DEFAULT_TEXT_PACK_URL,
    xml_repo_url: Annotated[str, Field(description="Git URL of the XML repo (xml edition)")] = DEFAULT_XML_P5_REPO,
    shallow: Annotated[bool, Field(description="Shallow clone --depth 1 (xml edition)")] = True,
    convert_md: Annotated[bool, Field(description="Convert merged text to Markdown (txt edition)")] = True,
    auto_heading: Annotated[bool, Field(description="Apply H2 headings (txt edition)")] = True,
    background: Background = True,
) -> Dict[str, Any]:
    """Download the ENTIRE CBETA canon (hundreds of MB, thousands of sutras). Use background=True and poll."""
    if edition == "xml":
        dest = resolve_path(dest_dir, "downloads-xml")
        return _run_job(
            "xml_sync",
            lambda job, log: ops.sync_xml_repo(dest, repo_url=xml_repo_url, shallow=shallow, log=log, cancel_event=job._cancel_event),
            {"dest_dir": dest, "repo_url": xml_repo_url, "edition": "xml"},
            background,
        )
    dest = resolve_path(dest_dir, "downloads")
    out = resolve_path(output_dir, "complete")
    return _run_job(
        "complete_pack",
        lambda job, log: ops.download_complete_text_pack(
            dest, pack_url=pack_url, output_dir=out, convert_md=convert_md,
            auto_heading=auto_heading, log=log, cancel_event=job._cancel_event,
        ),
        {"dest_dir": dest, "pack_url": pack_url, "edition": "txt"},
        background,
    )


@tool(long_running=True, open_world=True, rest=("POST /api/xml_repo/sync",))
def sync_xml_repo(
    dest_dir: Annotated[str, Field(description="Local checkout directory")] = "downloads-xml",
    repo_url: Annotated[str, Field(description="Git URL of the CBETA TEI P5 XML repository")] = DEFAULT_XML_P5_REPO,
    shallow: Annotated[bool, Field(description="Shallow clone --depth 1")] = True,
    branch: Annotated[Optional[str], Field(description="Branch to clone")] = None,
    background: Background = True,
) -> Dict[str, Any]:
    """Clone, or pull if already cloned, the official CBETA TEI P5 XML git repository."""
    dest = resolve_path(dest_dir, "downloads-xml")
    return _run_job(
        "xml_sync",
        lambda job, log: ops.sync_xml_repo(dest, repo_url=repo_url, shallow=shallow, branch=branch, log=log, cancel_event=job._cancel_event),
        {"dest_dir": dest, "repo_url": repo_url},
        background,
    )


@tool(read_only=True, rest=("GET /api/xml_repo/status",))
def get_xml_repo_info(
    dest_dir: Annotated[str, Field(description="Local XML checkout directory")] = "downloads-xml",
) -> Dict[str, Any]:
    """Inspect the local XML checkout: exists, commit, branch, remote and number of XML files."""
    return get_xml_repo_status(resolve_path(dest_dir, "downloads-xml"))


@tool(long_running=True, rest=("POST /api/xml_repo/convert_obsidian",))
def convert_xml_to_obsidian(
    xml_dir: Annotated[str, Field(description="Directory (searched recursively) or tree of CBETA TEI P5 .xml files")] = "downloads-xml",
    output_dir: Annotated[str, Field(description="Output directory for Obsidian Markdown notes")] = "complete",
    include_page_marks: Annotated[bool, Field(description="Insert page marks like 〔T0555c〕")] = False,
    include_line_anchors: Annotated[bool, Field(description="Insert line anchors like ^001")] = False,
    background: Background = True,
) -> Dict[str, Any]:
    """Convert CBETA TEI P5 XML into Obsidian Markdown (YAML frontmatter, callouts, verse quotes, footnoted variant readings)."""
    src = resolve_path(xml_dir, "downloads-xml")
    if not os.path.exists(src):
        raise ToolInputError(f"XML directory not found: {src}")
    out = resolve_path(output_dir, "complete")
    return _run_job(
        "xml_to_obsidian",
        lambda job, log: ops.convert_xml_to_obsidian(
            src, out, include_page_marks=include_page_marks,
            include_line_anchors=include_line_anchors, log=log, cancel_event=job._cancel_event,
        ),
        {"xml_dir": src, "output_dir": out},
        background,
    )


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def _require_job(job_id: str) -> JobInfo:
    job = JOBS.get_job(job_id)
    if not job:
        raise ToolInputError(f"Job not found: {job_id}")
    return job


@tool(read_only=True, rest=("GET /api/jobs",))
def list_jobs() -> List[Dict[str, Any]]:
    """List jobs started in this agent session, newest first."""
    return [job_view(j, log_tail=0) for j in reversed(list(JOBS.jobs.values()))]


@tool(read_only=True, rest=("GET /api/jobs/{job_id}",))
def get_job(
    job_id: Annotated[str, Field(description="Job ID returned by a long-running tool")],
    log_tail: Annotated[int, Field(description="How many of the latest log lines to include", ge=0, le=1000)] = 30,
) -> Dict[str, Any]:
    """Get a job's status, progress, result and latest log lines."""
    return job_view(_require_job(job_id), log_tail=log_tail)


@tool(read_only=True)
def wait_for_job(
    job_id: Annotated[str, Field(description="Job ID returned by a long-running tool")],
    timeout_s: Annotated[float, Field(description="Maximum seconds to wait before returning", ge=0, le=3600)] = 50,
    log_tail: Annotated[int, Field(description="How many of the latest log lines to include", ge=0, le=1000)] = 30,
) -> Dict[str, Any]:
    """Wait until a job finishes (or the timeout passes) and return its status; check 'status' and call again if still running."""
    job = _require_job(job_id)
    finished = _wait(job, timeout_s)
    data = job_view(job, log_tail=log_tail)
    data["timed_out"] = not finished
    return data


@tool(destructive=True, rest=("POST /api/jobs/{job_id}/cancel",))
def cancel_job(
    job_id: Annotated[str, Field(description="Job ID to cancel")],
) -> Dict[str, Any]:
    """Request cooperative cancellation of a running job."""
    if not JOBS.cancel_job(job_id):
        raise ToolInputError(f"Job not found: {job_id}")
    return {"status": "cancelled", "job_id": job_id}


# ---------------------------------------------------------------------------
# Presets (corpus library)
# ---------------------------------------------------------------------------

@tool(read_only=True, rest=("GET /api/presets",))
def list_presets() -> List[Dict[str, Any]]:
    """List scripture presets (built-in collections such as 唯識/般若/阿含 plus user-defined ones) with their sutra IDs."""
    return presets().list_presets()


@tool(read_only=True)
def get_preset(
    preset_id: Annotated[str, Field(description="Preset ID, e.g. 'weishi', 'prajna', 'agama'")],
) -> Dict[str, Any]:
    """Get one scripture preset; pass its default_ids to download_sutras or run_pipeline."""
    p = presets().get_preset(preset_id)
    if not p:
        raise ToolInputError(f"Preset not found: {preset_id}")
    return p.model_dump()


@tool(rest=("POST /api/presets",))
def save_preset(
    preset_id: Annotated[str, Field(description="Preset ID (letters, digits, _ and - only)")],
    title: Annotated[str, Field(description="Display title")],
    default_ids: Annotated[str, Field(description="Sutra IDs, one per line or comma separated")],
    category: Annotated[str, Field(description="Category label")] = "自訂部類",
    badge: Annotated[str, Field(description="Short badge label")] = "常用",
    description: Annotated[str, Field(description="Description")] = "",
    sutras: Annotated[Optional[List[Dict[str, str]]], Field(description="Optional sutra details: [{id, name, vols, author}]")] = None,
) -> Dict[str, Any]:
    """Create or update a scripture preset."""
    ids_text = "\n".join(parse_id_list(default_ids) or [s.strip() for s in default_ids.replace(",", "\n").splitlines() if s.strip()])
    saved = presets().save_preset({
        "id": preset_id, "title": title, "category": category, "badge": badge,
        "description": description, "sutras": sutras or [], "default_ids": ids_text, "is_custom": True,
    })
    return {"status": "saved", "preset": saved.model_dump()}


@tool(destructive=True, rest=("DELETE /api/presets/{preset_id}",))
def delete_preset(
    preset_id: Annotated[str, Field(description="Preset ID to delete")],
) -> Dict[str, Any]:
    """Delete a scripture preset."""
    if not presets().delete_preset(preset_id):
        raise ToolInputError(f"Preset not found: {preset_id}")
    return {"status": "deleted", "preset_id": preset_id}


@tool(rest=("POST /api/presets/reset",))
def reset_presets() -> Dict[str, Any]:
    """Restore the built-in presets to their defaults (custom presets are kept)."""
    pm = presets()
    for p in DEFAULT_BUDDHIST_PRESETS:
        pm.save_preset(dict(p))
    return {"status": "reset", "presets": pm.list_presets()}


# ---------------------------------------------------------------------------
# Output library (reading workbench)
# ---------------------------------------------------------------------------

@tool(read_only=True, rest=("GET /api/complete/files",))
def list_library_files(
    output_dir: Annotated[str, Field(description="Library directory")] = "complete",
) -> List[Dict[str, Any]]:
    """List finished sutras and e-books in the output library (Markdown, text, PDF, EPUB, ...), newest first."""
    return ops.list_library_files(resolve_path(output_dir, "complete"))


@tool(read_only=True, rest=("GET /api/complete/file", "GET /api/complete/download"))
def read_library_file(
    filename: Annotated[str, Field(description="File name as returned by list_library_files")],
    output_dir: Annotated[str, Field(description="Library directory")] = "complete",
    offset: Annotated[int, Field(description="Character offset to start reading from", ge=0)] = 0,
    max_chars: Annotated[int, Field(description="Maximum characters to return (0 = no limit)", ge=0)] = 20000,
) -> Dict[str, Any]:
    """Read a sutra from the output library in chunks (use next_offset to continue). Binary files return metadata and their absolute path."""
    try:
        data = ops.read_library_file(filename, resolve_path(output_dir, "complete"))
    except ValueError as e:
        raise ToolInputError(str(e))
    except FileNotFoundError:
        raise ToolInputError(f"File not found in library: {filename}")
    if data.get("is_binary"):
        return data
    content = data["content"]
    end = len(content) if max_chars == 0 else min(len(content), offset + max_chars)
    data["content"] = content[offset:end]
    data["offset"] = offset
    data["truncated"] = end < len(content)
    data["next_offset"] = end if end < len(content) else None
    return data
