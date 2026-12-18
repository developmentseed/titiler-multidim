"""Tests for zonal time series: the core and the REST front end."""

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from titiler.multidim.timeseries.core import (
    DatasetSpec,
    Limits,
    ZonalOptions,
    zonal_timeseries,
)
from titiler.multidim.timeseries.errors import (
    TimeseriesBudgetExceeded,
    TimeseriesDeadlineExceeded,
    TimeseriesInputError,
)
from titiler.multidim.timeseries.timesel import TimeSelection

NETCDF = "tests/fixtures/testfile.nc"  # time(5, daily), lat(180), lon(360)
ZARR = "tests/fixtures/zarr_store_v3.zarr"  # time(10, int), lat(36), lon(72)

LIMITS = Limits(
    max_read_bytes=1024**3,
    max_memory_bytes=1536 * 1024**2,
    max_time_steps=100_000,
    deadline_seconds=None,
)

BOX = {
    "type": "Polygon",
    "coordinates": [[[-10, -5], [20, -5], [20, 30], [-10, 30], [-10, -5]]],
}
FEATURE = {"type": "Feature", "properties": {"name": "box"}, "geometry": BOX}


def _reference(path, variable, weighted):
    """Brute-force zonal means for BOX with plain xarray.

    BOX is axis-aligned, so "cell center inside" is a coordinate comparison,
    independent of the rasterizer under test.
    """
    da = xr.open_dataset(path)[variable]
    lon, lat = np.meshgrid(da.lon.values, da.lat.values)
    mask = (lon >= -10) & (lon <= 20) & (lat >= -5) & (lat <= 30)
    w = mask * (np.cos(np.deg2rad(da.lat.values))[:, None] if weighted else 1.0)
    out = []
    for t in range(da.sizes["time"]):
        v = da.isel(time=t).values.astype("float64")
        valid = np.isfinite(v) & mask
        out.append((np.where(valid, v * w, 0)).sum() / np.where(valid, w, 0).sum())
    return np.array(out)


@pytest.fixture
def chunk_reads(monkeypatch):
    """Count chunk fetches of variable `v` made through the fsspec Zarr store."""
    import zarr.storage

    reads = []
    original = zarr.storage.FsspecStore.get

    async def counting_get(self, key, *args, **kwargs):
        if key.startswith("v/c/"):  # the data variable, not coordinates
            reads.append(key)
        return await original(self, key, *args, **kwargs)

    monkeypatch.setattr(zarr.storage.FsspecStore, "get", counting_get)
    return reads


@pytest.fixture
def gappy_zarr(tmp_path):
    """Monthly data, 0..360 longitudes, NaN gaps, small chunks."""
    times = pd.date_range("2020-01-01", periods=12, freq="15D")
    lat = np.arange(-9.5, 10, 1.0)
    lon = np.arange(0, 360, 2.5)
    rng = np.random.default_rng(0)
    data = rng.normal(size=(len(times), len(lat), len(lon)))
    data[2, 5:9, :] = np.nan
    data[7, :, 10:20] = np.nan
    ds = xr.Dataset(
        {"v": (("time", "lat", "lon"), data)},
        coords={"time": times, "lat": lat, "lon": lon},
    )
    path = str(tmp_path / "gappy.zarr")
    ds.to_zarr(path, encoding={"v": {"chunks": (3, 10, 40)}}, zarr_format=3)
    return path


# --------------------------------------------------------------------------
# Core


@pytest.mark.parametrize("weighted", [True, False])
def test_core_matches_reference(weighted):
    """Means equal a brute-force xarray computation."""
    result = zonal_timeseries(
        DatasetSpec(NETCDF, "data"),
        BOX,
        TimeSelection(),
        limits=LIMITS,
        options=ZonalOptions(area_weighted=weighted),
    )
    means = [s["mean"] for s in result.stats]
    np.testing.assert_allclose(means, _reference(NETCDF, "data", weighted))
    assert result.coverage == "center"
    assert len(result.labels) == 5


def test_block_size_does_not_change_results(gappy_zarr, chunk_reads):
    """Reading in many small blocks gives identical results and the same reads."""
    a = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"), BOX, TimeSelection(), limits=LIMITS
    )
    one_block_reads = sorted(chunk_reads)
    chunk_reads.clear()
    # room for one storage time chunk (3 steps) of the window at a time
    small = Limits(**{**LIMITS.__dict__, "max_memory_bytes": 30_000})
    b = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"), BOX, TimeSelection(), limits=small
    )
    assert a.plan.blocks == 1 and b.plan.blocks == 4
    # blocks follow storage time chunks, so no chunk is fetched twice
    assert sorted(chunk_reads) == one_block_reads
    for sa, sb in zip(a.stats, b.stats):
        for k in sa:
            assert sa[k] == pytest.approx(sb[k], nan_ok=True)


