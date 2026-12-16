"""Filtering, summarising and exporting of attendance records (no GUI / device deps)."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Optional

import pandas as pd

from zk_client import AttendanceRecord

COLUMNS = ["User ID", "Employee Name", "Date", "Time", "Punch Type", "Status Code"]


def parse_date(text: str, field: str = "Date") -> Optional[date]:
    """Parse YYYY-MM-DD; empty -> None; invalid -> ValueError with a clear message."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"{field} must be in YYYY-MM-DD format (got '{text}')") from None


def filter_records(records: Iterable[AttendanceRecord], search: str = "",
                   start: Optional[date] = None, end: Optional[date] = None) -> list[AttendanceRecord]:
    """Case-insensitive search on name or user ID + inclusive date range."""
    if start and end and start > end:
        raise ValueError("Start Date is after End Date")
    q = (search or "").strip().lower()
    out = []
    for r in records:
        d = r.timestamp.date()
        if start and d < start:
            continue
        if end and d > end:
            continue
        if q and q not in r.name.lower() and q not in r.user_id.lower():
            continue
        out.append(r)
    return out


def summarize(records: Iterable[AttendanceRecord]) -> tuple[int, int]:
    """Return (total_records, unique_employees)."""
    records = list(records)
    return len(records), len({r.user_id for r in records})


def to_row(r: AttendanceRecord) -> tuple:
    return (r.user_id, r.name, r.date_str, r.time_str, r.punch_type, r.status)


def to_dataframe(records: Iterable[AttendanceRecord]) -> pd.DataFrame:
    df = pd.DataFrame([to_row(r) for r in records], columns=COLUMNS)
    df["User ID"] = df["User ID"].astype(str)  # keep leading zeros
    return df


def default_export_name(ext: str, now: Optional[datetime] = None) -> str:
    now = now or datetime.now()
    return f"VF300_Attendance_{now.strftime('%Y%m%d_%H%M%S')}.{ext.lstrip('.')}"


def export_csv(records: Iterable[AttendanceRecord], path) -> Path:
    path = Path(path)
    # utf-8-sig so Excel opens non-ASCII names correctly
    to_dataframe(records).to_csv(path, index=False, encoding="utf-8-sig")
    return path


def export_excel(records: Iterable[AttendanceRecord], path) -> Path:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    path = Path(path)
    records = list(records)
    df = to_dataframe(records)
    summary = (df.groupby(["User ID", "Employee Name"]).agg(
        **{"Total Punches": ("Date", "size"), "Days Present": ("Date", "nunique"),
           "First Date": ("Date", "min"), "Last Date": ("Date", "max")}).reset_index()
        if not df.empty else pd.DataFrame(columns=["User ID", "Employee Name", "Total Punches",
                                                   "Days Present", "First Date", "Last Date"]))

    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="Attendance", index=False)
        summary.to_excel(writer, sheet_name="Summary", index=False)
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="1F6AA5")
        for ws, frame in ((writer.sheets["Attendance"], df), (writer.sheets["Summary"], summary)):
            ws.freeze_panes = "A2"
            if ws.max_row > 1:
                ws.auto_filter.ref = ws.dimensions
            for cell in ws[1]:
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal="center")
            for i, col in enumerate(frame.columns, start=1):
                width = max([len(str(col))] + [len(str(v)) for v in frame[col].tolist()])
                ws.column_dimensions[get_column_letter(i)].width = min(width + 3, 50)
    return path
