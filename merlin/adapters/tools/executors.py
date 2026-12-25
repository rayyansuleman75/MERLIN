"""Concrete executors for non-GUI tools in registry.json (EI-SW-1, FR-ACT-10, $0.00)."""

from __future__ import annotations

import csv
import hashlib
import importlib
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from merlin.adapters.action.fsops import CollisionPolicy, es_search, leveled_scan, transfer_path
from merlin.pool.models import ChatMessage, ChatRequest
from merlin.pool.router import ModelRouter

ToolFn = Callable[[dict[str, Any]], Awaitable[Any]]
SearchFn = Callable[[str, int], Awaitable[list[dict[str, str]]]]
NotifyFn = Callable[[str, str], bool]


class ToolDependencyError(RuntimeError):
    """Raised when an optional local format library (pypdf/openpyxl/python-pptx) is absent."""


def _validate_http_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Only http/https URLs are permitted, got {url!r}")
    return url.strip()


def _safe_non_overwriting_path(dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    idx = 1
    while True:
        alt = dest.parent / f"{stem}_{idx}{suffix}"
        if not alt.exists():
            return alt
        idx += 1


async def http_download(
    url: str,
    dest_path: str | Path,
    *,
    client: httpx.AsyncClient | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Stream an HTTP/HTTPS file to disk without silent overwrite, returning path & sha256."""
    safe_url = _validate_http_url(url)
    target = _safe_non_overwriting_path(Path(dest_path))
    digest = hashlib.sha256()
    total = 0

    async def _fetch(active_client: httpx.AsyncClient) -> None:
        nonlocal total
        async with active_client.stream("GET", safe_url, timeout=timeout_s) as resp:
            resp.raise_for_status()
            with target.open("wb") as fh:
                async for chunk in resp.aiter_bytes():
                    fh.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)

    try:
        if client is not None:
            await _fetch(client)
        else:
            async with httpx.AsyncClient(
                follow_redirects=True,
                transport=httpx.AsyncHTTPTransport(retries=2),
            ) as owned:
                await _fetch(owned)
    except BaseException:
        target.unlink(missing_ok=True)
        raise

    return {"path": str(target), "size_bytes": total, "sha256": digest.hexdigest()}


async def _default_web_search(query: str, limit: int) -> list[dict[str, str]]:
    """Zero-cost DuckDuckGo Instant Answer API query (no API key, no anti-bot bypass)."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            "https://api.duckduckgo.com/",
            params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
        )
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()

    results: list[dict[str, str]] = []
    abstract = str(data.get("AbstractText") or "").strip()
    if abstract:
        results.append(
            {
                "title": str(data.get("Heading") or query),
                "url": str(data.get("AbstractURL") or ""),
                "snippet": abstract,
            }
        )
    for topic in data.get("RelatedTopics") or []:
        if len(results) >= limit:
            break
        if isinstance(topic, dict) and topic.get("Text"):
            results.append(
                {
                    "title": str(topic.get("Text", ""))[:80],
                    "url": str(topic.get("FirstURL") or ""),
                    "snippet": str(topic.get("Text") or ""),
                }
            )
    return results[:limit]


async def web_search(
    query: str,
    *,
    limit: int = 5,
    search_fn: SearchFn | None = None,
) -> list[dict[str, str]]:
    clean = query.strip()
    if not clean:
        raise ValueError("web.search query must be non-empty")
    if limit < 1:
        raise ValueError("web.search limit must be >= 1")
    fn = search_fn if search_fn is not None else _default_web_search
    return await fn(clean, limit)


async def llm_summarize(
    router: ModelRouter,
    text: str,
    *,
    instruction: str = "Summarize concisely preserving exact facts and numbers.",
    request_id: str = "tool-summarize",
    max_tokens: int = 1024,
) -> str:
    """Summarize text strictly through ModelRouter (EI-SW-1, $0.00 ledger)."""
    if not text.strip():
        raise ValueError("llm.summarize text must be non-empty")
    req = ChatRequest(
        messages=(
            ChatMessage(role="system", content=instruction),
            ChatMessage(role="user", content=text),
        ),
        role="compact",
        request_id=request_id,
        max_tokens=max_tokens,
    )
    resp = await router.chat(req)
    return resp.content


def pdf_extract(file_path: str | Path) -> str:
    """Extract plain text from local PDF using optional pypdf package."""
    target = Path(file_path)
    if not target.is_file():
        raise FileNotFoundError(f"PDF file not found: {target}")
    try:
        pypdf = importlib.import_module("pypdf")
    except ModuleNotFoundError as exc:
        raise ToolDependencyError(
            "pdf.extract requires optional package 'pypdf' (pip install pypdf)"
        ) from exc
    reader = pypdf.PdfReader(str(target))
    return "\n".join((page.extract_text() or "") for page in reader.pages).strip()


def xls_read(file_path: str | Path, *, sheet: str | None = None) -> list[dict[str, Any]]:
    """Read CSV natively via stdlib; .xlsx uses optional openpyxl package."""
    target = Path(file_path)
    if not target.is_file():
        raise FileNotFoundError(f"Spreadsheet file not found: {target}")
    suffix = target.suffix.lower()
    if suffix == ".csv":
        with target.open("r", encoding="utf-8-sig", newline="") as fh:
            return [dict(row) for row in csv.DictReader(fh)]
    if suffix in (".xlsx", ".xlsm"):
        try:
            openpyxl = importlib.import_module("openpyxl")
        except ModuleNotFoundError as exc:
            raise ToolDependencyError(
                "xls.read(.xlsx) requires optional package 'openpyxl' (pip install openpyxl)"
            ) from exc
        wb = openpyxl.load_workbook(target, read_only=True, data_only=True)
        try:
            ws = wb[sheet] if sheet else wb.active
            rows_iter = ws.iter_rows(values_only=True)
            headers = [str(h or "") for h in next(rows_iter, ())]
            return [dict(zip(headers, r, strict=False)) for r in rows_iter]
        finally:
            wb.close()
    raise ValueError(f"Unsupported spreadsheet format: {suffix!r} (expected .csv or .xlsx)")


def xls_write(
    file_path: str | Path,
    rows: list[dict[str, Any]],
    *,
    sheet: str | None = None,
) -> str:
    """Write tabular rows to CSV natively via stdlib; .xlsx uses optional openpyxl."""
    target = Path(file_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    suffix = target.suffix.lower()
    if suffix == ".csv":
        headers: list[str] = []
        for row in rows:
            for key in row:
                if key not in headers:
                    headers.append(key)
        with target.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=headers)
            if headers:
                writer.writeheader()
                writer.writerows(rows)
        return str(target)
    if suffix == ".xlsx":
        try:
            openpyxl = importlib.import_module("openpyxl")
        except ModuleNotFoundError as exc:
            raise ToolDependencyError(
                "xls.write(.xlsx) requires optional package 'openpyxl' (pip install openpyxl)"
            ) from exc
        wb = openpyxl.Workbook()
        ws = wb.active
        if sheet:
            ws.title = sheet
        headers_xl: list[str] = []
        for row in rows:
            for key in row:
                if key not in headers_xl:
                    headers_xl.append(key)
        if headers_xl:
            ws.append(headers_xl)
            for row in rows:
                ws.append([row.get(h) for h in headers_xl])
        wb.save(target)
        return str(target)
    raise ValueError(f"Unsupported spreadsheet format: {suffix!r} (expected .csv or .xlsx)")


def pptx_build(outline: dict[str, Any], output_path: str | Path) -> str:
    """Build .pptx presentation from outline dict using optional python-pptx package."""
    try:
        pptx_mod = importlib.import_module("pptx")
    except ModuleNotFoundError as exc:
        raise ToolDependencyError(
            "pptx.build requires optional package 'python-pptx' (pip install python-pptx)"
        ) from exc
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    pres = pptx_mod.Presentation()
    title_text = str(outline.get("title") or "MERLIN Presentation")
    title_slide = pres.slides.add_slide(pres.slide_layouts[0])
    title_slide.shapes.title.text = title_text
    for slide_spec in outline.get("slides") or []:
        if not isinstance(slide_spec, dict):
            continue
        slide = pres.slides.add_slide(pres.slide_layouts[1])
        slide.shapes.title.text = str(slide_spec.get("title") or "")
        body = slide.placeholders[1].text_frame
        bullets = [str(b) for b in (slide_spec.get("bullets") or [])]
        for idx, bullet in enumerate(bullets):
            p = body.paragraphs[0] if idx == 0 else body.add_paragraph()
            p.text = bullet
    pres.save(str(target))
    return str(target)


def build_default_tool_executors(
    *,
    router: ModelRouter | None = None,
    search_fn: SearchFn | None = None,
    notify_fn: NotifyFn | None = None,
    http_client: httpx.AsyncClient | None = None,
    es_root: Path | None = None,
    collision_policy: CollisionPolicy = "ask",
) -> dict[str, ToolFn]:
    """Build async executor map keyed by registry.json non-GUI tool names."""

    async def _web_search(args: dict[str, Any]) -> Any:
        return await web_search(
            str(args["query"]),
            limit=int(args.get("limit", 5)),
            search_fn=search_fn,
        )

    async def _http_dl(args: dict[str, Any]) -> Any:
        return await http_download(
            str(args["url"]),
            str(args["dest_path"]),
            client=http_client,
        )

    async def _pdf(args: dict[str, Any]) -> Any:
        return pdf_extract(str(args["file_path"]))

    async def _summarize(args: dict[str, Any]) -> Any:
        if router is None:
            raise RuntimeError("llm.summarize requires a configured ModelRouter")
        raw_text = args["text"]
        if isinstance(raw_text, dict) and isinstance(raw_text.get("text"), str):
            text_val = raw_text["text"]
        elif isinstance(raw_text, (dict, list)):
            text_val = json.dumps(raw_text, ensure_ascii=False)
        else:
            text_val = str(raw_text)
        req_tag = re.sub(r"[^A-Za-z0-9_-]+", "", str(args.get("request_id", "sum")))[:12]
        return await llm_summarize(
            router,
            text_val,
            instruction=str(
                args.get("instruction")
                or "Summarize concisely preserving exact facts and numbers."
            ),
            request_id=f"tool-{req_tag}",
        )

    async def _pptx(args: dict[str, Any]) -> Any:
        return pptx_build(dict(args["outline"]), str(args["output_path"]))

    async def _xls_read(args: dict[str, Any]) -> Any:
        return xls_read(str(args["file_path"]), sheet=args.get("sheet"))

    async def _xls_write(args: dict[str, Any]) -> Any:
        return xls_write(str(args["file_path"]), list(args["rows"]), sheet=args.get("sheet"))

    async def _fs_move(args: dict[str, Any]) -> Any:
        policy: CollisionPolicy = (
            "auto_rename" if args.get("collision") == "auto_rename" else collision_policy
        )
        res = transfer_path(
            Path(str(args["src"])),
            Path(str(args["dst"])),
            op="move",
            collision_policy=policy,
        )
        return res.__dict__

    async def _fs_copy(args: dict[str, Any]) -> Any:
        policy: CollisionPolicy = (
            "auto_rename" if args.get("collision") == "auto_rename" else collision_policy
        )
        res = transfer_path(
            Path(str(args["src"])),
            Path(str(args["dst"])),
            op="copy",
            collision_policy=policy,
        )
        return res.__dict__

    async def _fs_scan(args: dict[str, Any]) -> Any:
        res = leveled_scan(
            Path(str(args["path"])),
            max_depth=int(args.get("max_depth", 2)),
            time_box_s=float(args.get("time_box_s", 10.0)),
        )
        return json.loads(json.dumps(res.__dict__, default=list))

    async def _es_search(args: dict[str, Any]) -> Any:
        res = es_search(
            str(args["query"]),
            root=es_root,
            limit=int(args.get("limit", 20)),
        )
        return list(res.hits)

    async def _notify(args: dict[str, Any]) -> Any:
        user = str(args["user"])
        text = str(args["text"])
        if notify_fn is not None:
            return bool(notify_fn(user, text))
        return True

    return {
        "web.search": _web_search,
        "http.download": _http_dl,
        "pdf.extract": _pdf,
        "llm.summarize": _summarize,
        "pptx.build": _pptx,
        "xls.read": _xls_read,
        "xls.write": _xls_write,
        "fs.move": _fs_move,
        "fs.copy": _fs_copy,
        "fs.scan": _fs_scan,
        "es.search": _es_search,
        "notify": _notify,
    }