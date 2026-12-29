"""Concrete executors for non-GUI tools in registry.json (EI-SW-1, FR-ACT-10, $0.00)."""

from __future__ import annotations

import csv
import hashlib
import html
import importlib
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from merlin.adapters.action.fsops import CollisionPolicy, es_search, leveled_scan, transfer_path
from merlin.pool.models import ChatMessage, ChatRequest
from merlin.pool.router import ModelRouter

logger = logging.getLogger(__name__)

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
WIKIPEDIA_API_URL = "https://en.wikipedia.org/w/api.php"
WIKIPEDIA_USER_AGENT = "MERLIN-Agent/0.1 (local supervised automation research project)"
DEFAULT_SUMMARIZE_MAX_TOKENS = 2048
DEFAULT_GROUNDED_INSTRUCTION = (
    "Use ONLY facts explicitly present in the provided input. Preserve exact facts, dates, "
    "and numbers. If the input is empty or lacks requested details, state explicitly what "
    "is missing and do NOT invent or fill gaps from memory."
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_PAGINATED_PATH_RE = re.compile(r"/page/(\d+)/?(?:$|\?|#)", re.IGNORECASE)
_EXPLICIT_DOMAIN_RE = re.compile(
    r"\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}\b",
    re.IGNORECASE,
)

ToolFn = Callable[[dict[str, Any]], Awaitable[Any]]
SearchFn = Callable[[str, int], Awaitable[list[dict[str, str]]]]
NotifyFn = Callable[[str, str], bool]


class ToolDependencyError(RuntimeError):
    """Raised when an optional local format library (pypdf/openpyxl/python-pptx) is absent."""


class SearchBackendError(RuntimeError):
    """Raised on non-recoverable web search backend errors (e.g. bad API key)."""


class SearchFallbackError(RuntimeError):
    """Raised on transient/quota web search failures eligible for Wikipedia fallback."""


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


def _strip_html(raw: str) -> str:
    return html.unescape(_HTML_TAG_RE.sub("", raw)).strip()


async def search_tavily(
    query: str,
    limit: int,
    *,
    api_key: str,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, str]]:
    """Query Tavily REST Search API using Bearer auth (free 1,000 credits/mo, no card)."""
    payload = {
        "query": query,
        "search_depth": "basic",
        "max_results": min(max(limit, 1), 20),
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async def _post(active: httpx.AsyncClient) -> dict[str, Any]:
        resp = await active.post(TAVILY_SEARCH_URL, headers=headers, json=payload, timeout=20.0)
        if resp.status_code in (401, 403):
            raise SearchBackendError(
                f"Tavily rejected API key (HTTP {resp.status_code}); check TAVILY_API_KEY in .env."
            )
        if resp.status_code in (429, 432, 433) or resp.status_code >= 500:
            raise SearchFallbackError(f"Tavily unavailable/quota HTTP {resp.status_code}")
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        return body

    try:
        if client is not None:
            data = await _post(client)
        else:
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(retries=2),
            ) as owned:
                data = await _post(owned)
    except httpx.RequestError as exc:
        raise SearchFallbackError(f"Tavily network error: {exc}") from exc

    results: list[dict[str, str]] = []
    for item in data.get("results") or []:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "title": str(item.get("title") or "").strip(),
                "url": str(item.get("url") or "").strip(),
                "snippet": str(item.get("content") or "").strip(),
                "source": "tavily",
            }
        )
    return results[:limit]


async def search_wikipedia(
    query: str,
    limit: int,
    *,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, str]]:
    """Zero-key MediaWiki Action API search fallback (encyclopedic queries only)."""
    params: dict[str, str | int] = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srlimit": min(max(limit, 1), 20),
        "utf8": 1,
        "format": "json",
    }
    headers = {"User-Agent": WIKIPEDIA_USER_AGENT}

    async def _get(active: httpx.AsyncClient) -> dict[str, Any]:
        resp = await active.get(WIKIPEDIA_API_URL, params=params, headers=headers, timeout=15.0)
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        return body

    if client is not None:
        data = await _get(client)
    else:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(retries=2),
        ) as owned:
            data = await _get(owned)

    hits = (data.get("query") or {}).get("search") or []
    results: list[dict[str, str]] = []
    for item in hits:
        if not isinstance(item, dict):
            continue
        pageid = item.get("pageid")
        title = str(item.get("title") or "").strip()
        snippet = _strip_html(str(item.get("snippet") or ""))
        url = f"https://en.wikipedia.org/?curid={pageid}" if pageid is not None else ""
        results.append(
            {
                "title": title,
                "url": url,
                "snippet": snippet,
                "source": "wikipedia",
            }
        )
    return results[:limit]


