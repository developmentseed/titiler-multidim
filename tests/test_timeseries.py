"""Tests for zonal time series: the shared core and both front ends."""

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
    max_features=20,
    deadline_seconds=None,
    workers=4,
)

BOX = {
    "type": "Polygon",
    "coordinates": [[[-10, -5], [20, -5], [20, 30], [-10, 30], [-10, -5]]],
}
FEATURE = {"type": "Feature", "properties": {"name": "box"}, "geometry": BOX}


def _mean_reducer(process_id="mean"):
    return {
        "process_graph": {
            "r": {
                "process_id": process_id,
                "arguments": {"data": {"from_parameter": "data"}},
                "result": True,
            }
        }
    }


def _graph(url, variable, geometries, reducer="mean", extent=None, period=None):
    nodes = {
        "load": {
            "process_id": "load_url",
            "arguments": {
                "url": url,
                "format": "NetCDF" if url.endswith(".nc") else "Zarr",
                "options": {"variable": variable},
            },
        }
    }
    last = "load"
    if extent:
        nodes["ft"] = {
            "process_id": "filter_temporal",
            "arguments": {"data": {"from_node": last}, "extent": extent},
        }
        last = "ft"
    if period:
        nodes["atp"] = {
            "process_id": "aggregate_temporal_period",
            "arguments": {
                "data": {"from_node": last},
                "period": period,
                "reducer": _mean_reducer(),
            },
        }
        last = "atp"
    nodes["agg"] = {
        "process_id": "aggregate_spatial",
        "arguments": {
            "data": {"from_node": last},
            "geometries": geometries,
            "reducer": _mean_reducer(reducer),
        },
    }
    nodes["save"] = {
        "process_id": "save_result",
        "arguments": {"data": {"from_node": "agg"}, "format": "JSON"},
        "result": True,
    }
    return {"process": {"process_graph": nodes}}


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
        [BOX],
        TimeSelection(),
        limits=LIMITS,
        options=ZonalOptions(area_weighted=weighted),
    )
    means = [s["mean"] for s in result.zones[0].stats]
    np.testing.assert_allclose(means, _reference(NETCDF, "data", weighted))
    assert result.zones[0].coverage == "center"
    assert len(result.labels) == 5


def test_worker_count_does_not_change_results(gappy_zarr):
    """Chunks reduced in any order and concurrency give identical results."""
    geoms = [
        BOX,
        {**BOX, "coordinates": [[[100, -5], [120, -5], [120, 5], [100, 5], [100, -5]]]},
    ]
    one = Limits(**{**LIMITS.__dict__, "workers": 1})
    many = Limits(**{**LIMITS.__dict__, "workers": 8})
    a = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"), geoms, TimeSelection(), limits=one
    )
    b = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"), geoms, TimeSelection(), limits=many
    )
    for za, zb in zip(a.zones, b.zones):
        for sa, sb in zip(za.stats, zb.stats):
            for k in sa:
                assert sa[k] == pytest.approx(sb[k])


def test_chunk_limit(gappy_zarr):
    """A store whose single chunk does not fit the memory limit is rejected."""
    # chunks are 3 x 10 x 40 float64 = 9600 bytes, needing ~77 KB each
    limits = Limits(**{**LIMITS.__dict__, "max_memory_bytes": 50_000})
    with pytest.raises(TimeseriesBudgetExceeded, match="storage chunks are"):
        zonal_timeseries(
            DatasetSpec(gappy_zarr, "v"), [BOX], TimeSelection(), limits=limits
        )


def test_nan_gaps_counted(gappy_zarr):
    """Pixels that are NaN count as masked, not as zeros."""
    result = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"), [BOX], TimeSelection(), limits=LIMITS
    )
    stats = result.zones[0].stats
    assert stats[0]["masked_pixels"] == 0
    assert stats[2]["masked_pixels"] > 0
    assert (
        stats[2]["valid_pixels"] + stats[2]["masked_pixels"] == stats[0]["valid_pixels"]
    )


def test_monthly_mean_is_pooled(gappy_zarr):
    """A monthly mean pools all valid pixels in the month."""
    daily = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"),
        [BOX],
        TimeSelection(),
        limits=LIMITS,
        options=ZonalOptions(area_weighted=False),
    )
    monthly = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"),
        [BOX],
        TimeSelection(),
        limits=LIMITS,
        options=ZonalOptions(area_weighted=False),
        period="month",
    )
    assert monthly.labels[0] == "2020-01"
    jan = [i for i, label in enumerate(daily.labels) if label.startswith("2020-01")]
    valid = np.array([daily.zones[0].stats[i]["valid_pixels"] for i in jan])
    means = np.array([daily.zones[0].stats[i]["mean"] for i in jan])
    assert monthly.zones[0].stats[0]["mean"] == pytest.approx(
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
        [east],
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
        [west],
        TimeSelection(),
        limits=LIMITS,
        dry_run=True,
    ).plan
    assert plan.chunks == 4 * 1 * 1


