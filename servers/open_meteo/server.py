"""
Open-Meteo MCP Server
=====================
Weather, climate, air quality, marine and flood data for any coordinates on Earth, from the free Open-Meteo APIs
(https://open-meteo.com). No API key is needed. The free API is for non-commercial use, see README.md.

Tools:
    geocoding, elevation                             place name to coordinates, terrain height
    weather_forecast, weather_archive                forecast up to 16 days, ERA5 history from 1940
    air_quality, marine_weather, flood_forecast      PM2.5, ozone, pollen, UV / waves / river discharge (GloFAS)
    dwd_icon_forecast, gfs_forecast, meteofrance_forecast, ecmwf_forecast, jma_forecast, metno_forecast,
    gem_forecast                                     the same forecast from one named weather model
    ensemble_forecast, seasonal_forecast, climate_projection
                                                     uncertainty, weeks to ~7 months ahead, CMIP6 to 2050

The tool names and arguments follow the open-source open-meteo-mcp server (https://github.com/cmer81/open-meteo-mcp,
MIT) so that prompts written for either one work with both. The code is a Python rewrite on FastMCP.

Layout:
    server.py              the tools and the server instructions (this file)
    openmeteo_client.py    HTTP calls, cache, error messages, the 25,000-character limit

Usage:
    python server.py                       # streamable HTTP on :8000/mcp
    python server.py --transport stdio     # for Claude Desktop, Cursor, ...

Requirements:
    pip install -r requirements.txt
"""

import argparse
import functools
import logging
import sys
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from openmeteo_client import TTL_S, archive_ttl, get_json, render
from pydantic import Field

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines carry the requested coordinates

INSTRUCTIONS = """\
Open-Meteo weather data. Every data tool takes latitude/longitude: resolve place names with `geocoding` first.

Choosing a tool:
- Forecast up to 16 days: `weather_forecast`, which picks the best model for the location. The model-specific tools \
(`dwd_icon_forecast`, `gfs_forecast`, `meteofrance_forecast`, `ecmwf_forecast`, `jma_forecast`, `metno_forecast`, \
`gem_forecast`) are for when a particular model is asked for, or to compare models with one call per model.
- Recent past: `past_days` on a forecast tool (up to 92 days). Any date from 1940 to yesterday: `weather_archive`.
- Forecast uncertainty: `ensemble_forecast`. Weeks to ~7 months ahead: `seasonal_forecast`. Climate-change \
scenarios, 1950 to 2050: `climate_projection`.
- Pollution, pollen and UV: `air_quality`. Waves and sea temperature: `marine_weather`. River discharge: \
`flood_forecast`. Terrain height: `elevation`.

Requests and responses:
- Ask for variables by name in `hourly`, `daily` or `current`. A request with none returns no data, so the tools \
refuse it.
- Set the period either with `start_date` and `end_date` (a fixed window) or with `forecast_days`, `past_days`, \
`forecast_hours` or `past_hours` (a window around now). Never both: Open-Meteo rejects the request.
- `forecast_days` counts today as day 1: `forecast_days=1` is today only, `2` is today and tomorrow. For "tomorrow" \
or "the day after", read the second or third day, not the first.
- Times are GMT unless `timezone` is set; `timezone: "auto"` uses the location's local time, which also makes daily \
values run from local midnight to midnight.
- Ask only for the variables and date range needed. Responses over 25,000 characters are cut short and marked \
`truncated: true`; narrow the request rather than drawing conclusions from partial data.
- `null` in a series means the model has no value for that time, not zero.
"""

mcp = FastMCP("Open-Meteo Server", instructions=INSTRUCTIONS)

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}

# --- argument types -------------------------------------------------------------------------------------------------
# Variable names and model IDs are plain strings: Open-Meteo checks them and says which one it does not know, and the
# lists grow with every model it adds. Short fixed lists (units, cell_selection) are checked here.

