"""
CBETAfetch 2.0 - FastAPI REST API & SSE Event Stream Routes
Supports both modern RESTful endpoints (/api/*) and backward-compatible endpoints.
"""

import os
import json
import asyncio
from typing import List, Optional, Dict, Any
from fastapi import APIRouter, Request, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, FileResponse
from pydantic import BaseModel, Field

from core.id_parser import parse_id_list
from core.downloader import DEFAULT_BASE_URL, DEFAULT_TEXT_PACK_URL
from core import operations as ops
from core.job_engine import JobEngine, JobStatus, JobInfo
from core.diagnostics import SystemDiagnostics
from core.xml_repo import get_xml_repo_status, DEFAULT_XML_P5_REPO
from core.preset_manager import PresetManager, PresetModel, DEFAULT_BUDDHIST_PRESETS
from core.update_checker import get_all_remote_updates

router = APIRouter()

# Global engine references configured during app creation
job_engine: JobEngine = JobEngine()
base_dir: str = os.getcwd()
preset_manager: PresetManager = PresetManager(storage_dir=os.path.join(base_dir, "data", "presets"))


# --- Pydantic Request Models ---

class DownloadPayload(BaseModel):
    id_list: str = Field(..., description="Newline or comma separated IDs or ranges e.g. T1585, T1500-T1505")
    dest_dir: str = Field(default="./downloads", description="Destination directory")
    example_url: Optional[str] = None
    formats: List[str] = Field(default=["txt"], description="List of formats: txt, html, epub, mobi, pdf, docx, odt, docusky, text-with-notes")
    html_url: Optional[str] = None
    pdf_url: Optional[str] = None
    epub_url: Optional[str] = None
    mobi_url: Optional[str] = None
    docx_url: Optional[str] = None
    odt_url: Optional[str] = None
    docusky_url: Optional[str] = None
    text_notes_url: Optional[str] = None


class ProcessPayload(BaseModel):
    project_dir: str = Field(default="./downloads", description="Directory containing downloaded files or zips")
    output_dir: Optional[str] = Field(default=None, description="Optional custom output directory")
    remove_zip: bool = Field(default=False, description="Remove zips after extraction")


class ConvertMdPayload(BaseModel):
    project_dir: str = Field(default="./downloads", description="Directory containing .txt files to convert")
    auto_heading: bool = Field(default=True, description="Apply H2 headings")
    remove_source: bool = Field(default=True, description="Delete .txt files after conversion")


class FormatHeadingsPayload(BaseModel):
    target_dir: Optional[str] = None
    project_dir: Optional[str] = None


class CompleteProcessPayload(BaseModel):
    edition: str = Field(default="txt", description="'txt' for zip pack or 'xml' for git repo")
    dest_dir: str = Field(default="./downloads", description="Directory for download and extraction")
    pack_url: str = Field(default=DEFAULT_TEXT_PACK_URL, description="URL of cbeta-text.zip")
    xml_repo_url: str = Field(default="https://github.com/cbeta-org/xml-p5", description="Git URL for CBETA TEI P5 XML repo")
    shallow: bool = Field(default=True, description="Shallow clone (--depth 1)")
    output_dir: Optional[str] = None
    convert_md: bool = True
    auto_heading: bool = True


class XmlSyncPayload(BaseModel):
    repo_url: str = Field(default="https://github.com/cbeta-org/xml-p5", description="Git URL of CBETA TEI P5 XML")
    dest_dir: str = Field(default="./downloads-xml", description="Local checkout path")
    shallow: bool = Field(default=True, description="Use shallow clone --depth 1")
    branch: Optional[str] = Field(default=None, description="Specific branch to clone")


class XmlToObsidianPayload(BaseModel):
    xml_dir: str = Field(default="./downloads-xml", description="Source XML directory containing CBETA .xml files")
    output_dir: str = Field(default="./complete", description="Output Obsidian Markdown directory")
    include_page_marks: bool = Field(default=False, description="Include page tags like 〔T0555c〕")
    include_line_anchors: bool = Field(default=False, description="Include line tags like ^001")


class PipelinePayload(BaseModel):
    id_list: str = Field(..., description="Sutra IDs or ranges to process through the full pipeline")
    dest_dir: str = Field(default="./downloads", description="Download cache directory")
    output_dir: Optional[str] = Field(default=None, description="Custom completed output directory")
    formats: List[str] = Field(default=["txt"], description="Download formats")
    remove_zip: bool = Field(default=True, description="Clean up zip archives after processing")
    auto_heading: bool = Field(default=True, description="Apply H2 headings to Markdown")