def test_estimate_matches_actual_reads(gappy_zarr, chunk_reads):
    """The plan's chunk count is what is fetched; shared chunks are fetched once."""
    a = {"type": "Polygon", "coordinates": [[[1, 1], [3, 1], [3, 3], [1, 3], [1, 1]]]}
    b = {"type": "Polygon", "coordinates": [[[5, 1], [7, 1], [7, 3], [5, 3], [5, 1]]]}
    far = {
        "type": "Polygon",
        "coordinates": [[[150, 1], [152, 1], [152, 3], [150, 3], [150, 1]]],
    }
    for geoms, expected in (([a], 4), ([a, b], 4), ([a, far], 8)):
        chunk_reads.clear()
        result = zonal_timeseries(
            DatasetSpec(gappy_zarr, "v"), geoms, TimeSelection(), limits=LIMITS
        )
        assert result.plan.chunks == expected
        assert len(chunk_reads) == expected, (geoms, sorted(chunk_reads))


def test_budget_rejects_before_reading(gappy_zarr, chunk_reads):
    """Over-budget requests raise without fetching any chunk."""
    limits = Limits(**{**LIMITS.__dict__, "max_read_bytes": 1000})
    with pytest.raises(TimeseriesBudgetExceeded, match="would read about"):
        zonal_timeseries(
            DatasetSpec(gappy_zarr, "v"), [BOX], TimeSelection(), limits=limits
        )
    assert chunk_reads == []


def test_memory_limit_reduces_concurrency(gappy_zarr, monkeypatch):
    """When fewer chunks fit than there are workers, concurrency is reduced."""
    import dask

    seen = []
    original = dask.config.set

    def spy(*args, **kwargs):
        if "num_workers" in kwargs:
            seen.append(kwargs["num_workers"])
        return original(*args, **kwargs)

    monkeypatch.setattr(dask.config, "set", spy)
    # room for two 9600-byte chunks at 8x, with 4 workers configured
    limits = Limits(**{**LIMITS.__dict__, "max_memory_bytes": 2 * 9600 * 8})
    zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"), [BOX], TimeSelection(), limits=limits
    )
    assert seen == [2]


def test_deadline():
    """The deadline is checked between blocks."""
    limits = Limits(**{**LIMITS.__dict__, "deadline_seconds": 1e-9})
    with pytest.raises(TimeseriesDeadlineExceeded):
        zonal_timeseries(
            DatasetSpec(NETCDF, "data"), [BOX], TimeSelection(), limits=limits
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
        DatasetSpec(NETCDF, "data"), [tiny], TimeSelection(), limits=LIMITS
    )
    assert result.zones[0].coverage == "touched"
    assert result.zones[0].stats[0]["valid_pixels"] == 1


def test_numeric_time_and_where():
    """Integer time coordinates select by value; where= masks like tiles do."""
    plain = zonal_timeseries(
        DatasetSpec(ZARR, "CDD0"),
        [BOX],
        TimeSelection(start="2", end="5"),
        limits=LIMITS,
    )
    assert plain.labels == ["2", "3", "4", "5"]
    masked = zonal_timeseries(
        DatasetSpec(ZARR, "CDD0", where=("FROST_DAYS>0.5",)),
        [BOX],
        TimeSelection(start="2", end="5"),
        limits=LIMITS,
    )
    assert all(
        m["valid_pixels"] <= p["valid_pixels"]
        for m, p in zip(masked.zones[0].stats, plain.zones[0].stats)
    )


def test_input_errors():
    """Invalid requests raise input errors."""
    with pytest.raises(TimeseriesInputError, match="matches no time steps"):
        zonal_timeseries(
            DatasetSpec(NETCDF, "data"),
            [BOX],
            TimeSelection(start="2030-01-01"),
            limits=LIMITS,
        )
    with pytest.raises(TimeseriesInputError, match="exactly one non-spatial"):
        zonal_timeseries(
            DatasetSpec(NETCDF, "data", sel=("time=2020-01-01",)),
            [BOX],
            TimeSelection(),
            limits=LIMITS,
        )
    with pytest.raises(TimeseriesInputError, match="need a Polygon"):
        zonal_timeseries(
            DatasetSpec(NETCDF, "data"),
            [{"type": "Point", "coordinates": [0, 0]}],
            TimeSelection(),
            limits=LIMITS,
        )
    with pytest.raises(TimeseriesInputError, match="cannot read"):
        zonal_timeseries(
            DatasetSpec(NETCDF, "nope"), [BOX], TimeSelection(), limits=LIMITS
        )


