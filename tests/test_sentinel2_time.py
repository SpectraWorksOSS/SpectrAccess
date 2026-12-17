"""Check blocked Sentinel-2 inversion against the independent scalar search."""

import numpy as np
from pyproj import Transformer
import pytest
from scipy.interpolate import CubicHermiteSpline
import xarray as xr

import spectraccess.connectors.sentinel2_cdse.imagery as s2


@pytest.mark.parametrize("latitude", [-65., 0., 52., 75.])
@pytest.mark.parametrize("direction", [-1, 1])
def test_block_matches_scalar(latitude, direction):
    transform = Transformer.from_crs(4979, 4978, always_xy=True)
    centre = np.array(transform.transform(0., latitude, 786000.))
    b = np.radians(latitude)
    velocity = direction * 7500 * np.array([-np.sin(b), 0., np.cos(b)])
    acceleration = -8 * centre / np.linalg.norm(centre)
    dt = np.arange(-30, 31, 2)[:, None]
    times = 1714564800. + dt[:, 0]
    pos = centre + velocity*dt + .5*acceleration*dt**2
    vel = velocity + acceleration*dt
    orbit = CubicHermiteSpline(times, pos, vel)

    # Crop edges, grid knots, and neighbouring centres on either side of
    # a detector seam. The first detector crosses north at the middle knot.
    x = np.array([0, 5, 5000, 9995, 10000, 10005, 15000, 19995, 20000])
    y = x[::-1]
    lon = (x - 10000) / (111320*np.cos(b))
    lat = latitude + (y - 10000) / 111320
    grid = (np.tile([359., 359.5, 0., .5, 1.], (5, 1)), 5000, 5000)
    azimuth = s2.interpolate_grid(grid, y, x, azimuth=True)
    azimuth[x > 10000] += 90
    zenith = np.linspace(.1, 6, len(x))
    actual = s2._solve_block(orbit, pos, transform, lon, lat, zenith, azimuth)
    expected = np.array([s2.imaging_time((times, pos, vel), *pixel)
                         for pixel in zip(lon, lat, zenith, azimuth)]).T
    print("max errors (s, deg)", np.max(np.abs(actual - expected), axis=1))
    np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-5)


@pytest.mark.parametrize("direction", [-1, 1])
def test_wide_block_knot_pruning_matches_exhaustive(direction):
    rng = np.random.default_rng(42)
    n = 4096
    ground = np.column_stack((np.full(n, 6378137.), rng.uniform(-55000, 55000, (n, 2))))
    look = np.column_stack((np.ones(n), rng.uniform(-.08, .08, (n, 2))))
    look /= np.linalg.norm(look, axis=1)[:, None]
    pos = np.column_stack((np.full(81, 7164137.), np.zeros(81),
                           direction*7500*np.arange(-40, 41)))
    delta = pos[:, None, :] - ground
    cosine = np.sum(delta*look, axis=2) / np.linalg.norm(delta, axis=2)
    np.testing.assert_array_equal(s2._nearest_knot(pos, ground, look), cosine.argmax(axis=0))


@pytest.mark.parametrize("middle_speed", [-10000., -9000.])
def test_stationary_endpoint_uses_scalar_bracket(middle_speed):
    times = np.arange(3.)
    pos = np.array([[7164137., y, 0.] for y in (1000., -2000., -5000.)])
    vel = np.array([[0., v, 0.] for v in (0., middle_speed, -3000.)])
    orbit = CubicHermiteSpline(times, pos, vel)
    transform = Transformer.from_crs(4979, 4978, always_xy=True)
    zero = np.zeros(2)
    result = s2._solve_block(orbit, pos, transform, zero, zero, zero, zero)
    expected = s2.imaging_time((times, pos, vel), 0., 0., 0., 0.)
    assert expected[0] > .6
    np.testing.assert_array_equal(np.array(result).T, [expected, expected])


@pytest.mark.parametrize("azimuth", [1., np.nan])
@pytest.mark.parametrize("times, anchor, message", [
    ([0., 1., 1.], 1., "increasing ephemeris"),
    ([0., 1., 2.], 3., "outside provider ephemeris"),
])
def test_block_rejects_bad_coverage(times, anchor, message, azimuth):
    grid = (np.ones((2, 2)), 5000., 5000.)
    grids = {("B02", 1, "zenith"): grid, ("B02", 1, "azimuth"): (grid[0]*azimuth, *grid[1:])}
    mask = xr.DataArray([[1]], dims=("y", "x"))
    eph = (np.array(times), np.ones((3, 3)), np.zeros((3, 3)))
    with pytest.raises(ValueError, match=message):
        s2._detector_layers(None, grids, "B02", [1], mask, mask.values, mask.values,
                            eph, {("B02", 1): {"utc_epoch": anchor}})


