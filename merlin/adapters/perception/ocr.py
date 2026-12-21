"""Local Windows.Media.Ocr wrapper producing text + bounding boxes (OCRV-01, FS-7)."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from merlin.core.compact import ElementRecord

_DEFAULT_SCRIPT = Path(__file__).with_name("_win_ocr.ps1")


class OcrUnavailableError(RuntimeError):
    """Raised when Windows.Media.Ocr is unavailable on the host OS."""


class OcrWord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    bounds: tuple[int, int, int, int]


class OcrLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    bounds: tuple[int, int, int, int]
    words: tuple[OcrWord, ...] = ()


class OcrResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    language: str
    text: str
    lines: tuple[OcrLine, ...]
    latency_ms: float = Field(ge=0.0)


def _as_list(raw: Any) -> list[Any]:
    """Normalize PowerShell 5.1 ConvertTo-Json single-item dict vs list output."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    return [raw]


def _to_bounds(raw: Any) -> tuple[int, int, int, int]:
    if not isinstance(raw, list) or len(raw) != 4:
        raise ValueError(f"Invalid OCR bounding box: {raw!r}")
    return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))


def ocr_result_to_elements(result: OcrResult) -> tuple[ElementRecord, ...]:
    """Convert OCR lines into pseudo-ElementRecords for the narrow waist (OCRV-01)."""
    records: list[ElementRecord] = []
    for idx, line in enumerate(result.lines, start=1):
        records.append(
            ElementRecord(
                role="text",
                label=line.text,
                interactive=True,
                bounds=line.bounds,
                selector_hint=f"ocr:id={idx}",
                attributes={"source": "ocr", "language": result.language},
            )
        )
    return tuple(records)


class WindowsOcrEngine:
    """Runs Windows.Media.Ocr via built-in Windows PowerShell 5.1 WinRT bridge."""

    def __init__(self, *, script_path: Path = _DEFAULT_SCRIPT) -> None:
        self._script_path = script_path

    def recognize_image(
        self,
        image_path: Path,
        *,
        offset: tuple[int, int] = (0, 0),
        language_tag: str | None = None,
        timeout_s: float = 15.0,
    ) -> OcrResult:
        """Recognize text and bounding boxes from a local image file."""
        if sys.platform != "win32":
            raise OcrUnavailableError("Windows.Media.Ocr requires Windows")
        if not image_path.is_file():
            raise FileNotFoundError(f"OCR image not found: {image_path}")
        if not self._script_path.is_file():
            raise FileNotFoundError(f"OCR bridge script not found: {self._script_path}")

        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(self._script_path),
            "-ImagePath",
            str(image_path),
            "-OffsetX",
            str(offset[0]),
            "-OffsetY",
            str(offset[1]),
        ]
        if language_tag:
            cmd.extend(["-LanguageTag", language_tag])

        t0 = time.perf_counter()
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s,
            check=False,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0

        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip()
            raise RuntimeError(f"Windows.Media.Ocr failed (rc={proc.returncode}): {err}")

        stdout = proc.stdout.strip()
        if not stdout:
            raise RuntimeError("Windows.Media.Ocr produced empty output")

        payload: dict[str, Any] = json.loads(stdout.splitlines()[-1])
        if not bool(payload.get("available", False)):
            raise OcrUnavailableError(str(payload.get("reason", "OCR engine unavailable")))

        lines: list[OcrLine] = []
        for raw_line in _as_list(payload.get("lines")):
            words = tuple(
                OcrWord(text=str(w["text"]), bounds=_to_bounds(w["bounds"]))
                for w in _as_list(raw_line.get("words"))
            )
            lines.append(
                OcrLine(
                    text=str(raw_line["text"]),
                    bounds=_to_bounds(raw_line["bounds"]),
                    words=words,
                )
            )

        return OcrResult(
            language=str(payload.get("language", "")),
            text=str(payload.get("text", "")),
            lines=tuple(lines),
            latency_ms=round(latency_ms, 2),
        )