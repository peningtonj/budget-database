"""parse_pbs.py's Defence-style 'Cost Summary for Program N.M' branch and
find_column_map()'s no-estimated-actual fallback, on synthetic sheet rows
shaped like the real Defence / ASA / PAES tables."""
from __future__ import annotations

from parse_pbs import find_column_map, parse_cost_summary_sheet

N = None


def _by_year(records, program_number):
    return {(r["fiscal_year"], r["estimate_type"]): r["amount_thousands"]
            for r in records if r["program_number"] == program_number}


def test_defence_cost_summary_blocks_take_total_operating_expenses() -> None:
    header = [
        [N, "2025-26", "2026-27", "2027-28"],
        [N, "Estimated\nActual", "Budget\n Estimate", "Forward\n Estimate"],
        [N, "$'000", "$'000", "$'000"],
    ]
    rows = [
        ["Table 13: Cost Summary for Program 1.1 - Operations Contributing to the Safety of the Immediate Neighbourhood [a]"],
        *header,
        ["Expenses funded by appropriation and own source revenue"],
        ["  Suppliers", 69861.4, 130333.1, 41],
        [N, 69861.4, 130333.1, 41],
        ["Total operating expenses", 69861.4, 130333.1, 41],
        ["Capital expenditure funded by appropriation and own source revenue"],
        ["Total capital expenditure", 500, 600, 700],
        ["Program 1.1 - Operations Contributing to the Safety of the Immediate Neighbourhood", 70361.4, 130933.1, 741],
        [],
        ["Table 39: Cost Summary for Program 2.20 Defence Force Superannuation Benefits and "
         "Cost Summary for Administered Program 2.21 Defence Force Superannuation Nominal Interest"],
        *header,
        ["Total operating expenses", 10, 20, 30],
    ]
    recs = parse_cost_summary_sheet(rows)

    assert _by_year(recs, "1.1") == {
        ("2025-26", "estimated_actual"): 69861,
        ("2026-27", "budget"): 130333,
        ("2027-28", "forward_estimate"): 41,
    }
    names = {r["program_number"]: r["program_name"] for r in recs}
    assert names["1.1"] == "Operations Contributing to the Safety of the Immediate Neighbourhood"
    # A two-program table is recorded under its first program only.
    assert names["2.20"] == "Defence Force Superannuation Benefits"


def test_pre_2020_layout_uses_total_expenses_not_net_cost() -> None:
    rows = [
        ["Table 16: Cost Summary for Program 2.1 Strategic Policy and Intelligence"],
        [],
        [N, "2017-18  Estimated Actual $'000", "2018-19  Budget Estimate $'000", "2019-20  Forward Estimate $'000"],
        ["Expenses"],
        ["Employees", 354338, 166373, 167315],
        ["Total expenses", 1169245, 766318, 712960],
        ["Income"],
        ["Total income", 6789, 7125, 7738],
        ["Program 2.1 Strategic Policy and Intelligence", 1162456, 759193, 705222],
    ]
    assert _by_year(parse_cost_summary_sheet(rows), "2.1")[("2018-19", "budget")] == 766318


def test_asa_style_program_line_under_budgeted_expenses_title() -> None:
    rows = [
        ["Table 3: Budgeted Expenses for Outcome 1"],
        [N, "2025-26 Estimated Actual $'000", "2026-27 Budget Estimate  $'000", "2027-28 Forward Estimate $'000"],
        ["Program 1.1 - Nuclear-Powered Submarines"],
        ["Employees", 160261, 243558, 296458],
        ["Total operating expenses", 381725, 505675, 586870],
        ["Total funded expenditure for Program 1.1 [c]", 385400, 512501, 593500],
    ]
    recs = parse_cost_summary_sheet(rows)
    assert _by_year(recs, "1.1")[("2026-27", "budget")] == 505675
    assert recs[0]["program_name"] == "Nuclear-Powered Submarines"


def test_plain_program_lines_ignored_outside_budgeted_expenses_tables() -> None:
    # Defence's "Total Budgeted Resources Available for Outcome 1" lists
    # programs as plain "Program 1.1 - ..." lines too -- not cost summaries.
    rows = [
        ["Table 12: Total Budgeted Resources Available for Outcome 1"],
        [N, "2025-26 Estimated Actual", "2026-27 Budget Estimate", "2027-28 Forward Estimate"],
        ["Program 1.1 - Operations Contributing to the Safety of the Immediate Neighbourhood"],
        ["  Expenditure funded by appropriations", 69861, 130333, 41],
        ["Total operating expense (incl. repayment of lease liabilities)", 1, 2, 3],
    ]
    assert parse_cost_summary_sheet(rows) == []


def test_column_map_falls_back_when_paes_has_no_actual_column() -> None:
    rows = [
        ["Tabel 18: Cost Summary for Program 1.1 Operations"],
        [],
        [N, "2017-18 Budget Estimate $'000", "2017-18 Revised Estimate $'000", "Variation $'000",
         "2018-19 Forward Estimate $'000", "2019-20 Forward Estimate $'000"],
        ["Total expenses", 792, 39754, 38962, 0, 0],
    ]
    _, cmap = find_column_map(rows)
    assert cmap == {
        1: ("2017-18", "budget"),
        2: ("2017-18", "revised_estimate"),
        4: ("2018-19", "forward_estimate"),
        5: ("2019-20", "forward_estimate"),
    }
    assert find_column_map(rows, allow_fallback=False) == (None, {})


def test_column_map_falls_back_for_first_year_paes_with_budget_and_forwards_only() -> None:
    rows = [
        [N, "2025-26 Budget Estimate $'000", "2026-27 Forward Estimate $'000", "2027-28 Forward  Estimate $'000"],
        ["Total operating expenses", 29309, 50401, 63673],
    ]
    _, cmap = find_column_map(rows)
    assert [t for _, t in sorted(cmap.values())] == ["budget", "forward_estimate", "forward_estimate"]


def test_estimated_actual_header_still_preferred_over_fallback() -> None:
    rows = [
        ["Table 1.2: Appropriation Bill (No. 3)"],
        [N, "2017-18 Budget Estimate", "2017-18 Revised Estimate"],
        [N, 1, 2],
        [],
        [N, "2016-17 Estimated actual", "2017-18 Budget", "2018-19 Forward estimate"],
        ["Total expenses", 5, 6, 7],
    ]
    _, cmap = find_column_map(rows)
    assert ("2016-17", "estimated_actual") in cmap.values()