@pytest.mark.parametrize("detector, anchor", [(1, 1.), (0, 3.)])
def test_missing_azimuth_or_unassigned_pixel_stays_unknown(detector, anchor):
    grids = {("B02", 1, kind): (np.full((2, 2), value), 5000., 5000.)
             for kind, value in (("zenith", 5.), ("azimuth", np.nan))}
    mask = xr.DataArray([[detector]], dims=("y", "x"))
    eph = (np.arange(3.), np.ones((3, 3)), np.zeros((3, 3)))
    layers = s2._detector_layers(None, grids, "B02", [1], mask, mask.values, mask.values,
                                 eph, {("B02", 1): {"utc_epoch": anchor}})
    for kind in ("time", "residual"):
        assert np.isnan(layers[kind].values).all()


def test_detector_edge_error_by_distance():
    '''Oblique strips on a 110 km tile, including a near-nadir crossing.'''
    from scipy.spatial import cKDTree

    transform = Transformer.from_crs(4979, 4978, always_xy=True)
    t = np.arange(-30., 31., 2.)
    radius = 6378137. + 786000.
    rate = 7500. / radius
    pos = radius * np.column_stack((np.cos(rate*t), np.zeros_like(t), np.sin(rate*t)))
    vel = 7500. * np.column_stack((-np.sin(rate*t), np.zeros_like(t), np.cos(rate*t)))
    orbit = CubicHermiteSpline(1714564800. + t, pos, vel)

    def truth(y, x, offset):
        lon = (x - 55000 + offset) / 111320
        lat = (55000 - y) / 110574
        seconds = (55000 - y + 450 + .015*(x - 55000)) / 6650
        seconds += 1714564800.
        ground = np.stack(transform.transform(lon, lat, np.zeros_like(lat)), axis=-1)
        u, v, w = np.moveaxis(orbit(seconds) - ground, -1, 0)
        lo, la = np.radians([lon, lat])
        east = v*np.cos(lo) - u*np.sin(lo)
        radial = u*np.cos(lo) + v*np.sin(lo)
        north = w*np.cos(la) - radial*np.sin(la)
        up = w*np.sin(la) + radial*np.cos(la)
        return (lon, lat, np.degrees(np.arctan2(np.hypot(east, north), up)),
                np.degrees(np.arctan2(east, north)) % 360, seconds)

    errors = []
    gy, gx = np.mgrid[:23, :23] * 5000.
    for offset in (-110000, 11000, 110000):
        _, _, z, a, _ = truth(gy, gx, offset)
        strip = np.abs(gx - 55000 - .18*(gy - 55000)) <= 11500
        edge = s2._edge_directions(*[(np.where(strip, angle, np.nan), 5000., 5000.)
                                     for angle in (z, a)])
        y = np.arange(5., 110000, 100.)
        x = 55000 + .18*(y - 55000) + np.where(np.arange(y.size) % 2, 12495, -12495)
        ok, zen, azi, reach = edge(y, x)
        assert ok.all()
        lon, lat, tz, ta, seconds = truth(y, x, offset)
        nearest = cKDTree(np.column_stack((gy[strip], gx[strip]))).query(np.column_stack((y, x)))[1]
        row = [reach]
        for zz, aa in ((zen, azi), (z[strip][nearest], a[strip][nearest])):
            solved, _ = s2._solve_block(orbit, pos, transform, lon, lat, zz, aa)
            row.extend((abs(zz - tz), abs((aa - ta + 180) % 360 - 180), abs(solved - seconds)))
        errors.append(np.column_stack(row))
    data = np.vstack(errors)
    for lower, upper in ((0, 2500), (2500, 5000), (5000, 7072)):
        sample = data[(data[:, 0] >= lower) & (data[:, 0] < upper)]
        print(lower, upper, len(sample), "max errors (zenith, azimuth, seconds), fit then nearest",
              sample[:, 1:].max(axis=0))
    assert np.all(data[:, 1:4].max(axis=0) < [0.00015, 0.0024, 0.000022])
    assert np.all(data[:, 1:4].max(axis=0) < data[:, 4:].max(axis=0))


def test_detector_edge_preserves_complete_cells_and_refuses_unsupported_points():
    z = np.array([[1., 2., np.nan], [3., 4., np.nan], [5., 6., np.nan]])
    a = np.array([[359., 1., np.nan], [357., 3., np.nan], [355., 5., np.nan]])
    grids = {("B02", 1, kind): (values, 5000., 5000.)
             for kind, values in (("zenith", z), ("azimuth", a))}
    rows = np.array([[25.], [5700.]])
    cols = np.array([[45., 3500., 6500., 10005.]])
    mask = xr.DataArray(np.ones((2, 4)), dims=("y", "x"))
    layers = s2._detector_layers(None, grids, "B02", [1], mask, rows, cols, ([], [], []), {})
    for kind in ("zenith", "azimuth"):
        expected = s2.interpolate_grid(grids["B02", 1, kind], rows, cols, azimuth=kind == "azimuth")
        actual = layers[kind].values[0]
        np.testing.assert_array_equal(actual[:, :2].view("uint64"), expected[:, :2].view("uint64"))
        assert np.isfinite(actual[:, 2]).all()
        assert np.isnan(actual[:, 3]).all()
    z[:, 1] = np.nan
    evaluate = s2._edge_directions(grids["B02", 1, "zenith"], grids["B02", 1, "azimuth"])
    assert not evaluate([25.], [45.])[0].any()  # only collinear support
