"""Experimental local Sentinel-2 L1C SAFE described-sample reader.

Sources: ESA S2 PSD 15.1 (datation, angle grids, spectral information),
https://sentiwiki.copernicus.eu/web/s2-processing (PB 04.00 offsets).
Sun-grid inversion is deliberately not claimed exact.
"""

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import numpy as np
from scipy.interpolate import RegularGridInterpolator
import xarray as xr

from spectraccess.core.assumptions import AssumptionBasis, AssumptionRecord
from spectraccess.core.imagery import describe, imagery, measurement_group, unknown
from spectraccess.core.imagery.raster import _read_band
from .processing import processing_steps
from .detectors import read_gml_mask

BANDS = ["B01", "B02", "B03", "B04", "B05", "B06", "B07", "B08", "B8A", "B09", "B10", "B11", "B12"]
SUN_ASSUMPTION = AssumptionRecord(
    "s2_sun_grid_inversion", "Bilinear interpolation of per-tile 5 km Sun_Angles_Grid; "
    "ESA per-pixel basis "
    "unverified; radiance inversion is not exact.", AssumptionBasis.OPERATOR_DECLARED,
    "ESA processor per-pixel sun-zenith basis is established and implemented.",
)
SUN_CLIP = AssumptionRecord(
    "s2_sun_zenith_clip", "Provider reflectance processing clips sun zenith at 70 degrees; "
    "https://sentiwiki.copernicus.eu/web/s2-products", AssumptionBasis.DOCUMENTED,
    "Provider revises its published sun-zenith convention.",
)
EDGE_ASSUMPTION = AssumptionRecord(
    "s2_detector_edge", "Where view_extrapolated is 1, fit local planes to east/up and "
    "north/up on paired nodes of this detector within 2.5 grid steps of cell centre. "
    "view_extrapolation_distance is distance to nearest paired node, limited to one "
    "cell diagonal. Synthetic maxima on 3300 strip-edge samples with 5 km grids: "
    "0.00015 degree zenith, 0.0024 degree azimuth, 0.000022 s LOS time. "
    "These are test results, not bounds on provider data.", AssumptionBasis.OPERATOR_DECLARED,
    "Provider supplies per-pixel directions or validated edge errors.",
)
TIME_ASSUMPTION = AssumptionRecord(
    "s2_los_time", "L1C pixel LOS inversion through a cubic Hermite provider orbit, "
    "checked against band/detector datation coverage. LOS uses WGS84 ellipsoid height 0 m; "
    "terrain height and angle interpolation affect time; "
    "relative B02/B03/B04 delays checked against published 0.527/1.005 s with a "
    "0.05 s fixture envelope. This is not an absolute-time uncertainty or standard deviation; "
    "no provider per-pixel time uncertainty is available.", AssumptionBasis.OPERATOR_DECLARED,
    "Provider L1C to L1B pixel mapping and timing uncertainty are available.",
)


def xml(path):
    """Strip namespace prefixes, including documents with qualified children."""
    root = ET.parse(path).getroot()
    for el in root.iter():
        el.tag = el.tag.rsplit("}", 1)[-1]
    return root


def text(root, name):
    el = root.find(".//" + name)
    if el is None or el.text is None:
        raise ValueError(f"missing provider field {name}")
    return el.text.strip()


def parse_product(path):
    root = xml(path)
    quant = float(text(root, "QUANTIFICATION_VALUE"))
    if quant <= 0:
        raise ValueError("QUANTIFICATION_VALUE must be positive")
    baseline = text(root, "PROCESSING_BASELINE")
    offsets = {BANDS[int(el.attrib["band_id"])]: float(el.text)
               for el in root.iter("RADIO_ADD_OFFSET")}
    e0 = {BANDS[int(el.attrib["bandId"])]: float(el.text)
          for el in root.iter("SOLAR_IRRADIANCE")}
    return root, quant, baseline, offsets, e0, float(text(root, "U"))


def spectral_responses(product, *, baseline, unit, product_id):
    """Keep embedded SRF identity, without assigning ESA's external version."""
    result = {}
    for el in product.iter("Spectral_Information"):
        band = BANDS[int(el.attrib["bandId"])]
        response = el.find("Spectral_Response")
        if response is None:
            continue
        values = np.fromstring(text(response, "VALUES"), sep=" ")
        start = float(text(el, "Wavelength/MIN"))
        step = float(text(response, "STEP"))
        result[f"embedded_{band}"] = xr.Dataset({
            "wavelength": ("wavelength_sample", start + step * np.arange(len(values)),
                           {"units": "nm", "basis": "published", "uncertainty_status": "unknown"}),
            "response": (("band", "wavelength_sample"), values[None],
                         {"units": "1", "basis": "published", "uncertainty_status": "unknown"}),
        }, coords={"band": [band]}, attrs={
            "representation": "tabulated", "source": "product Spectral_Information",
            "identity": json.dumps(["embedded", baseline, unit, product_id]),
            "flight_unit": unit, "processing_baseline": baseline,
            "normalisation": "as published", "step_nm": step,
        })
    return result