def test_chunk_limit(gappy_zarr, chunk_reads):
    """A request whose single time chunk does not fit the memory limit is rejected."""
    # 3 steps per chunk over BOX's window need ~28 KB
    limits = Limits(**{**LIMITS.__dict__, "max_memory_bytes": 20_000})
    with pytest.raises(TimeseriesBudgetExceeded, match="time steps per chunk"):
        zonal_timeseries(
            DatasetSpec(gappy_zarr, "v"), BOX, TimeSelection(), limits=limits
        )
    assert chunk_reads == []


def test_nan_gaps_counted(gappy_zarr):
    """Pixels that are NaN count as masked, not as zeros."""
    result = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"), BOX, TimeSelection(), limits=LIMITS
    )
    stats = result.stats
    assert stats[0]["masked_pixels"] == 0
    assert stats[2]["masked_pixels"] > 0
    assert (
        stats[2]["valid_pixels"] + stats[2]["masked_pixels"] == stats[0]["valid_pixels"]
    )


def test_monthly_mean_is_pooled(gappy_zarr):
    """A monthly mean pools all valid pixels in the month."""
    daily = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"),
        BOX,
        TimeSelection(),
        limits=LIMITS,
        options=ZonalOptions(area_weighted=False),
    )
    monthly = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"),
        BOX,
        TimeSelection(),
        limits=LIMITS,
        options=ZonalOptions(area_weighted=False),
        period="month",
    )
    assert monthly.labels[0] == "2020-01"
    jan = [i for i, label in enumerate(daily.labels) if label.startswith("2020-01")]
    valid = np.array([daily.stats[i]["valid_pixels"] for i in jan])
    means = np.array([daily.stats[i]["mean"] for i in jan])
    assert monthly.stats[0]["mean"] == pytest.approx(
        (means * valid).sum() / valid.sum()
    )


def test_chunk_estimate_and_longitude_mapping(gappy_zarr):
    """The plan counts storage chunks, through the 0..360 -> -180..180 shift."""
    # lon 0..10 (east of 0) and lat -5..5: one lat chunk, one lon chunk, 4 time chunks
    east = {
        "type": "Polygon",
        "coordinates": [[[1, -4], [9, -4], [9, 4], [1, 4], [1, -4]]],
    }
    plan = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"),
        east,
        TimeSelection(),
        limits=LIMITS,
        dry_run=True,
    ).plan
    assert plan.chunks == 4 * 2 * 1  # lat -4..4 spans both lat chunks of 10
    assert plan.bytes == plan.chunks * 3 * 10 * 40 * 8
    # a polygon west of 0 is stored at lon 350..360, the last lon chunk
    west = {
        "type": "Polygon",
        "coordinates": [[[-9, 1], [-1, 1], [-1, 4], [-9, 4], [-9, 1]]],
    }
    plan = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"),
        west,
        TimeSelection(),
        limits=LIMITS,
        dry_run=True,
    ).plan
    assert plan.chunks == 4 * 1 * 1


def test_estimate_matches_actual_reads(gappy_zarr, chunk_reads):
    """The plan's chunk count is what is fetched."""
    a = {"type": "Polygon", "coordinates": [[[1, 1], [3, 1], [3, 3], [1, 3], [1, 1]]]}
    result = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"), a, TimeSelection(), limits=LIMITS
    )
    assert result.plan.chunks == 4
    assert len(chunk_reads) == 4, sorted(chunk_reads)


def test_budget_rejects_before_reading(gappy_zarr, chunk_reads):
    """Over-budget requests raise without fetching any chunk."""
    limits = Limits(**{**LIMITS.__dict__, "max_read_bytes": 1000})
    with pytest.raises(TimeseriesBudgetExceeded, match="would read about"):
        zonal_timeseries(
            DatasetSpec(gappy_zarr, "v"), BOX, TimeSelection(), limits=limits
        )
    assert chunk_reads == []


def test_deadline():
    """The deadline is checked between blocks."""
    limits = Limits(**{**LIMITS.__dict__, "deadline_seconds": 1e-9})
    with pytest.raises(TimeseriesDeadlineExceeded):
        zonal_timeseries(
            DatasetSpec(NETCDF, "data"), BOX, TimeSelection(), limits=limits
        )