async def _default_web_search(query: str, limit: int) -> list[dict[str, str]]:
    """Config-driven search: Tavily API primary, zero-key Wikipedia API fallback."""
    backend = os.getenv("WEB_SEARCH_BACKEND", "auto").strip().lower()
    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()

    if backend == "wikipedia":
        return await search_wikipedia(query, limit)
    if backend == "tavily":
        if not tavily_key:
            raise SearchBackendError(
                "WEB_SEARCH_BACKEND=tavily requires TAVILY_API_KEY in environment/.env"
            )
        return await search_tavily(query, limit, api_key=tavily_key)
    if backend != "auto":
        raise ValueError(
            f"Unsupported WEB_SEARCH_BACKEND={backend!r} (expected auto|tavily|wikipedia)"
        )

    if tavily_key:
        try:
            return await search_tavily(query, limit, api_key=tavily_key)
        except SearchFallbackError as exc:
            logger.warning("Falling back to Wikipedia search after Tavily error: %s", exc)
            return await search_wikipedia(query, limit)

    logger.info("TAVILY_API_KEY not set; using zero-key Wikipedia API fallback")
    return await search_wikipedia(query, limit)


def _is_deep_paginated_url(url: str) -> bool:
    """Return True for page>=2 pagination URLs (query ?page=N or path /page/N)."""
    parsed = urlparse(url)
    for val in parse_qs(parsed.query).get("page", ()):
        if val.isdigit() and int(val) >= 2:
            return True
    match = _PAGINATED_PATH_RE.search(parsed.path)
    return match is not None and int(match.group(1)) >= 2


def _query_domain_affinity(query: str, url: str) -> int:
    """Prioritize URLs matching an explicit domain named in query (target-blind, INV-5)."""
    domains = [
        m.group(0).lower().removeprefix("www.")
        for m in _EXPLICIT_DOMAIN_RE.finditer(query)
    ]
    if not domains:
        return 0
    netloc = (urlparse(url).netloc or "").lower().removeprefix("www.")
    return 0 if any(netloc == d or netloc.endswith(f".{d}") for d in domains) else 1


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
    results = await fn(clean, limit)

    def _sort_key(r: dict[str, str]) -> tuple[int, int]:
        u = r.get("url", "")
        # Primary: prefer domain matching query token; Secondary: demote page>=2.
        return (_query_domain_affinity(clean, u), 1 if _is_deep_paginated_url(u) else 0)

    return sorted(results, key=_sort_key)


def _is_effectively_empty(raw: Any) -> bool:
    if raw is None:
        return True
    if isinstance(raw, (list, dict, tuple, set)):
        return len(raw) == 0
    if isinstance(raw, str):
        stripped = raw.strip()
        return not stripped or stripped in ("[]", "{}")
    return False


