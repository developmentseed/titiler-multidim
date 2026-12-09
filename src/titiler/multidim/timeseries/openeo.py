"""A pared-down openEO API (``/openeo``) over the zonal time series core.

Implements the synchronous-processing subset of openEO API 1.2 needed for
area-based time series: capabilities, process discovery and ``POST
/result``. The evaluator supports a short list of processes; anything else
is rejected with an openEO ``ProcessUnsupported`` error naming what is
supported.

Supported graph shape::

    load_url -> [filter_temporal] -> [aggregate_temporal_period]
             -> aggregate_spatial -> [save_result]

Nothing is read until ``aggregate_spatial``: the raster nodes only build a
lazy description of the cube, and ``aggregate_spatial`` hands it to
`zonal_timeseries`, the same function ``/timeseries/statistics`` uses. So
both endpoints share planning, budgets, masking, weighting and numerics.

Datasets are addressed by URL through openEO's ``load_url`` (there is no
STAC catalog behind titiler-multidim), with the same reader options as the
tile endpoints in ``options``::

    {"process_id": "load_url", "arguments": {
        "url": "s3://bucket/store.zarr", "format": "Zarr",
        "options": {"variable": "tas", "sel": ["level=500"]}}}
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping

from fastapi import APIRouter, Body
from starlette.requests import Request
from starlette.responses import JSONResponse

from titiler.multidim import __version__
from titiler.multidim.factory import _is_url_allowed
from titiler.multidim.timeseries.core import (
    DatasetSpec,
    Limits,
    ZonalOptions,
    ZonalTimeseries,
    geometries_from_geojson,
    zonal_timeseries,
)
from titiler.multidim.timeseries.errors import TimeseriesError
from titiler.multidim.timeseries.timesel import Period, TimeSelection

API_VERSION = "1.2.0"
SUPPORTED_FORMATS = {"zarr", "netcdf", "icechunk"}
OUTPUT_FORMATS = {"json", "geojson"}

# openEO reducer process -> core statistic
SPATIAL_REDUCERS = {
    "mean": "mean",
    "min": "min",
    "max": "max",
    "sd": "sd",
    "count": "valid_pixels",
}


class OpenEOError(Exception):
    """An error in openEO's format: ``{"code": ..., "message": ...}``."""

    def __init__(self, code: str, message: str, status_code: int = 400):
        """Create an error."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code

    def response(self) -> JSONResponse:
        """Render as an openEO error response."""
        return JSONResponse(
            {"code": self.code, "message": self.message},
            status_code=self.status_code,
        )


# --------------------------------------------------------------------------
# Lazy cubes


@dataclass(frozen=True)
class RasterCube:
    """A not-yet-read raster cube: what to read, not data."""

    dataset: DatasetSpec
    time: TimeSelection | None = None
    period: Period | None = None


@dataclass(frozen=True)
class VectorCube:
    """The result of aggregate_spatial."""

    result: ZonalTimeseries
    features: list[dict]
    statistic: str
    target_dimension: str | None


def _reducer(reducer: Any, allowed: Mapping[str, str], where: str) -> str:
    """Return the process id of a single-process reducer callback."""
    graph = reducer.get("process_graph") if isinstance(reducer, dict) else None
    if not isinstance(graph, dict) or len(graph) != 1:
        raise OpenEOError(
            "ProcessParameterInvalid",
            f"{where}: the reducer must be a single process, one of "
            f"{', '.join(sorted(allowed))}",
        )
    node = next(iter(graph.values()))
    process_id = node.get("process_id")
    arguments = dict(node.get("arguments") or {})
    if process_id not in allowed:
        raise OpenEOError(
            "ProcessParameterInvalid",
            f"{where}: unsupported reducer {process_id!r}; supported: "
            f"{', '.join(sorted(allowed))}",
        )
    if arguments.pop("data", None) != {"from_parameter": "data"}:
        raise OpenEOError(
            "ProcessParameterInvalid",
            f"{where}: the reducer's data must be {{'from_parameter': 'data'}}",
        )
    if arguments.pop("ignore_nodata", True) is not True or arguments:
        raise OpenEOError(
            "ProcessParameterInvalid",
            f"{where}: reducer arguments other than data are not supported",
        )
    return process_id


# --------------------------------------------------------------------------
# Processes


def load_url(url: str, format: str, options: dict | None = None) -> RasterCube:
    """openEO ``load_url``: a dataset by URL, with reader options."""
    if format.lower() not in SUPPORTED_FORMATS:
        raise OpenEOError(
            "FormatUnsuitable",
            f"format {format!r} is not supported; use one of "
            f"{', '.join(sorted(SUPPORTED_FORMATS))} (the store type is "
            "detected from the URL)",
        )
    if not _is_url_allowed(url):
        raise OpenEOError(
            "ProcessParameterInvalid",
            f"url not permitted: {url.split('?', maxsplit=1)[0]}",
        )
    opts = dict(options or {})
    variable = opts.pop("variable", None)
    if not variable:
        raise OpenEOError(
            "ProcessParameterMissing", "load_url: options.variable is required"
        )
    sel = opts.pop("sel", None)
    if isinstance(sel, dict):
        sel = [f"{k}={v}" for k, v in sel.items()]
    where = opts.pop("where", None) or []
    spec = DatasetSpec(
        url=url,
        variable=variable,
        group=opts.pop("group", None),
        decode_times=bool(opts.pop("decode_times", True)),
        sel=sel,
        where=[where] if isinstance(where, str) else where,
    )
    if opts:
        raise OpenEOError(
            "ProcessParameterInvalid",
            f"load_url: unsupported options {', '.join(sorted(opts))}",
        )
    return RasterCube(spec)


def filter_temporal(
    data: RasterCube, extent: list, dimension: str | None = None
) -> RasterCube:
    """openEO ``filter_temporal``: [start, end) with null for open ends."""
    if not isinstance(data, RasterCube):
        raise OpenEOError("DataCubeTypeInvalid", "filter_temporal needs a raster cube")
    if data.time is not None:
        raise OpenEOError(
            "ProcessParameterInvalid", "filter_temporal can only be applied once"
        )
    if not isinstance(extent, list) or len(extent) != 2:
        raise OpenEOError("ProcessParameterInvalid", "extent must be [start, end]")
    start, end = extent
    return replace(data, time=TimeSelection(start=start, end=end, end_inclusive=False))


def aggregate_temporal_period(
    data: RasterCube, period: str, reducer: dict, dimension: str | None = None
) -> RasterCube:
    """openEO ``aggregate_temporal_period`` (day, month, year; mean only).

    Evaluated together with aggregate_spatial as one pooled mean over every
    valid pixel and time step in the period. This equals openEO's
    per-pixel-mean-then-spatial-mean when gaps are the same at every time
    step, and differs (gaps are weighted by pixel, not by step) otherwise.
    """
    if not isinstance(data, RasterCube):
        raise OpenEOError(
            "DataCubeTypeInvalid",
            "aggregate_temporal_period must come before aggregate_spatial",
        )
    if period not in ("day", "month", "year"):
        raise OpenEOError(
            "ProcessParameterInvalid",
            f"period {period!r} is not supported; use day, month or year",
        )
    _reducer(reducer, {"mean": "mean"}, "aggregate_temporal_period")
    return replace(data, period=period)  # type: ignore[arg-type]


def aggregate_spatial(
    data: RasterCube,
    geometries: dict,
    reducer: dict,
    target_dimension: str | None = None,
    context: Any = None,
    *,
    _limits: Limits,
) -> VectorCube:
    """openEO ``aggregate_spatial``: runs the shared zonal time series core."""
    if not isinstance(data, RasterCube):
        raise OpenEOError(
            "DataCubeTypeInvalid", "aggregate_spatial needs a raster cube"
        )
    allowed = {"mean": "mean"} if data.period else SPATIAL_REDUCERS
    reducer_id = _reducer(reducer, allowed, "aggregate_spatial")
    geoms, features = geometries_from_geojson(geometries)
    result = zonal_timeseries(
        data.dataset,
        geoms,
        data.time or TimeSelection(),
        limits=_limits,
        period=data.period,
        options=ZonalOptions(),
    )
    return VectorCube(result, features, SPATIAL_REDUCERS[reducer_id], target_dimension)


def save_result(data: VectorCube, format: str, options: dict | None = None) -> dict:
    """openEO ``save_result``: a vector cube as GeoJSON."""
    if format.lower() not in OUTPUT_FORMATS:
        raise OpenEOError(
            "FormatUnsuitable",
            f"format {format!r} is not supported; use JSON or GeoJSON",
        )
    return to_geojson(data)


def to_geojson(cube: VectorCube) -> dict:
    """Serialize like titiler-openeo: ``properties.values`` maps label to value."""
    if not isinstance(cube, VectorCube):
        raise OpenEOError(
            "DataCubeTypeInvalid",
            "the result must be a vector cube (end the graph with aggregate_spatial)",
        )
    out = []
    for feature, zone in zip(cube.features, cube.result.zones, strict=True):
        values: dict[str, Any] = {}
        for label, stats in zip(cube.result.labels, zone.stats, strict=True):
            value = stats[cube.statistic]
            if cube.target_dimension is not None:
                value = {
                    "value": value,
                    "total_count": stats["valid_pixels"] + stats["masked_pixels"],
                    "valid_count": stats["valid_pixels"],
                }
            values[label] = value
        props = dict(feature.get("properties") or {})
        props["values"] = values
        out.append({**feature, "properties": props})
    return {"type": "FeatureCollection", "features": out}


REDUCER_SPEC = {
    "parameters": [
        {
            "name": "data",
            "description": "An array of numbers.",
            "schema": {"type": "array"},
        },
        {
            "name": "ignore_nodata",
            "description": "Only true is supported.",
            "schema": {"type": "boolean"},
            "optional": True,
            "default": True,
        },
    ],
    "returns": {"description": "A number.", "schema": {"type": ["number", "null"]}},
}

PROCESS_SPECS: list[dict] = [
    {
        "id": "load_url",
        "summary": "Load a multidimensional dataset (Zarr, NetCDF, icechunk) by URL",
        "description": (
            "`options` takes the tile endpoints' reader options: `variable` "
            "(required), `group`, `sel` (list of `dim=value` or an object), "
            "`where` and `decode_times`."
        ),
        "categories": ["cubes", "import"],
        "parameters": [
            {
                "name": "url",
                "description": "Dataset URL.",
                "schema": {"type": "string"},
            },
            {
                "name": "format",
                "description": "Zarr, NetCDF or icechunk.",
                "schema": {"type": "string"},
            },
            {
                "name": "options",
                "description": "Reader options.",
                "schema": {"type": "object"},
                "optional": True,
            },
        ],
        "returns": {
            "description": "A raster data cube.",
            "schema": {"type": "object", "subtype": "datacube"},
        },
    },
    {
        "id": "filter_temporal",
        "summary": "Select a time interval [start, end)",
        "description": "The end of the interval is excluded, as in openEO.",
        "categories": ["cubes", "filter"],
        "parameters": [
            {
                "name": "data",
                "description": "A raster data cube.",
                "schema": {"type": "object", "subtype": "datacube"},
            },
            {
                "name": "extent",
                "description": "[start, end]; null for an open end.",
                "schema": {"type": "array"},
            },
            {
                "name": "dimension",
                "description": "Ignored; the cube has one time dimension.",
                "schema": {"type": ["string", "null"]},
                "optional": True,
            },
        ],
        "returns": {
            "description": "A raster data cube.",
            "schema": {"type": "object", "subtype": "datacube"},
        },
    },
    {
        "id": "aggregate_temporal_period",
        "summary": "Aggregate by day, month or year (mean only)",
        "description": (
            "Must precede aggregate_spatial, whose reducer must then be mean. "
            "Computed as a pooled mean over all valid pixels and steps in "
            "the period."
        ),
        "categories": ["cubes", "aggregate"],
        "parameters": [
            {
                "name": "data",
                "description": "A raster data cube.",
                "schema": {"type": "object", "subtype": "datacube"},
            },
            {
                "name": "period",
                "description": "day, month or year.",
                "schema": {"type": "string", "enum": ["day", "month", "year"]},
            },
            {
                "name": "reducer",
                "description": "mean.",
                "schema": {"type": "object", "subtype": "process-graph"},
            },
            {
                "name": "dimension",
                "description": "Ignored.",
                "schema": {"type": ["string", "null"]},
                "optional": True,
            },
        ],
        "returns": {
            "description": "A raster data cube.",
            "schema": {"type": "object", "subtype": "datacube"},
        },
    },
    {
        "id": "aggregate_spatial",
        "summary": "Zonal statistics for each time step",
        "description": (
            "Reducers: mean (area-weighted on geographic grids), min, max, "
            "sd (weighted sample standard deviation) and count (valid pixels)."
        ),
        "categories": ["cubes", "aggregate"],
        "parameters": [
            {
                "name": "data",
                "description": "A raster data cube.",
                "schema": {"type": "object", "subtype": "datacube"},
            },
            {
                "name": "geometries",
                "description": "GeoJSON in EPSG:4326.",
                "schema": {"type": "object", "subtype": "geojson"},
            },
            {
                "name": "reducer",
                "description": "A single reducer process.",
                "schema": {"type": "object", "subtype": "process-graph"},
            },
            {
                "name": "target_dimension",
                "description": "If set, values include total and valid counts.",
                "schema": {"type": ["string", "null"]},
                "optional": True,
            },
            {
                "name": "context",
                "description": "Ignored.",
                "schema": {},
                "optional": True,
            },
        ],
        "returns": {
            "description": "A vector data cube.",
            "schema": {"type": "object", "subtype": "datacube"},
        },
    },
    {
        "id": "save_result",
        "summary": "Return the vector cube as GeoJSON",
        "description": "Formats: JSON or GeoJSON.",
        "categories": ["cubes", "export"],
        "parameters": [
            {
                "name": "data",
                "description": "A vector data cube.",
                "schema": {"type": "object", "subtype": "datacube"},
            },
            {
                "name": "format",
                "description": "JSON or GeoJSON.",
                "schema": {"type": "string"},
            },
            {
                "name": "options",
                "description": "Ignored.",
                "schema": {"type": "object"},
                "optional": True,
            },
        ],
        "returns": {"description": "GeoJSON.", "schema": {"type": "object"}},
    },
] + [
    {
        "id": name,
        "summary": f"{name} (as an aggregate_spatial reducer)",
        "description": "Only usable as a reducer callback.",
        "categories": ["math", "reducer"],
        **REDUCER_SPEC,
    }
    for name in SPATIAL_REDUCERS
]


# --------------------------------------------------------------------------
# Evaluator


def evaluate(process_graph: Mapping[str, Any], limits: Limits) -> Any:  # noqa: C901
    """Evaluate an openEO process graph and return its result node's value."""
    if not isinstance(process_graph, Mapping) or not process_graph:
        raise OpenEOError("ProcessGraphMissing", "the process graph is empty")
    result_ids = [k for k, n in process_graph.items() if n.get("result")]
    if len(result_ids) != 1:
        raise OpenEOError(
            "ProcessGraphInvalid", "the process graph needs exactly one result node"
        )

    implementations: dict[str, Callable[..., Any]] = {
        "load_url": load_url,
        "filter_temporal": filter_temporal,
        "aggregate_temporal_period": aggregate_temporal_period,
        "aggregate_spatial": lambda **kw: aggregate_spatial(**kw, _limits=limits),
        "save_result": save_result,
    }
    signatures: dict[str, Callable[..., Any]] = {
        "load_url": load_url,
        "filter_temporal": filter_temporal,
        "aggregate_temporal_period": aggregate_temporal_period,
        "aggregate_spatial": aggregate_spatial,
        "save_result": save_result,
    }
    values: dict[str, Any] = {}

    def resolve(value: Any, stack: tuple[str, ...]) -> Any:
        if isinstance(value, dict):
            if "from_node" in value:
                return run(value["from_node"], stack)
            if "process_graph" in value:
                return value  # a callback; the process interprets it
            if "from_parameter" in value:
                raise OpenEOError(
                    "ProcessParameterInvalid",
                    f"parameter {value['from_parameter']!r} is not defined "
                    "(user-defined process parameters are not supported)",
                )
            return {k: resolve(v, stack) for k, v in value.items()}
        if isinstance(value, list):
            return [resolve(v, stack) for v in value]
        return value

    def run(node_id: str, stack: tuple[str, ...] = ()) -> Any:
        if node_id in values:
            return values[node_id]
        if node_id in stack:
            raise OpenEOError("ProcessGraphInvalid", f"cycle at node {node_id!r}")
        node = process_graph.get(node_id)
        if node is None:
            raise OpenEOError("ProcessGraphInvalid", f"unknown node {node_id!r}")
        process_id = node.get("process_id")
        impl = implementations.get(process_id)
        if impl is None:
            raise OpenEOError(
                "ProcessUnsupported",
                f"process {process_id!r} is not supported; supported: "
                f"{', '.join(implementations)}",
            )
        arguments = node.get("arguments") or {}
        known = {
            p
            for p in inspect.signature(signatures[process_id]).parameters
            if not p.startswith("_")
        }
        if unknown := set(arguments) - known:
            raise OpenEOError(
                "ProcessArgumentUnsupported",
                f"{process_id}: unsupported arguments {', '.join(sorted(unknown))}",
            )
        kwargs = {k: resolve(v, stack + (node_id,)) for k, v in arguments.items()}
        try:
            values[node_id] = impl(**kwargs)
        except TypeError as e:
            raise OpenEOError("ProcessParameterMissing", f"{process_id}: {e}") from e
        return values[node_id]

    result = run(result_ids[0])
    return to_geojson(result) if isinstance(result, VectorCube) else result


