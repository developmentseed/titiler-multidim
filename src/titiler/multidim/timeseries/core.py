"""Zonal time series core.

One function, `zonal_timeseries`, computes area-based statistics for every
selected time step of a (time, y, x) variable. Front ends (``POST
/timeseries/statistics``) only translate their request into these
arguments and the result into their response format.

The computation is plain xarray on Dask arrays whose chunks are the store's
own chunks (`XarrayReader(storage_chunks=True)`):

* Each geometry is reprojected once to the grid's CRS and masked with
  rioxarray on the native grid: ``clip_box`` (lazy) narrows to the
  geometry's bounds, then ``clip`` rasterizes the geometry onto a 2D
  template of that window and crops to the cells it covers. Data is never
  reprojected or resampled, and no full-grid mask is ever built.
* Per time step, each geometry reduces to sufficient statistics (weighted
  sums, min, max, valid counts). All geometries are computed in one
  ``dask.compute``, so a storage chunk shared by several geometries is
  fetched once.
* Before anything is computed, the storage chunks the request touches are
  counted, and requests over ``max_read_bytes`` are rejected without
  reading data. Concurrency is reduced until the chunks being processed at
  once fit ``max_memory_bytes``; a store whose single chunk does not fit is
  rejected.
* Time selection and temporal aggregation are part of the same lazy graph:
  steps are selected by label on the time coordinate (no data read), and
  day/month/year pooling groups the sufficient statistics by period label,
  so a monthly mean is the exact pooled mean over all valid pixels in the
  month, not a mean of daily means. Everything is computed in one
  ``dask.compute``.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import math
import time
import warnings
from dataclasses import dataclass
from typing import Any, Iterator, Literal, Mapping, Sequence

import dask
import numpy as np
import xarray as xr
from dask.callbacks import Callback
from rasterio.crs import CRS
from rasterio.features import bounds as geometry_bounds
from rasterio.warp import transform_geom
from rioxarray.exceptions import (
    MissingSpatialDimensionError,
    NoDataInBounds,
    OneDimensionalRaster,
)
from titiler.xarray.io import X_DIM_NAMES, Y_DIM_NAMES

from titiler.multidim.reader import WhereConditionError, XarrayReader, parse_where
from titiler.multidim.timeseries.errors import (
    TimeseriesBudgetExceeded,
    TimeseriesDeadlineExceeded,
    TimeseriesInputError,
)
from titiler.multidim.timeseries.timesel import (
    Period,
    TimeSelection,
    period_labels,
    resolve_time_positions,
    time_labels,
)

logger = logging.getLogger(__name__)

WGS84 = CRS.from_epsg(4326)
POLYGONAL = ("Polygon", "MultiPolygon")
# Peak memory of one task per byte of decoded storage chunk (float64
# promotion plus the weighted-sum temporaries). Measured at 7.3x on
# single-chunk float32 stores of 100 and 200 MiB; see the PR.
MEMORY_PER_CHUNK_BYTE = 8

Coverage = Literal["center", "touched", "none"]

STAT_NAMES = (
    "mean",
    "std",
    "sd",
    "min",
    "max",
    "valid_pixels",
    "masked_pixels",
    "valid_percent",
)


@dataclass(frozen=True)
class DatasetSpec:
    """Which variable of which dataset to read (the titiler-multidim reader options)."""

    url: str
    variable: str
    group: str | None = None
    decode_times: bool = True
    sel: Sequence[str] | None = None
    where: Sequence[str] = ()


@dataclass(frozen=True)
class ZonalOptions:
    """How pixels are assigned to a geometry and weighted.

    Attributes:
        all_touched: Use every cell the geometry touches, instead of cells
            whose center is inside it. Center mode falls back to touched
            per geometry when no cell center is inside (a polygon smaller
            than a grid cell); the result reports which was used.
        area_weighted: On geographic grids, weight cells by cos(latitude) so
            means are area means. No effect on projected grids.
    """

    all_touched: bool = False
    area_weighted: bool = True


@dataclass(frozen=True)
class Limits:
    """Per-request budgets. See `ApiSettings.timeseries_*`."""

    max_read_bytes: int
    max_memory_bytes: int
    max_time_steps: int
    max_features: int
    deadline_seconds: float | None
    workers: int = 4

    @classmethod
    def from_settings(cls, settings: Any) -> "Limits":
        """Build limits from `ApiSettings`."""
        return cls(
            max_read_bytes=settings.timeseries_max_read_bytes,
            max_memory_bytes=settings.timeseries_max_memory_bytes,
            max_time_steps=settings.timeseries_max_time_steps,
            max_features=settings.timeseries_max_features,
            deadline_seconds=settings.timeseries_deadline_seconds or None,
            workers=settings.timeseries_workers,
        )


@dataclass
class ReadPlan:
    """What a request will read, computed before reading anything."""

    time_steps: int
    chunks: int
    chunk_bytes: int
    chunk_shape: dict[str, int]
    contiguous: bool

    @property
    def bytes(self) -> int:
        """Estimated decompressed bytes of storage chunks fetched."""
        return self.chunks * self.chunk_bytes

    def summary(self) -> dict[str, Any]:
        """JSON-friendly description, used by dry runs and logs."""
        return {
            "time_steps": self.time_steps,
            "chunks": self.chunks,
            "estimated_bytes": self.bytes,
            "chunk_shape": self.chunk_shape,
            "contiguous_storage": self.contiguous,
        }


@dataclass
class ZoneResult:
    """Statistics for one geometry, one entry per output label."""

    coverage: Coverage
    stats: list[dict[str, float | int | None]]


@dataclass
class ZonalTimeseries:
    """Result of `zonal_timeseries`; front ends serialize this."""

    labels: list[str]
    zones: list[ZoneResult]
    plan: ReadPlan


@contextlib.contextmanager
def _timed(step: str, **context: Any) -> Iterator[None]:
    """Log how long `step` took, with optional context, at INFO."""
    t0 = time.perf_counter()
    try:
        yield
    finally:
        extra = "".join(f" {k}={v}" for k, v in context.items())
        logger.info("timeseries %s: %.3f s%s", step, time.perf_counter() - t0, extra)


def _spatial_dims(da: xr.DataArray) -> tuple[str, str]:
    """(y, x) dimension names, as rioxarray sees them."""
    return str(da.rio.y_dim), str(da.rio.x_dim)


# --------------------------------------------------------------------------
# Geometry masks


@dataclass
class _Zone:
    """One geometry on the grid: a window of `da` and the cells used in it."""

    coverage: Coverage
    rows: slice = slice(0, 0)
    cols: slice = slice(0, 0)
    mask: np.ndarray | None = None  # (rows, cols) bool


def _zone(
    geom: Mapping[str, Any], index: int, da: xr.DataArray, all_touched: bool
) -> _Zone:
    """Mask one EPSG:4326 geometry onto the grid of `da` (no data read)."""
    if geom.get("type") not in POLYGONAL:
        raise TimeseriesInputError(
            f"geometry #{index} is a {geom.get('type')}; zonal statistics "
            "need a Polygon or MultiPolygon"
        )
    # reproject once; clip_box and clip then work in the grid's CRS
    crs = da.rio.crs
    native = geom if crs == WGS84 else transform_geom(WGS84, crs, geom)
    try:
        window = da.rio.clip_box(*geometry_bounds(native), auto_expand=True)
    except (NoDataInBounds, OneDimensionalRaster):
        return _Zone("none")

    # rasterize onto one 2D slice of the window, never the full grid;
    # copy(data=...) keeps the y/x coords and the CRS and reads nothing
    template = window[0].copy(data=np.ones(window.shape[-2:], dtype="float32"))
    ydim, xdim = _spatial_dims(da)
    for touched in (True,) if all_touched else (False, True):
        try:
            # drop=True crops to the cells used, and raises if there are none
            clipped = template.rio.clip([native], all_touched=touched)
        except NoDataInBounds:
            continue
        # locate the cropped window in `da`
        r0 = da.get_index(ydim).get_loc(clipped[ydim].values[0])
        c0 = da.get_index(xdim).get_loc(clipped[xdim].values[0])
        return _Zone(
            coverage="touched" if touched else "center",
            rows=slice(r0, r0 + clipped.sizes[ydim]),
            cols=slice(c0, c0 + clipped.sizes[xdim]),
            mask=clipped.notnull().values,
        )
    return _Zone("none")


# --------------------------------------------------------------------------
# Read estimate


class _ChunkGrid:
    """Maps positions of the normalized (time, y, x) array to storage chunks.

    `get_variable` renames, transposes, sorts (0-360 longitudes) and applies
    `sel`, so positions in `da` are not storage positions. Each axis is
    mapped back through its coordinate values, once per request.
    """

    def __init__(self, ds: xr.Dataset, variable: str, da: xr.DataArray):
        src = ds[variable]
        encoding = src.encoding
        preferred = encoding.get("preferred_chunks") or {}
        sizes = encoding.get("chunks") or encoding.get("chunksizes")
        self.contiguous = not preferred and not sizes
        if self.contiguous:
            # no storage chunks: reads are the Dask chunks chunk_like_storage made
            shape = dict(zip(src.dims, src.data.chunksize))
        else:
            shape = {
                d: preferred.get(d) or (sizes[i] if sizes else 1)
                for i, d in enumerate(src.dims)
            }
        self.chunk_shape = {str(d): max(1, int(s)) for d, s in shape.items()}
        # a chunk is fetched whole, including dims fixed by `sel`
        itemsize = np.dtype(encoding.get("dtype", src.dtype)).itemsize
        self.chunk_bytes = math.prod(self.chunk_shape.values()) * itemsize
        # what one chunk occupies once decoded, for the memory limit
        self.decoded_chunk_bytes = math.prod(src.data.chunksize) * src.dtype.itemsize

        tdim = str(da.dims[0])
        ydim, xdim = _spatial_dims(da)
        y_src, x_src = _source_spatial_dims(src)
        self.ids = {
            dim: self._axis_ids(ds, da, dim, src_dim)
            for dim, src_dim in ((tdim, tdim), (ydim, y_src), (xdim, x_src))
        }
        self.ydim, self.xdim = ydim, xdim

    def _axis_ids(self, ds, da, dim: str, src_dim: str | None) -> np.ndarray:
        n = da.sizes[dim]
        if src_dim is None or src_dim not in ds.indexes:
            return np.arange(n) // self.chunk_shape.get(src_dim or "", 1)
        values = da[dim].values
        positions = ds.indexes[src_dim].get_indexer(values)
        if dim == da.rio.x_dim and (positions < 0).any():
            # get_variable shifted 0..360 longitudes to -180..180
            alt = ds.indexes[src_dim].get_indexer(
                np.where(values < 0, values + 360, values)
            )
            positions = np.where(positions < 0, alt, positions)
        if (positions < 0).any():
            logger.warning(
                "timeseries: cannot map %s to storage; assuming one chunk per element",
                dim,
            )
            return np.arange(n)
        return positions // self.chunk_shape[src_dim]

    def chunks_touched(
        self, tdim: str, t_positions: np.ndarray, zones: list[_Zone]
    ) -> int:
        """Distinct storage chunks; chunks shared by geometries are fetched once."""
        spatial: set[tuple[int, int]] = set()
        for z in zones:
            if z.coverage != "none":
                ys = np.unique(self.ids[self.ydim][z.rows])
                xs = np.unique(self.ids[self.xdim][z.cols])
                spatial.update(itertools.product(ys.tolist(), xs.tolist()))
        return np.unique(self.ids[tdim][t_positions]).size * len(spatial)


def _source_spatial_dims(src: xr.DataArray) -> tuple[str | None, str | None]:
    """(y, x) dims of the stored variable, before `get_variable` renames them.

    rioxarray finds x/y, longitude/latitude and CF-attributed coordinates,
    but not plain lat/lon, so titiler's name lists are the fallback.
    """
    try:
        return str(src.rio.y_dim), str(src.rio.x_dim)
    except MissingSpatialDimensionError:
        return (
            next((n for n in Y_DIM_NAMES if n in src.dims), None),
            next((n for n in X_DIM_NAMES if n in src.dims), None),
        )


# --------------------------------------------------------------------------
# Statistics


def _sufficient_stats(
    da: xr.DataArray, zone: _Zone, tsel: Any, area_weighted: bool
) -> xr.Dataset:
    """Lazy per-time-step sums, extremes and counts for one geometry."""
    assert zone.mask is not None
    tdim = da.dims[0]
    spatial = _spatial_dims(da)
    ydim, xdim = spatial
    window = da.isel({tdim: tsel, ydim: zone.rows, xdim: zone.cols})
    data = window.where(xr.DataArray(zone.mask, dims=spatial))
    nodata = da.rio.nodata
    if nodata is not None and not np.isnan(nodata):
        data = data.where(data != nodata)

    if area_weighted and da.rio.crs.is_geographic:
        weights = np.cos(np.deg2rad(window[ydim].astype("float64")))
    else:
        weights = xr.ones_like(window[ydim], dtype="float64")
    valid = data.notnull()
    w = weights.where(valid)
    return xr.Dataset(
        {
            "w": w.sum(spatial),
            "w2": (w * w).sum(spatial),
            "s1": (data * weights).sum(spatial),
            "s2": (data * data * weights).sum(spatial),
            "min": data.min(spatial),
            "max": data.max(spatial),
            "valid": valid.sum(spatial),
        }
    )


def _final_stats(
    stats: xr.Dataset, labels: xr.DataArray | None, total_cells: int
) -> xr.Dataset:
    """Lazy final statistics, pooled by period label when `labels` is given."""
    steps: int | xr.DataArray
    if labels is None:
        sums, steps = stats, 1
        vmin, vmax = stats["min"], stats["max"]
    else:
        grouped = stats.groupby(labels)
        sums = grouped.sum()
        steps = grouped.count()["valid"]  # time steps per period
        vmin, vmax = grouped.min()["min"], grouped.max()["max"]

    w, valid = sums["w"], sums["valid"]
    has_data = (valid > 0) & (w > 0)
    mean = (sums["s1"] / w).where(has_data)
    var = (sums["s2"] / w - mean**2).clip(min=0)
    denom = w**2 - sums["w2"]  # reliability-weights correction for `sd`
    total = total_cells * steps
    return xr.Dataset(
        {
            "mean": mean,
            "std": np.sqrt(var),  # population, like numpy and rio-tiler
            "sd": np.sqrt(var * w**2 / denom.where(denom > 0)),
            "min": vmin.where(has_data),
            "max": vmax.where(has_data),
            "valid_pixels": valid,
            "masked_pixels": total - valid,
            "valid_percent": (100 * valid / total).round(2),
        }
    )


def _rows(columns: Mapping[str, Any]) -> list[dict[str, float | int | None]]:
    """Computed statistics (name -> values per label) as dicts, NaN as None."""
    values = {k: np.asarray(columns[k]) for k in STAT_NAMES}
    rows = []
    for i in range(values["mean"].size):
        row: dict[str, float | int | None] = {}
        for k, column in values.items():
            v = column[i].item()
            if k in ("valid_pixels", "masked_pixels"):
                row[k] = int(v)
            else:
                row[k] = None if isinstance(v, float) and math.isnan(v) else float(v)
        rows.append(row)
    return rows


class _Deadline(Callback):
    """Abort a Dask computation, between tasks, once the deadline passes."""

    def __init__(self, deadline: float, seconds: float):
        super().__init__()
        self.deadline, self.seconds, self.done = deadline, seconds, 0

    def _pretask(self, key, dsk, state):
        if time.monotonic() > self.deadline:
            raise TimeseriesDeadlineExceeded(
                f"stopped after {self.done} tasks ({self.seconds:.0f} s limit); "
                "use a shorter time range or a smaller area"
            )

    def _posttask(self, key, result, dsk, state, id):
        self.done += 1


# --------------------------------------------------------------------------
# Entry point


def _open(
    spec: DatasetSpec, limits: Limits, reader_cls: type[XarrayReader]
) -> XarrayReader:
    try:
        # contiguous variables get Dask "auto" chunks small enough that every
        # worker can hold one
        chunk_size = limits.max_memory_bytes // (MEMORY_PER_CHUNK_BYTE * limits.workers)
        with dask.config.set({"array.chunk-size": max(chunk_size, 1)}):
            return reader_cls(
                spec.url,
                variable=spec.variable,
                group=spec.group,
                decode_times=spec.decode_times,
                sel=list(spec.sel) if spec.sel else None,
                where=list(spec.where),
                storage_chunks=True,
            )
    except (KeyError, AssertionError, ValueError, WhereConditionError) as e:
        raise TimeseriesInputError(f"cannot read {spec.variable!r}: {e}") from e


def zonal_timeseries(  # noqa: C901
    dataset: DatasetSpec,
    geometries: Sequence[Mapping[str, Any]],
    time_selection: TimeSelection,
    *,
    limits: Limits,
    period: Period | None = None,
    options: ZonalOptions = ZonalOptions(),
    dry_run: bool = False,
    reader_cls: type[XarrayReader] = XarrayReader,
) -> ZonalTimeseries:
    """Compute zonal statistics for every selected time step.

    Args:
        dataset: Dataset and variable to read. After `sel`, the variable must
            have exactly one non-spatial dimension, which is treated as time.
        geometries: GeoJSON Polygon/MultiPolygon geometries in EPSG:4326.
        time_selection: Which time steps to read.
        limits: Budgets; a request over budget raises before any data is read.
        period: Optional calendar aggregation (day, month, year).
        options: Pixel assignment and weighting.
        dry_run: Return the read plan without reading data (and without
            enforcing the read budget).
        reader_cls: Reader used to open the dataset; the app's XarrayReader,
            so URL handling, icechunk and `where=` match the tile endpoints.

    Raises:
        TimeseriesInputError, TimeseriesBudgetExceeded,
        TimeseriesDeadlineExceeded.
    """
    started = time.monotonic()
    logger.info(
        "timeseries start: url=%s variable=%s geometries=%d period=%s dry_run=%s",
        dataset.url,
        dataset.variable,
        len(geometries),
        period,
        dry_run,
    )
    if not geometries:
        raise TimeseriesInputError("at least one geometry is required")
    if len(geometries) > limits.max_features:
        raise TimeseriesBudgetExceeded(
            f"{len(geometries)} geometries requested; the limit is {limits.max_features}"
        )

    with _timed("open dataset", url=dataset.url, variable=dataset.variable):
        reader = _open(dataset, limits, reader_cls)
    with reader:
        da = reader.input
        if da.ndim != 3:
            raise TimeseriesInputError(
                f"{dataset.variable!r} has dimensions {tuple(da.dims)} after "
                "selection; a time series needs exactly one non-spatial "
                "dimension (use sel= to fix the others, not the time dimension)"
            )
        tdim = str(da.dims[0])

        with _timed("resolve time selection"):
            t_positions = resolve_time_positions(da[tdim], time_selection)
        if t_positions.size == 0:
            raise TimeseriesInputError("the time selection matches no time steps")
        if t_positions.size > limits.max_time_steps:
            raise TimeseriesBudgetExceeded(
                f"{t_positions.size:,} time steps selected; the limit is "
                f"{limits.max_time_steps:,}"
            )
        with _timed("time labels", steps=t_positions.size, period=period):
            t_coord = da[tdim][t_positions]
            group_labels: xr.DataArray | None = None
            if period:
                group_labels = period_labels(t_coord, period)
                labels = np.unique(group_labels.values).tolist()  # groupby's order
            else:
                labels = time_labels(t_coord.values)

        with _timed("rasterize geometries", geometries=len(geometries)):
            zones = [
                _zone(g, i, da, options.all_touched) for i, g in enumerate(geometries)
            ]
        if all(z.coverage == "none" for z in zones):
            raise TimeseriesInputError("no geometry intersects the dataset")

        with _timed("read plan"):
            grid = _ChunkGrid(reader.ds, dataset.variable, da)
            where_vars = {c.variable for c in parse_where(dataset.where)} - {
                dataset.variable
            }
            plan = ReadPlan(
                time_steps=int(t_positions.size),
                # `where=` reads each condition variable's chunks too
                chunks=grid.chunks_touched(tdim, t_positions, zones)
                * (1 + len(where_vars)),
                chunk_bytes=grid.chunk_bytes,
                chunk_shape=grid.chunk_shape,
                contiguous=grid.contiguous,
            )
        logger.info("timeseries plan: %s", plan.summary())
        if dry_run:
            return ZonalTimeseries(labels=labels, zones=[], plan=plan)

        # as many concurrent chunks as fit in the memory budget
        task_bytes = grid.decoded_chunk_bytes * MEMORY_PER_CHUNK_BYTE
        workers = min(limits.workers, limits.max_memory_bytes // task_bytes)
        if workers < 1:
            raise TimeseriesBudgetExceeded(
                f"this dataset's storage chunks are {_human(grid.decoded_chunk_bytes)} "
                f"each (shape {grid.chunk_shape}); processing one needs about "
                f"{_human(task_bytes)}, more than the "
                f"{_human(limits.max_memory_bytes)} memory limit"
            )
        if plan.bytes > limits.max_read_bytes:
            raise TimeseriesBudgetExceeded(
                f"this request would read about {_human(plan.bytes)} "
                f"({plan.chunks:,} storage chunks of shape {grid.chunk_shape}); "
                f"the limit is {_human(limits.max_read_bytes)}. Use a shorter "
                "time range or a smaller area. Datasets chunked with few time "
                "steps per chunk are expensive to read as long time series."
            )

        contiguous_t = t_positions[-1] - t_positions[0] + 1 == t_positions.size
        tsel = (
            slice(int(t_positions[0]), int(t_positions[-1]) + 1)
            if contiguous_t
            else t_positions
        )
        active = [z for z in zones if z.coverage != "none"]
        with _timed("build graph", zones=len(active)):
            lazy = [
                _final_stats(
                    _sufficient_stats(da, z, tsel, options.area_weighted),
                    group_labels,
                    int(z.mask.sum()),  # type: ignore[union-attr]
                )
                for z in active
            ]
            arrays = [final[k] for final in lazy for k in STAT_NAMES]

        deadline = (
            _Deadline(started + limits.deadline_seconds, limits.deadline_seconds)
            if limits.deadline_seconds
            else contextlib.nullcontext()
        )
        with (
            _timed(
                "compute",
                workers=workers,
                chunks=plan.chunks,
                estimated=_human(plan.bytes),
            ),
            deadline,
            dask.config.set(scheduler="threads", num_workers=workers),
            warnings.catch_warnings(),
        ):
            # all-NaN steps are expected (gaps); _finalize handles them
            warnings.filterwarnings("ignore", "All-NaN", RuntimeWarning)
            # Each statistic is passed as its own DataArray: computing whole
            # Datasets in one call fails Dask's graph optimization
            # ("Missing dependency ... where-...") with dask 2026.8.0 and
            # xarray 2026.9.0. One call still merges all graphs, so a storage
            # chunk shared by several geometries is fetched once.
            flat = dask.compute(*arrays)
            n = len(STAT_NAMES)
            computed = iter(
                dict(zip(STAT_NAMES, flat[i : i + n])) for i in range(0, len(flat), n)
            )

    with _timed("collect results", labels=len(labels)):
        results = []
        for zone in zones:
            if zone.coverage == "none":
                empty = dict.fromkeys(STAT_NAMES)
                empty.update(valid_pixels=0, masked_pixels=0, valid_percent=0.0)
                results.append(ZoneResult("none", [dict(empty) for _ in labels]))
            else:
                results.append(ZoneResult(zone.coverage, _rows(next(computed))))

    logger.info(
        "timeseries done: %s in %.2f s", _human(plan.bytes), time.monotonic() - started
    )
    return ZonalTimeseries(labels=labels, zones=results, plan=plan)


def _human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def geometries_from_geojson(obj: Mapping[str, Any]) -> tuple[list[dict], list[dict]]:
    """Split a GeoJSON Geometry/Feature/FeatureCollection into geometries and features."""
    kind = obj.get("type")
    if kind == "FeatureCollection":
        feats = list(obj.get("features") or [])
    elif kind == "Feature":
        feats = [obj]
    elif kind in POLYGONAL:
        feats = [{"type": "Feature", "geometry": obj, "properties": {}}]
    else:
        raise TimeseriesInputError(
            f"expected a GeoJSON Polygon, MultiPolygon, Feature or "
            f"FeatureCollection, got {kind!r}"
        )
    geoms = []
    for i, f in enumerate(feats):
        g = f.get("geometry")
        if not g:
            raise TimeseriesInputError(f"feature #{i} has no geometry")
        geoms.append(dict(g))
    return geoms, feats
