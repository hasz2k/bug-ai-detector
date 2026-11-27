from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.fonts import addMapping
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

BASE_DIR = Path(__file__).resolve().parent.parent
REPORTS_DIR = BASE_DIR / "reports"

TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
CSV_HEADER = ["Timestamp", "Label", "Confidence", "Top", "Left", "Width", "Height"]
BBOX_KEYS = ("top", "left", "width", "height")

PDF_TABLE_HEADER = ["Label", "Confidence", "Position (Top, Left)"]
PDF_COLUMN_RATIOS = (0.42, 0.21, 0.37)

Detection = dict[str, Any]

# Helvetica w reportlab nie ma polskich znaków (ą, ł, ż...) — szukamy fontu TTF w systemie.
_FONT_CANDIDATES = (
    ("/usr/share/fonts/TTF/DejaVuSans.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/noto/NotoSans-Regular.ttf", "/usr/share/fonts/noto/NotoSans-Bold.ttf"),
    ("/usr/share/fonts/liberation/LiberationSans-Regular.ttf", "/usr/share/fonts/liberation/LiberationSans-Bold.ttf"),
    ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
)


def _register_fonts() -> tuple[str, str]:
    for regular, bold in _FONT_CANDIDATES:
        if Path(regular).is_file() and Path(bold).is_file():
            pdfmetrics.registerFont(TTFont("ReportSans", regular))
            pdfmetrics.registerFont(TTFont("ReportSans-Bold", bold))
            for b, i in ((0, 0), (0, 1)):
                addMapping("ReportSans", b, i, "ReportSans")
            for b, i in ((1, 0), (1, 1)):
                addMapping("ReportSans", b, i, "ReportSans-Bold")
            return "ReportSans", "ReportSans-Bold"
    return "Helvetica", "Helvetica-Bold"


FONT, FONT_BOLD = _register_fonts()


def _styles() -> Any:
    sheet = getSampleStyleSheet()
    for name in ("Normal", "Heading1", "Heading2"):
        sheet[name].fontName = FONT_BOLD if name.startswith("Heading") else FONT
    return sheet


def _report_path(session_id: str, extension: str, reports_dir: Path) -> Path:
    if not SESSION_ID_PATTERN.fullmatch(session_id):
        raise ValueError(
            "session_id może zawierać tylko litery, cyfry, '-' i '_' (maks. 64 znaki)"
        )
    reports_dir.mkdir(parents=True, exist_ok=True)
    return reports_dir / f"report_{session_id}.{extension}"


def _csv_safe(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def generate_csv_report(
    session_id: str,
    detections: list[Detection],
    reports_dir: Path = REPORTS_DIR,
) -> Path:
    path = _report_path(session_id, "csv", reports_dir)
    timestamp = datetime.now().strftime(TIMESTAMP_FORMAT)

    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(CSV_HEADER)
        for det in detections:
            bbox = det.get("bbox", {})
            row = [
                timestamp,
                det.get("label", ""),
                det.get("confidence", 0.0),
                *(bbox.get(key, "") for key in BBOX_KEYS),
            ]
            writer.writerow([_csv_safe(value) for value in row])

    return path


def _build_detections_table(detections: list[Detection], available_width: float) -> Table:
    rows = [PDF_TABLE_HEADER]
    for det in detections:
        bbox = det.get("bbox", {})
        rows.append([
            det.get("label", "Unknown"),
            f"{det.get('confidence', 0):.0%}",
            f"{bbox.get('top', '0%')}, {bbox.get('left', '0%')}",
        ])
    if not detections:
        rows.append(["No detections", "", ""])

    column_widths = [available_width * ratio for ratio in PDF_COLUMN_RATIOS]
    table = Table(rows, colWidths=column_widths, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
        ("FONTNAME", (0, 0), (-1, 0), FONT_BOLD),
        ("FONTNAME", (0, 1), (-1, -1), FONT),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 8),
        ("BACKGROUND", (0, 1), (-1, -1), colors.HexColor("#F8FAFC")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
    ]))
    return table


