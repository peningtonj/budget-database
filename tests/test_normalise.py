"""Pure-function checks for the ingest normalisation: source-file renaming,
agency-name matching, and the per-year figure selection."""
from __future__ import annotations

import os

from build_db import clean_agency
from normalise_db import _NOT_AN_AGENCY_RE, _is_abbrev, _key
from rename_source_files import _paper_name, _workbook_name
import sqlite3

from derive_db import _overlap_kind, build_portfolio_now, fold, name_similarity
from series import stitch_series


def test_workbook_names_gain_year_and_document_type() -> None:
    assert _workbook_name("2017-18 Budget", "ACARA.xlsx") == "2017-18 PBS ACARA.xlsx"
    assert _workbook_name("2019-20 MYEFO", "ACCC - clean.xlsx") == "2019-20 PAES ACCC - clean.xlsx"
    assert _workbook_name("2021-22 Budget", "2021-22 Budget ANSTO.xlsx") == "2021-22 PBS Budget ANSTO.xlsx"


def test_descriptive_workbook_names_are_left_alone() -> None:
    for edition, name in [
        ("2017-18 MYEFO", "ASIC PAES 2017-18.xlsx"),
        ("2024-25 Budget", "2024-25 PB Statement - ACMA.xlsx"),
        ("2019-20 Budget", "2019-20_PBS_Excel_Tables_FFMA - clean.xlsx"),
        ("2017-18 Budget", "2017-18 PBS - Agriculture  without titles.xlsx"),  # double space kept
    ]:
        assert _workbook_name(edition, name) == name


def test_2022_23_budgets_are_told_apart() -> None:
    assert _workbook_name("2022-23 March Budget", "2022-23 PBS Treasury.xlsx") == "2022-23 March PBS Treasury.xlsx"
    assert _workbook_name("2022-23 October Budget", "2022-23 OCT PBS - ACARA.xlsx") == "2022-23 OCT PBS - ACARA.xlsx"
    assert (_workbook_name("2022-23 October Budget", "2022-23_Infra_PBS_15_NGA.xlsx")
            == "October 2022-23_Infra_PBS_15_NGA.xlsx")


def test_renaming_never_changes_the_derived_agency() -> None:
    for edition, name in [
        ("2017-18 Budget", "ACARA.xlsx"),
        ("2021-22 Budget", "2021-22 Budget ANSTO.xlsx"),
        ("2022-23 March Budget", "2022-23 PBS Treasury.xlsx"),
        ("2022-23 October Budget", "2022-23_Infra_PBS_15_NGA.xlsx"),
    ]:
        assert clean_agency(os.path.join("x", _workbook_name(edition, name))) == clean_agency(os.path.join("x", name))


def test_budget_paper_names() -> None:
    assert _paper_name("2026-27 Budget", "2026-27 Budget.pdf") == "2026-27 Budget Paper No. 2.pdf"
    assert _paper_name("2023-24 MYEFO", "2023-24 MYEFO .pdf") == "2023-24 MYEFO.pdf"


def test_agency_key_ignores_presentation() -> None:
    assert _key("Office of the Inspector-General of Aged Care") == _key("Office of the Inspector General of Aged Care")
    assert _key("1. Department of the Treasury") == _key("Department of Treasury")
    assert _key("Attorney-General’s Department") == _key("Attorney-General's Department")
    assert _key("TREASURY") == _key("Treasury")


def test_abbreviations_are_not_display_names() -> None:
    assert _is_abbrev("NDIA") and _is_abbrev("PM&C") and _is_abbrev("SAus")
    assert not _is_abbrev("Comcare") and not _is_abbrev("Services Australia")


def test_row_labels_are_not_agencies() -> None:
    for label in ["Administered receipt/payment",
                  "Reducing Spending on Consultants, Contractors and Labour Hire — One Year Extension (b)",
                  "Supplementary Funding for the Australian Pesticides and Veterinary Medicines Authority"]:
        assert _NOT_AN_AGENCY_RE.search(label)
    for agency in ["Services Australia", "Department of Health, Disability and Ageing", "ATO"]:
        assert not _NOT_AN_AGENCY_RE.search(agency)