def test_small_polygon_falls_back_to_touched():
    """A polygon inside one cell uses that cell and says so."""
    tiny = {
        "type": "Polygon",
        "coordinates": [
            [[10.1, 10.1], [10.2, 10.1], [10.2, 10.2], [10.1, 10.2], [10.1, 10.1]]
        ],
    }
    result = zonal_timeseries(
        DatasetSpec(NETCDF, "data"), tiny, TimeSelection(), limits=LIMITS
    )
    assert result.coverage == "touched"
    assert result.stats[0]["valid_pixels"] == 1


def test_numeric_time_and_where():
    """Integer time coordinates select by value; where= masks like tiles do."""
    plain = zonal_timeseries(
        DatasetSpec(ZARR, "CDD0"),
        BOX,
        TimeSelection(start="2", end="5"),
        limits=LIMITS,
    )
    assert plain.labels == ["2", "3", "4", "5"]
    masked = zonal_timeseries(
        DatasetSpec(ZARR, "CDD0", where=("FROST_DAYS>0.5",)),
        BOX,
        TimeSelection(start="2", end="5"),
        limits=LIMITS,
    )
    assert all(
        m["valid_pixels"] <= p["valid_pixels"]
        for m, p in zip(masked.stats, plain.stats)
    )


def test_input_errors():
    """Invalid requests raise input errors."""
    with pytest.raises(TimeseriesInputError, match="matches no time steps"):
        zonal_timeseries(
            DatasetSpec(NETCDF, "data"),
            BOX,
            TimeSelection(start="2030-01-01"),
            limits=LIMITS,
        )
    with pytest.raises(TimeseriesInputError, match="exactly one non-spatial"):
        zonal_timeseries(
            DatasetSpec(NETCDF, "data", sel=("time=2020-01-01",)),
            BOX,
            TimeSelection(),
            limits=LIMITS,
        )
    with pytest.raises(TimeseriesInputError, match="need a Polygon"):
        zonal_timeseries(
            DatasetSpec(NETCDF, "data"),
            {"type": "Point", "coordinates": [0, 0]},
            TimeSelection(),
            limits=LIMITS,
        )
    outside = {
        "type": "Polygon",
        "coordinates": [[[10, 95], [20, 95], [20, 99], [10, 99], [10, 95]]],
    }
    with pytest.raises(TimeseriesInputError, match="does not intersect"):
        zonal_timeseries(
            DatasetSpec(NETCDF, "data"), outside, TimeSelection(), limits=LIMITS
        )
    with pytest.raises(KeyError, match="No variable named 'nope'"):
        zonal_timeseries(
            DatasetSpec(NETCDF, "nope"), BOX, TimeSelection(), limits=LIMITS
        )


# --------------------------------------------------------------------------
# REST front end


def test_rest_unweighted_matches_existing_statistics(app):
    """With area_weighted=false, each step's mean equals GET-style /statistics."""
    params = {"url": NETCDF, "variable": "data"}
    ts = app.post(
        "/timeseries/statistics",
        params={**params, "area_weighted": "false"},
        json=FEATURE,
    )
    assert ts.status_code == 200
    body = ts.json()
    assert body["properties"]["name"] == "box"
    for label, stats in body["properties"]["statistics"].items():
        single = app.post(
            "/statistics", params={**params, "sel": f"time={label}"}, json=FEATURE
        ).json()["properties"]["statistics"]["b1"]
        assert stats["b1"]["mean"] == pytest.approx(single["mean"])
        assert stats["b1"]["count"] == single["count"]


def test_rest_takes_one_feature_and_dry_run(app):
    """The body is exactly one Feature, as in titiler-cmr; dry runs return the plan."""
    params = {"url": NETCDF, "variable": "data"}
    fc = {"type": "FeatureCollection", "features": [FEATURE]}
    assert app.post("/timeseries/statistics", params=params, json=fc).status_code == 422
    no_geometry = {"type": "Feature", "properties": {}, "geometry": None}
    r = app.post("/timeseries/statistics", params=params, json=no_geometry)
    assert r.status_code == 400 and "no geometry" in r.json()["detail"]
    dry = app.post(
        "/timeseries/statistics", params={**params, "dry_run": "true"}, json=FEATURE
    ).json()
    assert dry["within_budget"] is True and dry["time_steps"] == 5


def test_rest_errors(app):
    """REST errors use FastAPI's detail format."""
    r = app.post(
        "/timeseries/statistics",
        params={"url": NETCDF, "variable": "data", "time_range": "2030-01-01/.."},
        json=FEATURE,
    )
    assert r.status_code == 400 and "no time steps" in r.json()["detail"]
    r = app.post(
        "/timeseries/statistics",
        params={"url": [NETCDF, NETCDF], "variable": "data"},
        json=FEATURE,
    )
    assert r.status_code == 400