def angle_grids(tile):
    """Return distinct sun and per-(band, detector) angle grids with step sizes."""
    result = {}
    for el in tile.iter():
        if el.tag not in {"Sun_Angles_Grid", "Viewing_Incidence_Angles_Grids"}:
            continue
        band = BANDS[int(el.attrib["bandId"])] if "bandId" in el.attrib else None
        detector = int(el.attrib["detectorId"]) if "detectorId" in el.attrib else None
        for tag in ("Zenith", "Azimuth"):
            part = el.find(tag)
            values = np.array([np.fromstring(row.text, sep=" ") for row in part.findall(".//VALUES")])
            result[(band, detector, tag.lower())] = (
                values, float(text(part, "ROW_STEP")), float(text(part, "COL_STEP")))
    return result


def interpolate_grid(grid, row_m, col_m, *, azimuth=False):
    """Bilinear tie-point evaluation, no extrapolation or filling missing nodes.

    Azimuth interpolates circular components across north. Missing provider
    nodes remain NaN; a detector is never substituted for another detector.
    """
    values, dy, dx = grid
    axes = (np.arange(values.shape[0]) * dy, np.arange(values.shape[1]) * dx)
    points = np.stack(np.broadcast_arrays(row_m, col_m), axis=-1)
    def interp(v):
        return RegularGridInterpolator(axes, v, bounds_error=False, fill_value=np.nan)(points)
    if azimuth:
        radians = np.radians(values)
        return np.degrees(np.arctan2(interp(np.sin(radians)), interp(np.cos(radians)))) % 360
    return interp(values)


def gps_epoch(value):
    """GPS timestamp to UTC for Sentinel-2 era (2015 onward)."""
    timestamp = value.strip().replace("Z", "+00:00")
    # Python 3.10 accepts only three or six fractional digits. Provider
    # GPS_TIME fields also contain five; padding preserves their value.
    timestamp = re.sub(r"\.([0-9]{1,5})(?=[+-]|$)",
                       lambda match: "." + match[1].ljust(6, "0"), timestamp)
    stamp = datetime.fromisoformat(timestamp)
    stamp = stamp.replace(tzinfo=timezone.utc)
    day = stamp.strftime("%Y-%m-%d")
    leap = 18 if day >= "2017-01-01" else 17 if day >= "2015-07-01" else 16
    return stamp.timestamp() - leap


def parse_datation(datastrip):
    """Preserve per-band/detector GPS reference and L1B reference line."""
    result = {}
    for el in datastrip.iter("Band_Time_Stamp"):
        band = BANDS[int(el.attrib["bandId"])]
        for det in el.findall("Detector"):
            result[(band, int(det.attrib["detectorId"]))] = {
                "gps_time": text(det, "GPS_TIME"),
                "utc_epoch": gps_epoch(text(det, "GPS_TIME")),
                "reference_line": float(text(det, "REFERENCE_LINE")),
            }
    return result


def ephemeris(datastrip):
    times, positions, velocities = [], [], []
    for pt in datastrip.iter("GPS_Point"):
        p, v = pt.find("POSITION_VALUES"), pt.find("VELOCITY_VALUES")
        if p is None or v is None:
            continue
        scale = {"mm": .001, "mm/s": .001, "m": 1., "m/s": 1.}
        times.append(gps_epoch(text(pt, "GPS_TIME")))
        positions.append(np.fromstring(p.text, sep=" ") * scale[p.get("unit", "mm")])
        velocities.append(np.fromstring(v.text, sep=" ") * scale[v.get("unit", "mm/s")])
    order = np.argsort(times)
    return np.asarray(times)[order], np.asarray(positions)[order], np.asarray(velocities)[order]