async def llm_summarize(
    router: ModelRouter,
    text: str,
    *,
    instruction: str = "",
    request_id: str = "tool-summarize",
    max_tokens: int = DEFAULT_SUMMARIZE_MAX_TOKENS,
) -> str:
    """Summarize strictly grounded text through ModelRouter (EI-SW-1, $0.00 ledger)."""
    if _is_effectively_empty(text):
        raise ValueError("llm.summarize received empty input; refusing ungrounded summary")
    extra = instruction.strip()
    system_prompt = (
        f"{DEFAULT_GROUNDED_INSTRUCTION}\n\nTask instruction: {extra}"
        if extra
        else DEFAULT_GROUNDED_INSTRUCTION
    )
    req = ChatRequest(
        messages=(
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=text),
        ),
        role="long_context",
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
        if _is_effectively_empty(raw_text):
            raise ValueError(
                "llm.summarize received empty input; refusing ungrounded summary"
            )
        if isinstance(raw_text, dict) and isinstance(raw_text.get("text"), str):
            text_val = raw_text["text"]
        elif isinstance(raw_text, (dict, list)):
            text_val = json.dumps(raw_text, ensure_ascii=False)
        else:
            text_val = str(raw_text)
        req_tag = re.sub(r"[^A-Za-z0-9_-]+", "", str(args.get("request_id", "sum")))[:12]
        raw_max_tok = args.get("max_tokens")
        max_tok = (
            int(raw_max_tok) if raw_max_tok is not None else DEFAULT_SUMMARIZE_MAX_TOKENS
        )
        return await llm_summarize(
            router,
            text_val,
            instruction=str(args.get("instruction") or ""),
            request_id=f"tool-{req_tag}",
            max_tokens=max_tok,
        )

    async def _pptx(args: dict[str, Any]) -> Any:
        return pptx_build(dict(args["outline"]), str(args["output_path"]))

    async def _xls_read(args: dict[str, Any]) -> Any:
        return xls_read(str(args["file_path"]), sheet=args.get("sheet"))

    async def _xls_write(args: dict[str, Any]) -> Any:
        raw_rows = args["rows"]
        if isinstance(raw_rows, str):
            cleaned = raw_rows.strip()
            if cleaned.startswith("```"):
                lines = cleaned.splitlines()
                if len(lines) >= 3 and lines[-1].strip() == "```":
                    cleaned = "\n".join(lines[1:-1]).strip()
            else:
                fence_start = cleaned.lower().find("```json")
                if fence_start == -1:
                    fence_start = cleaned.find("```")
                if fence_start != -1:
                    after_fence = cleaned[fence_start + 3 :]
                    newline_idx = after_fence.find("\n")
                    if newline_idx != -1:
                        body = after_fence[newline_idx + 1 :]
                        fence_end = body.find("```")
                        if fence_end != -1:
                            cleaned = body[:fence_end].strip()
            parsed: Any = None
            try:
                parsed = json.loads(cleaned)
            except ValueError as exc:
                decoder = json.JSONDecoder()
                search_from = 0
                found = False
                while True:
                    idx = cleaned.find("[", search_from)
                    if idx == -1:
                        break
                    try:
                        candidate, _ = decoder.raw_decode(cleaned, idx)
                    except ValueError:
                        search_from = idx + 1
                        continue
                    if isinstance(candidate, list) and all(
                        isinstance(r, dict) for r in candidate
                    ):
                        parsed = candidate
                        found = True
                        break
                    search_from = idx + 1
                if not found:
                    raise ValueError(
                        f"xls.write 'rows' string must be a valid JSON list of objects: {exc}"
                    ) from exc
            raw_rows = parsed
        if not isinstance(raw_rows, list) or not all(isinstance(r, dict) for r in raw_rows):
            raise ValueError("xls.write 'rows' must be a list of objects (dict rows)")
        if not raw_rows:
            raise ValueError("xls.write refused empty rows list (refusing 0-byte output)")
        return xls_write(str(args["file_path"]), raw_rows, sheet=args.get("sheet"))

    def _resolve_collision(raw: Any) -> CollisionPolicy:
        if raw is None:
            return collision_policy
        val = str(raw).strip().lower()
        if val == "ask":
            return "ask"
        if val == "auto_rename":
            return "auto_rename"
        raise ValueError(
            f"Unsupported collision policy {raw!r} (expected 'ask' or 'auto_rename')"
        )

    async def _fs_move(args: dict[str, Any]) -> Any:
        policy = _resolve_collision(args.get("collision"))
        res = transfer_path(
            Path(str(args["src"])),
            Path(str(args["dst"])),
            op="move",
            collision_policy=policy,
        )
        return res.__dict__

    async def _fs_copy(args: dict[str, Any]) -> Any:
        policy = _resolve_collision(args.get("collision"))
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
        if notify_fn is None:
            raise RuntimeError(
                "notify tool has no delivery transport configured (notify_fn is None)"
            )
        return bool(notify_fn(user, text))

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