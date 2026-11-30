"""
Open every PBS/PAES workbook once, in parallel, and cache its cell values
(see parse_pbs.load_sheets) so the build steps that follow -- build_db.py,
build_measures_db.py, build_agency_aliases.py -- read cached values
instead of each reopening every workbook. Already-cached workbooks are
skipped, so this is quick after the first run. Optional: each step fills
the cache itself as it goes, just serially.

    python3 pipeline/warm_sheet_cache.py [--workers N]
"""
import argparse
import glob
import os
import sys
import time
import warnings
from multiprocessing import Pool

from parse_pbs import _cache_path, load_sheets

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_EXTS = (".xlsx", ".xls", ".xlsm", ".xlsb")


def workbooks():
    for kind in ("Budget", "MYEFO"):
        for path in glob.glob(os.path.join(ROOT, "data", "pbs", kind, "**", "*"), recursive=True):
            name = os.path.basename(path)
            if name.lower().endswith(_EXTS) and not name.startswith(("~$", ".")) and os.path.isfile(path):
                yield path


def _load(path):
    warnings.simplefilter("ignore")   # openpyxl's print-area/data-validation chatter
    try:
        load_sheets(path)
        return path, None
    except Exception as e:  # noqa: BLE001 -- reported, and the build step reports it again
        return path, repr(e)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workers", type=int, default=os.cpu_count())
    args = ap.parse_args()

    paths = sorted(workbooks())
    todo = [p for p in paths if not os.path.exists(_cache_path(p))]
    print(f"{len(paths)} workbooks, {len(paths) - len(todo)} already cached, loading {len(todo)} "
          f"with {args.workers} workers")
    t = time.time()
    failed = []
    with Pool(args.workers) as pool:
        for i, (path, err) in enumerate(pool.imap_unordered(_load, todo, chunksize=4), 1):
            if err:
                failed.append((path, err))
            if i % 250 == 0:
                print(f"  {i}/{len(todo)}  {time.time() - t:.0f}s", flush=True)
    print(f"done in {time.time() - t:.0f}s; {len(failed)} could not be read")
    for path, err in failed:
        print("  ", os.path.relpath(path, ROOT), "::", err[:120])
    return 1 if failed and len(failed) == len(todo) else 0


if __name__ == "__main__":
    sys.exit(main())
