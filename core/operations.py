"""
CBETAfetch 2.0 - Framework-neutral Feature Operations
=====================================================

Every user-facing feature of CBETAfetch lives here as a plain Python function,
so that the same behaviour is shared by all front-ends:

- ``server/routes.py``  (Web UI / REST API, runs operations as background jobs)
- ``agent/tools.py``    (AI-agent tool layer used by the MCP server and the JSON CLI)

Long-running operations accept ``log`` (a ``Callable[[str], None]``), an optional
``cancel_event`` (``threading.Event``) for cooperative cancellation and, where
relevant, a ``progress`` callback ``(percent, message)``. They return a
JSON-serializable ``dict`` summarising what happened.
"""

import os
import threading
from typing import Any, Callable, Dict, List, Optional

from core import converter, headings, processor, xml_repo, xml_to_obsidian
from core.downloader import DEFAULT_TEXT_PACK_URL, SutraDownloader
from core.xml_repo import DEFAULT_XML_P5_REPO

Logger = Callable[[str], None]
ProgressFn = Callable[[float, str], None]

TEXT_FORMATS = {"txt", "text-with-notes", "txt_notes", "txt-notes"}
BINARY_EXTENSIONS = (".pdf", ".epub", ".mobi", ".docx", ".odt")

LIBRARY_TYPE_MAP = {
    ".md": ("markdown", "sutra_md", "Markdown 經文"),
    ".txt": ("text", "sutra_md", "純文字經文"),
    ".pdf": ("pdf", "ebook", "PDF 文件"),
    ".epub": ("epub", "ebook", "EPUB 電子書"),
    ".mobi": ("mobi", "ebook", "MOBI 電子書"),
    ".docx": ("word", "document", "Word 文件"),
    ".odt": ("opendoc", "document", "ODT 開放文件"),
    ".xml": ("xml", "data", "XML 經文數據"),
    ".html": ("html", "data", "HTML 網頁"),
}


def _noop(_msg: str) -> None:
    pass


def _cancelled(cancel_event: Optional[threading.Event]) -> bool:
    return bool(cancel_event and cancel_event.is_set())


# ---------------------------------------------------------------------------
# Download / process / convert
# ---------------------------------------------------------------------------