Lat = Annotated[float, Field(ge=-90, le=90)]
Lon = Annotated[float, Field(ge=-180, le=180)]
Latitude = Annotated[Lat, Field(description="Latitude in decimal degrees (WGS84), e.g. 41.89 for Rome.")]
Longitude = Annotated[Lon, Field(description="Longitude in decimal degrees (WGS84), e.g. 12.51 for Rome.")]
Day = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="Date as YYYY-MM-DD.")]
Hour = Annotated[
    str,
    Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$", description="Timestamp as YYYY-MM-DDTHH:MM, to select hours."),
]
TemperatureUnit = Annotated[Literal["celsius", "fahrenheit"], Field(description="Unit of temperatures.")]
WindSpeedUnit = Annotated[Literal["kmh", "ms", "mph", "kn"], Field(description="Unit of wind speeds.")]
PrecipitationUnit = Annotated[Literal["mm", "inch"], Field(description="Unit of rain, snow and showers.")]
TimeFormat = Annotated[
    Literal["iso8601", "unixtime"], Field(description="iso8601 gives readable times, unixtime gives epoch seconds.")
]
CellSelection = Annotated[
    Literal["land", "sea", "nearest"],
    Field(description='Grid cell to use near a coastline: prefer "land", prefer "sea", or the "nearest" cell.'),
]
Timezone = Annotated[
    str | None,
    Field(description='IANA time zone (e.g. "Europe/Rome"), or "auto" for the location\'s own. Default GMT.'),
]
Elevation = Annotated[
    float | None,
    Field(description="Elevation in metres to adjust the values to. Default: the terrain height at the point."),
]
Tilt = Annotated[
    float | None,
    Field(
        ge=0,
        le=90,
        description="Solar panel tilt in degrees (0 = flat, 90 = vertical). With azimuth, it sets global_tilted_irradiance.",
    ),
]
Azimuth = Annotated[
    float | None,
    Field(
        ge=-180,
        le=180,
        description="Solar panel azimuth in degrees (0 = south, -90 = east, 90 = west, 180 = north). Used with tilt.",
    ),
]
PastDays = Annotated[
    int | None,
    Field(
        ge=0,
        le=92,
        description="Days before today to include, in addition to the forecast. Not with start_date/end_date.",
    ),
]


def _vars(description: str) -> Any:
    return Annotated[list[str] | None, Field(description=description)]


def _need(tool: str, params: dict[str, Any], *keys: str) -> None:
    """Open-Meteo answers a request with no variables with just the location. Say so, so nobody reads it as data."""
    if not any(params.get(key) for key in keys):
        raise ToolError(
            f"{tool}: ask for at least one of {', '.join(keys)}. Without variables there is no data to return."
        )


# Open-Meteo has served the CAMS Europe domain as all zeros, with no error. Pollen is legitimately 0 out of season and
# UV is 0 at night, but these never are 0 for a whole period.
_NEVER_ZERO = (
    "pm10", "pm2_5", "nitrogen_dioxide", "ozone", "carbon_monoxide", "sulphur_dioxide", "european_aqi", "us_aqi",
)  # fmt: skip
_MIN_VALUES_TO_JUDGE = 6


def _warn_if_all_zero(data: Any, domains: str | None) -> None:
    """Add a `warning` to an air quality response whose pollutant series are exactly 0 throughout."""
    hourly = data.get("hourly") if isinstance(data, dict) else None
    if not isinstance(hourly, dict):
        return
    flat = [
        name
        for name, values in hourly.items()
        if name.startswith(_NEVER_ZERO)
        and isinstance(values, list)
        and len([v for v in values if v is not None]) >= _MIN_VALUES_TO_JUDGE
        and all(v == 0 for v in values if v is not None)
    ]
    if flat:
        retry = "" if domains == "cams_global" else ' Retry with domains="cams_global".'
        data["warning"] = (
            f"{', '.join(flat)} are exactly 0 for the whole period. Air is never that clean: this is missing data "
            f"from the CAMS domain used, not a measurement.{retry}"
        )


# --- forecast tools -------------------------------------------------------------------------------------------------
# weather_forecast and the seven model tools take the same arguments and differ only in the endpoint and the models
# they accept, so one signature serves all eight.


