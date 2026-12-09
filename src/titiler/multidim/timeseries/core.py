"""Zonal time series core.

One function, `zonal_timeseries`, computes area-based statistics for every
selected time step of a (time, y, x) variable. Front ends (``POST
/timeseries/statistics``) only translate their request into these
arguments and the result into their response format.

The computation is plain numpy over windows read through the same lazy
`XarrayReader` the tile endpoints use (so `where=` masking is the tiles'
`_MaskedArray`):

* Each geometry is reprojected once to the grid's CRS and rasterized with
  rasterio onto the window of cells its bounds overlap, then cropped to the
  cells it covers. Data is never reprojected or resampled, and no full-grid
  mask is ever built.
* Geometries whose storage chunks overlap are grouped, and each group's
  bounding window is read once per block of time steps, so a storage chunk
  shared by several geometries is fetched once. One windowed read lets
  Zarr/Icechunk fetch all of its chunks concurrently.
* Before anything is read, the storage chunks the request touches are
  counted, and requests over ``max_read_bytes`` are rejected. Time steps
  are read in blocks aligned to the storage time chunks (so no chunk is
  fetched twice), sized to fit ``max_memory_bytes``; the next block is
  read while the current one is reduced. The deadline is checked between
  blocks.
* Per time step, each geometry reduces to sufficient statistics (weighted
  sums, min, max, valid counts). Day/month/year pooling sums those by
  period label, so a monthly mean is the exact pooled mean over all valid
  pixels in the month, not a mean of daily means.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Iterator, Literal, Mapping, Sequence

import numpy as np
import xarray as xr
from rasterio.crs import CRS
from rasterio.features import bounds as geometry_bounds
from rasterio.features import geometry_mask
from rasterio.warp import transform_geom
from rasterio.windows import Window
from rasterio.windows import transform as window_transform
from rioxarray.exceptions import MissingSpatialDimensionError, OneDimensionalRaster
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
# Estimated peak memory per window cell per time step: the block being
# reduced and the one being prefetched (up to 8 bytes each, as read), the
# float64 copy of a geometry's window and the reduction temporaries.
# An estimate, not a measurement; Zarr's transient decoded chunks are extra.
MEMORY_PER_CELL = 48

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
_SUMS = ("w", "w2", "s1", "s2", "valid")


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

    @classmethod
    def from_settings(cls, settings: Any) -> "Limits":
        """Build limits from `ApiSettings`."""
        return cls(
            max_read_bytes=settings.timeseries_max_read_bytes,
            max_memory_bytes=settings.timeseries_max_memory_bytes,
            max_time_steps=settings.timeseries_max_time_steps,
            max_features=settings.timeseries_max_features,
            deadline_seconds=settings.timeseries_deadline_seconds or None,
        )


@dataclass
class ReadPlan:
    """What a request will read, computed before reading anything."""

    time_steps: int
    chunks: int
    chunk_bytes: int
    chunk_shape: dict[str, int]
    contiguous: bool
    blocks: int = 0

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
            "blocks": self.blocks,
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
    weights: np.ndarray | None = None  # (rows,) per-row cell weight


def _overlap(coords: np.ndarray, half: float, lo: float, hi: float) -> slice | None:
    """Cells (by center coordinate) whose extent overlaps [lo, hi]."""
    idx = np.flatnonzero((coords + half >= lo) & (coords - half <= hi))
    return slice(int(idx[0]), int(idx[-1]) + 1) if idx.size else None


def _zone(
    geom: Mapping[str, Any],
    index: int,
    da: xr.DataArray,
    all_touched: bool,
    area_weighted: bool,
) -> _Zone:
    """Mask one EPSG:4326 geometry onto the grid of `da` (no data read)."""
    if geom.get("type") not in POLYGONAL:
        raise TimeseriesInputError(
            f"geometry #{index} is a {geom.get('type')}; zonal statistics "
            "need a Polygon or MultiPolygon"
        )
    # reproject the geometry once, never the data
    crs = da.rio.crs
    native = geom if crs == WGS84 else transform_geom(WGS84, crs, geom)
    ydim, xdim = _spatial_dims(da)
    try:
        xres, yres = da.rio.resolution()
        transform = da.rio.transform()
    except OneDimensionalRaster:
        return _Zone("none")
    minx, miny, maxx, maxy = geometry_bounds(native)
    rows = _overlap(da[ydim].values, abs(yres) / 2, miny, maxy)
    cols = _overlap(da[xdim].values, abs(xres) / 2, minx, maxx)
    if rows is None or cols is None:
        return _Zone("none")

    # rasterize onto the window around the geometry, never the full grid
    window = Window(
        cols.start, rows.start, cols.stop - cols.start, rows.stop - rows.start
    )
    shape = (window.height, window.width)
    for touched in (True,) if all_touched else (False, True):
        mask = geometry_mask(
            [native],
            out_shape=shape,
            transform=window_transform(window, transform),
            all_touched=touched,
            invert=True,
        )
        if not mask.any():
            continue
        # crop to the cells used
        r = np.flatnonzero(mask.any(axis=1))
        c = np.flatnonzero(mask.any(axis=0))
        r0, r1 = rows.start + r[0], rows.start + r[-1] + 1
        lat = da[ydim].values[r0:r1].astype("float64")
        weights = (
            np.cos(np.deg2rad(lat))
            if area_weighted and crs.is_geographic
            else np.ones_like(lat)
        )
        return _Zone(
            coverage="touched" if touched else "center",
            rows=slice(int(r0), int(r1)),
            cols=slice(int(cols.start + c[0]), int(cols.start + c[-1] + 1)),
            mask=mask[r[0] : r[-1] + 1, c[0] : c[-1] + 1],
            weights=weights,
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
        # contiguous storage reads exactly the requested hyperslab: count
        # single elements
        self.contiguous = not preferred and not sizes
        shape = {
            d: 1 if self.contiguous else preferred.get(d) or (sizes[i] if sizes else 1)
            for i, d in enumerate(src.dims)
        }
        self.chunk_shape = {str(d): max(1, int(s)) for d, s in shape.items()}
        # a chunk is fetched whole, including dims fixed by `sel`
        itemsize = np.dtype(encoding.get("dtype", src.dtype)).itemsize
        self.chunk_bytes = math.prod(self.chunk_shape.values()) * itemsize

        self.tdim = str(da.dims[0])
        self.ydim, self.xdim = _spatial_dims(da)
        y_src, x_src = _source_spatial_dims(src)
        self.ids = {
            dim: self._axis_ids(ds, da, dim, src_dim)
            for dim, src_dim in (
                (self.tdim, self.tdim),
                (self.ydim, y_src),
                (self.xdim, x_src),
            )
        }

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

    def spatial_chunks(self, rows: slice, cols: slice) -> set[tuple[int, int]]:
        """Storage chunk (y, x) ids under a window of `da`."""
        ys = np.unique(self.ids[self.ydim][rows]).tolist()
        xs = np.unique(self.ids[self.xdim][cols]).tolist()
        return set(itertools.product(ys, xs))

    def time_chunks(self, t_positions: np.ndarray) -> np.ndarray:
        """Storage time-chunk id of each selected step."""
        return self.ids[self.tdim][t_positions]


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


@dataclass
class _Cluster:
    """Geometries read together: one window covering all of their windows."""

    zones: list[_Zone]
    chunks: set[tuple[int, int]]
    rows: slice = field(init=False)
    cols: slice = field(init=False)

    def __post_init__(self):
        """Bounding window of the member zones."""
        self.rows = slice(
            min(z.rows.start for z in self.zones), max(z.rows.stop for z in self.zones)
        )
        self.cols = slice(
            min(z.cols.start for z in self.zones), max(z.cols.stop for z in self.zones)
        )

    @property
    def cells(self) -> int:
        """Cells in the window, per time step."""
        return (self.rows.stop - self.rows.start) * (self.cols.stop - self.cols.start)


def _clusters(zones: list[_Zone], grid: _ChunkGrid) -> list[_Cluster]:
    """Group geometries that share storage chunks, so each chunk is read once.

    Geometries with no chunk in common are read separately, so far-apart
    geometries do not read everything between them.
    """
    groups = [([z], grid.spatial_chunks(z.rows, z.cols)) for z in zones]
    merged = True
    while merged:
        merged = False
        for i, j in itertools.combinations(range(len(groups)), 2):
            if groups[i][1] & groups[j][1]:
                zi, ci = groups[i]
                zj, cj = groups.pop(j)
                groups[i] = (zi + zj, ci | cj)
                merged = True
                break
    clusters = [_Cluster(zs, set()) for zs, _ in groups]
    for cl in clusters:
        # the bounding window may cover chunks between the geometries
        cl.chunks = grid.spatial_chunks(cl.rows, cl.cols)
    return clusters


def _blocks(time_chunks: np.ndarray, max_steps: int) -> list[slice]:
    """Split selected steps into blocks of whole storage time chunks.

    Each block holds at most `max_steps` steps unless one chunk's steps alone
    exceed it (the caller rejects that case first). A storage chunk never
    spans two blocks, so it is fetched once.
    """
    starts = np.flatnonzero(np.diff(time_chunks)) + 1
    bounds = [0, *starts.tolist(), time_chunks.size]
    blocks: list[slice] = []
    begin = 0
    for prev, end in itertools.pairwise(bounds):
        if end - begin > max_steps and prev > begin:
            blocks.append(slice(begin, prev))
            begin = prev
    blocks.append(slice(begin, time_chunks.size))
    return blocks


# --------------------------------------------------------------------------
# Statistics


def _reduce(
    block: np.ndarray,
    zone: _Zone,
    cluster: _Cluster,
    nodata: float | None,
) -> dict[str, np.ndarray]:
    """Per-time-step sums, extremes and counts for one geometry in one block."""
    assert zone.mask is not None and zone.weights is not None
    r0 = zone.rows.start - cluster.rows.start
    c0 = zone.cols.start - cluster.cols.start
    h, w = zone.mask.shape
    v = block[:, r0 : r0 + h, c0 : c0 + w].astype("float64")  # a copy
    valid = np.isfinite(v) & zone.mask
    if nodata is not None and not np.isnan(nodata):
        valid &= v != nodata
    any_valid = valid.any(axis=(1, 2))
    vmin = np.where(valid, v, np.inf).min(axis=(1, 2))
    vmax = np.where(valid, v, -np.inf).max(axis=(1, 2))
    v[~valid] = 0.0
    wv = valid * zone.weights[:, None]  # (t, h, w) cell weights, 0 if invalid
    return {
        "w": wv.sum(axis=(1, 2)),
        "w2": np.einsum("thw,h->t", wv, zone.weights),
        "s1": np.einsum("thw,thw->t", v, wv),
        "s2": np.einsum("thw,thw,thw->t", v, v, wv),
        "min": np.where(any_valid, vmin, np.nan),
        "max": np.where(any_valid, vmax, np.nan),
        "valid": valid.sum(axis=(1, 2)),
    }


def _final_stats(
    acc: dict[str, np.ndarray],
    groups: np.ndarray | None,
    n_labels: int,
    total_cells: int,
) -> dict[str, np.ndarray]:
    """Final statistics, pooled by period when `groups` (label index per step) is given."""
    steps: int | np.ndarray
    if groups is None:
        sums = {k: acc[k] for k in _SUMS}
        vmin, vmax, steps = acc["min"], acc["max"], 1
    else:
        sums = {k: np.bincount(groups, acc[k], n_labels) for k in _SUMS}
        steps = np.bincount(groups, minlength=n_labels)
        # fmin/fmax skip NaN (steps with no valid pixel)
        vmin = np.full(n_labels, np.nan)
        vmax = np.full(n_labels, np.nan)
        np.fmin.at(vmin, groups, acc["min"])
        np.fmax.at(vmax, groups, acc["max"])

    w, valid = sums["w"], sums["valid"].astype("int64")
    has_data = (valid > 0) & (w > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        mean = np.where(has_data, sums["s1"] / w, np.nan)
        var = np.clip(sums["s2"] / w - mean**2, 0, None)
        denom = w**2 - sums["w2"]  # reliability-weights correction for `sd`
        sd = np.sqrt(np.where(denom > 0, var * w**2 / denom, np.nan))
        total = total_cells * steps
        return {
            "mean": mean,
            "std": np.sqrt(var),  # population, like numpy and rio-tiler
            "sd": sd,
            "min": np.where(has_data, vmin, np.nan),
            "max": np.where(has_data, vmax, np.nan),
            "valid_pixels": valid,
            "masked_pixels": total - valid,
            "valid_percent": np.round(100 * valid / total, 2),
        }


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


# --------------------------------------------------------------------------
# Entry point


def _open(spec: DatasetSpec, reader_cls: type[XarrayReader]) -> XarrayReader:
    try:
        return reader_cls(
            spec.url,
            variable=spec.variable,
            group=spec.group,
            decode_times=spec.decode_times,
            sel=list(spec.sel) if spec.sel else None,
            where=list(spec.where),
        )
    except (KeyError, AssertionError, ValueError, WhereConditionError) as e:
        raise TimeseriesInputError(f"cannot read {spec.variable!r}: {e}") from e


def _index(positions: np.ndarray) -> slice | np.ndarray:
    """A slice when positions are consecutive (cheaper for every backend)."""
    if positions[-1] - positions[0] + 1 == positions.size:
        return slice(int(positions[0]), int(positions[-1]) + 1)
    return positions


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
            enforcing the budgets).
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
        reader = _open(dataset, reader_cls)
    with reader:
        da = reader.input
        if da.ndim != 3:
            raise TimeseriesInputError(
                f"{dataset.variable!r} has dimensions {tuple(da.dims)} after "
                "selection; a time series needs exactly one non-spatial "
                "dimension (use sel= to fix the others, not the time dimension)"
            )
        tdim = str(da.dims[0])
        ydim, xdim = _spatial_dims(da)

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
            groups: np.ndarray | None = None
            if period:
                period_values = period_labels(t_coord, period).values
                unique, groups = np.unique(period_values, return_inverse=True)
                labels = unique.tolist()
            else:
                labels = time_labels(t_coord.values)

        with _timed("rasterize geometries", geometries=len(geometries)):
            zones = [
                _zone(g, i, da, options.all_touched, options.area_weighted)
                for i, g in enumerate(geometries)
            ]
        active = [z for z in zones if z.coverage != "none"]
        if not active:
            raise TimeseriesInputError("no geometry intersects the dataset")

        with _timed("read plan"):
            grid = _ChunkGrid(reader.ds, dataset.variable, da)
            clusters = _clusters(active, grid)
            time_chunks = grid.time_chunks(t_positions)
            where_vars = {c.variable for c in parse_where(dataset.where)} - {
                dataset.variable
            }
            # memory per selected step: every cluster window, plus the
            # `where=` condition variables read alongside
            step_bytes = (
                sum(cl.cells for cl in clusters)
                * MEMORY_PER_CELL
                * (1 + len(where_vars))
            )
            max_steps = max(limits.max_memory_bytes // step_bytes, 1)
            blocks = _blocks(time_chunks, max_steps)
            plan = ReadPlan(
                time_steps=int(t_positions.size),
                # `where=` reads each condition variable's chunks too
                chunks=np.unique(time_chunks).size
                * len(set().union(*(cl.chunks for cl in clusters)))
                * (1 + len(where_vars)),
                chunk_bytes=grid.chunk_bytes,
                chunk_shape=grid.chunk_shape,
                contiguous=grid.contiguous,
                blocks=len(blocks),
            )
        logger.info("timeseries plan: %s", plan.summary())
        if dry_run:
            return ZonalTimeseries(labels=labels, zones=[], plan=plan)

        largest = max(b.stop - b.start for b in blocks)
        if largest * step_bytes > limits.max_memory_bytes:
            raise TimeseriesBudgetExceeded(
                f"this dataset stores {largest} time steps per chunk "
                f"(chunk shape {grid.chunk_shape}); reading one chunk's steps "
                f"for this area needs about {_human(largest * step_bytes)}, "
                f"more than the {_human(limits.max_memory_bytes)} memory limit. "
                "Use a smaller area."
            )
        if plan.bytes > limits.max_read_bytes:
            raise TimeseriesBudgetExceeded(
                f"this request would read about {_human(plan.bytes)} "
                f"({plan.chunks:,} storage chunks of shape {grid.chunk_shape}); "
                f"the limit is {_human(limits.max_read_bytes)}. Use a shorter "
                "time range or a smaller area. Datasets chunked with few time "
                "steps per chunk are expensive to read as long time series."
            )

        def read(block: slice) -> list[np.ndarray]:
            tsel = _index(t_positions[block])
            return [
                np.asarray(da.isel({tdim: tsel, ydim: cl.rows, xdim: cl.cols}).values)
                for cl in clusters
            ]

        n = int(t_positions.size)
        acc = {id(z): {k: np.empty(n) for k in (*_SUMS, "min", "max")} for z in active}
        nodata = da.rio.nodata

        def check_deadline(done: int) -> None:
            """Checked before each block's read starts."""
            seconds = limits.deadline_seconds
            if seconds and time.monotonic() > started + seconds:
                raise TimeseriesDeadlineExceeded(
                    f"stopped after {done} of {len(blocks)} blocks "
                    f"({seconds:.0f} s limit); use a shorter time range or a "
                    "smaller area"
                )

        with _timed(
            "read and reduce",
            blocks=len(blocks),
            chunks=plan.chunks,
            estimated=_human(plan.bytes),
        ):
            # read the next block while this one is reduced
            pool = ThreadPoolExecutor(max_workers=1)
            try:
                check_deadline(0)
                pending = pool.submit(read, blocks[0])
                for i, block in enumerate(blocks):
                    windows = pending.result()
                    if i + 1 < len(blocks):
                        check_deadline(i + 1)
                        pending = pool.submit(read, blocks[i + 1])
                    for cl, window in zip(clusters, windows, strict=True):
                        for z in cl.zones:
                            for k, v in _reduce(window, z, cl, nodata).items():
                                acc[id(z)][k][block] = v
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

    with _timed("collect results", labels=len(labels)):
        results = []
        for zone in zones:
            if zone.coverage == "none":
                empty = dict.fromkeys(STAT_NAMES)
                empty.update(valid_pixels=0, masked_pixels=0, valid_percent=0.0)
                results.append(ZoneResult("none", [dict(empty) for _ in labels]))
            else:
                assert zone.mask is not None
                final = _final_stats(
                    acc[id(zone)], groups, len(labels), int(zone.mask.sum())
                )
                results.append(ZoneResult(zone.coverage, _rows(final)))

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
