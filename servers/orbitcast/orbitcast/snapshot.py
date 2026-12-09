"""
Save the data the server reads first in the image, at build time: python -m orbitcast.snapshot

    orbits     every active satellite's orbit from CelesTrak, or from SatChecker (IAU CPS) when CelesTrak does not
               answer (orbits.load_tles reads it before any download)
    ESA plans  Sentinel-1/2 plan lists and current plan files (plans.save_plans; plans.plan_index reads them
               while they still reach the current time)

deploy.yaml rebuilds the image daily, so both are normally under a day old and tool calls need no download.

Exits with an error, failing the build, if neither CelesTrak nor SatChecker can be reached, or the orbits hold too
few satellites: the previous image then keeps running with its own copy. Catalogue satellites missing from the download are reported
but do not fail the build. ESA failures do not fail the build either: without a saved plan list the server
downloads it at runtime, and uses the built-in Sentinel list if that fails too.
"""

import sys

from .catalog import ESA_FALLBACK, OTHER_BUILTIN, name_key
from .orbits import SNAPSHOT_FILE, download_orbits, save_orbits
from .plans import SAVED_PLAN_DIR, save_plans

MIN_SATELLITES = 1000  # CelesTrak and SatChecker list over ten thousand satellites; far fewer is a broken answer


def main() -> int:
    """Download, check and save the orbits; returns the exit code."""
    try:
        tles, provenance = download_orbits()
    except Exception as ex:
        print(f"ERROR: no orbit source could be reached ({type(ex).__name__}: {ex}). The build stops here, so the "
              "previous image keeps running.", file=sys.stderr)
        return 1
    if len(tles) < MIN_SATELLITES:
        print(f"ERROR: {provenance.get('tle_source', 'the download')} gave {len(tles)} satellites, fewer than "
              f"{MIN_SATELLITES}. The build stops here, so the previous image keeps running.", file=sys.stderr)
        return 1
    found = {name_key(sat_name) for sat_name in tles}
    missing = sorted(sat_name for sat_name in {**ESA_FALLBACK, **OTHER_BUILTIN} if name_key(sat_name) not in found)
    if missing:
        print(f"WARNING: no orbit for catalogue satellites {missing}; they cannot be forecast from this image.")
    save_orbits(SNAPSHOT_FILE, tles, provenance)
    print(f"Saved the orbits of {len(tles)} satellites to {SNAPSHOT_FILE}, from {provenance.get('tle_source', '?')} "
          f"({provenance['tle_fetched_utc']}).")

    for mission, info in save_plans().items():
        if "error" in info:
            print(f"WARNING: ESA {mission} plan list not saved ({info['error']}); the server will download it.")
            continue
        print(f"Saved ESA {mission} plan list and {len(info['files'])} plan files to {SAVED_PLAN_DIR}.")
        for failure in info["failed"]:
            print(f"WARNING: plan file not saved, {failure}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
