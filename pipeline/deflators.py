"""
Whole-economy GDP deflator index per fiscal year, for expressing dollar
figures in CURRENT_FY terms (derive_db.py loads it into the deflators
table; the MCP server's real_terms option uses it).

Financial-year figures (Jul-Jun) are derived from the World Bank's
NY.GDP.DEFL.ZS calendar-year series for Australia (itself sourced from the
same ABS/UN National Accounts data Treasury uses), averaging the two
calendar years each fiscal year spans. 2025-26 onward has no realised
figure yet, so those years are chained forward from Budget Paper No. 1
2026-27, Statement 1, Table 1.1's Real GDP / Nominal GDP forecasts
(growth = (1 + nominal%) / (1 + real%) - 1).

The website's frontend/src/lib/inflation.svelte.js carries the same table
for its own inflation toggle -- keep the two in sync.
"""

DEFLATOR_INDEX = {
    "2016-17": 75.8419,
    "2017-18": 77.9124,
    "2018-19": 79.9918,
    "2019-20": 82.1176,
    "2020-21": 84.1449,
    "2021-22": 88.4878,
    "2022-23": 94.5197,
    "2023-24": 98.7385,
    "2024-25": 101.1538,
    "2025-26": 105.6056,
    "2026-27": 108.2003,
    "2027-28": 108.7294,
    "2028-29": 111.1162,
    "2029-30": 114.0973,
}

# The year real-terms figures are expressed in: the latest Budget's own
# budget year, not the last forward-estimate year.
CURRENT_FY = "2026-27"
