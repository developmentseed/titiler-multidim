"""``POST /timeseries/statistics``: the titiler-cmr-style front end.

Translates query parameters and a GeoJSON body into a `zonal_timeseries`
call. The response nests statistics the way titiler-cmr does
(``properties.statistics[<time label>]["b1"]``), so clients written for
titiler-cmr's time series can read it unchanged.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Union

from attrs import define, field
from fastapi import Body, Depends, HTTPException, Query
from geojson_pydantic import Feature, FeatureCollection
from titiler.core.dependencies import DefaultDependency
from titiler.core.factory import FactoryExtension
from titiler.core.resources.responses import GeoJSONResponse, JSONResponse

from titiler.multidim.reader import api_settings
from titiler.multidim.timeseries.core import (
    DatasetSpec,
    Limits,
    ZonalOptions,
    ZonalTimeseries,
    geometries_from_geojson,
    zonal_timeseries,
)
from titiler.multidim.timeseries.errors import TimeseriesError
from titiler.multidim.timeseries.timesel import TimeSelection

logger = logging.getLogger(__name__)


@dataclass
class TimeseriesParams(DefaultDependency):
    """Time series query parameters (names follow the timeseries ADR)."""

    time_range: Annotated[
        str | None,
        Query(
            description=(
                "Time range `start/end`, `start/..` or `../end`; both ends "
                "inclusive. Defaults to every time step."
            ),
            examples=["2020-01-01/2020-12-31"],
        ),
    ] = None
    time_steps: Annotated[
        list[str] | None,
        Query(
            description=(
                "Specific time steps, each matched to the nearest available "
                "step. Cannot be combined with `time_range`."
            ),
        ),
    ] = None
    temporal_resolution: Annotated[
        Literal["day", "month", "year"] | None,
        Query(
            description=(
                "Aggregate time steps by calendar period. Statistics are "
                "pooled over all valid pixels in the period (a monthly mean "
                "is not a mean of daily means)."
            ),
        ),
    ] = None
    all_touched: Annotated[
        bool,
        Query(
            description=(
                "Use every cell the geometry touches instead of cells whose "
                "center is inside it. Geometries smaller than a cell fall "
                "back to this automatically."
            ),
        ),
    ] = False
    area_weighted: Annotated[
        bool,
        Query(
            description=(
                "On geographic grids, weight cells by cos(latitude) so means "
                "are area means."
            ),
        ),
    ] = True
    dry_run: Annotated[
        bool,
        Query(
            description=(
                "Return the read plan (time steps, chunks, estimated bytes) "
                "without reading data."
            ),
        ),
    ] = False


def to_http_exception(err: TimeseriesError) -> HTTPException:
    """Map a core error to the REST error format."""
    return HTTPException(status_code=err.status_code, detail=str(err))


def _band_stats(stats: dict[str, Any]) -> dict[str, Any]:
    # `count` mirrors rio-tiler's BandStatistics field of the same meaning
    out = dict(stats)
    out["count"] = stats["valid_pixels"]
    return out


def serialize(result: ZonalTimeseries, features: list[dict]) -> list[dict]:
    """Attach per-time statistics to each input feature."""
    out = []
    for feature, zone in zip(features, result.zones, strict=True):
        props = dict(feature.get("properties") or {})
        props["coverage"] = zone.coverage
        props["statistics"] = {
            label: {"b1": _band_stats(stats)}
            for label, stats in zip(result.labels, zone.stats, strict=True)
        }
        out.append({**feature, "properties": props})
    return out


@define
class MultidimTimeseriesExtension(FactoryExtension):
    """Register ``POST /timeseries/statistics`` on an Xarray factory."""

    limits: Limits = field(factory=lambda: Limits.from_settings(api_settings))

    def register(self, factory):
        """Register the route, reusing the factory's URL and reader dependencies."""

        @factory.router.post(
            "/timeseries/statistics",
            summary="Zonal statistics for every time step",
            response_class=GeoJSONResponse,
            responses={
                200: {
                    "content": {"application/geo+json": {}},
                    "description": (
                        "The input Feature(s) with `properties.statistics` "
                        "keyed by time step (or period)."
                    ),
                }
            },
            operation_id=f"{factory.operation_prefix}postTimeseriesStatistics",
            tags=["Timeseries"],
        )
        def timeseries_statistics(
            geojson: Annotated[
                Union[FeatureCollection, Feature],
                Body(description="GeoJSON Feature or FeatureCollection (EPSG:4326)."),
            ],
            src_path=Depends(factory.path_dependency),
            reader_params=Depends(factory.reader_dependency),
            params=Depends(TimeseriesParams),
        ):
            """Compute area-based statistics for each selected time step."""
            if len(src_path) != 1:
                raise HTTPException(
                    status_code=400,
                    detail="/timeseries/statistics takes exactly one url",
                )
            started = time.perf_counter()
            body = geojson.model_dump(mode="json", exclude_none=True)
            try:
                geometries, features = geometries_from_geojson(body)
                result = zonal_timeseries(
                    DatasetSpec(
                        url=src_path[0],
                        variable=reader_params.variable,
                        group=reader_params.group,
                        decode_times=(
                            True
                            if reader_params.decode_times is None
                            else reader_params.decode_times
                        ),
                        sel=reader_params.sel,
                        where=reader_params.where or (),
                    ),
                    geometries,
                    TimeSelection.from_interval(params.time_range, params.time_steps),
                    limits=self.limits,
                    period=params.temporal_resolution,
                    options=ZonalOptions(
                        all_touched=params.all_touched,
                        area_weighted=params.area_weighted,
                    ),
                    dry_run=params.dry_run,
                )
            except TimeseriesError as err:
                logger.info(
                    "timeseries request failed after %.3f s: %s",
                    time.perf_counter() - started,
                    err,
                )
                raise to_http_exception(err) from err

            if params.dry_run:
                return JSONResponse(
                    {
                        **result.plan.summary(),
                        "max_read_bytes": self.limits.max_read_bytes,
                        "within_budget": result.plan.bytes
                        <= self.limits.max_read_bytes,
                        "labels": len(result.labels),
                    }
                )

            serialize_start = time.perf_counter()
            out = serialize(result, features)
            response = (
                {**body, "features": out}
                if body["type"] == "FeatureCollection"
                else out[0]
            )
            now = time.perf_counter()
            logger.info(
                "timeseries serialize: %.3f s; request total: %.3f s",
                now - serialize_start,
                now - started,
            )
            return response
