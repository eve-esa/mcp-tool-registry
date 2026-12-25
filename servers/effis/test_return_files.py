#!/usr/bin/env python3
"""Offline tests: tools write files and name their absolute paths.

No network. Shapefile and GML fixtures are built in a temp directory.
compute_metrics downloads are replaced with tiny arrays. A second set of
checks runs the same tools through OutputFilesMiddleware.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np
import shapefile
from fastmcp import Client
from PIL import Image

SERVER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SERVER_DIR))
sys.path.insert(0, str(SERVER_DIR.parents[1] / "shared"))

from eve_mcp_runtime.files import OutputFilesMiddleware  # noqa: E402

import server  # noqa: E402


def _write_fire_shapefile(directory: Path, commune: str, encoding: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    shp_path = directory / "modis.ba.poly.shp"
    with shapefile.Writer(str(shp_path), encoding=encoding) as writer:
        writer.field("FIREDATE", "C", 20)
        writer.field("COMMUNE", "C", 80)
        writer.field("PROVINCE", "C", 40)
        writer.field("COUNTRY", "C", 8)
        writer.field("AREA_HA", "C", 20)
        writer.poly(
            [
                [
                    [23.5, 37.9],
                    [23.6, 37.9],
                    [23.6, 38.0],
                    [23.5, 38.0],
                    [23.5, 37.9],
                ]
            ]
        )
        writer.record("2024-08-01", commune, "Attica", "EL", "12")
    return shp_path


def _set_ldid(shp_path: Path, ldid: int) -> None:
    dbf_path = shp_path.with_suffix(".dbf")
    raw = bytearray(dbf_path.read_bytes())
    raw[29] = ldid
    dbf_path.write_bytes(raw)


def _save_env(tmp: Path) -> dict[str, str]:
    return {"EFFIS_SAVE_DIR": str(tmp / "out")}


async def _burnt_areas(tmp: Path, **kwargs):
    return await server.get_effis_burnt_areas(
        bbox="23.0,37.5,24.0,38.5",
        max_features=5,
        date="2024-08-01",
        shapefile_dir=str(tmp),
        **kwargs,
    )


def _summary(blocks) -> dict:
    assert blocks[0].type == "text"
    assert len(blocks) == 1
    return json.loads(blocks[0].text)


def _geojson(summary: dict) -> dict:
    path = Path(summary["geojson_path"])
    assert path.is_file()
    return json.loads(path.read_text(encoding="utf-8"))


def test_shapefile_ldid_writes_geojson(tmp_path: Path) -> None:
    shp = _write_fire_shapefile(tmp_path / "ldid", "Avinyó", "latin-1")
    _set_ldid(shp, 0x57)
    with patch.dict(os.environ, _save_env(tmp_path)):
        blocks = asyncio.run(_burnt_areas(tmp_path / "ldid"))

    summary = _summary(blocks)
    assert summary["fires"][0]["commune"] == "Avinyó"
    assert summary["total_features"] == 1
    geojson = _geojson(summary)
    assert geojson["type"] == "FeatureCollection"
    assert geojson["features"][0]["properties"]["COMMUNE"] == "Avinyó"
    assert Path(summary["geojson_path"]).name.startswith("burnt_areas_2024-08-01_")
    print("  [PASS] shapefile LDID 0x57 keeps Avinyó and writes GeoJSON")


def test_cpg_greek_and_literal_question_marks(tmp_path: Path) -> None:
    greek_dir = tmp_path / "cpg"
    shp = _write_fire_shapefile(greek_dir, "Στύρα", "cp1253")
    shp.with_suffix(".cpg").write_text("windows-1253", encoding="ascii")
    with patch.dict(os.environ, _save_env(tmp_path)):
        blocks = asyncio.run(_burnt_areas(greek_dir))
    summary = _summary(blocks)
    assert summary["fires"][0]["commune"] == "Στύρα"
    geojson = _geojson(summary)
    assert geojson["features"][0]["properties"]["COMMUNE"] == "Στύρα"

    q_dir = tmp_path / "questions"
    q_shp = _write_fire_shapefile(q_dir, "??????", "ascii")
    _set_ldid(q_shp, 0x57)
    raw = q_shp.with_suffix(".dbf").read_bytes()
    assert b"?" in raw
    with patch.dict(os.environ, _save_env(tmp_path)):
        q_blocks = asyncio.run(_burnt_areas(q_dir))
    q_summary = _summary(q_blocks)
    assert q_summary["fires"][0]["commune"].startswith("??????")
    print("  [PASS] .cpg windows-1253 restores Greek; literal '?' stays '?'")


def test_gml_utf8_greek(tmp_path: Path) -> None:
    gml = """<?xml version="1.0" encoding="UTF-8"?>
