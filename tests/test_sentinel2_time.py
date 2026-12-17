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
