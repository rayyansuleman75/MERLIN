# OmniParser V2.0 Baseline Notes (`M0.3` / `BOOT-09`)

- **Date:** 2026-12-20
- **Environment:** Google Colab Free T4 GPU (`Python 3.13`), `microsoft/OmniParser` repo + `microsoft/OmniParser-v2.0` MIT-licensed weights (`icon_detect_v3/model.pt` YOLOv9-E + `icon_caption_florence` Florence-2), `easyocr` (`['en']`), `BOX_TRESHOLD=0.05`, `iou_threshold=0.7`.
- **Deployment / maintenance friction observed (relevant to `OCRV-04`):**
  1. Official HuggingFace Space (`microsoft/OmniParser-v2`) failed server-side with `Error: No API found`.
  2. Colab's `requirements.txt` caused a `numpy` 1.x/2.x ABI crash (`Expected 96 from C header, got 88 from PyObject`), requiring forced `numpy>=2.0,<3` alignment + session restart.
  3. Upstream `util/utils.py` eagerly instantiated `PaddleOCR` with removed 2.x args (`use_gpu`, etc.), crashing on PaddleOCR 3.x (OmniParser issue #329) even though `use_paddleocr=False`.
  4. Colab's `transformers 5.24.1` broke `microsoft/Florence-2-base` remote code (`forced_bos_token_id`); pinning `transformers==4.57.6` then required two more patches: `attn_implementation="eager"` (`_supports_sdpa`) and `use_cache=False` (`past_key_values` `NoneType`).

## Quantitative Summary (6 Screenshots + 1 Earlier Notepad Run)

| # | Target | Resolution | Latency | Total | Text (OCR) | Icon (YOLO+Caption) |
|---|---|---|---:|---:|---:|---:|
| 1 | Notepad (`View` menu open) | `1426×721` | `0.91 s` | 46 | 7 | 39 |
| 2 | Paint (toolbar + hand-drawn circle) | `1518×855` | `0.91 s` | 73 | 5 | 68 |
| 3 | VSCode (`pad_notes.md` open) | `1920×1008` | `5.58 s` | 267 | 154 | 113 |
| 4 | `the-internet.herokuapp.com/login` | `1920×1008` | `1.23 s` | 40 | 14 | 26 |
| 5 | `Toffeeshare.com` (active share + QR + Urdu ad) | `1920×1008` | `1.62 s` | 64 | 13 | 51 |
| 6 | GitHub (`MERLIN` repo, dark mode) | `1920×1008` | `2.35 s` | 126 | 38 | 88 |

*Summary (6 runs): min `0.91 s` · median `1.43 s` · max `5.58 s` *(GPU inference only; excludes upload/network/Colab cold start)*. Earlier Notepad run without open menu: `1426×721`, `0.94 s` (`0.26 s` captioning), 37 elements.*

## Per-Screenshot Output Quality Observations

1. **Notepad (`0.91 s`, 46 elements):** Accurately boxed `File`, `Edit`, `View`, `Zoom`, `Zoom in/out`, `Restore default zoom`, `Status bar`, `Word wrap`, `Markdown`, `Bold`, `Italic`, `Strikethrough`, `Link`, `Settings`, `Account`, `Close`/`Maximize`/`Minimize`, and status-bar labels. Weaknesses: OCR garbled formatting bar (`'B I & @ € ~'`, `'H1 ~'`, `'t ~ . 0'`); Florence-2 hallucinated toolbar/border slivers (`'Show Window Help'`, `'Compass'`, `'Marketing'`, `'View as lower shelf'`, `'Add New Project Project'`, `'a ruler.'`, `'A log.'`, `'Empty'`); status-bar text flagged `interactivity=True`.
2. **Paint (`0.91 s`, 73 elements):** Cleanly read top ribbon groups (`File`, `Edit`, `View`, `Selection`, `Image`, `Tools`, `Brushes`, `Shapes`, `Colors`, `Copilot`, `Layers`, `Save`, `Redo`, `Text`, `Color picker tool.`). Weaknesses: **the entire drawing canvas + black circle was boxed as one `interactive=True` `'Circle'` icon (`bbox=[0.170, 0.346, 0.996, 0.925]`)**; color swatches mislabeled as `'online or active status.'`, `'recording or playing a song.'`, `'a loading or buffering indicator.'`, or generic `'a single button that is not selected.'`; edge slivers produced SVG garbage (`'M0,5L0,9 5,5z'`, `'So-0'`).
3. **VSCode (`5.58 s`, 267 elements):** Dense text caused **6× slower latency** and **267 elements** (would bloat compact-state token budgets if used raw). OCR dropped filename dots (`DECISIONSmd`, `RISKmd`, `pad_notesmd`), misread `File` as `'Eile'`, and turned `'D:\pad_test.txt'` into `'D: Ipad_test.txt'`. Hallucinated sidebar/toolbar icons (`'World War Z'`, `'Photos'`, `'Map'`, `'Travel Route'`, `'Cranberry Link'`, `'Solar Panel'`, `'Payment Management'`, `'AudioAudioAudio'`, `'GuyGuy'`, `'Microsoft 365'`).
4. **`the-internet.herokuapp.com/login` (`1.23 s`, 40 elements):** Correctly boxed `Login` button, `Username` box, and `Password` box — **but both text inputs received identical generic captions (`'A blank space for text or image.'`) with no field binding and no `IsPassword` flag**, unlike UIA (`BOOT-07`), which returned `AutomationId: username`/`password`, `LabeledBy`, and `IsPassword=True`. Margin sliver emitted `'M0,0L0,5 4.5,5z'`; footer clipped/mislabeled (`'Sunkist'`, `'A graph or graphette tool.'`).
5. **`Toffeeshare.com` (`1.62 s`, 64 elements):** Detected nav links, `Download`, `Nearby devices`, QR code (`'QR code scanner.'`), social share icons, and active share metadata (`a828f2a2490.pdf`, `2.62 MB`, active share URL redacted). **Critical `C-8` / `SEC-3` finding:** an embedded **Urdu/RTL Google AdSense banner** (`1,024 USDT` / Bitunix) was completely garbled by English-only OCR into `'1 DiLuiU 1,024USDT -LbI 240128 444 3f07dus Xuij 94 Uf '` and marked **`interactive=True`**.
6. **GitHub (`2.35 s`, 126 elements):** Cleanly read top repo nav tabs (`Code`, `Issues`, `Pull requests`, `Actions`, `Projects`, `Wiki`, `Security and quality`, `Insights`, `Settings`), `Pin`/`Watch`/`Fork`/`Star`, `main`, `Add file`, and folder names (dot stripped from `.github`). Severe icon hallucinations (`'CatCat'`, `'GuyGuy'`, `'Overwatching'`, `'hospital or medical services.'` ×2, `'Tools for cooking and cooking utensils.'`, `'Ticket keeper'`, `'horton protection'`, `'Handsome'`, `'a music player.'`).

## Overall Verdict (`BOOT-09`)
- **PASS (baseline complete).** OmniParser V2.0 finds visual icons reasonably well (~0.9–1.6 s on uncluttered UIs), **but** produces zero semantic identifiers (`AutomationId`, `IsEnabled`, `IsPassword`, `ValuePattern`), explodes on text-dense UIs (267 elements / 5.58 s on VSCode), confuses canvas content & third-party ads with interactive controls, breaks on Urdu/RTL text with default English OCR, and requires significant dependency patching to run on modern Python/Colab stacks.
- **Architectural confirmation:** Structure-first (`DOM → UIA`) remains MERLIN's primary tier; OmniParser/vision belongs strictly at **Tier-3 escalation (`<5%`, `NFR-6`)**, never as the default loop.