<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs"
    xmlns:gml="http://www.opengis.net/gml"
    xmlns:ms="http://mapserver.gis.umn.edu/mapserver">
  <gml:featureMember>
    <ms:modis.ba.poly>
      <ms:FIREDATE>2024-08-01</ms:FIREDATE>
      <ms:COMMUNE>Τοπική Κοινότητα Στύρων</ms:COMMUNE>
      <ms:PROVINCE>Εύβοια</ms:PROVINCE>
      <ms:COUNTRY>EL</ms:COUNTRY>
      <ms:AREA_HA>10</ms:AREA_HA>
      <ms:msGeometry>
      <gml:Polygon srsName="EPSG:4326">
        <gml:outerBoundaryIs><gml:LinearRing>
          <gml:coordinates>37.9,23.5 37.9,23.6 38.0,23.6 38.0,23.5 37.9,23.5</gml:coordinates>
        </gml:LinearRing></gml:outerBoundaryIs>
      </gml:Polygon>
      </ms:msGeometry>
    </ms:modis.ba.poly>
  </gml:featureMember>
</wfs:FeatureCollection>
""".encode()

    class _Response:
        content = gml

    async def _call():
        with (
            patch.dict(os.environ, _save_env(tmp_path)),
            patch.object(server, "_http_get", new=AsyncMock(return_value=_Response())),
        ):
            return await server.get_effis_burnt_areas(
                bbox="23.0,37.5,24.0,38.5",
                max_features=1,
                date=None,
            )

    blocks = asyncio.run(_call())
    summary = _summary(blocks)
    assert summary["fires"][0]["commune"] == "Τοπική Κοινότητα Στύρων"
    assert summary["fires"][0]["country"] == "EL"
    geojson = _geojson(summary)
    assert geojson["features"][0]["properties"]["COMMUNE"] == "Τοπική Κοινότητα Στύρων"
    print("  [PASS] WFS GML UTF-8 keeps Greek commune names")


def _fake_composite(token, bounds, size, time_from, time_to, max_cloud, metric):
    value = 0.8 if str(time_from) < "2020-06-01" else 0.1
    return np.full((8, 8), value, np.float32)


def _fake_multiband(*_args, **_kwargs):
    image = np.zeros((2, 8, 8), np.float32)
    image[0] = 0.05
    image[1] = 0.45
    return image


def _fake_ndvi(*_args, **_kwargs):
    return np.full((8, 8), 0.2, np.float32)


async def _compute(**overrides):
    args = {
        "bbox": "23.5,37.9,23.6,38.0",
        "fire_date": "2020-06-01",
        "months_before": 1,
        "months_after": 1,
        "metrics": ["ndvi", "regrowth"],
        "resolution_m": 0,
        "width": 8,
        "height": 8,
        "recovery_months": [12, 24, 36, 48],
        "max_cloud_cover": 30.0,
    }
    args.update(overrides)
    with (
        patch.object(server, "_resolve_cdse_creds", return_value=("id", "secret")),
        patch.object(server, "_cdse_get_token", new=AsyncMock(return_value="token")),
        patch.object(server, "_cdse_catalog_search", new=AsyncMock(return_value=[])),
        patch.object(server, "_download_composite", new=AsyncMock(side_effect=_fake_composite)),
        patch.object(server, "_download_multiband_composite", new=AsyncMock(side_effect=_fake_multiband)),
        patch.object(server, "_download_ndvi_median_composite", new=AsyncMock(side_effect=_fake_ndvi)),
    ):
        return await server.compute_metrics(**args)


def test_compute_metrics_writes_named_files(tmp_path: Path) -> None:
    with patch.dict(os.environ, _save_env(tmp_path)):
        blocks = asyncio.run(_compute())
    compact = _summary(blocks)
    names = [entry["name"] for entry in compact["files"]]
    assert names[:4] == [
        "severity_map.png",
        "burn_mask.png",
        "recovery_2020-06-01.png",
        "recovery_2020-06-01.csv",
    ]
    assert "metrics_2020-06-01.json" in names
    assert "composite_ndvi_Tplus_48mo.png" in names
    for entry in compact["files"]:
        path = Path(entry["path"])
        assert path.is_file() and path.stat().st_size == entry["bytes"]
        assert str(path) in blocks[0].text
    severity = Image.open(BytesIO(Path(compact["files"][0]["path"]).read_bytes()))
    burn = Image.open(BytesIO(Path(compact["files"][1]["path"]).read_bytes()))
    assert severity.getpixel((0, 0)) == (139, 0, 0)
    assert burn.getpixel((0, 0)) == 255
    print(f"  [PASS] compute_metrics writes {len(names)} named files")


def _ensure_middleware() -> None:
    stack = getattr(server.mcp, "middleware", None)
    if stack is None:
        server.mcp.add_middleware(OutputFilesMiddleware(server_dir=SERVER_DIR))
        return
    if any(isinstance(item, OutputFilesMiddleware) for item in stack):
        return
    server.mcp.add_middleware(OutputFilesMiddleware(server_dir=SERVER_DIR))


async def _call_through_middleware(name: str, arguments: dict):
    _ensure_middleware()
    async with Client(server.mcp) as client:
        return await client.call_tool_mcp(name, arguments)


def test_middleware_attaches_geojson_and_strips_the_path(tmp_path: Path) -> None:
    shp = _write_fire_shapefile(tmp_path / "mw", "Avinyó", "latin-1")
    _set_ldid(shp, 0x57)
    with patch.dict(os.environ, _save_env(tmp_path)):
        result = asyncio.run(
            _call_through_middleware(
                "get_effis_burnt_areas",
                {
                    "bbox": "23.0,37.5,24.0,38.5",
                    "max_features": 5,
                    "date": "2024-08-01",
                    "shapefile_dir": str(tmp_path / "mw"),
                },
            )
        )
    blobs = [block for block in result.content if block.type == "resource"]
    assert len(blobs) == 1
    filename = str(blobs[0].resource.uri).rsplit("/", 1)[-1]
    assert filename.startswith("burnt_areas_2024-08-01_")
    assert filename.endswith(".geojson")
    text = result.content[0].text
    assert filename in text
    assert str(tmp_path) not in text
    print("  [PASS] middleware attaches the named GeoJSON and strips its path")


def test_middleware_skips_an_oversize_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MCP_MAX_ATTACHMENT_BYTES", "40")
    shp = _write_fire_shapefile(tmp_path / "big", "Avinyó", "latin-1")
    _set_ldid(shp, 0x57)
    monkeypatch.setenv("EFFIS_SAVE_DIR", str(tmp_path / "out"))
    result = asyncio.run(
        _call_through_middleware(
            "get_effis_burnt_areas",
            {
                "bbox": "23.0,37.5,24.0,38.5",
                "max_features": 5,
                "date": "2024-08-01",
                "shapefile_dir": str(tmp_path / "big"),
            },
        )
    )
    assert all(block.type != "resource" for block in result.content)
    note = "\n".join(block.text for block in result.content if block.type == "text")
    assert "over the 40 bytes limit" in note
    assert ".geojson" in note
    assert str(tmp_path) not in note
    print("  [PASS] middleware names an oversize GeoJSON and does not attach it")


def _write_ranked_shapefile(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    shp_path = directory / "modis.ba.poly.shp"
    rows = [
        ("2026-01-01", "Small", "Ανατολική Αττική", "EL", "10", "0", "0", "0"),
        ("2026-06-01", "Huge", "Ανατολική Αττική", "EL", "9000", "0", "0", "0"),
        ("2026-03-01", "Forest", "Ανατολική Αττική", "EL", "100", "40", "30", "0"),
        ("2026-04-01", "Spain", "Cáceres", "ES", "12000", "0", "0", "0"),
        ("2025-08-01", "Old", "Ανατολική Αττική", "EL", "50000", "0", "0", "0"),
        ("2024-07-01", "Older", "Ανατολική Αττική", "EL", "80000", "0", "90", "0"),
    ]
    with shapefile.Writer(str(shp_path), encoding="utf-8") as writer:
        writer.field("FIREDATE", "C", 20)
        writer.field("COMMUNE", "C", 40)
        writer.field("PROVINCE", "C", 40)
        writer.field("COUNTRY", "C", 8)
        writer.field("AREA_HA", "C", 20)
        writer.field("BROADLEA", "C", 20)
        writer.field("CONIFER", "C", 20)
        writer.field("MIXED", "C", 20)
        for index, row in enumerate(rows):
            shift = index * 0.01
            writer.poly(
                [
                    [
                        [23.5 + shift, 37.9],
                        [23.55 + shift, 37.9],
                        [23.55 + shift, 38.0],
                        [23.5 + shift, 38.0],
                        [23.5 + shift, 37.9],
                    ]
                ]
            )
            writer.record(*row)
    shp_path.with_suffix(".cpg").write_text("UTF-8", encoding="ascii")


def test_ranks_largest_fire_and_filters(tmp_path: Path) -> None:
    """The largest fire is not the first row in the shapefile."""
    directory = tmp_path / "rank"
    _write_ranked_shapefile(directory)

    async def _query(**kwargs):
        return await server.get_effis_burnt_areas(
            bbox="23.0,37.5,24.0,38.5",
            shapefile_dir=str(directory),
            **kwargs,
        )

    with patch.dict(os.environ, _save_env(tmp_path)):
        largest = _summary(asyncio.run(_query(date="2026", max_features=1)))
        greece = _summary(asyncio.run(_query(date="2026", max_features=1, country="Greece")))
        forest = _summary(
            asyncio.run(
                _query(
                    date="2026",
                    max_features=1,
                    country="EL",
                    land_cover="forest",
                )
            )
        )
        province = _summary(asyncio.run(_query(date="2026", max_features=5, province="Αττική")))
        unknown = _summary(asyncio.run(_query(date="2026", country="Atlantis")))
        span = _summary(asyncio.run(_query(
            date_from="2025",
            date_to="2026",
            country="Greece",
            min_area_ha=1000,
            max_features=2,
        )))
        forest_span = _summary(asyncio.run(_query(
            date_from="2024-01-01",
            date_to="2026-12-31",
            country="EL",
            land_cover="forest",
            min_area_ha=50,
            max_area_ha=20000,
            max_features=5,
        )))

    assert largest["fires"][0]["area_ha"] == 12000
    assert largest["fires"][0]["country"] == "ES"
    assert largest["matched_total"] == 4
    assert largest["truncated"] is True
    assert greece["fires"][0]["area_ha"] == 9000
    assert greece["fires"][0]["country"] == "EL"
    assert greece["filters"]["country"] == "EL"
    assert greece["matched_total"] == 3
    assert forest["fires"][0]["area_ha"] == 100
    assert forest["fires"][0]["commune"] == "Forest"
    assert forest["fires"][0]["land_cover"]["broadlea"] == 40
    assert forest["fires"][0]["land_cover"]["conifer"] == 30
    assert forest["matched_total"] == 1
    assert [fire["country"] for fire in province["fires"]] == ["EL", "EL", "EL"]
    assert unknown["ok"] is False
    assert unknown["error_type"] == "invalid_filter"
    assert span["data_source"] == "local_shapefile"
    assert [fire["area_ha"] for fire in span["fires"]] == [50000, 9000]
    assert span["matched_total"] == 2
    assert span["filters"]["date_from"] == "2025"
    assert span["filters"]["date_to"] == "2026"
    assert forest_span["fires"][0]["area_ha"] == 100
    assert forest_span["fires"][0]["commune"] == "Forest"
    assert forest_span["matched_total"] == 1
    print("  [PASS] shapefile rank keeps the largest fire and applies filters")


def _wfs_fixtures() -> list[dict[str, str]]:
    return [
        {
            "id": "1",
            "FIREDATE": "2026-01-02 00:00:00",
            "COUNTRY": "EL",
            "PROVINCE": "Ανατολική Αττική",
            "COMMUNE": "Παλλήνη",
            "AREA_HA": "10",
            "BROADLEA": "0",
            "CONIFER": "0",
            "MIXED": "0",
        },
        {
            "id": "2",
            "FIREDATE": "2026-08-01 00:00:00",
            "COUNTRY": "EL",
            "PROVINCE": "Ανατολική Αττική",
            "COMMUNE": "Μάτι",
            "AREA_HA": "5000",
            "BROADLEA": "0",
            "CONIFER": "80",
            "MIXED": "0",
        },
        {
            "id": "3",
            "FIREDATE": "2026-07-01 00:00:00",
            "COUNTRY": "ES",
            "PROVINCE": "Cáceres",
            "COMMUNE": "Pinofranqueado",
            "AREA_HA": "9000",
            "BROADLEA": "10",
            "CONIFER": "0",
            "MIXED": "0",
        },
        {
            "id": "4",
            "FIREDATE": "2025-08-01 00:00:00",
            "COUNTRY": "EL",
            "PROVINCE": "Ανατολική Αττική",
            "COMMUNE": "Old",
            "AREA_HA": "99999",
            "BROADLEA": "0",
            "CONIFER": "0",
            "MIXED": "0",
        },
    ]


def _filter_fixtures(filt: str, rows: list[dict[str, str]]) -> list[dict[str, str]]:
    import re

    clauses = re.findall(
        r"<ogc:(PropertyIs(?:EqualTo|GreaterThanOrEqualTo|LessThanOrEqualTo|GreaterThan|Like))"
        r"(?:\s[^>]*)?>(.*?)</ogc:\1>",
        filt,
        flags=re.S,
    )
    chosen = list(rows)
    for op, body in clauses:
        prop = re.search(r"<ogc:PropertyName>([^<]+)</ogc:PropertyName>", body).group(1)
        literal = re.search(r"<ogc:Literal>([^<]*)</ogc:Literal>", body).group(1)
        kept = []
        for row in chosen:
            value = row.get(prop, "")
            if op == "PropertyIsEqualTo" and value != literal:
                continue
            if op == "PropertyIsLike":
                if literal.endswith("*") and not literal.startswith("*"):
                    if not value.startswith(literal[:-1]):
                        continue
                elif literal.strip("*").casefold() not in value.casefold():
                    continue
            if op in {"PropertyIsGreaterThanOrEqualTo", "PropertyIsGreaterThan"}:
                number = float(value or 0)
                cut = float(literal)
                if op.endswith("OrEqualTo") and number < cut:
                    continue
                if op == "PropertyIsGreaterThan" and number <= cut:
                    continue
            if op == "PropertyIsLessThanOrEqualTo" and float(value or 0) > float(literal):
                continue
            kept.append(row)
        chosen = kept
    return chosen


def _gml_for(rows: list[dict[str, str]]) -> bytes:
    members = []
    for row in rows:
        fields = "".join(f"<ms:{key}>{value}</ms:{key}>" for key, value in row.items())
        members.append(
            "<gml:featureMember><ms:modis.ba.poly>"
            f"{fields}"
            "<ms:msGeometry><gml:Polygon><gml:outerBoundaryIs><gml:LinearRing>"
            "<gml:coordinates>37.9,23.5 37.9,23.6 38.0,23.6 38.0,23.5 37.9,23.5</gml:coordinates>"
            "</gml:LinearRing></gml:outerBoundaryIs></gml:Polygon></ms:msGeometry>"
            "</ms:modis.ba.poly></gml:featureMember>"
        )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs" '
        'xmlns:gml="http://www.opengis.net/gml" '
        'xmlns:ms="http://mapserver.gis.umn.edu/mapserver">' + "".join(members) + "</wfs:FeatureCollection>"
    )
    return body.encode()


def test_wfs_ranks_largest_without_reading_every_fire(tmp_path: Path) -> None:
    rows = _wfs_fixtures()
    calls: list[dict] = []

    class _Response:
        def __init__(self, content: bytes):
            self.content = content

    async def _fake(_url, params=None, headers=None):
        params = params or {}
        calls.append(params)
        matched = _filter_fixtures(params.get("FILTER", ""), rows)
        if params.get("RESULTTYPE") == "hits":
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs" '
                f'numberOfFeatures="{len(matched)}"/>'
            )
            return _Response(xml.encode())
        limit = int(params.get("MAXFEATURES", "1"))
        return _Response(_gml_for(matched[:limit]))

    async def _call(**kwargs):
        with (
            patch.dict(os.environ, _save_env(tmp_path)),
            patch.object(server, "EFFIS_SHAPEFILE_DIR", ""),
            patch.object(server, "_http_get", new=_fake),
        ):
            return await server.get_effis_burnt_areas(
                bbox="23.0,37.5,24.0,38.5",
                max_features=1,
                date="2026",
                **kwargs,
            )

    greece = _summary(asyncio.run(_call(country="Greece")))
    greece_calls = list(calls)
    calls.clear()
    overall = _summary(asyncio.run(_call()))

    assert greece["fires"][0]["area_ha"] == 5000
    assert greece["fires"][0]["country"] == "EL"
    assert greece["matched_total"] == 2
    assert greece["truncated"] is True
    assert greece["data_source"] == "effis_wfs"
    assert overall["fires"][0]["area_ha"] == 9000
    assert overall["fires"][0]["country"] == "ES"
    assert overall["matched_total"] == 3
    geometry_calls = [item for item in greece_calls if item.get("OUTPUTFORMAT") == "GML2"]
    assert geometry_calls
    assert all(int(item["MAXFEATURES"]) <= 20 for item in geometry_calls)
    assert any(item.get("RESULTTYPE") == "hits" for item in greece_calls)
    print("  [PASS] WFS rank returns the largest fire from hit counts")


def run_return_file_tests() -> None:
    import tempfile

    print("\n" + "=" * 60)
    print("  UNIT TEST: tools name output files")
    print("=" * 60)
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        test_shapefile_ldid_writes_geojson(tmp)
        test_cpg_greek_and_literal_question_marks(tmp)
        test_gml_utf8_greek(tmp)
        test_ranks_largest_fire_and_filters(tmp)
        test_wfs_ranks_largest_without_reading_every_fire(tmp)
        test_compute_metrics_writes_named_files(tmp)
        test_middleware_attaches_geojson_and_strips_the_path(tmp)


if __name__ == "__main__":
    run_return_file_tests()
    print("  [PASS] return-file tests")
