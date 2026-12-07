"""
Save the orbits of every active satellite in the image, at build time: python -m orbitcast.snapshot

The server reads this file before asking CelesTrak (orbits.load_tles), so tool calls need no download and still
work when CelesTrak is down. deploy.yaml rebuilds the image daily, so the file is normally under a day old.

Exits with an error, failing the build, if CelesTrak cannot be reached or returns too few satellites: the
previous image then keeps running with its own copy. Catalogue satellites missing from the download are reported
but do not fail the build.
"""

import sys

from .catalog import ESA_FALLBACK, OTHER_BUILTIN, name_key
from .orbits import SNAPSHOT_FILE, download_orbits, save_orbits

MIN_SATELLITES = 1000  # CelesTrak lists over ten thousand active satellites; far fewer means a broken answer


def main() -> int:
    """Download, check and save the orbits; returns the exit code."""
    try:
        tles, provenance = download_orbits()
    except Exception as ex:
        print(f"ERROR: CelesTrak could not be reached ({type(ex).__name__}: {ex}). The build stops here, so the "
              "previous image keeps running.", file=sys.stderr)
        return 1
    if len(tles) < MIN_SATELLITES:
        print(f"ERROR: CelesTrak returned {len(tles)} satellites, fewer than {MIN_SATELLITES}. The build stops "
              "here, so the previous image keeps running.", file=sys.stderr)
        return 1
    found = {name_key(sat_name) for sat_name in tles}
    missing = sorted(sat_name for sat_name in {**ESA_FALLBACK, **OTHER_BUILTIN} if name_key(sat_name) not in found)
    if missing:
        print(f"WARNING: no orbit for catalogue satellites {missing}; they cannot be forecast from this image.")
    save_orbits(SNAPSHOT_FILE, tles, provenance)
    print(f"Saved the orbits of {len(tles)} satellites to {SNAPSHOT_FILE} ({provenance['tle_fetched_utc']}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