def generate_pdf_report(
    session_id: str,
    target_url: str,
    detections: list[Detection],
    reports_dir: Path = REPORTS_DIR,
) -> Path:
    path = _report_path(session_id, "pdf", reports_dir)
    doc = SimpleDocTemplate(str(path), pagesize=letter)
    styles = _styles()
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Heading1"],
        fontName=FONT_BOLD,
        fontSize=18,
        textColor=colors.HexColor("#1E293B"),
        spaceAfter=12,
    )

    metadata = [
        ("Session ID", session_id),
        ("Target URL", target_url),
        ("Date", datetime.now().strftime(TIMESTAMP_FORMAT)),
    ]

    story: list[Any] = [Paragraph("Bug AI Detector — Executive Report", title_style)]
    story.extend(
        Paragraph(f"<b>{name}:</b> {escape(value)}", styles["Normal"])
        for name, value in metadata
    )
    story.append(Spacer(1, 16))
    story.append(_build_detections_table(detections, doc.width))

    doc.build(story)
    return path


# --- Raport z audytu agenta Playwright --------------------------------------
AUDIT_CSV_HEADER = ["Step", "Action", "URL", "Label", "Class", "Confidence", "Top", "Left", "Width", "Height", "Screenshot"]


def _audit_rows(steps: list[dict[str, Any]], only_bugs: bool) -> list[tuple[dict[str, Any], Detection]]:
    rows = []
    for step in steps:
        for det in step.get("detections", []):
            if only_bugs and not det.get("is_bug"):
                continue
            rows.append((step, det))
    return rows


def generate_audit_reports(
    session_id: str,
    target_url: str,
    steps: list[dict[str, Any]],
    reports_dir: Path = REPORTS_DIR,
) -> tuple[Path, Path]:
    """Raport audytu: CSV ze wszystkimi bugami + PDF ze zrzutami kroków, w których wykryto bugi.

    Każdy krok: {"index", "action", "message", "url", "screenshot" (ścieżka lub None), "detections"}.
    """
    csv_path = _report_path(f"audit_{session_id}", "csv", reports_dir)
    pdf_path = _report_path(f"audit_{session_id}", "pdf", reports_dir)
    bug_rows = _audit_rows(steps, only_bugs=True)

    with csv_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(AUDIT_CSV_HEADER)
        for step, det in bug_rows:
            bbox = det.get("bbox", {})
            shot = step.get("screenshot")
            row = [
                step.get("index"), step.get("action"), step.get("url"),
                det.get("label", ""), det.get("class", ""), round(float(det.get("confidence", 0.0)), 4),
                *(bbox.get(key, "") for key in BBOX_KEYS),
                Path(shot).name if shot else "",
            ]
            writer.writerow([_csv_safe(value) for value in row])

    doc = SimpleDocTemplate(str(pdf_path), pagesize=letter)
    styles = _styles()
    title_style = ParagraphStyle(
        "AuditTitle", parent=styles["Heading1"], fontName=FONT_BOLD, fontSize=18,
        textColor=colors.HexColor("#1E293B"), spaceAfter=12,
    )
    bug_steps = [s for s in steps if any(d.get("is_bug") for d in s.get("detections", []))]
    total_objects = sum(len(s.get("detections", [])) for s in steps)

    story: list[Any] = [Paragraph("Bug AI Detector — Playwright Audit Report", title_style)]
    for name, value in (
        ("Session ID", session_id),
        ("Target URL", target_url),
        ("Date", datetime.now().strftime(TIMESTAMP_FORMAT)),
        ("Steps analysed", str(len(steps))),
        ("UI objects detected", str(total_objects)),
        ("Visual bugs detected", str(len(bug_rows))),
        ("Steps with bugs", str(len(bug_steps))),
    ):
        story.append(Paragraph(f"<b>{name}:</b> {escape(value)}", styles["Normal"]))
    story.append(Spacer(1, 12))

    if not bug_steps:
        story.append(Paragraph("No visual bugs detected during this session.", styles["Normal"]))

    for step in bug_steps:
        bugs = [d for d in step["detections"] if d.get("is_bug")]
        story.append(PageBreak())
        story.append(Paragraph(
            f"Step {step.get('index')}: {escape(str(step.get('message') or step.get('action')))}",
            styles["Heading2"],
        ))
        story.append(Paragraph(f"<b>URL:</b> {escape(str(step.get('url', '')))}", styles["Normal"]))
        story.append(Spacer(1, 8))
        shot = step.get("screenshot")
        if shot and Path(shot).is_file():
            img = Image(str(shot))
            scale = doc.width / img.imageWidth
            img.drawWidth, img.drawHeight = doc.width, img.imageHeight * scale
            story.append(img)
            story.append(Spacer(1, 8))
        story.append(_build_detections_table(bugs, doc.width))

    doc.build(story)
    return pdf_path, csv_path