def imaging_time(eph, lon, lat, zenith_deg, azimuth_deg, *, anchor=None, height=0.):
    """Port of cubic-Hermite LOS inversion; returns UTC epoch s, residual deg.

    Numerical search is not a timing uncertainty estimate. Anchor checks that
    band/detector datation belongs to the provider orbit coverage.
    """
    from pyproj import Transformer
    times, pos, vel = eph
    if len(times) < 3 or np.any(np.diff(times) <= 0):
        raise ValueError("at least three increasing ephemeris points required")
    g = np.array(Transformer.from_crs(4979, 4978, always_xy=True).transform(lon, lat, height))
    lo, la, z, a = np.radians([lon, lat, zenith_deg, azimuth_deg])
    east = np.array([-np.sin(lo), np.cos(lo), 0])
    north = np.array([-np.sin(la)*np.cos(lo), -np.sin(la)*np.sin(lo), np.cos(la)])
    up = np.array([np.cos(la)*np.cos(lo), np.cos(la)*np.sin(lo), np.sin(la)])
    look = np.sin(z)*np.sin(a)*east + np.sin(z)*np.cos(a)*north + np.cos(z)*up
    def angle(s):
        d = s - g
        return np.degrees(np.arccos(np.clip((d @ look) / np.linalg.norm(d, axis=-1), -1., 1.)))
    def orbit(t):
        k = np.clip(np.searchsorted(times, t) - 1, 0, len(times)-2)
        h = times[k+1] - times[k]
        x = ((t-times[k])/h)[:, None]
        return ((2*x**3-3*x**2+1)*pos[k] + (x**3-2*x**2+x)*h[:, None]*vel[k]
                + (-2*x**3+3*x**2)*pos[k+1] + (x**3-x**2)*h[:, None]*vel[k+1])
    k = int(np.argmin(angle(pos)))
    if anchor is not None:
        # Datation identifies the pass; never extrapolate the orbit.
        if not times[0] <= anchor <= times[-1]:
            raise ValueError("band/detector datation outside provider ephemeris")
    low, high = times[max(k-1, 0)], times[min(k+1, len(times)-1)]
    for _ in range(3):
        grid = np.linspace(low, high, 2001)
        angles = angle(orbit(grid))
        j = int(np.argmin(angles))
        low, high = grid[max(j-2, 0)], grid[min(j+2, len(grid)-1)]
    return float(grid[j]), float(angles[j])


def _dot(a, b):
    return np.einsum("ij,ij->i", a, b)


def _nearest_knot(pos, ground, look):
    """Same angular search as imaging_time, pruning distant orbit knots."""
    # Moving from the block centre to any pixel changes the direction to a
    # knot by at most the angular radius of the enclosing sphere at that knot.
    # Adding the spread of look directions bounds the change in LOS angle.
    centre = ground.mean(axis=0)
    radius = np.linalg.norm(ground - centre, axis=1).max()
    delta = pos - centre
    distance = np.linalg.norm(delta, axis=1)
    direction = look[0]
    spread = np.linalg.norm(look - direction, axis=1).max()
    error = 2*np.arcsin(min(1., spread/2)) + np.arcsin(
        radius / np.maximum(distance, max(radius, 1.)))
    error[distance <= radius] = np.pi
    angle = np.arccos(np.clip((delta @ direction) / distance, -1., 1.))
    candidates = np.flatnonzero(angle - error <= (angle + error).min() + 1e-7)
    best = np.full(len(look), -np.inf)
    index = np.zeros(len(look), dtype=int)
    for k in candidates:
        d = pos[k] - ground
        cosine = _dot(d, look) / np.sqrt(_dot(d, d))
        better = cosine > best
        index[better] = k
        np.maximum(best, cosine, out=best)
    return index


def _decreasing_slope(orbit, k, d, look):
    """Certify a single maximum (possibly an endpoint) across both cubics."""
    # Acceleration is linear on each segment, so its norm peaks at an end.
    h = np.diff(orbit.x)
    left = 2*orbit.c[1]
    right = left + 6*orbit.c[0]*h[:, None]
    acc = np.maximum(np.linalg.norm(left, axis=1), np.linalg.norm(right, axis=1))
    before, after = np.maximum(k-1, 0), np.minimum(k, len(h)-1)
    span = np.maximum(h[before], h[after])
    a = np.maximum(acc[before], acc[after])
    v = orbit(orbit.x, 1)[k]
    speed = np.sqrt(_dot(v, v))
    fastest = speed + a*span
    slowest = np.maximum(0., speed - a*span)
    distance = np.sqrt(_dot(d, d)) + fastest*span
    projection = _dot(d, look) - fastest*span
    # Bound the derivative of the scaled slope from above. The two
    # acceleration terms combine to a dot product with |d|^2 times the
    # component of look perpendicular to d. (d.v)' = v.v + d.acc.
    radial = np.abs(_dot(d, v)) + span*(fastest**2 + distance*a)
    return a*distance**2 + fastest*radial < projection*slowest**2


