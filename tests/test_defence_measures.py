"""parse_measures.parse_defence_measures_sheet() on synthetic rows shaped
like Defence's own measures tables (one row per measure, $m columns)."""
from __future__ import annotations

from collections import defaultdict

from parse_measures import parse_defence_measures_sheet

N = None


def _totals(recs):
    out = defaultdict(int)
    for r in recs:
        out[(r["measure_name"], r["direction"], tuple(r["programs"]))] += r["amount_thousands"]
    return dict(out)


def test_budget_table_stops_before_other_budget_adjustments() -> None:
    rows = [
        ["Table 2: Defence 2021-22 Budget Measures"],
        [],
        [N, "Program", "2020-21 Estimated Actual $m", "2021-22 Budget Estimate $m",
         "2022-23 Forward Estimate $m", "Total Forward Estimates $m"],
        ["Departmental Budget Measures"],
        ["Receipt Measures"],
        ["Australian Defence Force operations in Afghanistan", "1.2", 0, -4.6, 0, -4.6],
        ["Total Receipt Measures", N, 0, -4.6, 0, -4.6],
        ["Payment Measures"],
        ["Australian Defence Force operations in Afghanistan", "1.2", 0, 127.3, -45.4, 81.9],
        ["Digital Economy Strategy [c][d]", "2.11", "-", "-", "-", 0],
        ["Newcastle Airport Improvements", "2.10", 0, 10, 56.098, 66.098],
        ["Total Departmental Budget Measures", N, 0, 139.2, 25.4, 166.1],
        ["Other Budget Adjustments"],
        ["Foreign Exchange", "Various", -392.5, -745.9, -878.6, -3623.0],
    ]
    recs = parse_defence_measures_sheet(rows, "Defence")
    assert _totals(recs) == {
        ("Australian Defence Force operations in Afghanistan", "receipt", ("1.2",)): -4600,
        ("Australian Defence Force operations in Afghanistan", "payment", ("1.2",)): 81900,
        ("Newcastle Airport Improvements", "payment", ("2.10",)): 66098,
    }
    assert not any(r["measure_name"] == "Foreign Exchange" for r in recs)


def test_split_administered_departmental_lines_belong_to_the_measure_above() -> None:
    rows = [
        ["Table 2: Defence 2022-23 October Budget Measures"],
        [N, "Program", "2022-23 Budget Estimate $m", "2023-24 Forward Estimate $m", "Total $m"],
        ["Payment Measures"],
        ["Improving Home Ownership for Defence Personnel and Veterans [a]"],
        ["Departmental ", "Various", -4.8, -11.3, -16.1],
        ["Administered", "2.22", 5.8, 13.5, 19.3],
        ["Cyber Hubs pilot - extension", "2.11", 7.1, 0, 7.1],
        ["Total Departmental Payment Measures", N, 1.0, 2.2, 3.2],
    ]
    totals = _totals(parse_defence_measures_sheet(rows, "Defence"))
    name = "Improving Home Ownership for Defence Personnel and Veterans"
    assert totals[(name, "payment", ())] == -16100
    assert totals[(name, "payment", ("2.22",))] == 19300
    assert totals[("Cyber Hubs pilot - extension", "payment", ("2.11",))] == 7100
    assert not any(k[0] in ("Administered", "Departmental") for k in totals)


def test_thousands_header_is_not_scaled() -> None:
    rows = [
        ["Table 1: Defence 2022-23 Additional estimates measures [a]"],
        [N, "Program", "2022-23 Revised Estimate $'000", "2023-24 Forward Estimate $'000",
         "Total  Forward Estimates $'000"],
        ["Payment measures"],
        ["Australian Defence Force Deployments", "Various", 37367.22, 0, 37367.22],
        ["Total payment measures", N, 37367.22, 0, 37367.22],
        ["Other Departmental budget adjustments"],
        ["Foreign Exchange", "Various", 358781.253, 0, 358781.253],
    ]
    assert _totals(parse_defence_measures_sheet(rows, "Defence")) == {
        ("Australian Defence Force Deployments", "payment", ()): 37367,
    }


def test_non_defence_tables_are_ignored() -> None:
    rows = [
        ["Table 1.2: Department of Health 2024-25 Budget Measures"],
        [N, "Program", "2024-25 $'000", "2025-26 $'000"],
        ["Some measure", "1.1", 5, 6],
    ]
    assert parse_defence_measures_sheet(rows, "Health") == []
