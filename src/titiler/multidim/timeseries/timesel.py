"""Time selection and period labels for zonal time series.

Both front ends (``/timeseries/statistics`` and ``/openeo/result``) express
time as a `TimeSelection` and group steps with the same `Period` names.
Selection uses xarray's own label indexing, so ranges follow the same
partial-string rules as the tile endpoints' ``sel=time=...``: an inclusive
end of ``2020-01-04`` includes all of that day. openEO's ``filter_temporal``
excludes its end instant, so that bound (and nearest-step matching on cftime
and integer coordinates, where xarray cannot compare strings) is parsed into
the coordinate's own type.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Sequence

import numpy as np
import pandas as pd
import xarray as xr

from titiler.multidim.timeseries.errors import TimeseriesInputError

Period = Literal["day", "month", "year"]

# strftime formats; these are also openEO's aggregate_temporal_period labels
PERIOD_LABEL_FORMATS: dict[str, str] = {
    "day": "%Y-%m-%d",
    "month": "%Y-%m",
    "year": "%Y",
}


@dataclass(frozen=True)
class TimeSelection:
    """Which time steps to read.

    Attributes:
        start: Lower bound (inclusive), or None for unbounded.
        end: Upper bound, or None for unbounded.
        end_inclusive: Whether `end` is included (as a partial date: all of
            ``2020-01-04``) or excluded (as an instant: before midnight).
        steps: Specific time steps, matched to the nearest available step.
            Mutually exclusive with start/end.
    """

    start: str | None = None
    end: str | None = None
    end_inclusive: bool = True
    steps: Sequence[str] | None = field(default=None)

    def __post_init__(self):
        """Reject a range combined with explicit steps."""
        if self.steps and (self.start is not None or self.end is not None):
            raise TimeseriesInputError(
                "time steps cannot be combined with a time range"
            )

    @classmethod
    def from_interval(cls, interval: str | None, steps: Sequence[str] | None = None):
        """Parse ``start/end``, ``start/..`` or ``../end`` (inclusive end)."""
        if not interval:
            return cls(steps=steps or None)
        parts = interval.split("/")
        if len(parts) != 2:
            raise TimeseriesInputError(
                f"invalid time range {interval!r}: expected 'start/end'"
            )
        start, end = (None if p in ("", "..") else p for p in parts)
        return cls(start=start, end=end, steps=steps or None)


def _parse_label(index: pd.Index, value: str) -> Any:
    """Parse a time label into the index's own type (an instant, not a period)."""
    try:
        if isinstance(index, pd.DatetimeIndex):
            ts = pd.Timestamp(value)
            return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo else ts
        if isinstance(index, xr.CFTimeIndex):
            ts = pd.Timestamp(value)
            return type(index[0])(
                ts.year, ts.month, ts.day, ts.hour, ts.minute, ts.second
            )
        if np.issubdtype(index.dtype, np.number):
            return index.dtype.type(value)
    except (ValueError, TypeError) as e:
        raise TimeseriesInputError(f"invalid time value {value!r}: {e}") from e
    raise TimeseriesInputError(f"unsupported time coordinate type {index.dtype}")


def _range_bound(index: pd.Index, value: str | None) -> Any:
    """A bound for label slicing: partial strings for dates, numbers for numbers."""
    if value is None or isinstance(index, xr.CFTimeIndex):
        return value
    if isinstance(index, pd.DatetimeIndex):
        ts = pd.Timestamp(value)
        # the index is tz-naive: an explicit offset ("...Z") becomes UTC
        return (
            ts.tz_convert("UTC").tz_localize(None).isoformat() if ts.tzinfo else value
        )
    return _parse_label(index, value)


def resolve_time_positions(coord: xr.DataArray, selection: TimeSelection) -> np.ndarray:
    """Return the sorted, unique positions of the selected steps along `coord`.

    Selection runs on a light positions array that shares the time
    coordinate, so it reads no data; the caller applies the positions to the
    Dask-backed variable lazily.
    """
    dim = str(coord.dims[0])
    positions = xr.DataArray(
        np.arange(coord.size), dims=dim, coords={dim: coord.values}
    )
    index = positions.get_index(dim)
    if not index.is_monotonic_increasing:
        raise TimeseriesInputError("the time coordinate must be sorted ascending")

    try:
        if selection.steps:
            labels = [_parse_label(index, s) for s in selection.steps]
            return np.unique(positions.sel({dim: labels}, method="nearest").values)

        end = selection.end if selection.end_inclusive else None
        selected = positions.sel(
            {dim: slice(_range_bound(index, selection.start), _range_bound(index, end))}
        )
        if selection.end is not None and not selection.end_inclusive:
            before = selected[dim].values < _parse_label(index, selection.end)
            selected = selected.isel({dim: before})
    except (KeyError, ValueError, TypeError) as e:
        raise TimeseriesInputError(f"invalid time selection: {e}") from e
    return selected.values


def time_labels(values: np.ndarray) -> list[str]:
    """Render time coordinate values as strings for output keys."""
    if np.issubdtype(values.dtype, np.datetime64):
        return [pd.Timestamp(v).isoformat() for v in values]
    if values.dtype == object and len(values) and hasattr(values[0], "isoformat"):
        return [v.isoformat() for v in values]
    return [str(v.item() if hasattr(v, "item") else v) for v in values]


def period_labels(coord: xr.DataArray, period: Period) -> xr.DataArray:
    """The calendar period of each time step, for grouping lazy statistics.

    Computed from the coordinate alone (no data). Labels sort
    chronologically, so grouping by them keeps time order, and only periods
    that contain selected steps appear.
    """
    try:
        labels = coord.dt.strftime(PERIOD_LABEL_FORMATS[period])
    except (TypeError, AttributeError) as e:
        raise TimeseriesInputError(
            "temporal aggregation needs a datetime time coordinate "
            "(open the dataset with decode_times=true)"
        ) from e
    return labels.rename("label")