async def _forecast_arguments(
    latitude: Latitude,
    longitude: Longitude,
    hourly: _vars(
        "Hourly variables, e.g. temperature_2m, precipitation, wind_speed_10m, relative_humidity_2m, cloud_cover, "
        "weather_code, shortwave_radiation."
    ) = None,
    daily: _vars(
        "Daily variables, e.g. temperature_2m_max, temperature_2m_min, precipitation_sum, wind_speed_10m_max, "
        "sunrise, sunset, uv_index_max, weather_code."
    ) = None,
    minutely_15: _vars(
        "Variables at 15-minute resolution, e.g. temperature_2m, precipitation. Regional models only."
    ) = None,
    current: _vars(
        "Variables to return for the current time, e.g. temperature_2m, wind_speed_10m, weather_code."
    ) = None,
    current_weather: Annotated[
        bool | None, Field(description="Add the legacy current_weather block. Prefer current.")
    ] = None,
    temperature_unit: TemperatureUnit = "celsius",
    wind_speed_unit: WindSpeedUnit = "kmh",
    precipitation_unit: PrecipitationUnit = "mm",
    timeformat: TimeFormat = "iso8601",
    timezone: Timezone = None,
    past_days: PastDays = None,
    past_hours: Annotated[
        int | None,
        Field(ge=0, description="Hours before now to include. Alternative to past_days. Not with start_date/end_date."),
    ] = None,
    forecast_days: Annotated[
        int | None,
        Field(
            ge=1,
            le=16,
            description="Days to forecast, counting today as day 1 (2 = today and tomorrow). Default 7. Not with start_date/end_date.",
        ),
    ] = None,
    forecast_hours: Annotated[
        int | None,
        Field(ge=0, description="Hours to forecast. Alternative to forecast_days. Not with start_date/end_date."),
    ] = None,
    start_date: Day | None = None,
    end_date: Day | None = None,
    start_hour: Hour | None = None,
    end_hour: Hour | None = None,
    cell_selection: CellSelection | None = None,
    tilt: Tilt = None,
    azimuth: Azimuth = None,
    models: Annotated[str | None, Field(description="One model ID. Omit for the default.")] = None,
) -> str:
    raise NotImplementedError  # only the signature is used, see _register_forecast_tool


def _register_forecast_tool(name: str, title: str, path: str, description: str) -> None:
    @functools.wraps(_forecast_arguments)
    async def tool(**params: Any) -> str:
        _need(name, params, "hourly", "daily", "minutely_15", "current", "current_weather")
        return render(await get_json("forecast", path, params, TTL_S["forecast"]))

    tool.__name__ = name
    mcp.tool(tool, name=name, title=title, description=description, annotations=READ_ONLY)


_ONE_MODEL = (
    "Takes the same arguments as weather_forecast. Name exactly one model in `models`: only one is accepted per "
    "request. To compare models, make one call per model."
)

_register_forecast_tool(
    "weather_forecast",
    "Weather Forecast",
    "/v1/forecast",
    "Weather forecast for coordinates, up to 16 days, with hourly, daily, 15-minute and current values. Without "
    "`models` the API picks the best model for the location, which is the recommended use. Only one model per "
    "request is accepted: to compare models, use the model-specific tools, one call each.",
)
_register_forecast_tool(
    "dwd_icon_forecast",
    "DWD ICON Forecast",
    "/v1/dwd-icon",
    f"Forecast from the German DWD ICON models, e.g. dwd_icon_global, dwd_icon_eu, dwd_icon_d2 (2 km, Central Europe). {_ONE_MODEL}",
)
_register_forecast_tool(
    "gfs_forecast",
    "GFS Forecast",
    "/v1/gfs",
    f"Forecast from the US NOAA GFS family, e.g. ncep_gfs_global, ncep_hrrr_conus (3 km, USA), ncep_nbm_conus. {_ONE_MODEL}",
)
_register_forecast_tool(
    "meteofrance_forecast",
    "Météo-France Forecast",
    "/v1/meteofrance",
    f"Forecast from the French Météo-France models, e.g. meteofrance_arome_france (1.5 km) or meteofrance_arpege_europe. {_ONE_MODEL}",
)
_register_forecast_tool(
    "ecmwf_forecast",
    "ECMWF Forecast",
    "/v1/ecmwf",
    'Forecast from the ECMWF models. Valid model IDs: "ecmwf_ifs025" (IFS open data 0.25°, the default), '
    '"ecmwf_ifs" (IFS HRES 9 km), "ecmwf_ifs04" (IFS open data 0.4°), "ecmwf_aifs025" and "ecmwf_aifs025_single" '
    '(AIFS machine-learning model: ensemble mean, single run), "ecmwf_ifs_europe_ensemble_mean" and '
    '"ecmwf_aifs_europe_ensemble_mean" (Europe only), "best_match". IDs with an underscore before the resolution '
    f'digits (e.g. "ecmwf_ifs_025") are not valid. {_ONE_MODEL}',
)
_register_forecast_tool(
    "jma_forecast",
    "JMA Forecast",
    "/v1/jma",
    f"Forecast from the Japan Meteorological Agency models, e.g. jma_msm (5 km, Japan) or jma_gsm (global). {_ONE_MODEL}",
)
_register_forecast_tool(
    "metno_forecast",
    "MET Norway Forecast",
    "/v1/metno",
    "Forecast from the Norwegian Meteorological Institute models, e.g. metno_nordic or metno_seamless. `models` is "
    f"optional here: omit it for the default MET Norway model. {_ONE_MODEL}",
)
_register_forecast_tool(
    "gem_forecast",
    "GEM Forecast",
    "/v1/gem",
    f"Forecast from the Canadian Meteorological Centre GEM models, e.g. gem_global, gem_regional, gem_hrdps_continental. {_ONE_MODEL}",
)