# --------------------------------------------------------------------------
# Front ends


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


@pytest.mark.parametrize(
    "reducer,stat",
    [
        ("mean", "mean"),
        ("min", "min"),
        ("max", "max"),
        ("sd", "sd"),
        ("count", "valid_pixels"),
    ],
)
def test_openeo_matches_rest(app, reducer, stat):
    """Both front ends return the same numbers for the same request."""
    rest = app.post(
        "/timeseries/statistics",
        params={"url": NETCDF, "variable": "data"},
        json=FEATURE,
    ).json()
    oeo = app.post("/openeo/result", json=_graph(NETCDF, "data", FEATURE, reducer))
    assert oeo.status_code == 200, oeo.text
    values = oeo.json()["features"][0]["properties"]["values"]
    assert values.keys() == rest["properties"]["statistics"].keys()
    for label, value in values.items():
        assert value == rest["properties"]["statistics"][label]["b1"][stat]


def test_openeo_time_filter_end_is_exclusive(app):
    """filter_temporal excludes its end; time_range includes it."""
    rest = app.post(
        "/timeseries/statistics",
        params={
            "url": NETCDF,
            "variable": "data",
            "time_range": "2020-01-02/2020-01-03",
        },
        json=FEATURE,
    ).json()["properties"]["statistics"]
    oeo = app.post(
        "/openeo/result",
        json=_graph(NETCDF, "data", FEATURE, extent=["2020-01-02", "2020-01-04"]),
    ).json()["features"][0]["properties"]["values"]
    assert list(oeo) == list(rest) == ["2020-01-02T00:00:00", "2020-01-03T00:00:00"]


def test_openeo_monthly_matches_rest(app):
    """aggregate_temporal_period equals temporal_resolution."""
    rest = app.post(
        "/timeseries/statistics",
        params={"url": NETCDF, "variable": "data", "temporal_resolution": "month"},
        json=FEATURE,
    ).json()["properties"]["statistics"]
    oeo = app.post(
        "/openeo/result", json=_graph(NETCDF, "data", FEATURE, period="month")
    ).json()
    assert oeo["features"][0]["properties"]["values"] == {
        "2020-01": rest["2020-01"]["b1"]["mean"]
    }


def test_rest_feature_collection_and_dry_run(app):
    """FeatureCollections keep their features; dry runs return the plan."""
    fc = {
        "type": "FeatureCollection",
        "features": [FEATURE, {**FEATURE, "properties": {"name": "two"}}],
    }
    r = app.post(
        "/timeseries/statistics", params={"url": NETCDF, "variable": "data"}, json=fc
    )
    assert [f["properties"]["name"] for f in r.json()["features"]] == ["box", "two"]
    dry = app.post(
        "/timeseries/statistics",
        params={"url": NETCDF, "variable": "data", "dry_run": "true"},
        json=FEATURE,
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


def test_openeo_errors(app):
    """openEO errors use openEO's code/message format."""
    graph = _graph(NETCDF, "data", FEATURE, reducer="median")
    r = app.post("/openeo/result", json=graph)
    assert r.status_code == 400 and r.json()["code"] == "ProcessParameterInvalid"

    graph = _graph(NETCDF, "data", FEATURE)
    graph["process"]["process_graph"]["load"]["process_id"] = "load_collection"
    r = app.post("/openeo/result", json=graph)
    assert r.json()["code"] == "ProcessUnsupported"

    graph = _graph(NETCDF, "data", FEATURE, reducer="min", period="month")
    r = app.post("/openeo/result", json=graph)
    assert r.status_code == 400 and "mean" in r.json()["message"]

    graph = _graph(NETCDF, "data", FEATURE, extent=["2030-01-01", None])
    r = app.post("/openeo/result", json=graph)
    assert r.status_code == 400 and "no time steps" in r.json()["message"]


def test_openeo_discovery(app):
    """Capabilities and process discovery."""
    caps = app.get("/openeo/").json()
    assert caps["api_version"] == "1.2.0"
    assert {"path": "/result", "methods": ["POST"]} in caps["endpoints"]
    ids = {p["id"] for p in app.get("/openeo/processes").json()["processes"]}
    assert {"load_url", "aggregate_spatial", "save_result", "mean"} <= ids


def test_where_lazy_matches_tile_masking():
    """The time series' Dask where= gives the same pixels and encoding as tiles'."""
    from titiler.multidim.reader import XarrayReader

    kwargs: dict = {"variable": "CDD0", "sel": ["time=3"], "where": ["FROST_DAYS>0.5"]}
    with (
        XarrayReader(ZARR, **kwargs) as tiles,
        XarrayReader(ZARR, storage_chunks=True, **kwargs) as series,
    ):
        assert series.input.chunks is not None
        np.testing.assert_array_equal(tiles.input.values, series.input.values)
        np.testing.assert_equal(series.input.encoding, tiles.input.encoding)


# --------------------------------------------------------------------------
# Time selection and pooling (xarray label indexing, lazy period groups)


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
        [SQUARE],
        TimeSelection.from_interval("2020-01-01/2020-01-04"),
        limits=LIMITS,
    )
    assert len(inclusive.labels) == 96
    assert inclusive.labels[-1] == "2020-01-04T23:00:00"
    # openEO's exclusive end is an instant: everything before Jan 4 00:00
    exclusive = zonal_timeseries(
        DatasetSpec(path, "v"),
        [SQUARE],
        TimeSelection(start="2020-01-01", end="2020-01-04", end_inclusive=False),
        limits=LIMITS,
    )
    assert len(exclusive.labels) == 72
    assert exclusive.labels[-1] == "2020-01-03T23:00:00"