def _row(fy, etype, edition, amt):
    return {"fiscal_year": fy, "estimate_type": etype, "edition": edition, "amount_thousands": amt}


def test_stitch_series_prefers_actuals_then_latest_budget() -> None:
    rows = [
        _row("2023-24", "budget", "2023-24 Budget", 100),
        _row("2023-24", "revised_estimate", "2023-24 MYEFO", 110),
        _row("2023-24", "estimated_actual", "2024-25 Budget", 120),
        _row("2023-24", "estimated_actual", "2024-25 MYEFO", 125),
        _row("2026-27", "budget", "2025-26 Budget", 300),
        _row("2026-27", "budget", "2026-27 Budget", 310),
    ]
    got = {r["fiscal_year"]: (r["estimate_type"], r["edition"], r["amount_thousands"]) for r in stitch_series(rows)}
    assert got["2023-24"] == ("estimated_actual", "2024-25 MYEFO", 125)
    assert got["2026-27"] == ("budget", "2026-27 Budget", 310)


def test_stitch_series_skips_superseded_2022_23_actuals() -> None:
    rows = [
        _row("2021-22", "estimated_actual", "2022-23 March Budget", 200),
        _row("2021-22", "estimated_actual", "2022-23 October Budget", 180),
        _row("2021-22", "estimated_actual", "2022-23 MYEFO", 120),
    ]
    assert stitch_series(rows)[0]["edition"] == "2022-23 March Budget"


def test_stitch_series_ignores_a_zero_restatement() -> None:
    rows = [
        _row("2020-21", "estimated_actual", "2021-22 Budget", 14_080_500),
        _row("2020-21", "estimated_actual", "2021-22 MYEFO", 0),
    ]
    assert stitch_series(rows)[0]["amount_thousands"] == 14_080_500


def test_program_names_fold_and_compare() -> None:
    assert fold("Reasonable & Necessary Support for Participants") == fold("Reasonable and necessary support for participants")
    assert name_similarity("Reducing Australia's greenhouse gas emissions",
                           "Reduce Australia's greenhouse gas emissions") >= 0.5
    assert name_similarity("Air Transport", "Surface Transport") < 0.5


def _unit(eds, forecasts=()):
    return {"eds": set(eds), "forecasts": set(forecasts or eds)}


def test_handover_is_sequential_not_concurrent() -> None:
    # Old department restates past figures (no forecasts) in the handover edition.
    old, new = _unit({1, 2, 3, 4}, {1, 2, 3}), _unit({4, 5, 6})
    assert _overlap_kind(old, new)[0] == "sequential"
    # A one-edition restatement nested inside the successor's run.
    assert _overlap_kind(_unit({5}, set()), _unit({5, 6, 7}))[0] == "sequential"


def test_side_by_side_programs_are_concurrent() -> None:
    assert _overlap_kind(_unit({3, 4, 5, 6}), _unit({4, 5, 6, 7}))[0] == "concurrent"


# --- expense lines and transfers -------------------------------------------------

from parse_pbs import appropriation_type, parse_outcome_sheet  # noqa: E402

_HEADER = ["", "2025-26 Estimated actual $'000", "2026-27 Budget $'000", "2027-28 Forward estimate $'000",
           "2028-29 Forward estimate $'000"]


def _sheet(*rows):
    return [["Table 2.1.1: Budgeted expenses for Outcome 1"], ["Outcome 1: Foster a productive labour market"],
            _HEADER, *[list(r) for r in rows]]


def test_appropriation_types() -> None:
    assert appropriation_type("Ordinary annual services (Appropriation Bill (No. 1))") == "ordinary_annual_services"
    assert appropriation_type("Medicare Guarantee Fund Special Account") == "special_account"
    assert appropriation_type("Wage Justice for Early Childhood Education and Care Workers (Special Account) Act 2024") \
        == "special_account"
    assert appropriation_type("A New Tax System (Family Assistance)(Administration) Act 1999") == "special_appropriation"
    assert appropriation_type("Payments to corporate entities") == "payment_to_corporate_entities"


