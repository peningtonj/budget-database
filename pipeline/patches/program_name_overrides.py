"""
Renames for programs whose name is shared by two different agencies in the
same portfolio. The backend identifies a program by (program_name,
portfolio) -- see program_profile() in backend/measures/views.py -- so two
agencies' programs with one name would be summed into a single series.

Keyed by (agency, program_name as parsed); applied by build_db.py as each
row is inserted.
"""

OVERRIDES = {
    # Defence's own Program 2.16 (2023-24 MYEFO onward) shares its name with
    # the Australian Submarine Agency's only program, 1.1. ASA is the agency
    # set up for it, so it keeps the plain name; Defence's gets a suffix.
    ("Defence", "Nuclear-Powered Submarines"): "Nuclear-Powered Submarines (Defence)",
}