# --- the other tools ------------------------------------------------------------------------------------------------


@mcp.tool(title="Weather Archive (Historical)", annotations=READ_ONLY)
async def weather_archive(
    latitude: Latitude,
    longitude: Longitude,
    start_date: Annotated[Day, Field(description="First day, YYYY-MM-DD. Data starts 1940-01-01.")],
    end_date: Annotated[
        Day, Field(description="Last day, YYYY-MM-DD. Up to yesterday; the last few days are preliminary.")
    ],
    hourly: _vars(
        "Hourly variables, e.g. temperature_2m, precipitation, wind_speed_10m, soil_moisture_0_to_7cm."
    ) = None,
    daily: _vars(
        "Daily variables, e.g. temperature_2m_max, temperature_2m_min, temperature_2m_mean, precipitation_sum."
    ) = None,
    models: Annotated[
        str | None,
        Field(
            description="era5 (0.25°, from 1940), era5_land (9 km), cerra (Europe, 5 km), ecmwf_ifs. Default: best_match."
        ),
    ] = None,
    temperature_unit: TemperatureUnit = "celsius",
    wind_speed_unit: WindSpeedUnit = "kmh",
    precipitation_unit: PrecipitationUnit = "mm",
    timeformat: TimeFormat = "iso8601",
    timezone: Timezone = None,
    elevation: Elevation = None,
    tilt: Tilt = None,
    azimuth: Azimuth = None,
    cell_selection: CellSelection | None = None,
) -> str:
    """Historical weather from the ERA5 reanalysis (1940 to yesterday) for a point and a date range."""
    params = {k: v for k, v in locals().items()}
    _need("weather_archive", params, "hourly", "daily")
    return render(await get_json("archive", "/v1/archive", params, archive_ttl(end_date)))


@mcp.tool(title="Air Quality", annotations=READ_ONLY)
async def air_quality(
    latitude: Latitude,
    longitude: Longitude,
    hourly: _vars(
        "Hourly variables, e.g. pm10, pm2_5, ozone, nitrogen_dioxide, european_aqi, us_aqi, uv_index, alder_pollen."
    ) = None,
    current: _vars("Variables for the current time, e.g. european_aqi, us_aqi, pm2_5, ozone.") = None,
    domains: Annotated[
        Literal["auto", "cams_europe", "cams_global"],
        Field(
            description='"cams_europe": higher resolution, Europe only. "cams_global": worldwide, coarser. "auto" (default) uses Europe where available.'
        ),
    ] = "auto",
    timezone: Timezone = None,
    timeformat: TimeFormat = "iso8601",
    past_days: PastDays = None,
    forecast_days: Annotated[
        int | None,
        Field(
            ge=0,
            le=7,
            description="Days to forecast, counting today as day 1 (2 = today and tomorrow). Default 5. Not with start_date/end_date.",
        ),
    ] = None,
    start_date: Day | None = None,
    end_date: Day | None = None,
) -> str:
    """Air quality forecast: PM2.5, PM10, ozone, nitrogen dioxide, pollen, European and US AQI, UV index and other pollutants."""
    params = {k: v for k, v in locals().items()}
    _need("air_quality", params, "hourly", "current")
    data = await get_json("air_quality", "/v1/air-quality", params, TTL_S["air_quality"])
    _warn_if_all_zero(data, params.get("domains"))
    return render(data)