def test_lines_are_captured_and_sum_to_the_program_total() -> None:
    rows = _sheet(
        ["Program 1.1: Employment Services"],
        ["Administered expenses"],
        ["Ordinary annual services (Appropriation Bill (No. 1))", 900, 1000, 1100, 1200],
        ["Special accounts"],
        ["Some Fund Special Account (a)", 100, 200, 0, 0],
        ["Total expenses for Program 1.1", 1000, 1200, 1100, 1200],
        ["(a) Paid from a special appropriation in 2025-26."],
    )
    lines = []
    _, _, recs = parse_outcome_sheet(rows, sheet_name="Table 2.1.1", lines_out=lines)
    assert {r["amount_thousands"] for r in recs if r["fiscal_year"] == "2026-27"} == {1200}
    by_label = {}
    for ln in lines:
        if ln["fiscal_year"] == "2026-27":
            by_label[ln["line_label"]] = ln
    assert by_label["Some Fund Special Account (a)"]["appropriation_type"] == "special_account"
    assert by_label["Some Fund Special Account (a)"]["footnote"].startswith("Paid from a special appropriation")
    assert sum(ln["amount_thousands"] for ln in by_label.values()) == 1200


def test_outcome_level_departmental_expenses_become_a_program() -> None:
    rows = _sheet(
        ["Program 1.1: Employment Services"],
        ["Administered total", 900, 1000, 1100, 1200],
        ["Total expenses for Program 1.1", 900, 1000, 1100, 1200],
        ["Outcome 1 Totals by appropriation type"],
        ["Departmental total", 300, 310, 320, 330],
        ["Total expenses for Outcome 1", 1200, 1310, 1420, 1530],
    )
    lines = []
    _, _, recs = parse_outcome_sheet(rows, sheet_name="Table 2.1.1", lines_out=lines)
    dept = {r["fiscal_year"]: r["amount_thousands"] for r in recs if r["program_number"] == "1.0"}
    assert dept == {"2025-26": 300, "2026-27": 310, "2027-28": 320, "2028-29": 330}
    assert {r["program_name"] for r in recs if r["program_number"] == "1.0"} == {"Departmental (Outcome 1)"}



def _recs(rows):
    lines = []
    _, _, recs = parse_outcome_sheet(rows, sheet_name="Table 2.1.1", lines_out=lines)
    return {(r["program_number"], r["fiscal_year"]): r["amount_thousands"] for r in recs}, lines


def test_departmental_lines_in_the_summary_fill_the_gap() -> None:
    # DHDA layout: no "Departmental total" row, departmental lines listed individually.
    recs, _ = _recs(_sheet(
        ["Program 1.1: Health Policy"],
        ["Ordinary annual services", 900, 1000, 1100, 1200],
        ["Total expenses for Program 1.1", 900, 1000, 1100, 1200],
        ["Outcome 1 totals by appropriation type"],
        ["Administered expenses"],
        ["Ordinary annual services", 900, 1000, 1100, 1200],
        ["Departmental expenses"],
        ["Departmental appropriation", 200, 210, 220, 230],
        ["Expenses not requiring appropriation in the Budget year", 10, 10, 10, 10],
        ["Total expenses for Outcome 1", 1110, 1220, 1330, 1440],
        ["Average staffing level (number)", 3333, 3163],
    ))
    assert recs[("1.0", "2026-27")] == 220