# --------------------------------------------------------------------------
# Time selection and pooling (xarray label indexing, period groups)


def _small_store(tmp_path, name, times):
    lat = np.arange(-9.5, 10, 1.0)
    lon = np.arange(-9.5, 10, 1.0)
    data = np.arange(len(times), dtype="float64")[:, None, None] + np.zeros(
        (len(times), lat.size, lon.size)
    )
    path = str(tmp_path / name)
    xr.Dataset(
        {"v": (("time", "lat", "lon"), data)},
        coords={"time": times, "lat": lat, "lon": lon},
    ).to_zarr(path, encoding={"v": {"chunks": (24, 20, 20)}}, zarr_format=3)
    return path


SQUARE = {
    "type": "Polygon",
    "coordinates": [[[-5, -5], [5, -5], [5, 5], [-5, 5], [-5, -5]]],
}


def test_inclusive_end_covers_the_whole_last_day(tmp_path):
    """time_range=.../2020-01-04 on hourly data includes all of Jan 4 (as sel= does)."""
    path = _small_store(
        tmp_path, "hourly.zarr", pd.date_range("2020-01-01", periods=120, freq="h")
    )
    inclusive = zonal_timeseries(
        DatasetSpec(path, "v"),
        SQUARE,
        TimeSelection.from_interval("2020-01-01/2020-01-04"),
        limits=LIMITS,
    )
    assert len(inclusive.labels) == 96
    assert inclusive.labels[-1] == "2020-01-04T23:00:00"


def test_utc_bounds(tmp_path):
    """Bounds with an explicit offset ("Z" or "+01:00") are UTC."""
    path = _small_store(
        tmp_path, "hourly.zarr", pd.date_range("2020-01-01", periods=120, freq="h")
    )
    for selection in (
        TimeSelection(start="2020-01-02T00:00:00Z", end="2020-01-02T23:00:00Z"),
        TimeSelection(start="2020-01-02T01:00:00+01:00", end="2020-01-02T23:00:00Z"),
    ):
        result = zonal_timeseries(
            DatasetSpec(path, "v"), SQUARE, selection, limits=LIMITS
        )
        assert result.labels[0] == "2020-01-02T00:00:00"
        assert result.labels[-1] == "2020-01-02T23:00:00"


def test_periods_only_where_steps_are_selected(gappy_zarr):
    """Pooling yields only periods that contain selected steps (no empty bins)."""
    result = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"),
        BOX,
        TimeSelection(steps=["2020-01-01", "2020-03-16"]),
        limits=LIMITS,
        period="month",
    )
    assert result.labels == ["2020-01", "2020-03"]


def test_noleap_calendar(tmp_path):
    """cftime coordinates: ranges, nearest steps and monthly pooling."""
    times = xr.date_range(
        "2001-02-20", periods=20, freq="D", calendar="noleap", use_cftime=True
    )
    path = _small_store(tmp_path, "noleap.zarr", times)
    spec = DatasetSpec(path, "v")
    # 2001-02 in a noleap calendar has 28 days
    ranged = zonal_timeseries(
        spec,
        SQUARE,
        TimeSelection.from_interval("2001-02-27/2001-03-01"),
        limits=LIMITS,
    )
    assert ranged.labels == [
        "2001-02-27T00:00:00",
        "2001-02-28T00:00:00",
        "2001-03-01T00:00:00",
    ]
    nearest = zonal_timeseries(
        spec, SQUARE, TimeSelection(steps=["2001-02-27T13:00"]), limits=LIMITS
    )
    assert nearest.labels == ["2001-02-28T00:00:00"]
    monthly = zonal_timeseries(
        spec,
        SQUARE,
        TimeSelection(),
        limits=LIMITS,
        period="month",
        options=ZonalOptions(area_weighted=False),
    )
    assert monthly.labels == ["2001-02", "2001-03"]
    # values are the step index: Feb 20-28 -> 0..8, Mar 1-11 -> 9..19
    assert monthly.stats[0]["mean"] == pytest.approx(4.0)
    assert monthly.stats[1]["mean"] == pytest.approx(14.0)


def test_period_needs_datetime_coordinate():
    """Integer time coordinates select by value but cannot be pooled by period."""
    with pytest.raises(TimeseriesInputError, match="datetime time coordinate"):
        zonal_timeseries(
            DatasetSpec(ZARR, "CDD0"),
            BOX,
            TimeSelection(),
            limits=LIMITS,
            period="month",
        )
