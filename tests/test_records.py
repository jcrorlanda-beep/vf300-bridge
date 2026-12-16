from datetime import date, datetime

import pandas as pd
import pytest
from openpyxl import load_workbook

import records as rec
from zk_client import PUNCH_LABELS, build_records, generate_mock_data, punch_label


class U:
    def __init__(self, user_id, name):
        self.user_id, self.name = user_id, name


class A:
    def __init__(self, user_id, ts, punch, status=1):
        self.user_id, self.timestamp, self.punch, self.status = user_id, ts, punch, status


@pytest.fixture
def sample():
    users = [U("1", "Alice Johnson"), U("2", "Bob Smith"), U("007", "James Bond")]
    atts = [
        A("1", datetime(2026, 12, 1, 8, 0, 5), 0),
        A("1", datetime(2026, 12, 1, 17, 2, 0), 1),
        A("2", datetime(2026, 12, 2, 8, 15, 0), 0),
        A("2", datetime(2026, 12, 2, 12, 0, 0), 2),
        A("007", datetime(2026, 12, 3, 13, 0, 0), 3, status=15),
        A("42", datetime(2026, 12, 4, 9, 0, 0), 4),
        A("1", datetime(2026, 12, 5, 19, 0, 0), 5),
    ]
    return build_records(users, atts)


def test_punch_labels():
    assert PUNCH_LABELS == {0: "Check-In", 1: "Check-Out", 2: "Break-Out", 3: "Break-In",
                            4: "Overtime-In", 5: "Overtime-Out"}
    assert punch_label(9) == "Unknown (9)"
    assert punch_label("x") == "Unknown (x)"


def test_build_records_maps_names_and_labels(sample):
    assert len(sample) == 7
    first = sample[0]
    assert (first.user_id, first.name, first.date_str, first.time_str, first.punch_type) == \
           ("1", "Alice Johnson", "2026-12-01", "08:00:05", "Check-In")
    orphan = [r for r in sample if r.user_id == "42"][0]
    assert orphan.name == "Unknown (42)" and orphan.punch_type == "Overtime-In"
    bond = [r for r in sample if r.user_id == "007"][0]
    assert bond.status == 15 and bond.punch_type == "Break-In"
    assert [r.timestamp for r in sample] == sorted(r.timestamp for r in sample)


def test_filter_by_name_and_id(sample):
    assert {r.user_id for r in rec.filter_records(sample, "alice")} == {"1"}
    assert {r.user_id for r in rec.filter_records(sample, "BOB")} == {"2"}
    assert {r.user_id for r in rec.filter_records(sample, "007")} == {"007"}
    assert len(rec.filter_records(sample, "  ")) == 7
    assert rec.filter_records(sample, "nobody") == []


def test_filter_by_date_range_inclusive(sample):
    out = rec.filter_records(sample, start=date(2026, 12, 2), end=date(2026, 12, 3))
    assert {r.date_str for r in out} == {"2026-12-02", "2026-12-03"} and len(out) == 3
    assert len(rec.filter_records(sample, start=date(2026, 12, 5))) == 1
    assert len(rec.filter_records(sample, end=date(2026, 12, 1))) == 2
    combo = rec.filter_records(sample, "alice", date(2026, 12, 2), None)
    assert len(combo) == 1 and combo[0].punch_type == "Overtime-Out"


def test_filter_invalid_inputs(sample):
    with pytest.raises(ValueError, match="after"):
        rec.filter_records(sample, start=date(2026, 12, 5), end=date(2026, 12, 1))
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        rec.parse_date("12/01/2026", "Start Date")
    assert rec.parse_date("") is None
    assert rec.parse_date(" 2026-12-01 ") == date(2026, 12, 1)


def test_summarize(sample):
    assert rec.summarize(sample) == (7, 4)
    assert rec.summarize([]) == (0, 0)


def test_default_export_name():
    assert rec.default_export_name("xlsx", datetime(2026, 12, 15, 3, 4, 5)) == \
        "VF300_Attendance_20261215_030405.xlsx"


def test_export_csv_roundtrip(sample, tmp_path):
    p = rec.export_csv(sample, tmp_path / "out.csv")
    df = pd.read_csv(p, dtype={"User ID": str}, encoding="utf-8-sig")
    assert list(df.columns) == rec.COLUMNS
    assert len(df) == 7
    assert "007" in df["User ID"].tolist()  # leading zeros preserved
    assert df.iloc[0]["Punch Type"] == "Check-In"


def test_export_excel_roundtrip(sample, tmp_path):
    p = rec.export_excel(sample, tmp_path / "out.xlsx")
    wb = load_workbook(p)
    assert wb.sheetnames == ["Attendance", "Summary"]
    ws = wb["Attendance"]
    assert [c.value for c in ws[1]] == rec.COLUMNS
    assert ws.max_row == 8 and ws.freeze_panes == "A2"
    df = pd.read_excel(p, sheet_name="Summary", dtype={"User ID": str})
    alice = df[df["User ID"] == "1"].iloc[0]
    assert alice["Total Punches"] == 3 and alice["Days Present"] == 2


def test_export_empty(tmp_path):
    rec.export_excel([], tmp_path / "e.xlsx")
    rec.export_csv([], tmp_path / "e.csv")
    assert pd.read_csv(tmp_path / "e.csv").empty


def test_mock_data_is_deterministic():
    u1, a1 = generate_mock_data(end=datetime(2026, 12, 15))
    u2, a2 = generate_mock_data(end=datetime(2026, 12, 15))
    assert len(u1) == 8 and [(a.user_id, a.timestamp) for a in a1] == [(a.user_id, a.timestamp) for a in a2]
    recs = build_records(u1, a1)
    assert {r.punch for r in recs} <= set(range(6))