@mcp.tool(title="Marine Weather", annotations=READ_ONLY)
async def marine_weather(
    latitude: Latitude,
    longitude: Longitude,
    hourly: _vars(
        "Hourly variables, e.g. wave_height, wave_direction, wave_period, swell_wave_height, sea_surface_temperature."
    ) = None,
    daily: _vars("Daily variables, e.g. wave_height_max, wave_direction_dominant, wave_period_max.") = None,
    current: _vars("Variables for the current time, e.g. wave_height, sea_surface_temperature.") = None,
    minutely_15: _vars(
        "Variables at 15-minute resolution: ocean_current_velocity, ocean_current_direction, sea_level_height_msl."
    ) = None,
    models: Annotated[
        str | None,
        Field(description="One model ID, e.g. ecmwf_wam025, ncep_gfswave025, era5_ocean. Default: best_match."),
    ] = None,
    length_unit: Annotated[Literal["metric", "imperial"], Field(description="metric (metres) or imperial (feet).")]
    | None = None,
    temperature_unit: TemperatureUnit = "celsius",
    wind_speed_unit: WindSpeedUnit = "kmh",
    timezone: Timezone = None,
    timeformat: TimeFormat = "iso8601",
    past_days: PastDays = None,
    forecast_days: Annotated[
        int | None,
        Field(
            ge=0,
            le=16,
            description="Days to forecast, counting today as day 1 (2 = today and tomorrow). Default 7. Not with start_date/end_date.",
        ),
    ] = None,
    start_date: Day | None = None,
    end_date: Day | None = None,
    cell_selection: CellSelection | None = None,
) -> str:
    """Marine forecast: wave height, period and direction, swell, sea surface temperature, ocean currents."""
    params = {k: v for k, v in locals().items()}
    _need("marine_weather", params, "hourly", "daily", "current", "minutely_15")
    return render(await get_json("marine", "/v1/marine", params, TTL_S["marine"]))


@mcp.tool(title="Elevation", annotations=READ_ONLY)
async def elevation(
    latitude: Annotated[
        Lat | list[Lat], Field(description="Latitude, or a list of latitudes to look up several points in one call.")
    ],
    longitude: Annotated[Lon | list[Lon], Field(description="Longitude, or a list the same length as latitude.")],
) -> str:
    """Terrain height in metres above sea level for one or more points, from a digital elevation model."""
    lats = latitude if isinstance(latitude, list) else [latitude]
    lons = longitude if isinstance(longitude, list) else [longitude]
    if len(lats) != len(lons):
        raise ToolError(
            f"elevation: latitude has {len(lats)} values and longitude has {len(lons)}. Give one of each per point."
        )
    return render(
        await get_json("forecast", "/v1/elevation", {"latitude": lats, "longitude": lons}, TTL_S["elevation"])
    )


@mcp.tool(title="Flood Forecast", annotations=READ_ONLY)
async def flood_forecast(
    latitude: Latitude,
    longitude: Longitude,
    daily: _vars(
        "Daily variables. Default river_discharge. Also river_discharge_mean, _median, _max, _min, _p25, _p75."
    ) = None,
    models: Annotated[
        str | None,
        Field(
            description="GloFAS version: seamless_v4, forecast_v4, consolidated_v4, or the _v3 versions. Default: seamless_v4."
        ),
    ] = None,
    timezone: Timezone = None,
    timeformat: TimeFormat = "iso8601",
    past_days: PastDays = None,
    forecast_days: Annotated[
        int | None,
        Field(
            ge=0,
            le=366,
            description="Days to forecast, counting today as day 1 (2 = today and tomorrow). Default 92. Not with start_date/end_date.",
        ),
    ] = None,
    start_date: Day | None = None,
    end_date: Day | None = None,
    ensemble: Annotated[
        bool | None, Field(description="Return all 50 ensemble members instead of a single series.")
    ] = None,
    cell_selection: Annotated[
        CellSelection, Field(description="Grid cell to use. Rivers are on the grid, so nearest is the default.")
    ] = "nearest",
) -> str:
    """River discharge in m³/s and flood forecast from GloFAS (Global Flood Awareness System), 5 km grid."""
    params = {k: v for k, v in locals().items()}
    params["daily"] = daily or ["river_discharge"]
    return render(await get_json("flood", "/v1/flood", params, TTL_S["flood"]))