def test_departmental_already_in_programs_is_not_double_counted() -> None:
    # DEWR layout: the departmental total includes a departmental program's own lines.
    recs, _ = _recs(_sheet(
        ["Program 2.1: Skills"],
        ["Administered expenses"],
        ["Ordinary annual services", 900, 1000, 1100, 1200],
        ["Total expenses for Program 2.1", 900, 1000, 1100, 1200],
        ["Program 2.2: Submarine Program"],
        ["Departmental expenses"],
        ["Departmental appropriation", 5, 5, 5, 5],
        ["Total expenses for Program 2.2", 5, 5, 5, 5],
        ["Outcome 2 Totals by appropriation type"],
        ["Departmental total", 305, 315, 325, 335],
        ["Total expenses for Outcome 1", 1205, 1315, 1425, 1535],
    ))
    assert recs[("1.0", "2026-27")] == 310


def test_corporate_payments_only_in_the_summary() -> None:
    # DISR layout: payments to corporate entities left out of programs, added in the summary.
    recs, lines = _recs(_sheet(
        ["Program 1.1: Science"],
        ["Administered expenses"],
        ["Ordinary annual services", 100, 100, 100, 100],
        ["Total expenses for Program 1.1", 100, 100, 100, 100],
        ["Outcome 1 Totals by appropriation type"],
        ["Administered expenses"],
        ["Ordinary annual services", 1100, 1100, 1100, 1100],
        ["Less payments to corporate entities", -1000, -1000, -1000, -1000],
        ["Payments to corporate entities", 1000, 1000, 1000, 1000],
        ["Administered Total", 1100, 1100, 1100, 1100],
        ["Total expenses for Outcome 1", 1100, 1100, 1100, 1100],
    ))
    assert recs[("1.CE", "2026-27")] == 1000
    assert any(ln["appropriation_type"] == "payment_to_corporate_entities" and ln["program_number"] == "1.CE"
               for ln in lines)


def test_programs_without_total_rows_and_outcomes_without_programs() -> None:
    recs, _ = _recs(_sheet(
        ["Program 1.1: Support"],
        ["Administered expenses"],
        ["Ordinary annual services", 5, 0, 0, 0],
        ["Administered total", 5, 0, 0, 0],
        ["Program 1.2: Program support"],
        ["Departmental expenses"],
        ["Departmental appropriation", 200, 225, 170, 175],
        ["Departmental total", 200, 225, 170, 175],
        ["Total expenses for Outcome 1", 205, 225, 170, 175],
        ["Average staffing level (number)", 891, 1083],
    ))
    assert recs[("1.2", "2026-27")] == 225 and recs[("1.1", "2025-26")] == 5
    recs, _ = _recs(_sheet(
        ["Departmental expenses"],
        ["Departmental appropriation", 290, 288, 291, 295],
        ["Departmental total", 290, 288, 291, 295],
        ["Total expenses for Outcome 1", 290, 288, 291, 295],
    ))
    assert recs[("1.1", "2026-27")] == 288


def test_outcome_description_from_nearest_edition_sharing_a_program() -> None:
    import sqlite3
    from normalise_db import fill_outcome_descriptions
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE program_expenses (edition, budget_year, agency, outcome_number, program_name, "
                "outcome_description, outcome_description_source, outcome_description_edition)")
    con.executemany("INSERT INTO program_expenses VALUES (?,?,?,?,?,?,NULL,NULL)", [
        ("2024-25 Budget", "2024-25", "ABS", 1, "Australian Bureau of Statistics", "Old wording"),
        ("2025-26 Budget", "2025-26", "ABS", 1, "Australian Bureau of Statistics", "Informed decisions"),
        ("2026-27 Budget", "2026-27", "ABS", 1, "Australian Bureau of Statistics", None),
        # Same outcome number, no program in common: a different outcome, left blank.
        ("2026-27 Budget", "2026-27", "ABS", 2, "Census", None),
        ("2025-26 Budget", "2025-26", "ABS", 2, "Something else", "Unrelated"),
    ])
    assert fill_outcome_descriptions(con) == (1, 2)
    assert con.execute("SELECT outcome_description, outcome_description_source, outcome_description_edition "
                       "FROM program_expenses WHERE edition='2026-27 Budget' AND outcome_number=1").fetchone() \
        == ("Informed decisions", "other_edition", "2025-26 Budget")
    assert con.execute("SELECT outcome_description FROM program_expenses WHERE edition='2026-27 Budget' "
                       "AND outcome_number=2").fetchone() == (None,)


