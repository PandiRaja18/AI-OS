"""Download SEC Financial Statement Data Sets and build labelled scenarios.

    python scripts/fetch_sec_data.py --quarters 2025q1 2025q2 --email you@org.com
    python scripts/fetch_sec_data.py --quarters 2025q1 2025q2 --build

Already have the data? Point `--out` at the folder holding it and the download
is skipped; a quarter may be either `2025q1.zip` or an extracted `2025q1/`
folder. `--email` is required only when something actually has to be fetched,
because the SEC asks automated clients to identify themselves.

Source page:
    https://www.sec.gov/data-research/sec-markets-data/financial-statement-data-sets
Archive URL pattern (verified against that page):
    https://www.sec.gov/files/dera/data/financial-statement-data-sets/{year}q{n}.zip
Coverage: 2009Q1 onward, updated quarterly. US government work, public domain.

Quarters are built as one set, not one set per quarter: a figure that a later
filing moves on from is only visible when both quarters are read together.
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.datasets import sec  # noqa: E402

BASE_URL = "https://www.sec.gov/files/dera/data/financial-statement-data-sets"
EXPECTED_MEMBERS = {"sub.txt", "num.txt", "pre.txt", "tag.txt"}
CHUNK = 1 << 20


def quarter_url(quarter: str) -> str:
    return f"{BASE_URL}/{quarter.lower()}.zip"


def locate(quarter: str, target: Path) -> Path | None:
    """The archive or extracted folder already on disk, if there is one."""
    name = quarter.lower()
    folder = target / name
    if folder.is_dir() and _has_members(folder):
        return folder
    archive = target / f"{name}.zip"
    if archive.exists() and verify(archive):
        return archive
    return None


def _has_members(folder: Path) -> bool:
    present = {path.name.lower() for path in folder.rglob("*") if path.is_file()}
    return {"sub.txt", "num.txt"}.issubset(present)


def download(quarter: str, target: Path, email: str, timeout: float = 120.0) -> Path:
    """Fetch one quarterly archive."""
    import httpx

    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{quarter.lower()}.zip"
    headers = {"User-Agent": f"AI-OS research harness ({email})"}
    url = quarter_url(quarter)
    print(f"  get    {url}")
    with httpx.stream(
        "GET", url, headers=headers, timeout=timeout, follow_redirects=True
    ) as response:
        if response.status_code == 404:
            raise SystemExit(f"{quarter} is not published at {url}")
        response.raise_for_status()
        with path.open("wb") as handle:
            for chunk in response.iter_bytes(CHUNK):
                handle.write(chunk)
    print(f"  saved  {path.name} ({path.stat().st_size // 1024} KB)")
    if not verify(path):
        raise SystemExit(f"{path.name} does not contain the expected members")
    return path


def verify(path: Path) -> bool:
    """A readable ZIP holding the four data files."""
    try:
        with zipfile.ZipFile(path) as bundle:
            members = {name.lower() for name in bundle.namelist()}
    except (zipfile.BadZipFile, OSError):
        return False
    return EXPECTED_MEMBERS.issubset(members)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quarters", nargs="+", required=True, help="e.g. 2025q1 2025q2"
    )
    parser.add_argument("--email", help="contact address, required only to download")
    parser.add_argument("--out", default="data/sec", help="where the archives live")
    parser.add_argument("--build", action="store_true", help="also build scenarios")
    parser.add_argument("--limit", type=int, default=2000, help="scenarios in the set")
    parser.add_argument(
        "--no-synthetic",
        action="store_true",
        help="leave out the unit and formatting classes, which are derived",
    )
    parser.add_argument(
        "--no-controls", action="store_true", help="leave out the agreeing cases"
    )
    args = parser.parse_args()

    target = Path(args.out)
    sources: list[Path] = []
    print(f"SEC Financial Statement Data Sets in {target}")
    for quarter in args.quarters:
        found = locate(quarter, target)
        if found is not None:
            kind = "folder" if found.is_dir() else "archive"
            print(f"  have   {found.name} ({kind})")
            sources.append(found)
            continue
        if not args.email:
            raise SystemExit(
                f"{quarter} is not in {target}; pass --email to download it"
            )
        sources.append(download(quarter, target, args.email))

    if not args.build:
        print("\nData ready. Re-run with --build to generate scenarios.")
        return 0

    print("\nBuilding scenarios")
    built = sec.build_scenarios(
        sources,
        limit=args.limit,
        include_controls=not args.no_controls,
        include_synthetic=not args.no_synthetic,
    )
    out_dir = target / "scenarios"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{built.name}.json"
    path.write_text(built.model_dump_json(indent=2), encoding="utf-8")

    print(f"  {len(built.scenarios)} scenarios -> {path}")
    print(f"  sampling      {built.sampling}")
    print(f"  by generator  {json.dumps(built.by_generator())}")
    print(f"  in this set   {json.dumps(built.by_class())}")
    print(f"  in population {json.dumps(built.population)}")
    print(
        f"  dev/test      {len(built.split('dev'))}/{len(built.split('test'))}"
    )
    missing = [
        name
        for name in ("stale_snapshot", "scope_mismatch", "paraphrased_metric")
        if not built.population.get(name)
    ]
    if missing:
        print(f"\n  WARNING: no scenarios for {', '.join(missing)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
