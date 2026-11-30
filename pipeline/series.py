"""
Which program-expense figure to show for each fiscal year, shared between
normalise_db.py (which precomputes it into program_expense_series at
ingest time) and backend/measures/views.py (which still stitches ad-hoc
groupings -- a whole agency, outcome or portfolio -- on request).

Kept dependency-free (no Django), like portfolio_aliases.py, so the
ingest scripts can import it directly.

program_expenses holds every edition's own statement of every year it
mentions, so the same fiscal year appears many times -- a Budget's
forward estimate, the next Budget's estimated actual, a PAES actual. Summing
across editions multiplies a program's spending; stitch_series() picks the
one most authoritative figure per fiscal year instead.
"""
from collections import defaultdict

# The latest ingested Budget edition -- its own "budget" and "forward_estimate"
# rows are the government's most up to date prediction for years not yet
# covered by an estimated_actual. Update this each time a newer Budget is
# ingested into program_expenses.
LATEST_BUDGET_EDITION = "2026-27 Budget"

# 2022-23 October Budget is the one edition whose own estimated_actual is
# never used -- not preferred over another edition's for the same fiscal
# year, and not even used as a last-resort fallback when no other edition
# covers that year for a given program (confirmed superseded once normal
# annual reporting resumed with the 2023-24 Budget; if a program's own
# portfolio/outcome happened to change right at that boundary, a genuine
# blank for that year is more honest than borrowing a since-superseded
# figure). Shared by stitch_series and program_estimate_history's own
# actual_series (views.py) -- keep both in sync with this, not a local copy.
#
# 2022-23 MYEFO is excluded for the same reason: it sits inside that exact
# same turbulent portfolio-transition window (the 2022 election's mid-year
# machinery-of-government changes), and its own "Actual expenses" column
# restates 2021-22 a *third* time -- confirmed via direct inspection
# (ACQSC "Quality Aged Care Services": $202.3m March Budget / $173.1m
# October Budget / $121.2m MYEFO; ADHA "Digital Health": $305.8m / $323.3m
# / $238.0m) that its figures are yet another, still-lower restatement,
# not a settling-down toward one stable number. It would otherwise win the
# stitch_series dict-overwrite race for that one row despite being
# chronologically last: `.order_by("edition")` sorts "2022-23 MYEFO"
# *before* "2022-23 March Budget" (ASCII 'Y' < 'a'), the one case where
# alphabetical order doesn't already match chronological order the way it
# does for every other year's Budget-then-MYEFO pair (and March-then-
# October within this same year). Only its estimated_actual contribution
# is excluded -- its own revised_estimate for 2022-23 itself is unaffected
# (EXCLUDED_ACTUAL_EDITIONS is never consulted for that tier).
EXCLUDED_ACTUAL_EDITIONS = {"2022-23 October Budget", "2022-23 MYEFO"}

# Four tiers of accuracy for a given fiscal year's own program-expense
# figure, most authoritative first -- both "actual" tiers (1 and 2) outrank
# the same year's own in-year forecast (3): an actual claim, even a
# Budget's own near-year-end guess, is more reliable than a mid-year
# revision. Between the two actual tiers, a *later* MYEFO/PAES edition's
# own restatement of a now-closed year ("Actual expenses") outranks the
# earlier Budget edition's own claim for that same year ("Estimated
# actual") -- the later restatement, made with more of that year's real
# accounts settled, wins.
#
# (1) estimated_actual from a MYEFO/PAES edition ("Actual expenses" --
#     that year's own following MYEFO restating it as closed).
# (2) estimated_actual from a Budget edition ("Estimated actual" -- that
#     year's own following Budget's claim, used only when tier 1 doesn't
#     exist for that year yet).
# (3) revised_estimate -- that same year's own PAES/MYEFO mid-year update
#     to its Budget-time forecast (only some agencies publish one --
#     build_db.py ingests it from data/pbs/MYEFO alongside the Budget-only
#     estimated_actual/budget/forward_estimate rows it's always ingested).
# (4) budget/forward_estimate -- the latest *Budget* edition's own
#     forecast (never a MYEFO's -- see program_estimate_history's own
#     vintages, which are Budget-only for the same reason: a MYEFO's own
#     forward estimates aren't wanted here), for a year nothing more
#     authoritative has reported on yet.
#
# stitch_series and program_estimate_history's own actual_series both
# apply exactly this tiering (tiers 1-3 only, for actual_series -- see its
# own docstring) -- keep any change to the ordering in sync across both.