def test_utc_bounds(tmp_path):
    """Bounds with an explicit offset ("Z", as openEO clients send) are UTC."""
    path = _small_store(
        tmp_path, "hourly.zarr", pd.date_range("2020-01-01", periods=120, freq="h")
    )
    for selection in (
        TimeSelection(
            start="2020-01-02T00:00:00Z",
            end="2020-01-03T00:00:00Z",
            end_inclusive=False,
        ),
        TimeSelection(start="2020-01-02T01:00:00+01:00", end="2020-01-02T23:00:00Z"),
    ):
        result = zonal_timeseries(
            DatasetSpec(path, "v"), [SQUARE], selection, limits=LIMITS
        )
        assert result.labels[0] == "2020-01-02T00:00:00"
        assert result.labels[-1] == "2020-01-02T23:00:00"


def test_periods_only_where_steps_are_selected(gappy_zarr):
    """Pooling yields only periods that contain selected steps (no empty bins)."""
    result = zonal_timeseries(
        DatasetSpec(gappy_zarr, "v"),
        [BOX],
        TimeSelection(steps=["2020-01-01", "2020-03-16"]),
        limits=LIMITS,
        period="month",
    )
    assert result.labels == ["2020-01", "2020-03"]


def test_noleap_calendar(tmp_path):
    """cftime coordinates: ranges, exclusive end, nearest steps and monthly pooling."""
    times = xr.date_range(
        "2001-02-20", periods=20, freq="D", calendar="noleap", use_cftime=True
    )
    path = _small_store(tmp_path, "noleap.zarr", times)
    spec = DatasetSpec(path, "v")
    # 2001-02 in a noleap calendar has 28 days
    ranged = zonal_timeseries(
        spec,
        [SQUARE],
        TimeSelection.from_interval("2001-02-27/2001-03-01"),
        limits=LIMITS,
    )
    assert ranged.labels == [
        "2001-02-27T00:00:00",
        "2001-02-28T00:00:00",
        "2001-03-01T00:00:00",
    ]
    exclusive = zonal_timeseries(
        spec,
        [SQUARE],
        TimeSelection(start="2001-02-27", end="2001-03-01", end_inclusive=False),
        limits=LIMITS,
    )
    assert exclusive.labels == ["2001-02-27T00:00:00", "2001-02-28T00:00:00"]
    nearest = zonal_timeseries(
        spec, [SQUARE], TimeSelection(steps=["2001-02-27T13:00"]), limits=LIMITS
    )
    assert nearest.labels == ["2001-02-28T00:00:00"]
    monthly = zonal_timeseries(
        spec,
        [SQUARE],
        TimeSelection(),
        limits=LIMITS,
        period="month",
        options=ZonalOptions(area_weighted=False),
    )
    assert monthly.labels == ["2001-02", "2001-03"]
    # values are the step index: Feb 20-28 -> 0..8, Mar 1-11 -> 9..19
    assert monthly.zones[0].stats[0]["mean"] == pytest.approx(4.0)
    assert monthly.zones[0].stats[1]["mean"] == pytest.approx(14.0)


def test_period_needs_datetime_coordinate():
    """Integer time coordinates select by value but cannot be pooled by period."""
    with pytest.raises(TimeseriesInputError, match="datetime time coordinate"):
        zonal_timeseries(
            DatasetSpec(ZARR, "CDD0"),
            [BOX],
            TimeSelection(),
            limits=LIMITS,
            period="month",
        )