@mcp.tool(title="Seasonal Forecast", annotations=READ_ONLY)
async def seasonal_forecast(
    latitude: Latitude,
    longitude: Longitude,
    hourly: _vars("6-hourly variables, e.g. temperature_2m, precipitation, wind_speed_10m.") = None,
    daily: _vars("Daily variables, e.g. temperature_2m_max, temperature_2m_min, precipitation_sum.") = None,
    weekly: _vars(
        "Weekly means and anomalies against climatology, e.g. temperature_2m_mean, temperature_2m_anomaly."
    ) = None,
    monthly: _vars(
        "Monthly means and anomalies against climatology, e.g. temperature_2m_mean, precipitation_anomaly."
    ) = None,
    forecast_days: Annotated[
        int | None,
        Field(
            ge=0,
            le=217,
            description="Days to forecast, counting today as day 1 (2 = today and tomorrow). Default 92, up to 217. Not with start_date/end_date.",
        ),
    ] = None,
    past_days: PastDays = None,
    start_date: Day | None = None,
    end_date: Day | None = None,
    temperature_unit: TemperatureUnit = "celsius",
    wind_speed_unit: WindSpeedUnit = "kmh",
    precipitation_unit: PrecipitationUnit = "mm",
    timezone: Timezone = None,
    timeformat: TimeFormat = "iso8601",
    cell_selection: CellSelection | None = None,
    models: Annotated[
        str | None,
        Field(
            description="ecmwf_seas5 (monthly), ecmwf_ec46 (46 days), or their _ensemble_mean versions. Default: best_match."
        ),
    ] = None,
) -> str:
    """Long-range forecast of temperature and precipitation up to ~7 months ahead, as 6-hourly, daily, weekly and monthly series."""
    params = {k: v for k, v in locals().items()}
    _need("seasonal_forecast", params, "hourly", "daily", "weekly", "monthly")
    return render(await get_json("seasonal", "/v1/seasonal", params, TTL_S["seasonal"]))


@mcp.tool(title="Climate Projection", annotations=READ_ONLY)
async def climate_projection(
    latitude: Latitude,
    longitude: Longitude,
    start_date: Annotated[Day, Field(description="First day, YYYY-MM-DD. Data starts 1950-01-01.")],
    end_date: Annotated[Day, Field(description="Last day, YYYY-MM-DD. Data ends 2050-12-31.")],
    daily: _vars(
        "Required. Daily variables, e.g. temperature_2m_max, temperature_2m_min, temperature_2m_mean, precipitation_sum, wind_speed_10m_mean."
    ) = None,
    models: Annotated[
        list[str] | None,
        Field(
            description="CMIP6 models: CMCC_CM2_VHR4, FGOALS_f3_H, HiRAM_SIT_HR, MRI_AGCM3_2_S, EC_Earth3P_HR, MPI_ESM1_2_XR, NICAM16_8S. Default: MRI_AGCM3_2_S only, one model, not an average. Pass several to get one series per model. Some models return null for some dates (e.g. EC_Earth3P_HR)."
        ),
    ] = None,
    temperature_unit: TemperatureUnit = "celsius",
    wind_speed_unit: WindSpeedUnit = "kmh",
    precipitation_unit: PrecipitationUnit = "mm",
    disable_bias_correction: Annotated[
        bool | None, Field(description="Return raw model output instead of bias-corrected values.")
    ] = None,
    timezone: Timezone = None,
    timeformat: TimeFormat = "iso8601",
    cell_selection: CellSelection | None = None,
) -> str:
    """Climate change projections from the CMIP6 high-resolution models (HighResMIP), 1950 to 2050, daily, at 10 km. Without `models` you get a single model: say so, and do not describe it as an average or ensemble."""
    params = {k: v for k, v in locals().items()}
    _need("climate_projection", params, "daily")
    return render(await get_json("climate", "/v1/climate", params, TTL_S["climate"]))