def is_myefo_edition(edition):
    return edition.endswith("MYEFO")


def stitch_series(rows, latest_edition=LATEST_BUDGET_EDITION):
    """rows: dicts with fiscal_year, estimate_type, edition, amount_thousands
    -- possibly several rows sharing the same (fiscal_year, estimate_type,
    edition), e.g. one per program when aggregating a whole agency or
    outcome, which get summed first. Then, per fiscal year, the four-tier
    accuracy order documented above: a MYEFO/PAES edition's own
    estimated_actual ("Actual expenses") first; else a Budget edition's own
    estimated_actual ("Estimated actual"); else that same year's own
    revised_estimate (a PAES/MYEFO mid-year update, only some agencies
    publish one); else latest_edition's own budget/forward_estimate.

    Callers MUST pass `rows` ordered by edition -- excluding
    EXCLUDED_ACTUAL_EDITIONS from ever contributing an estimated_actual
    figure settles the one real case *within* the MYEFO tier or the Budget
    tier where two editions both claim the same fiscal_year's
    estimated_actual, so there's nothing left to overwrite there; order
    still matters for the final budget/forward_estimate fallback pass
    (must land on latest_edition specifically).

    2022-23 October Budget and 2022-23 March Budget both claim 2021-22's
    estimated_actual (within the Budget tier); 2022-23 MYEFO and (via the
    following year) 2023-24 MYEFO both eventually touch nearby years too --
    see EXCLUDED_ACTUAL_EDITIONS above for why 2022-23 October Budget's and
    2022-23 MYEFO's own figures are never used at all, not even as a last
    resort. No equivalent exclusion exists for revised_estimate: only one
    MYEFO/PAES edition ever reports a revised_estimate for a given fiscal
    year (its own current year), so there's no analogous double-claim to
    resolve.
    """
    summed = defaultdict(int)
    for r in rows:
        summed[(r["fiscal_year"], r["estimate_type"], r["edition"])] += r[
            "amount_thousands"
        ]

    # A PAES sometimes restates a restructured program's prior-year actual
    # as 0 (NDIS 2020-21 in the 2021-22 PAES, against $14.1bn in the
    # 2021-22 Budget). A zero actual never beats a non-zero one.
    nonzero_actual = {fy for (fy, etype, ed), amt in summed.items()
                      if etype == "estimated_actual" and amt and ed not in EXCLUDED_ACTUAL_EDITIONS}

    def usable(fy, amt):
        return amt or fy not in nonzero_actual

    by_fiscal_year = {}
    # Tier 1: a MYEFO/PAES edition's own "Actual expenses".
    for (fy, etype, ed), amt in summed.items():
        if (etype == "estimated_actual" and is_myefo_edition(ed) and ed not in EXCLUDED_ACTUAL_EDITIONS
                and usable(fy, amt)):
            by_fiscal_year[fy] = {
                "fiscal_year": fy,
                "estimate_type": etype,
                "edition": ed,
                "amount_thousands": amt,
            }
    # Tier 2: a Budget edition's own "Estimated actual".
    for (fy, etype, ed), amt in summed.items():
        if (
            fy not in by_fiscal_year
            and etype == "estimated_actual"
            and not is_myefo_edition(ed)
            and ed not in EXCLUDED_ACTUAL_EDITIONS
            and usable(fy, amt)
        ):
            by_fiscal_year[fy] = {
                "fiscal_year": fy,
                "estimate_type": etype,
                "edition": ed,
                "amount_thousands": amt,
            }
    # Tier 3: that same year's own revised_estimate.
    for (fy, etype, ed), amt in summed.items():
        if fy not in by_fiscal_year and etype == "revised_estimate":
            by_fiscal_year[fy] = {
                "fiscal_year": fy,
                "estimate_type": etype,
                "edition": ed,
                "amount_thousands": amt,
            }
    # Tier 4: latest_edition's own budget/forward_estimate.
    for (fy, etype, ed), amt in summed.items():
        if fy not in by_fiscal_year and ed == latest_edition:
            by_fiscal_year[fy] = {
                "fiscal_year": fy,
                "estimate_type": etype,
                "edition": ed,
                "amount_thousands": amt,
            }

    return sorted(by_fiscal_year.values(), key=lambda r: r["fiscal_year"])