# --- UI & Static Routes ---

@router.get("/", response_class=HTMLResponse)
async def serve_index():
    index_file = os.path.join(base_dir, "templates", "index.html")
    if os.path.isfile(index_file):
        with open(index_file, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    return HTMLResponse("<h3>CBETAfetch 2.0</h3><p>Template file not found.</p>", status_code=404)


# --- System Status & Diagnostics ---

@router.get("/api/status")
async def get_system_status():
    active_job = job_engine.get_active_job()
    return {
        "status": "ready" if not active_job else "busy",
        "active_job": active_job.to_dict() if active_job else None,
        "total_jobs": len(job_engine.jobs)
    }


@router.get("/api/config")
async def get_config():
    return {
        "base_dir": base_dir,
        "default_download_dir": os.path.join(base_dir, "downloads"),
        "default_complete_dir": os.path.join(base_dir, "complete"),
        "default_base_url": DEFAULT_BASE_URL,
        "default_pack_url": DEFAULT_TEXT_PACK_URL
    }


@router.get("/api/remote/updates")
async def get_remote_updates_endpoint(
    zip_url: str = DEFAULT_TEXT_PACK_URL,
    git_url: str = "https://github.com/cbeta-org/xml-p5",
    local_xml_dir: Optional[str] = "./downloads-xml"
):
    """
    Fetch the last modified timestamps and metadata for both the ZIP pack and Git repo.
    """
    return get_all_remote_updates(zip_url=zip_url, git_url=git_url, local_xml_dir=local_xml_dir)


@router.get("/api/system/self-test")
async def run_self_test():
    report = SystemDiagnostics.run_all_checks(base_dir=base_dir, job_engine=job_engine)
    return report.to_dict()


# --- Job Management ---

@router.get("/api/jobs")
async def list_jobs():
    return job_engine.list_jobs()


@router.get("/api/jobs/{job_id}")
async def get_job_details(job_id: str):
    job = job_engine.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.to_dict()


@router.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    success = job_engine.cancel_job(job_id)
    if not success:
        raise HTTPException(status_code=404, detail="Job not found or already stopped")
    return {"status": "cancelled", "job_id": job_id}


# --- SSE Streaming Logs ---

@router.get("/logs")
@router.get("/api/logs/stream")
async def stream_logs():
    """
    Server-Sent Events endpoint streaming global execution logs.
    Compatible with legacy CBETAfetch frontend polling.
    """
    async def event_generator():
        last_idx = 0
        try:
            while True:
                with job_engine.lock:
                    total_len = len(job_engine.global_logs)
                    # Protect against ring-buffer truncation where last_idx > total_len
                    if last_idx > total_len:
                        last_idx = max(0, total_len - 50)

                    if last_idx < total_len:
                        new_logs = job_engine.global_logs[last_idx:total_len]
                        last_idx = total_len
                        yield f"data: {json.dumps(new_logs)}\n\n"

                await asyncio.sleep(0.4)
        except (asyncio.CancelledError, GeneratorExit):
            # Client disconnected, terminate generator cleanly
            pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


# --- Core Action Routes ---

@router.post("/download")
@router.post("/api/download")
async def start_download(payload: DownloadPayload):
    ids = parse_id_list(payload.id_list)
    if not ids:
        return JSONResponse(status_code=400, content={"status": "error", "message": "No valid IDs provided"})

    dest_dir = os.path.abspath(payload.dest_dir)
    formats = payload.formats or ["txt"]

    format_urls = {}
    if payload.html_url:
        format_urls["html"] = payload.html_url
    if payload.pdf_url:
        format_urls["pdf"] = payload.pdf_url
    if payload.epub_url:
        format_urls["epub"] = payload.epub_url
    if payload.mobi_url:
        format_urls["mobi"] = payload.mobi_url
    if payload.docx_url:
        format_urls["docx"] = payload.docx_url
    if payload.odt_url:
        format_urls["odt"] = payload.odt_url
    if payload.docusky_url:
        format_urls["docusky"] = payload.docusky_url
    if payload.text_notes_url:
        format_urls["text-with-notes"] = payload.text_notes_url

    base_url = None
    if payload.example_url and "/download/" in payload.example_url:
        base_url = payload.example_url.split("/download/")[0] + "/download/"

    def task(job: JobInfo, log):
        job.metadata["result"] = ops.download_sutras(
            ids=ids, dest_dir=dest_dir, formats=formats, base_url=base_url,
            format_urls=format_urls, log=log, cancel_event=job._cancel_event
        )

    job = job_engine.submit_task("download", task, metadata={"ids_count": len(ids), "formats": formats})
    return {"status": "started", "job_id": job.job_id}


@router.post("/process")
@router.post("/api/process")
async def start_process(payload: ProcessPayload):
    project_dir = os.path.abspath(payload.project_dir)
    if not os.path.exists(project_dir):
        return JSONResponse(status_code=400, content={"status": "error", "message": f"Project directory not found: {project_dir}"})

    def task(job: JobInfo, log):
        job.metadata["result"] = ops.process_downloads(
            project_dir=project_dir, output_dir=payload.output_dir,
            remove_zip=payload.remove_zip, log=log
        )

    job = job_engine.submit_task("process", task, metadata={"project_dir": project_dir})
    return {"status": "started", "job_id": job.job_id}


@router.post("/convert_md")
@router.post("/api/convert_md")
async def start_convert_md(payload: ConvertMdPayload):
    target_dir = os.path.abspath(payload.project_dir)
    if not os.path.exists(target_dir):
        return JSONResponse(status_code=400, content={"status": "error", "message": f"Target directory not found: {target_dir}"})

    def task(job: JobInfo, log):
        job.metadata["result"] = ops.convert_to_markdown(
            target_dir=target_dir, auto_heading=payload.auto_heading,
            remove_source=payload.remove_source, log=log
        )

    job = job_engine.submit_task("convert_md", task, metadata={"target_dir": target_dir})
    return {"status": "started", "job_id": job.job_id}


@router.post("/format_headings")
@router.post("/api/format_headings")
async def start_format_headings(payload: FormatHeadingsPayload):
    target = payload.target_dir or payload.project_dir
    if not target:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Missing target_dir or project_dir"})

    abs_target = os.path.abspath(target)
    if not os.path.exists(abs_target):
        return JSONResponse(status_code=400, content={"status": "error", "message": f"Path not found: {abs_target}"})

    def task(job: JobInfo, log):
        job.metadata["result"] = ops.format_headings(abs_target, log=log)

    job = job_engine.submit_task("format_headings", task, metadata={"target": abs_target})
    return {"status": "started", "job_id": job.job_id}


@router.post("/complete_process")
@router.post("/api/complete_process")
async def start_complete_process(payload: CompleteProcessPayload):
    dest_dir = os.path.abspath(payload.dest_dir)

    # Route based on edition: "xml" or "txt"
    if payload.edition.lower() == "xml":
        repo_url = payload.xml_repo_url or DEFAULT_XML_P5_REPO

        def xml_task(job: JobInfo, log):
            job.metadata["result"] = ops.sync_xml_repo(
                dest_dir=dest_dir, repo_url=repo_url, shallow=payload.shallow,
                log=log, cancel_event=job._cancel_event
            )

        job = job_engine.submit_task("xml_sync", xml_task, metadata={"dest_dir": dest_dir, "repo_url": repo_url})
        return {"status": "started", "job_id": job.job_id, "edition": "xml"}

    # Default to TXT pack
    pack_url = payload.pack_url or DEFAULT_TEXT_PACK_URL

    def task(job: JobInfo, log):
        job.metadata["result"] = ops.download_complete_text_pack(
            dest_dir=dest_dir, pack_url=pack_url, output_dir=payload.output_dir,
            convert_md=payload.convert_md, auto_heading=payload.auto_heading,
            log=log, cancel_event=job._cancel_event
        )

    job = job_engine.submit_task("complete_pack", task, metadata={"dest_dir": dest_dir, "pack_url": pack_url, "edition": "txt"})
    return {"status": "started", "job_id": job.job_id, "edition": "txt"}


@router.post("/api/xml_repo/sync")
async def sync_xml_repo(payload: XmlSyncPayload):
    dest_dir = os.path.abspath(payload.dest_dir)
    repo_url = payload.repo_url or DEFAULT_XML_P5_REPO

    def xml_task(job: JobInfo, log):
        job.metadata["result"] = ops.sync_xml_repo(
            dest_dir=dest_dir, repo_url=repo_url, shallow=payload.shallow,
            branch=payload.branch, log=log, cancel_event=job._cancel_event
        )

    job = job_engine.submit_task("xml_sync", xml_task, metadata={"dest_dir": dest_dir, "repo_url": repo_url})
    return {"status": "started", "job_id": job.job_id}


@router.get("/api/xml_repo/status")
async def get_xml_status(dest_dir: str = "./downloads-xml"):
    status = get_xml_repo_status(dest_dir)
    return status


@router.post("/api/xml_repo/convert_obsidian")
async def convert_xml_obsidian_endpoint(payload: XmlToObsidianPayload):
    xml_dir = os.path.abspath(payload.xml_dir)
    output_dir = os.path.abspath(payload.output_dir)

    def task(job: JobInfo, log):
        job.metadata["result"] = ops.convert_xml_to_obsidian(
            xml_dir=xml_dir, output_dir=output_dir,
            include_page_marks=payload.include_page_marks,
            include_line_anchors=payload.include_line_anchors,
            log=log, cancel_event=job._cancel_event
        )

    job = job_engine.submit_task("xml_to_obsidian", task, metadata={"xml_dir": xml_dir, "output_dir": output_dir})
    return {"status": "started", "job_id": job.job_id}


# --- Presets & Corpus Library ---

BUDDHIST_PRESETS = [
    {
        "id": "weishi",
        "title": "唯識根本經論",
        "category": "瑜伽唯識",
        "badge": "慈恩宗規",
        "description": "窺基大師會釋十師異義之《成唯識論》與無著世親根本論典",
        "sutras": [
            {"id": "T1585", "name": "成唯識論", "vols": "10卷", "author": "護法等菩薩造 玄奘譯"},
            {"id": "T1586", "name": "唯識三十論頌", "vols": "1卷", "author": "世親菩薩造 玄奘譯"},
            {"id": "T1590", "name": "唯識二十論", "vols": "1卷", "author": "世親菩薩造 玄奘譯"},
            {"id": "T1592", "name": "攝大乘論", "vols": "3卷", "author": "無著菩薩造 佛陀扇多譯"},
            {"id": "T1599", "name": "辯中邊論", "vols": "3卷", "author": "世親菩薩造 玄奘譯"}
        ],
        "default_ids": "T1585\nT1586\nT1590\nT1592\nT1599"
    },
    {
        "id": "prajna",
        "title": "般若波羅蜜多部",
        "category": "般若空宗",
        "badge": "斷疑生信",
        "description": "大乘空宗核心寶典，破執顯性、甚深般若直指菩提",
        "sutras": [
            {"id": "T0235", "name": "金剛般若波羅蜜經", "vols": "1卷", "author": "鳩摩羅什譯"},
            {"id": "T0251", "name": "般若波羅蜜多心經", "vols": "1卷", "author": "玄奘譯"},
            {"id": "T0261", "name": "大成大集地藏十輪經", "vols": "8卷", "author": "玄奘譯"},
            {"id": "T0220", "name": "大般若波羅蜜多經(精選)", "vols": "初分卷一", "author": "玄奘譯"}
        ],
        "default_ids": "T0235\nT0251\nT0261"
    },
    {
        "id": "agama",
        "title": "根本阿含部類",
        "category": "原始根本",
        "badge": "正法久住",
        "description": "初期佛教佛陀親炙言教，四阿含根本聖典選輯",
        "sutras": [
            {"id": "T0001", "name": "長阿含經", "vols": "22卷", "author": "後秦 佛陀耶舍共竺佛念譯"},
            {"id": "T0026", "name": "中阿含經", "vols": "60卷", "author": "東晉 僧伽提婆譯"},
            {"id": "T0099", "name": "雜阿含經", "vols": "50卷", "author": "劉宋 求那跋陀羅譯"}
        ],
        "default_ids": "T0001\nT0026\nT0099"
    },
    {
        "id": "saddharma",
        "title": "法華楞嚴楞伽部",
        "category": "法華涅槃",
        "badge": "如來藏識",
        "description": "一乘圓教與性相融通之傳世重典，直指如來藏真如妙心",
        "sutras": [
            {"id": "T0262", "name": "妙法蓮華經", "vols": "7卷", "author": "後秦 鳩摩羅什譯"},
            {"id": "T0945", "name": "大佛頂如來密因修證了義諸菩薩萬行首楞嚴經", "vols": "10卷", "author": "般剌密帝譯"},
            {"id": "T0670", "name": "楞伽阿跋多羅寶經", "vols": "4卷", "author": "劉宋 求那跋陀羅譯"}
        ],
        "default_ids": "T0262\nT0945\nT0670"
    },
    {
        "id": "chan",
        "title": "禪宗祖師要籍",
        "category": "禪門祖印",
        "badge": "直指人心",
        "description": "東土祖師真傳心印，不立文字，見性成佛之宗門寶鑑",
        "sutras": [
            {"id": "T2008", "name": "六祖大師法寶壇經", "vols": "1卷", "author": "唐 惠能大師說"},
            {"id": "T2076", "name": "景德傳燈錄", "vols": "30卷", "author": "宋 道原纂"}
        ],
        "default_ids": "T2008\nT2076"
    },
    {
        "id": "rare_canons",
        "title": "嘉興藏與卍續藏珍稀論著",
        "category": "明清嘉興",
        "badge": "雙字藏號",
        "description": "嘉興藏方冊本與續藏珍稀注疏（測試雙字元 JB、ZS 藏號解析能力）",
        "sutras": [
            {"id": "JB234", "name": "慈恩宗規", "vols": "1卷", "author": "明 嘉興大藏經"},
            {"id": "JB235", "name": "慈恩傳略", "vols": "1卷", "author": "明 嘉興大藏經"},
            {"id": "X0367", "name": "金剛經解註", "vols": "1卷", "author": "卍新纂續藏經"}
        ],
        "default_ids": "JB234\nJB235\nX0367"
    }
]


@router.get("/api/presets")
async def get_presets():
    """Return all Buddhist presets (built-in and user-customized)."""
    return preset_manager.list_presets()


@router.post("/api/presets")
async def save_preset_endpoint(preset: PresetModel):
    """Create or update a scripture preset."""
    saved = preset_manager.save_preset(preset.model_dump())
    return {"status": "saved", "preset": saved.model_dump()}


@router.delete("/api/presets/{preset_id}")
async def delete_preset_endpoint(preset_id: str):
    """Delete a scripture preset."""
    success = preset_manager.delete_preset(preset_id)
    if not success:
        raise HTTPException(status_code=404, detail="Preset not found")
    return {"status": "deleted", "preset_id": preset_id}


@router.post("/api/presets/reset")
async def reset_presets_endpoint():
    """Reset presets to default Buddhist classics."""
    for p in DEFAULT_BUDDHIST_PRESETS:
        preset_manager.save_preset(p)
    return {"status": "reset", "presets": preset_manager.list_presets()}


# --- Complete Output File Management & Workbench ---

@router.get("/api/complete/files")
async def list_complete_files(output_dir: Optional[str] = None):
    """
    List processed scripture files in the complete directory across all supported formats.
    """
    target = os.path.abspath(output_dir) if output_dir else os.path.join(base_dir, "complete")
    return ops.list_library_files(target)


@router.get("/api/complete/file")
async def get_complete_file_content(filename: str, output_dir: Optional[str] = None):
    """
    Safely retrieve content or metadata of a file in the complete directory.
    If binary file (PDF, EPUB, DOCX, ODT, MOBI), returns metadata without attempting UTF-8 read.
    """
    target_dir = os.path.abspath(output_dir) if output_dir else os.path.join(base_dir, "complete")
    try:
        data = ops.read_library_file(filename, target_dir)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid filename")
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading file: {e}")
    data.pop("path", None)
    return data


@router.get("/api/complete/download")
async def download_complete_file(filename: str, output_dir: Optional[str] = None):
    """Directly stream/download any file from complete directory to browser."""
    target_dir = os.path.abspath(output_dir) if output_dir else os.path.join(base_dir, "complete")
    try:
        full_path = ops.resolve_library_file(filename, target_dir)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid filename")
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(full_path, filename=os.path.basename(full_path))


# --- End-to-End Fluent 4-Step Smart Adaptive Pipeline ---

@router.post("/api/pipeline/run")
async def run_pipeline(payload: PipelinePayload):
    """
    Smart Adaptive Multi-Stream Pipeline:
    1. Parse IDs -> 2. Batch Download ->
    3. (If TXT formats): Unzip & Combine -> Convert MD & Format H2 Headings
    4. (If E-Book / Docs formats): Organize & Extract Artifacts -> Ready in Workbench
    """
    ids = parse_id_list(payload.id_list)
    if not ids:
        return JSONResponse(status_code=400, content={"status": "error", "message": "No valid sutra IDs provided"})

    dest_dir = os.path.abspath(payload.dest_dir)
    final_output_dir = os.path.abspath(payload.output_dir) if payload.output_dir else os.path.join(base_dir, "complete")
    formats = payload.formats or ["txt"]

    def pipeline_task(job: JobInfo, log):
        job.metadata["result"] = ops.run_pipeline(
            ids=ids, dest_dir=dest_dir, output_dir=final_output_dir, formats=formats,
            remove_zip=payload.remove_zip, auto_heading=payload.auto_heading,
            log=log, cancel_event=job._cancel_event,
            progress=lambda pct, msg: job_engine.update_progress(job.job_id, pct, msg)
        )

    job = job_engine.submit_task("pipeline", pipeline_task, metadata={"ids_count": len(ids), "formats": formats})
    return {"status": "started", "job_id": job.job_id}

