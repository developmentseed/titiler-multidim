"""TiTiler Xarray mosaic factory."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps
from typing import Annotated, Any, Literal
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit

import jinja2
import numpy as np
from attrs import define, field
from fastapi import Depends, HTTPException, Path, Query
from fastapi.routing import APIRoute
from geojson_pydantic.features import Feature
from rio_tiler.constants import WGS84_CRS
from rio_tiler.models import Info
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.templating import Jinja2Templates
from titiler.core.dependencies import (
    BidxParams,
    CoordCRSParams,
    CRSParams,
    DefaultDependency,
)
from titiler.core.errors import BadRequestError
from titiler.core.models.mapbox import TileJSON
from titiler.core.factory import ColorMapFactory
from titiler.core.models.responses import ColorMapList, InfoGeoJSON, Point
from titiler.core.resources.enums import ImageType
from titiler.core.resources.responses import GeoJSONResponse, JSONResponse
from titiler.core.utils import bounds_to_geometry
from titiler.mosaic.factory import MOSAIC_THREADS, MosaicTilerFactory
from titiler.xarray.dependencies import (
    DatasetParams,
    PartFeatureParams,
    XarrayIOParams,
    XarrayParams,
)

from titiler.multidim.mosaic import XarrayMosaicBackend
from titiler.multidim.reader import XarrayReader, api_settings


def _normalize_url(url: str) -> str:
    """Lowercase scheme and host and end the path with "/" for prefix matching.

    The trailing "/" makes prefixes match whole path segments: "s3://b/a/"
    must not admit "s3://b/abc". "." and ".." segments raise ValueError rather
    than being resolved: S3 keeps them literally while HTTP servers resolve
    them, so no single resolution is safe. Bare (and relative) paths become
    absolute file:// urls, so "/data/x" and "file:///data/x" match alike.
    """
    parts = urlsplit(url)
    segments = unquote(parts.path).split("/")
    if "." in segments or ".." in segments:
        raise ValueError(f"'.' or '..' path segment in {url!r}")
    if not parts.scheme:
        parts = urlsplit(f"file://{os.path.abspath(url)}")
    return urlunsplit(
        parts._replace(
            scheme=parts.scheme.lower(),
            netloc=parts.netloc.lower(),
            path=parts.path.rstrip("/") + "/",
        )
    )


# a bad configured prefix raises here, failing startup instead of being dropped
_allowed_prefixes = tuple(_normalize_url(p) for p in api_settings.allowed_url_prefixes)


def _is_url_allowed(url: str) -> bool:
    """True if no prefixes are configured or url lies under one of them."""
    if not _allowed_prefixes:
        return True
    try:
        return _normalize_url(url).startswith(_allowed_prefixes)
    except ValueError:
        return False


@dataclass
class MultidimXarrayParams(XarrayParams):
    """XarrayParams plus cross-variable masking."""

    where: Annotated[
        list[str] | None,
        Query(
            description=(
                "Mask the selected variable by numeric conditions on any "
                "variable of the same dataset, `{variable}{op}{number}` "
                "with op one of ==, !=, <, <=, >, >= "
                "(e.g. `where=main_data_quality_flag==0`). Repeat the "
                "parameter to AND conditions. Pixels failing any condition "
                "render as nodata. URL-encode the value. In a URL, `+` means "
                "a space, so write `1e5` or `1e%2B5`, not `1e+5`."
            ),
        ),
    ] = None


def DatasetPathParams(
    url: list[str] = Query(
        min_length=1,
        max_length=20,
        description="One to twenty ordered Xarray dataset URLs.",
    ),
) -> list[str]:
    """Return the ordered Xarray source URLs."""
    for u in url:
        if not _is_url_allowed(u):
            raise HTTPException(
                status_code=400,
                detail=f"url not permitted: {u.split('?', maxsplit=1)[0]}",
            )
    return url


@define(kw_only=True)
class XarrayMosaicTilerFactory(MosaicTilerFactory):
    """Xarray Mosaic Tiler Factory"""

    backend: type[XarrayMosaicBackend] = XarrayMosaicBackend
    dataset_reader: type[XarrayReader] = XarrayReader
    path_dependency: Callable[..., list[str]] = DatasetPathParams
    reader_dependency: type[DefaultDependency] = MultidimXarrayParams
    layer_dependency: type[DefaultDependency] = BidxParams
    dataset_dependency: type[DefaultDependency] = DatasetParams
    img_part_dependency: type[DefaultDependency] = PartFeatureParams

    def register_routes(self) -> None:
        """Register the Xarray route surface, without MosaicJSON asset routes."""
        self.info()
        self.tilesets()
        self.tile()
        self.map_viewer()
        self.tilejson()
        self.point()
        self.part()
        self.statistics()
        self.variables()

    def info(self) -> None:
        """Register Xarray-shaped info endpoints."""

        @self.router.get(
            "/info",
            response_model=Info,
            response_model_exclude_none=True,
            response_class=JSONResponse,
            responses={200: {"description": "Return dataset's basic info."}},
            operation_id=f"{self.operation_prefix}getInfo",
        )
        def info_endpoint(
            src_path=Depends(self.path_dependency),
            reader_params=Depends(self.reader_dependency),
            show_times: Annotated[
                bool | None,
                Query(
                    description="Show info about the time dimension (only available for single URLs"
                ),
            ] = None,
        ):
            """Return native source info or aggregate mosaic info."""
            with self.backend(
                src_path,
                reader=self.dataset_reader,
                reader_options=reader_params.as_dict(),
            ) as src:
                info = src.info()
                if show_times and len(src_path) == 1:
                    source = src._readers[src_path[0]]
                    if "time" in source.input.dims:
                        info["count"] = len(source.input.time)
                        info["times"] = [str(t) for t in source.input.time.values]
            return info

        @self.router.get(
            "/info.geojson",
            response_model=InfoGeoJSON,
            response_model_exclude_none=True,
            response_class=GeoJSONResponse,
            responses={
                200: {
                    "content": {"application/geo+json": {}},
                    "description": "Return dataset's basic info as a GeoJSON feature.",
                }
            },
            operation_id=f"{self.operation_prefix}getInfoGeoJSON",
        )
        def info_geojson(
            src_path=Depends(self.path_dependency),
            reader_params=Depends(self.reader_dependency),
            crs=Depends(CRSParams),
        ):
            """Return native source info or aggregate mosaic info as GeoJSON."""
            with self.backend(
                src_path,
                reader=self.dataset_reader,
                reader_options=reader_params.as_dict(),
            ) as src:
                bounds = src.get_geographic_bounds(crs or WGS84_CRS)
                return Feature(
                    type="Feature",
                    bbox=bounds,
                    geometry=bounds_to_geometry(bounds),
                    properties=src.info(),
                )

    def tilejson(self) -> None:  # noqa: C901
        """Register a TileJSON endpoint with Xarray metadata."""

        @self.router.get(
            "/{tileMatrixSetId}/tilejson.json",
            response_model=TileJSON,
            responses={200: {"description": "Return a tilejson"}},
            response_model_exclude_none=True,
            operation_id=f"{self.operation_prefix}getTileJSON",
        )
        def tilejson(
            request: Request,
            tileMatrixSetId: Annotated[
                Literal[tuple(self.supported_tms.list())],  # type: ignore
                Path(description="Identifier selecting a supported TileMatrixSetId."),
            ],
            tilesize: Annotated[
                int | None,
                Query(gt=0, description="Tilesize in pixels. Default to 512."),
            ] = 512,
            tile_format: Annotated[
                ImageType | None,
                Query(description="Output image format."),
            ] = None,
            minzoom: Annotated[
                int | None, Query(description="Overwrite minzoom.")
            ] = None,
            maxzoom: Annotated[
                int | None, Query(description="Overwrite maxzoom.")
            ] = None,
            src_path=Depends(self.path_dependency),
            reader_params=Depends(self.reader_dependency),
        ):
            """Return a TileJSON document for the requested sources."""
            route_params: dict[str, Any] = {
                "z": "{z}",
                "x": "{x}",
                "y": "{y}",
                "tileMatrixSetId": tileMatrixSetId,
            }
            if tile_format:
                route_params["format"] = tile_format.value
            tiles_url = self.url_for(request, "tile", **route_params)
            qs = [
                (key, value)
                for key, value in request.query_params._list
                if key.lower()
                not in {"tilematrixsetid", "tile_format", "minzoom", "maxzoom"}
            ]
            if "tilesize" not in request.query_params:
                qs.append(("tilesize", str(tilesize)))
            tiles_url += f"?{urlencode(qs)}"

            tms = self.supported_tms.get(tileMatrixSetId)
            with self.backend(
                src_path,
                tms=tms,
                reader=self.dataset_reader,
                reader_options=reader_params.as_dict(),
            ) as src:
                info = src.info()
                return {
                    "bounds": src.get_geographic_bounds(tms.rasterio_geographic_crs),
                    "minzoom": minzoom if minzoom is not None else src.minzoom,
                    "maxzoom": maxzoom if maxzoom is not None else src.maxzoom,
                    "tiles": [tiles_url],
                    "raster_layers": self.get_renders(src),
                    "band_descriptions": info.get("band_descriptions"),
                    "data_type": info.get("dtype"),
                    "minmax": info.get("minmax"),
                }

    def point(self) -> None:
        """Register a strategy-composited Xarray point endpoint."""

        @self.router.get(
            "/point/{lon},{lat}",
            response_model=Point,
            response_class=JSONResponse,
            responses={200: {"description": "Return a value for a point"}},
            operation_id=f"{self.operation_prefix}getDataForPoint",
        )
        def point(
            lon: float,
            lat: float,
            src_path=Depends(self.path_dependency),
            reader_params=Depends(self.reader_dependency),
            coord_crs=Depends(CoordCRSParams),
            layer_params=Depends(self.layer_dependency),
            dataset_params=Depends(self.dataset_dependency),
            pixel_selection=Depends(self.pixel_selection_dependency),
        ):
            """Return one point response using the requested mosaic strategy."""
            with self.backend(
                src_path,
                reader=self.dataset_reader,
                reader_options=reader_params.as_dict(),
            ) as src:
                point_data, _ = src.point(
                    lon,
                    lat,
                    coord_crs=coord_crs or WGS84_CRS,
                    pixel_selection=pixel_selection,
                    threads=MOSAIC_THREADS,
                    **layer_params.as_dict(),
                    **dataset_params.as_dict(),
                )
            return {
                "coordinates": [lon, lat],
                "values": point_data.array.tolist(),
                "band_names": point_data.band_names,
                "band_descriptions": point_data.band_descriptions,
            }

    def statistics(self) -> None:
        """Register strategy-composited statistics without mosaic-only fields."""

        super().statistics()

        @self.router.get(
            "/histogram",
            response_class=JSONResponse,
            responses={200: {"description": "Return histogram for this data variable"}},
            response_model_exclude_none=True,
        )
        def histogram(
            src_path=Depends(self.path_dependency),
            reader_params=Depends(self.reader_dependency),
            pixel_selection=Depends(self.pixel_selection_dependency),
        ):
            """Return a native or strategy-composited ten-bucket histogram."""
            with self.backend(
                src_path,
                reader=self.dataset_reader,
                reader_options=reader_params.as_dict(),
            ) as src:
                # Antimeridian-crossing mosaics report wrapped bounds
                # (west > east), which part() cannot window; read each side
                # of the dateline separately and pool the unmasked values.
                west, south, east, north = src.bounds
                values = np.concatenate(
                    [
                        src.part(
                            (interval_west, south, interval_east, north),
                            pixel_selection=pixel_selection,
                            threads=MOSAIC_THREADS,
                        )[0].array.compressed()
                        for interval_west, interval_east in src._longitude_intervals(
                            west, east
                        )
                    ]
                )

            counts, edges = np.histogram(values, bins=10)

            return [
                {"bucket": edges[index : index + 2].tolist(), "value": count}
                for index, count in enumerate(counts.tolist())
            ]

    def variables(self) -> None:
        """Register the shared-variable endpoint."""

        @self.router.get(
            "/variables",
            response_class=JSONResponse,
            responses={200: {"description": "Return dataset variables."}},
        )
        def get_variables(
            src_path=Depends(self.path_dependency),
            io_params=Depends(XarrayIOParams),
        ) -> list[str]:
            """Return variables shared by every requested source."""
            variables = [
                self.dataset_reader.list_variables(
                    src_path=path,
                    group=io_params.group,
                    decode_times=io_params.decode_times,
                )
                for path in src_path
            ]
            if any(set(current) != set(variables[0]) for current in variables[1:]):
                raise BadRequestError(
                    "Requested Xarray sources have different variables."
                )
            return variables[0]

    def map_viewer(self) -> None:
        """Register /map.html and redirect legacy /map URLs."""

        @self.router.get("/{tileMatrixSetId}/map", include_in_schema=False)
        def map_redirect(request: Request, tileMatrixSetId: str):
            """Redirect legacy map URLs."""
            url = f"{request.url.path}.html"
            if request.url.query:
                url += f"?{request.url.query}"
            return RedirectResponse(url)

        @self.router.get("/{tileMatrixSetId}/map.html", response_class=HTMLResponse)
        def map_viewer(
            request: Request,
            tileMatrixSetId: Annotated[
                Literal[tuple(self.supported_tms.list())],  # type: ignore
                "Identifier selecting one of the supported TileMatrixSetIds",
            ],
            url: Annotated[
                list[str] | None,
                Query(description="Ordered Xarray dataset URLs"),
            ] = None,
            variable: Annotated[
                str | None, Query(description="Xarray Variable")
            ] = None,
            group: Annotated[
                str | None,
                Query(description="Select a specific zarr group."),
            ] = None,
            decode_times: Annotated[
                bool,
                Query(description="Whether to decode times"),
            ] = True,
            sel: Annotated[
                list[str] | None,
                Query(description="Xarray indexing using `{dimension}={value}`."),
            ] = None,
            tile_format: Annotated[
                ImageType | None,
                Query(description="Default output image format."),
            ] = None,
            tilesize: Annotated[
                int, Query(gt=0, description="Tilesize in pixels.")
            ] = 256,
            minzoom: Annotated[
                int | None, Query(description="Overwrite minzoom.")
            ] = None,
            maxzoom: Annotated[
                int | None, Query(description="Overwrite maxzoom.")
            ] = None,
            post_process=Depends(self.process_dependency),
            colormap=Depends(self.colormap_dependency),
            render_params=Depends(self.render_dependency),
            dataset_params=Depends(self.dataset_dependency),
        ):
            """Return the existing map viewer or form."""
            titiler_templates = Jinja2Templates(
                env=jinja2.Environment(
                    loader=jinja2.ChoiceLoader([jinja2.PackageLoader("titiler.core")])
                )
            )
            local_templates = Jinja2Templates(
                env=jinja2.Environment(
                    loader=jinja2.ChoiceLoader([jinja2.PackageLoader(__package__, ".")])
                )
            )
            if url:
                tilejson_url = self.url_for(
                    request, "tilejson", tileMatrixSetId=tileMatrixSetId
                )
                query = list(request.query_params._list)
                if "tilesize" not in request.query_params:
                    query.append(("tilesize", tilesize))
                tilejson_url += f"?{urlencode(query)}"

                point_url = self.url_for(request, "point", lon="{lon}", lat="{lat}")
                point_query = [
                    (key, value)
                    for key, value in request.query_params._list
                    if key.lower()
                    not in {
                        "tilesize",
                        "tile_format",
                        "minzoom",
                        "maxzoom",
                        "buffer",
                        "padding",
                        "colormap",
                        "colormap_name",
                    }
                ]
                point_url += f"?{urlencode(point_query)}"
                tms = self.supported_tms.get(tileMatrixSetId)
                return titiler_templates.TemplateResponse(
                    request,
                    name="map.html",
                    context={
                        "request": request,
                        "tilejson_endpoint": tilejson_url,
                        "point_endpoint": point_url,
                        "tms": tms,
                        "resolutions": [matrix.cellSize for matrix in tms],
                    },
                    media_type="text/html",
                )
            return local_templates.TemplateResponse(
                request,
                name="map-form.html",
                context={"request": request},
                media_type="text/html",
            )


@define(kw_only=True)
class TitledColorMapFactory(ColorMapFactory):
    """ColorMapFactory whose ``/colorMaps`` list gives each colormap's ``title``.

    titiler's ``ColorMapRef`` model has an optional ``title``, but the stock
    factory never fills it. Colormap ids stay URL-safe (they are path and query
    parameters); ``title`` is the human-readable name for display, e.g. in a
    client's colormap picker. Colormaps missing from ``titles`` get none.
    """

    titles: dict[str, str] = field(factory=dict)

    def register_routes(self):
        """Register the stock routes, then wrap the list route to add titles."""
        super().register_routes()

        index, route = next(
            (i, r)
            for i, r in enumerate(self.router.routes)
            if isinstance(r, APIRoute) and r.name == "available_colormaps"
        )
        stock_endpoint = route.endpoint

        @wraps(stock_endpoint)
        def available_colormaps(*args, **kwargs):
            response = stock_endpoint(*args, **kwargs)
            if isinstance(response, ColorMapList):
                for colormap in response.colormaps:
                    colormap.title = self.titles.get(colormap.id)
            return response

        # A route's handler is built from its endpoint when the route is
        # created, so replace the route rather than its endpoint.
        self.router.routes.pop(index)
        self.router.add_api_route(
            route.path,
            available_colormaps,
            methods=list(route.methods),
            name=route.name,
            response_model=route.response_model,
            response_model_exclude_none=route.response_model_exclude_none,
            summary=route.summary,
            operation_id=route.operation_id,
            responses=route.responses,
        )
        self.router.routes.insert(index, self.router.routes.pop())