def _solve_block(orbit, pos, transformer, lon, lat, zenith, azimuth, *, velocities=None):
    ground = np.column_stack(transformer.transform(lon, lat, np.zeros_like(lon)))
    lo, la, z, a = np.radians([lon, lat, zenith, azimuth])
    east, north, up = np.sin(z)*np.sin(a), np.sin(z)*np.cos(a), np.cos(z)
    radial = up*np.cos(la) - north*np.sin(la)
    look = np.column_stack((radial*np.cos(lo) - east*np.sin(lo),
                            radial*np.sin(lo) + east*np.cos(lo),
                            up*np.sin(la) + north*np.cos(la)))
    times = orbit.x
    k = _nearest_knot(pos, ground, look)
    low, high = times[np.maximum(k-1, 0)], times[np.minimum(k+1, len(times)-1)]
    t = times[k]
    knot = pos[k] - ground
    safe = _decreasing_slope(orbit, k, knot, look)
    # Maximise cos(angle) = dot(d, look)/|d| within the scalar bracket.
    # Newton's method on its derivative multiplied by |d|^3 avoids arccos
    # roundoff near perfect alignment. Never evaluate outside coverage.
    for _ in range(8):
        d, v, acc = orbit(t) - ground, orbit(t, 1), orbit(t, 2)
        dd, dv = _dot(d, d), _dot(d, v)
        dl, vl = _dot(d, look), _dot(v, look)
        slope = vl*dd - dl*dv
        curvature = _dot(acc, look)*dd + vl*dv - dl*(_dot(v, v) + _dot(d, acc))
        safe &= curvature < 0
        step = np.divide(slope, curvature, out=np.zeros_like(t), where=safe)
        updated = np.clip(t - step, low, high)
        # A root between adjacent epoch floats can alternate between them.
        converged = np.abs(updated - t) <= np.spacing(np.abs(t))
        if converged.all():
            break
        t = updated
    d = orbit(t) - ground
    cosine = _dot(d, look)/np.sqrt(_dot(d, d))
    residual = np.degrees(np.arccos(np.clip(cosine, -1., 1.)))
    # Allow roundoff in the two normalised dot products near a knot.
    knot_cosine = _dot(knot, look)/np.sqrt(_dot(knot, knot))
    safe &= converged & (cosine >= knot_cosine - 4*np.finfo(float).eps)
    if not safe.all():
        eph = (times, pos, orbit(times, 1) if velocities is None else velocities)
        for i in np.flatnonzero(~safe):
            t[i], residual[i] = imaging_time(eph, lon[i], lat[i], zenith[i], azimuth[i])
    return t, residual


def _edge_directions(zenith, azimuth):
    """Build local tangent-plane fits only for incomplete detector cells."""
    from scipy.spatial import cKDTree

    z, dy, dx = zenith
    a = azimuth[0]
    if z.shape != a.shape or (dy, dx) != azimuth[1:]:
        return None
    valid = np.isfinite(z) & np.isfinite(a) & (z >= 0) & (z < 90)
    nodes = np.argwhere(valid)
    if len(nodes) < 3 or valid.all():
        return None
    tree = cKDTree(nodes * (dy, dx))
    # Divide horizontal look components by up. These slopes vary nearly
    # linearly across track, even when the bearing swings through north.
    bearing = np.radians(a[valid])
    slopes = np.tan(np.radians(z[valid]))[:, None] * np.column_stack(
        (np.sin(bearing), np.cos(bearing)))
    shape = np.array(z.shape) - 1
    planes = np.full((*shape, 3, 2), np.nan)
    for row, col in np.ndindex(*shape):
        if valid[row:row+2, col:col+2].all():
            continue
        offsets = nodes - (row + .5, col + .5)
        nearby = np.sum(offsets**2, axis=1) <= 2.5**2
        if nearby.sum() < 3:
            continue
        design = np.column_stack((np.ones(nearby.sum()), offsets[nearby]))
        fit, _, rank, _ = np.linalg.lstsq(design, slopes[nearby], rcond=None)
        if rank == 3:
            planes[row, col] = fit

    def evaluate(rows, cols):
        points = np.column_stack((rows, cols))
        ij = points / (dy, dx)
        cells = np.clip(ij.astype(int), 0, shape - 1)
        coefficients = planes[tuple(cells.T)]
        offsets = ij - cells - .5
        east, north = (coefficients[:, 0] + np.einsum(
            "ij,ijk->ik", offsets, coefficients[:, 1:])).T
        distance = tree.query(points)[0]
        supported = ((ij >= 0) & (ij <= shape)).all(axis=1) & (distance <= np.hypot(dy, dx))
        supported &= np.isfinite(east) & np.isfinite(north)
        return (supported, np.degrees(np.arctan(np.hypot(east, north))),
                np.degrees(np.arctan2(east, north)) % 360, distance)

    return evaluate