# --------------------------------------------------------------------------
# HTTP


def create_openeo_router(limits: Limits) -> APIRouter:
    """Create the ``/openeo`` router (mount it with prefix="/openeo")."""
    router = APIRouter()

    @router.get("/", operation_id="openeo.capabilities")
    def capabilities(request: Request):
        """openEO capabilities."""
        return {
            "api_version": API_VERSION,
            "backend_version": __version__,
            "stac_version": "1.0.0",
            "type": "Catalog",
            "id": "titiler-multidim-openeo",
            "title": "titiler-multidim openEO",
            "description": (
                "Synchronous zonal time series over multidimensional "
                "datasets (pared-down openEO). Load data with load_url."
            ),
            "production": False,
            "endpoints": [
                {"path": "/", "methods": ["GET"]},
                {"path": "/collections", "methods": ["GET"]},
                {"path": "/processes", "methods": ["GET"]},
                {"path": "/file_formats", "methods": ["GET"]},
                {"path": "/result", "methods": ["POST"]},
            ],
            "links": [
                {
                    "rel": "self",
                    "href": str(request.url),
                    "type": "application/json",
                }
            ],
        }

    @router.get("/collections")
    def collections():
        """No catalog: datasets are addressed by URL with load_url."""
        return {"collections": [], "links": []}

    @router.get("/processes")
    def processes():
        """Supported processes."""
        return {"processes": PROCESS_SPECS, "links": []}

    @router.get("/file_formats")
    def file_formats():
        """Supported input and output formats."""
        return {
            "input": {
                name: {"gis_data_types": ["raster"], "parameters": {}}
                for name in ("Zarr", "NetCDF", "icechunk")
            },
            "output": {
                name: {"gis_data_types": ["vector"], "parameters": {}}
                for name in ("JSON", "GeoJSON")
            },
        }

    @router.post("/result", operation_id="openeo.result")
    def result(body: dict = Body(...)):
        """Process a graph synchronously and return the result."""
        process = body.get("process", body)
        try:
            return evaluate(process.get("process_graph"), limits)
        except OpenEOError as err:
            return err.response()
        except TimeseriesError as err:
            return OpenEOError(err.openeo_code, str(err), err.status_code).response()

    return router


__all__ = ["create_openeo_router", "evaluate", "OpenEOError"]