@mcp.tool(title="Ensemble Forecast", annotations=READ_ONLY)
async def ensemble_forecast(
    latitude: Latitude,
    longitude: Longitude,
    models: Annotated[
        str | list[str],
        Field(
            description='Required, there is no default. One or more IDs, e.g. "icon_seamless_eps", "ncep_gefs_seamless", "ecmwf_ifs025_ensemble". Add _ensemble_mean for the mean only.'
        ),
    ],
    hourly: _vars(
        "Hourly variables, e.g. temperature_2m, precipitation, wind_speed_10m. Each member is returned as its own series."
    ) = None,
    daily: _vars("Daily variables, e.g. temperature_2m_max, temperature_2m_min, precipitation_sum.") = None,
    forecast_days: Annotated[
        int | None,
        Field(
            ge=0,
            le=36,
            description="Days to forecast, counting today as day 1 (2 = today and tomorrow). Default 7, up to 35 for some models. Not with start_date/end_date.",
        ),
    ] = None,
    temperature_unit: TemperatureUnit = "celsius",
    wind_speed_unit: WindSpeedUnit = "kmh",
    precipitation_unit: PrecipitationUnit = "mm",
    timezone: Timezone = None,
    elevation: Elevation = None,
    timeformat: TimeFormat = "iso8601",
    past_days: PastDays = None,
    past_hours: Annotated[
        int | None,
        Field(ge=0, description="Hours before now to include. Alternative to past_days. Not with start_date/end_date."),
    ] = None,
    forecast_hours: Annotated[
        int | None,
        Field(ge=0, description="Hours to forecast. Alternative to forecast_days. Not with start_date/end_date."),
    ] = None,
    start_date: Day | None = None,
    end_date: Day | None = None,
    tilt: Tilt = None,
    azimuth: Azimuth = None,
    cell_selection: CellSelection | None = None,
    temporal_resolution: Annotated[
        Literal["native", "hourly", "hourly_3", "hourly_6"] | None,
        Field(
            description='"native" keeps each model\'s own time step; "hourly", "hourly_3" and "hourly_6" resample to 1, 3 or 6 hours.'
        ),
    ] = None,
) -> str:
    """Ensemble forecast: many runs of one model, to show how uncertain the forecast is. Each member is a separate series."""
    params = {k: v for k, v in locals().items()}
    _need("ensemble_forecast", params, "hourly", "daily")
    return render(await get_json("ensemble", "/v1/ensemble", params, TTL_S["ensemble"]))


@mcp.tool(title="Geocoding", annotations=READ_ONLY)
async def geocoding(
    name: Annotated[
        str, Field(min_length=2, description="Place name or postal code to search for, e.g. Rome or 00184.")
    ],
    count: Annotated[int, Field(ge=1, le=100, description="Maximum number of results.")] = 10,
    language: Annotated[
        str | None, Field(description='Language of the returned place names, e.g. "fr". Default English.')
    ] = None,
    countryCode: Annotated[
        str | None,
        Field(pattern=r"^[A-Z]{2}$", description="Only return places in this country, as ISO 3166-1 alpha-2, e.g. IT."),
    ] = None,
) -> str:
    """Find places by name or postal code. Returns latitude, longitude, elevation, country, time zone and population.

    Use it to turn a place name into the coordinates every other tool needs. For a bounding box or street address
    use the geocode server instead.
    """
    params = {"name": name, "count": count, "language": language, "countryCode": countryCode, "format": "json"}
    return render(await get_json("geocoding", "/v1/search", params, TTL_S["geocoding"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Open-Meteo MCP server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="http",
        help="http (default) serves streamable-http on port 8000, as AgentCore needs; stdio for local MCP clients",
    )
    parser.add_argument("--port", type=int, default=8000, help="HTTP port (default 8000)")
    args = parser.parse_args()
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        # port=8000 is the AgentCore contract. --port still overrides it for local runs.
        mcp.run(transport="streamable-http", host="0.0.0.0", port=args.port, path="/mcp", stateless_http=True)