def _detector_layers(raw, grids, band, detectors, mask, row_m, col_m, eph, datation):
    """Evaluate native pixels once. Expand the masked detector axis on demand."""
    import dask.array as da
    from pyproj import Transformer
    from scipy.interpolate import CubicHermiteSpline

    times, pos, vel = eph
    solve = len(times) >= 3 and all((band, d) in datation for d in detectors)
    layers = {kind: np.full(mask.shape, np.nan) for kind in ("zenith", "azimuth")}
    layers["reach"] = np.full(mask.shape, np.nan, dtype=np.float32)
    if solve:
        layers.update(time=np.full(mask.shape, np.nan), residual=np.full(mask.shape, np.nan))
    used_edge = False
    orbit = None
    for det in detectors:
        indices = np.flatnonzero(mask.values == det)
        edge = None
        checked = False
        for start in range(0, indices.size, 32768):
            y, x = np.unravel_index(indices[start:start+32768], mask.shape)
            for kind in ("zenith", "azimuth"):
                layers[kind][y, x] = interpolate_grid(
                    grids[band, det, kind], row_m[y, 0], col_m[0, x], azimuth=kind == "azimuth")
            complete = np.isfinite(layers["zenith"][y, x]) & np.isfinite(layers["azimuth"][y, x])
            layers["reach"][y, x] = np.where(complete, -1, np.nan)
            if not complete.all():
                if not checked:
                    edge = _edge_directions(grids[band, det, "zenith"], grids[band, det, "azimuth"])
                    checked = True
                if edge is not None:
                    r, c = y[~complete], x[~complete]
                    ok, z, a, distance = edge(row_m[r, 0], col_m[0, c])
                    used_edge |= bool(ok.any())
                    r, c = r[ok], c[ok]
                    layers["zenith"][r, c] = z[ok]
                    layers["azimuth"][r, c] = a[ok]
                    layers["reach"][r, c] = distance[ok]
            valid = np.isfinite(layers["zenith"][y, x])
            if not solve or not valid.any():
                continue
            if orbit is None:
                if np.any(np.diff(times) <= 0):
                    raise ValueError("at least three increasing ephemeris points required")
                orbit = CubicHermiteSpline(times, pos, vel)
                transformer = Transformer.from_crs(4979, 4978, always_xy=True)
            if not times[0] <= datation[band, det]["utc_epoch"] <= times[-1]:
                raise ValueError("band/detector datation outside provider ephemeris")
            valid &= np.isfinite(layers["azimuth"][y, x])
            if not valid.any():
                continue
            y, x = y[valid], x[valid]
            layers["time"][y, x], layers["residual"][y, x] = _solve_block(
                orbit, pos, transformer, raw.longitude.values[y, x], raw.latitude.values[y, x],
                layers["zenith"][y, x], layers["azimuth"][y, x], velocities=vel)
    chunks = (512, 512)
    selected = da.from_array(mask.values, chunks=chunks) == np.array(detectors)[:, None, None]
    arrays = {name: xr.DataArray(da.where(selected, da.from_array(values, chunks=chunks), np.nan),
                               dims=("detector", "y", "x"), coords=dict(mask.coords, detector=detectors))
              for name, values in layers.items()}
    # A pixel can coincide with a valid node in an incomplete cell. Keep a
    # separate flag so zero distance cannot hide use of the fitted plane.
    reach = arrays.pop("reach")
    arrays["view_extrapolated"] = (reach >= 0).astype("float32").where(reach.notnull())
    arrays["view_extrapolation_distance"] = reach.where(reach >= 0)
    arrays["view_extrapolated"].attrs["has_estimates"] = int(used_edge)
    return arrays