def test_split_total_label_and_repeated_program_number() -> None:
    recs, _ = _recs(_sheet(
        ["Program 1.1: Old structure"],
        ["Ordinary annual services", 500, 0, 0, 0],
        ["Total expenses for"],
        ["Program 1.1", 500, 0, 0, 0],
        ["Program 1.1: New structure"],
        ["Ordinary annual services", 0, 600, 610, 620],
        ["Total expenses for Program 1.1", 0, 600, 610, 620],
        ["Total expenses for Outcome 1", 500, 600, 610, 620],
    ))
    assert recs[("1.1", "2025-26")] == 500 and recs[("1.1", "2026-27")] == 600


def test_several_outcomes_on_one_sheet() -> None:
    from parse_pbs import _split_outcome_tables
    rows = [["Table 2.1: Budgeted expenses for Outcome 1"], ["x"],
            ["Table 2.4: Budgeted expenses for Outcome 2"], ["y"],
            ["Table 2.4: Budgeted expenses for Outcome 2 (continued)"], ["z"]]
    assert [len(part) for part in _split_outcome_tables(rows)] == [2, 4]



def test_bare_portfolio_names_take_the_name_in_force() -> None:
    from normalise_db import portfolio_in_force
    assert portfolio_in_force("Health", "2021-22 Budget") == "Health"
    assert portfolio_in_force("Health", "2022-23 October Budget") == "Health and Aged Care"
    assert portfolio_in_force("Health", "2025-26 Budget") == "Health and Aged Care"
    assert portfolio_in_force("Health", "2025-26 MYEFO") == "Health, Disability and Ageing"
    assert portfolio_in_force("Industry", "2022-23 March Budget") == "Industry, Science, Energy and Resources"
    assert portfolio_in_force("Education", "2024-25 Budget") == "Education"


def test_ceased_programs_follow_their_outcome_to_todays_portfolio() -> None:
    con = sqlite3.connect(":memory:")
    con.executescript("""
    CREATE TABLE programs (program_id TEXT, portfolio TEXT, last_edition TEXT);
    CREATE TABLE program_estimates (program_id TEXT, edition TEXT, agency TEXT, outcome_number INT,
                                    portfolio TEXT, amount_m REAL);
    CREATE TABLE program_links (program_id TEXT, other_program_id TEXT, link_type TEXT, merged INT);
    INSERT INTO programs VALUES ('ccs', 'Education', 'B'), ('skills', 'Employment', 'B'),
        ('dese1', 'ESE', 'A'), ('dese3', 'ESE', 'A'), ('old', 'Gone', 'A'), ('lone', 'ESE', 'A');
    INSERT INTO program_estimates VALUES
        ('ccs', 'A', 'DESE', 1, 'ESE', 9000), ('dese1', 'A', 'DESE', 1, 'ESE', 300),
        ('skills', 'A', 'DESE', 3, 'ESE', 4000), ('dese3', 'A', 'DESE', 3, 'ESE', 200),
        ('old', 'A', 'Gone Agency', 1, 'Gone', 50), ('lone', 'A', 'Tiny Agency', 1, 'ESE', 5),
        ('ccs', 'B', 'DoE', 1, 'Education', 10000), ('skills', 'B', 'DEWR', 2, 'Employment', 4500);
    INSERT INTO program_links VALUES ('old', 'skills', 'candidate_successor', 0);
    """)
    basis, unplaced = build_portfolio_now(con, {"A": 1, "B": 2})
    now = dict(con.execute("SELECT program_id, portfolio_now || '/' || portfolio_now_basis FROM programs"))
    assert now["ccs"] == "Education/current"
    assert now["dese1"] == "Education/outcome"
    assert now["dese3"] == "Employment/outcome"
    assert now["old"] == "Employment/successor"
    assert now["lone"] is None and unplaced == 1   # its portfolio split evenly: not guessed