def download_sutras(
    ids: List[str],
    dest_dir: str,
    formats: Optional[List[str]] = None,
    base_url: Optional[str] = None,
    format_urls: Optional[Dict[str, str]] = None,
    log: Logger = _noop,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Batch-download sutras by ID in one or more formats."""
    formats = formats or ["txt"]
    log(f"Starting download task for {len(ids)} sutras...")
    log(f"Target formats: {', '.join(formats)}")
    log(f"Destination: {dest_dir}")
    dl = SutraDownloader(download_dir=dest_dir)

    def cb(msg: str) -> None:
        if _cancelled(cancel_event):
            dl.cancel()
        log(msg)

    summary = dl.download_from_ids(
        ids=ids,
        formats=formats,
        base_url=base_url,
        format_urls=format_urls or {},
        progress_callback=cb,
    )
    cancelled = _cancelled(cancel_event) or summary.cancelled
    if cancelled:
        log("Download cancelled by user.")
    else:
        log(f"Download finished: {summary.succeeded} succeeded, {summary.failed} failed.")

    return {
        "dest_dir": dest_dir,
        "total": summary.total,
        "succeeded": summary.succeeded,
        "failed": summary.failed,
        "cancelled": cancelled,
        "files": [
            {
                "url": r.url,
                "filename": r.filename,
                "path": r.filepath,
                "success": r.success,
                "error": r.error,
                "size_bytes": r.size_bytes,
            }
            for r in summary.results
        ],
    }


def process_downloads(
    project_dir: str,
    output_dir: Optional[str] = None,
    remove_zip: bool = False,
    log: Logger = _noop,
) -> Dict[str, Any]:
    """Extract downloaded zips, sort volumes and merge each sutra into one text file."""
    log(f"Starting process & combine task on {project_dir}...")
    files = processor.process_project(
        working_dir=project_dir,
        output_dir=output_dir,
        remove_zip=remove_zip,
        logger=log,
    )
    log(f"Processed {len(files)} scripture(s) into complete directory.")
    return {"project_dir": project_dir, "count": len(files), "files": files}


def convert_to_markdown(
    target_dir: str,
    auto_heading: bool = True,
    remove_source: bool = True,
    log: Logger = _noop,
) -> Dict[str, Any]:
    """Convert every .txt file in a directory to Markdown (optionally with H2 headings)."""
    log(f"Starting Markdown conversion on {target_dir}...")
    count = converter.convert_directory_to_md(
        target_dir=target_dir,
        auto_heading=auto_heading,
        remove_source=remove_source,
        logger=log,
    )
    log(f"Markdown conversion completed: {count} files converted.")
    return {"target_dir": target_dir, "converted": count}


def format_headings(target: str, log: Logger = _noop) -> Dict[str, Any]:
    """Apply H2 卷/品/地 headings to one .md file or every .md file under a directory."""
    log(f"Formatting H2 headings in {target}...")
    count = headings.format_md_headings_in_directory(target, logger=log)
    log(f"Headings formatting completed. Modified {count} files.")
    return {"target": target, "modified": count}


def download_complete_text_pack(
    dest_dir: str,
    pack_url: str = DEFAULT_TEXT_PACK_URL,
    output_dir: Optional[str] = None,
    convert_md: bool = True,
    auto_heading: bool = True,
    log: Logger = _noop,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Download the full CBETA plain-text pack, merge all sutras and convert to Markdown."""
    log("Starting Complete Text Pack Process...")
    log(f"Source URL: {pack_url}")
    log(f"Destination: {dest_dir}")

    dl = SutraDownloader(download_dir=dest_dir)
    if cancel_event is not None:
        dl.stop_event = cancel_event
    log("Downloading full archive...")
    res = dl.download_file(pack_url, dest_dir=dest_dir, progress_callback=log, log_progress_dots=True)

    if not res.success:
        log(f"Complete pack download failed: {res.error}")
        return {"success": False, "error": res.error, "pack_url": pack_url}

    zip_path = res.filepath or os.path.join(dest_dir, res.filename)
    log(f"Download successful: {zip_path}")

    files = processor.process_cbeta_text_pack(
        zip_path=zip_path,
        dest_dir=dest_dir,
        output_dir=output_dir,
        remove_zip=True,
        convert_md=convert_md,
        auto_heading=auto_heading,
        logger=log,
    )
    log("Complete Text Pack Process finished.")
    files = files or []
    # The full canon yields thousands of files: return a sample to keep job payloads small.
    return {"success": True, "pack_url": pack_url, "count": len(files), "files_sample": files[:50]}


def sync_xml_repo(
    dest_dir: str,
    repo_url: str = DEFAULT_XML_P5_REPO,
    shallow: bool = True,
    branch: Optional[str] = None,
    log: Logger = _noop,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Clone (or pull) the official CBETA TEI P5 XML git repository."""
    log("啟動 CBETA TEI P5 XML 全藏庫同步作業...")
    log(f"遠端 Repo: {repo_url}")
    log(f"本地目標: {dest_dir}")
    res = xml_repo.clone_or_update_xml_repo(
        repo_url=repo_url,
        target_dir=dest_dir,
        shallow=shallow,
        branch=branch,
        progress_callback=log,
        stop_event=cancel_event,
    )
    if res.success:
        log(f"XML 全藏庫同步圓滿完成！Commit: {res.commit_hash}")
    else:
        log(f"XML 同步失敗或已取消: {res.message}")
    return {
        "success": bool(res.success),
        "action": getattr(res, "action", None),
        "message": getattr(res, "message", None),
        "target_dir": dest_dir,
        "commit_hash": getattr(res, "commit_hash", None),
    }


def convert_xml_to_obsidian(
    xml_dir: str,
    output_dir: str,
    include_page_marks: bool = False,
    include_line_anchors: bool = False,
    log: Logger = _noop,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Batch-convert CBETA TEI P5 XML files into Obsidian-flavoured Markdown notes."""
    log("啟動 CBETA TEI P5 XML 轉 Obsidian Markdown 作業...")
    log(f"來源 XML 目錄: {xml_dir}")
    log(f"匯出目標目錄: {output_dir}")
    count = xml_to_obsidian.convert_xml_directory_to_obsidian(
        xml_dir=xml_dir,
        output_dir=output_dir,
        include_line_anchors=include_line_anchors,
        include_page_marks=include_page_marks,
        progress_callback=log,
        stop_event=cancel_event,
    )
    cancelled = _cancelled(cancel_event)
    if cancelled:
        log(f"XML 轉 Obsidian 作業已被使用者中斷 (共完成 {count} 部)。")
    else:
        log(f"✨ 轉換作業圓滿完成！共產出 {count} 份標準 Obsidian Markdown 經文筆記。")
    return {"xml_dir": xml_dir, "output_dir": output_dir, "converted": count, "cancelled": cancelled}


def run_pipeline(
    ids: List[str],
    dest_dir: str,
    output_dir: str,
    formats: Optional[List[str]] = None,
    remove_zip: bool = True,
    auto_heading: bool = True,
    log: Logger = _noop,
    cancel_event: Optional[threading.Event] = None,
    progress: Optional[ProgressFn] = None,
) -> Dict[str, Any]:
    """
    End-to-end adaptive pipeline:
    parse IDs -> batch download -> (text formats) unzip, merge, Markdown + H2 headings
    -> (e-book/doc formats) organise artifacts into the output library.
    """
    formats = formats or ["txt"]
    report = progress or (lambda _p, _m: None)
    has_text = any(f.lower() in TEXT_FORMATS for f in formats)
    has_other = any(f.lower() not in TEXT_FORMATS for f in formats)
    result: Dict[str, Any] = {
        "ids": ids,
        "formats": formats,
        "dest_dir": dest_dir,
        "output_dir": output_dir,
        "cancelled": False,
        "downloaded": 0,
        "download_failed": 0,
        "merged_files": [],
        "markdown_converted": 0,
        "artifacts": [],
    }

    report(5.0, "步驟一：驗證與解析經號")
    log(f"=== ☸ CBETA 智慧適應型研讀流水線啟動 (共 {len(ids)} 筆經號) ===")
    log(f"目標清單: {', '.join(ids[:10])}{' ...' if len(ids) > 10 else ''}")
    log(f"下載格式: {', '.join(formats)} | 暫存路徑: {dest_dir} | 產出目錄: {output_dir}")

    if has_text and has_other:
        log("模式偵測: 雙軌流 (純文字經文合併排版 ＋ 電子書排版文檔自動歸檔)")
    elif has_text:
        log("模式偵測: 純文字與 Markdown 研讀流 (解壓 ➔ 卷次排序 ➔ 合併 ➔ H2排版)")
    else:
        log("模式偵測: 電子書與排版文件流 (直接下載 ➔ 格式校驗 ➔ 歸檔至文檔庫)")

    report(15.0, "步驟二：批次下載資源中")
    log("\n--- [步驟二：多格式並行批次下載] ---")
    dl = SutraDownloader(download_dir=dest_dir)

    def cb(msg: str) -> None:
        if _cancelled(cancel_event):
            dl.cancel()
        log(msg)

    summary = dl.download_from_ids(ids=ids, formats=formats, progress_callback=cb)
    result["downloaded"] = summary.succeeded
    result["download_failed"] = summary.failed

    if _cancelled(cancel_event):
        log("流水線在下載階段被中斷。")
        result["cancelled"] = True
        return result

    log(f"下載階段完成：成功 {summary.succeeded} / 總共 {summary.total}")

    if has_text:
        report(45.0, "步驟三：解壓卷次與智能合併")
        log("\n--- [文字排版流：解壓縮與卷次自然排序合併] ---")
        created = processor.process_project(
            working_dir=dest_dir, output_dir=output_dir, remove_zip=remove_zip, logger=log
        )
        result["merged_files"] = created
        log(f"合併完成：產出 {len(created)} 部完整典籍純文字檔")

        if _cancelled(cancel_event):
            log("流水線在合併階段被中斷。")
            result["cancelled"] = True
            return result

        report(75.0, "步驟四：Markdown 轉換與 H2 卷品地排版")
        log("\n--- [文字排版流：Markdown 轉換、防撞註解與 H2 標題排版] ---")
        conv = converter.convert_directory_to_md(
            target_dir=output_dir, auto_heading=auto_heading, remove_source=True, logger=log
        )
        result["markdown_converted"] = conv
        log(f"排版轉換完成：共 {conv} 部典籍轉換為標準 Markdown")
    else:
        log("\n--- [智慧跳過：未包含純文字格式，自動略過純文字卷次合併與 Markdown 轉換步驟] ---")

    if has_other:
        report(85.0, "電子書與排版文件自動歸檔")
        log("\n--- [電子書與文件流：自動歸檔排版文檔至成果庫] ---")
        docs = processor.organize_downloaded_artifacts(dest_dir, output_dir, logger=log)
        result["artifacts"] = docs
        log(f"歸檔完成：共 {len(docs)} 份電子書/排版文件已就緒！")

    report(100.0, "流水線全流程圓滿完成")
    log("\n=== ✨ CBETA 適應型研讀流水線全流程圓滿完成！請至研讀工作台查閱 ===")
    return result


# ---------------------------------------------------------------------------
# Output library (complete directory)
# ---------------------------------------------------------------------------

def list_library_files(target_dir: str) -> List[Dict[str, Any]]:
    """List processed scripture files in the output library, newest first."""
    if not os.path.isdir(target_dir):
        return []

    files_list: List[Dict[str, Any]] = []
    for root, _, entries in os.walk(target_dir):
        for entry in sorted(entries):
            if entry.startswith("."):
                continue
            full_path = os.path.join(root, entry)
            if not os.path.isfile(full_path):
                continue

            ext = os.path.splitext(entry)[1].lower()
            if entry.lower().endswith(".docusky.xml"):
                ext = ".xml"
            if ext not in LIBRARY_TYPE_MAP:
                continue

            ftype, category, label = LIBRARY_TYPE_MAP[ext]
            files_list.append({
                "filename": entry,
                "rel_path": os.path.relpath(full_path, target_dir),
                "path": full_path,
                "size_kb": round(os.path.getsize(full_path) / 1024, 1),
                "modified": os.path.getmtime(full_path),
                "type": ftype,
                "category": category,
                "label": label,
                "is_binary": ext in BINARY_EXTENSIONS,
            })

    files_list.sort(key=lambda x: x["modified"], reverse=True)
    return files_list


def resolve_library_file(filename: str, target_dir: str) -> str:
    """
    Resolve a library filename to an absolute path, refusing path traversal.
    Raises ``ValueError`` for an invalid name and ``FileNotFoundError`` if missing.
    """
    safe_name = os.path.basename(filename or "")
    if not safe_name or safe_name in (".", ".."):
        raise ValueError("Invalid filename")
    full_path = os.path.normpath(os.path.join(target_dir, safe_name))
    if not os.path.isfile(full_path):
        raise FileNotFoundError("File not found")
    return full_path


def read_library_file(filename: str, target_dir: str) -> Dict[str, Any]:
    """Read a text file (or describe a binary file) from the output library."""
    full_path = resolve_library_file(filename, target_dir)
    safe_name = os.path.basename(full_path)
    ext = os.path.splitext(safe_name)[1].lower()

    if ext in BINARY_EXTENSIONS:
        return {
            "filename": safe_name,
            "path": full_path,
            "is_binary": True,
            "size_kb": round(os.path.getsize(full_path) / 1024, 1),
            "type": ext.lstrip("."),
            "content": None,
        }

    with open(full_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    return {
        "filename": safe_name,
        "path": full_path,
        "is_binary": False,
        "content": content,
        "line_count": len(content.splitlines()),
        "char_count": len(content),
        "type": "markdown" if safe_name.endswith(".md") else "text",
    }