def read_imagery(root, *, bands=None, bounds=None, collection=None, external_srfs=None):
    """Read L1C SAFE native groups. Bounds are lon/lat, read before evaluation.

    Missing MTD_TL/MTD_DS or detector masks produce explicit unknowns. External
    SRFs are separate entries supplied by callers, never substituted silently.
    For a multi-tile product choose an extracted single granule explicitly.

    Centre and footprint coordinates share read-only NumPy storage across
    bands. Make a deep copy to edit them. Masked per-detector view angles,
    times and residuals use lazy arrays to avoid storing empty detector
    planes. Select the desired subset and call .load() before .item() or
    editing through .values, which otherwise produces a temporary array.
    """
    root = Path(root)
    product_path = root / "MTD_MSIL1C.xml"
    product, quant, baseline, offsets, e0, u = parse_product(product_path)
    tiles = list(root.glob("GRANULE/*/MTD_TL.xml"))
    if len(tiles) > 1:
        raise ValueError("read one tile at a time")
    tile = xml(tiles[0]) if tiles else None
    grids = angle_grids(tile) if tile is not None else {}
    strips = list(root.glob("DATASTRIP/*/MTD_DS.xml"))
    strip = xml(strips[0]) if len(strips) == 1 else None
    datation = parse_datation(strip) if strip is not None else {}
    eph = ephemeris(strip) if strip is not None else ([], [], [])
    files = {}
    for path in root.rglob("*.jp2"):
        match = re.search(r"_(B(?:\d{2}|8A))(?:_\d+m)?\.jp2$", path.name)
        if match and "MSK_" not in path.name:
            if match[1] in files:
                raise ValueError("ambiguous duplicate native band raster")
            files[match[1]] = path
    selected = list(bands) if bands is not None else [b for b in BANDS if b in files]
    unit_el = product.find(".//SPACECRAFT_NAME")
    unit = unit_el.text if unit_el is not None else "unstated"
    geometry = {}
    groups = {}
    for band in selected:
        raw = _read_band(files[band], bounds=bounds, geometry=geometry)
        from affine import Affine
        transform = Affine(*json.loads(raw.attrs["transform"]))
        resolution = int(round(abs(transform.a)))
        if tile is not None:
            positions = [p for p in tile.iter("Geoposition") if int(p.attrib["resolution"]) == resolution]
            if len(positions) != 1:
                raise ValueError("MTD_TL lacks a unique native-resolution geoposition")
            position = positions[0]
            expected_x = float(text(position, "ULX")) + raw.x.values[0]*resolution
            expected_y = float(text(position, "ULY")) - raw.y.values[0]*resolution
            if not (np.isclose(transform.c, expected_x, rtol=0, atol=1e-5)
                    and np.isclose(transform.f, expected_y, rtol=0, atol=1e-5)
                    and transform.b == transform.d == 0 and transform.e == -resolution
                    and raw.attrs["crs"] == text(tile, "HORIZONTAL_CS_CODE")):
                raise ValueError("native raster grid differs from MTD_TL")
        if float(baseline) >= 4 and band not in offsets:
            raise ValueError(f"RADIO_ADD_OFFSET missing at PB {baseline}: {band}")
        offset = offsets.get(band, 0.)
        rho = (raw.dn.where(raw.dn != 0) + offset) / quant
        coords = {"y": raw.y, "x": raw.x}
        descriptors = {}
        row_m = (raw.y.values[:, None] + .5) * resolution
        col_m = (raw.x.values[None, :] + .5) * resolution
        for kind, key in (("zenith", "sun_zenith"), ("azimuth", "sun_azimuth")):
            grid = grids.get((None, None, kind))
            if grid is not None:
                values = interpolate_grid(grid, row_m, col_m, azimuth=kind == "azimuth")
                descriptors[key] = describe(xr.DataArray(values, dims=("y", "x"), coords=coords),
                    basis="interpolated_from_provider_grid", source=str(tiles[0]),
                    interpolation="bilinear circular" if kind == "azimuth" else "bilinear", units="degree")
            else:
                descriptors[key] = unknown("MTD_TL sun grid absent", units="degree")
        sza = descriptors["sun_zenith"].clip(max=70)
        conversion = {"solar_spectrum": "provider SOLAR_IRRADIANCE; spectrum identity unstated in SAFE",
                      "solar_irradiance": e0.get(band), "U": u,
                      "sun_angle_convention": "bilinear per-tile 5 km sun grid, SZA clipped at 70 degree",
                      "exactness": "not_exact", "sun_zenith_source": str(tiles[0]) if tiles else "unknown"}
        rad = rho * e0[band] * u * np.cos(np.radians(sza)) / np.pi
        chain = [{"kind": "calibration", "actor": "ESA", "processor": "MSI L1C",
                  "parameters": {"QUANTIFICATION_VALUE": quant, "RADIO_ADD_OFFSET": offset,
                                 "processing_baseline": baseline, "collection": collection,
                                 "flight_unit": unit}},
                 {"kind": "orthorectification", "actor": "ESA", "processor": "MSI L1C",
                  "parameters": {"source": "https://sentiwiki.copernicus.eu/web/s2-processing"}}]
        chain[1:1] = processing_steps(baseline, collection)
        group = measurement_group({
            "toa_reflectance": describe(rho.expand_dims(band=[band]), basis="evaluated_from_provider_model",
                                        source=str(product_path), units="1", sun_normalisation="true_rho_with_70_degree_clip"),
            "radiance": describe(rad.expand_dims(band=[band]), basis="evaluated_from_provider_model",
                                 source=str(product_path), units="W m-2 sr-1 um-1", assumptions=[SUN_ASSUMPTION, SUN_CLIP],
                                 conversion=json.dumps(conversion)),
        }, primary="toa_reflectance", geometry_kind="map_grid", processing_chain=chain,
           provider_level="L1C", sensor="MSI", flight_unit=unit,
           processing_baseline=baseline, **raw.attrs)
        for name in raw.data_vars:
            if name != "dn":
                group[name] = raw[name]
        group.update(descriptors)
        group["solar_irradiance"] = describe(xr.DataArray([e0[band]], dims="band", coords={"band": [band]}),
                                            basis="published", units="W m-2 um-1", source=str(product_path))
        group["earth_sun_distance_factor"] = describe(xr.DataArray(u), basis="published", units="1",
                                                       source=str(product_path), provider_field="U")
        detectors = sorted({d for b, d, _ in grids if b == band})
        mask_paths = list(root.rglob(f"MSK_DETFOO_{band}.jp2"))
        mask = None
        if len(mask_paths) == 1:
            candidate = _read_band(mask_paths[0], bounds=bounds, geometry=None)
            if candidate.attrs["transform"] == raw.attrs["transform"] and candidate.dn.shape == raw.dn.shape:
                mask = candidate.dn
                group["detector_index"] = describe(mask, basis="published", source=str(mask_paths[0]), units="1")
        if mask is None:
            gml_paths = list(root.rglob(f"MSK_DETFOO_{band}.gml"))
            if len(gml_paths) == 1:
                mask = read_gml_mask(gml_paths[0], shape=raw.dn.shape, transform=transform,
                                     crs=raw.attrs["crs"]).assign_coords(y=raw.y, x=raw.x)
                group["detector_index"] = describe(mask, basis="evaluated_from_provider_model", source=str(gml_paths[0]),
                    units="1", evaluation="provider polygons rasterised at native pixel centres")
        if detectors:
            arrays = (_detector_layers(raw, grids, band, detectors, mask, row_m, col_m, eph, datation)
                      if mask is not None else {})
            assumptions = []
            if mask is not None:
                if arrays["view_extrapolated"].attrs["has_estimates"]:
                    assumptions.append(EDGE_ASSUMPTION)
                group["view_extrapolated"] = describe(arrays["view_extrapolated"],
                    basis="evaluated_from_provider_model", source=str(tiles[0]), units="1",
                    assumptions=assumptions, meaning="0 bilinear, 1 local direction fit, NaN unavailable")
                group["view_extrapolation_distance"] = describe(arrays["view_extrapolation_distance"],
                    basis="evaluated_from_provider_model", source=str(tiles[0]), units="m",
                    assumptions=assumptions, meaning="distance to nearest paired detector node for fitted pixels")

            for kind in ("zenith", "azimuth"):
                if mask is None:
                    values = np.stack([interpolate_grid(grids[(band, d, kind)], row_m, col_m,
                                                        azimuth=kind == "azimuth") for d in detectors])
                    arrays[kind] = xr.DataArray(values, dims=("detector", "y", "x"),
                                                coords=dict(coords, detector=detectors))
                group["view_" + kind] = describe(arrays[kind],
                    basis="evaluated_from_provider_model" if assumptions else "interpolated_from_provider_grid",
                    source=str(tiles[0]), units="degree", assumptions=assumptions,
                    interpolation=("bilinear per detector with local fits where view_extrapolated is 1"
                                   if assumptions else "bilinear per detector; no filling"))
            if "time" in arrays:
                group["time"] = describe(arrays["time"],
                    basis="evaluated_from_provider_model", assumptions=[TIME_ASSUMPTION, *assumptions],
                    relative_band_delay_check_envelope_s=0.05,
                    absolute_time_uncertainty="unknown",
                    source="MTD_DS GPS_Point + Band_Time_Stamp; MTD_TL angles", units="seconds since 1970-01-01 00:00:00 UTC")
                group["time_los_residual"] = arrays["residual"].assign_attrs(
                    units="degree", meaning="fit residual, not uncertainty")
            else:
                group["time"] = unknown("ephemeris, band/detector datation or native detector mask missing")
        else:
            for name in ("view_zenith", "view_azimuth", "time"):
                group[name] = unknown("MTD_TL per-band/detector angle grids missing")
        if "detector_index" not in group:
            group["detector_index"] = unknown("native detector mask missing", units="1")
        for name, unit in (("view_extrapolated", "1"), ("view_extrapolation_distance", "m")):
            if name not in group:
                group[name] = unknown("native detector mask or view grids missing", units=unit)
        # Every evaluated descriptor is band-specific before native-grid concat.
        for name in ("view_zenith", "view_azimuth", "time", "detector_index", "time_los_residual",
                     "view_extrapolated", "view_extrapolation_distance"):
            if name in group:
                group[name] = group[name].expand_dims(band=[band])
        groups.setdefault(f"r{resolution}m", []).append(group)
    combined = {}
    for name, parts in groups.items():
        if any(p.attrs["transform"] != parts[0].attrs["transform"] or
               p.attrs["crs"] != parts[0].attrs["crs"] or p.toa_reflectance.shape[1:] != parts[0].toa_reflectance.shape[1:]
               for p in parts):
            raise ValueError("native bands at the same resolution must share a grid")
        # Keep identical geometry shared across bands during concatenation.
        shared = ("longitude", "latitude", "footprint_longitude", "footprint_latitude")
        variables = [v for v in parts[0].data_vars if v not in shared]
        combined[name] = xr.concat(parts, dim="band", data_vars=variables, coords="minimal",
                                   compat="override", join="outer")
        for variable in shared:
            combined[name][variable] = parts[0][variable].expand_dims(band=combined[name].band)
        # Attribute dictionaries cannot broadcast. Keep complete provenance keyed
        # by band; only identical attributes also appear at variable scope.
        for variable in combined[name].data_vars:
            records = {str(p.band.values[0]): dict(p[variable].attrs) for p in parts
                       if variable in p and "basis" in p[variable].attrs}
            if len(records) != len(parts):
                continue
            shared = {k: v for k, v in next(iter(records.values())).items()
                      if all(record.get(k) == v for record in records.values())}
            shared.setdefault("basis", "unknown")
            shared.setdefault("uncertainty_status", "unknown")
            shared.update(provenance_scope="per_band", per_band_metadata=json.dumps(records, sort_keys=True))
            combined[name][variable].attrs = shared
        chain = []
        for part in parts:
            for step in json.loads(part.attrs["stage"])["processing_chain"]:
                step["parameters"]["bands"] = part.band.values.tolist()
                chain.append(step)
        stage = json.loads(combined[name].attrs["stage"])
        stage["processing_chain"] = chain
        combined[name].attrs["stage"] = json.dumps(stage)
        conversions = {str(p.band.values[0]): json.loads(p.radiance.attrs["conversion"]) for p in parts}
        combined[name]["radiance"].attrs["conversion"] = json.dumps({
            "solar_spectrum": "provider band irradiances; source spectrum unstated in SAFE",
            "sun_angle_convention": "bilinear per-tile 5 km sun grid, SZA clipped at 70 degree",
            "solar_irradiance_variable": "solar_irradiance", "U_variable": "earth_sun_distance_factor",
            "per_band_parameters": conversions, "exactness": "not_exact",
        })
    srfs = spectral_responses(product, baseline=baseline, unit=unit, product_id=root.name)
    srfs.update(external_srfs or {})
    tree = imagery(combined, spectral_responses=srfs, sensor="MSI", product_id=root.name)
    # Provider XML preserved verbatim, including coefficients not interpreted here.
    tree["/provider_models"] = xr.DataTree(xr.Dataset(attrs={
        "product_xml": product_path.read_text(encoding="utf-8"),
        "tile_xml": tiles[0].read_text(encoding="utf-8") if tiles else "unstated",
        "datastrip_xml": strips[0].read_text(encoding="utf-8") if len(strips) == 1 else "unstated",
        "datation": json.dumps({f"{b}/{d}": v for (b, d), v in datation.items()}),
    }))
    return tree
