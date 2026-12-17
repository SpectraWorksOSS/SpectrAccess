"""Optional rasterio input, retaining native pixel corners and CRS."""

import json

import numpy as np
import xarray as xr

from .model import describe


def read_band(path, *, bounds=None):
    """Read one local band, optionally only a whole-pixel geographic window."""
    return _read_band(path, bounds=bounds, geometry={})


def _read_band(path, *, bounds, geometry):
    """Share geometry within a read, or skip it for mask-only windows."""
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import Window, from_bounds

    with rasterio.open(path) as src:
        if src.crs is None:
            raise ValueError(f"raster lacks CRS: {path}")
        window = Window(0, 0, src.width, src.height)
        if bounds is not None:
            projected = transform_bounds("EPSG:4326", src.crs, *bounds, densify_pts=21)
            raw = from_bounds(*projected, transform=src.transform)
            left, top = np.floor([raw.col_off, raw.row_off]).astype(int)
            right, bottom = np.ceil([raw.col_off + raw.width, raw.row_off + raw.height]).astype(int)
            if right <= 0 or bottom <= 0 or left >= src.width or top >= src.height:
                raise ValueError("site box does not intersect raster")
            window = Window(max(0, left), max(0, top),
                            min(src.width, right) - max(0, left),
                            min(src.height, bottom) - max(0, top))
        value = src.read(1, window=window, masked=True).astype(float).filled(np.nan)
        t = src.window_transform(window)
        data = xr.Dataset({"dn": (("y", "x"), value)}, coords={
            "y": np.arange(value.shape[0]) + int(window.row_off),
            "x": np.arange(value.shape[1]) + int(window.col_off),
        }, attrs={"crs": src.crs.to_string(), "transform": json.dumps(list(t)[:6]),
                  "source": str(path)})
        if geometry is None:
            return data
        key = (src.crs, t, value.shape)
        if key not in geometry:
            geometry[key] = _coordinates(src.crs, t, value.shape)
        for name, array in geometry[key].items():
            data[name] = describe(array, basis="evaluated_from_provider_model", source=str(path),
                                  units="degrees_east" if "longitude" in name else "degrees_north")
        return data


def _coordinates(crs, transform, shape):
    from pyproj import Transformer

    project = Transformer.from_crs(crs, 4326, always_xy=True)
    rows, cols = shape

    def grid(offset, extra):
        x, y = transform * (np.arange(cols + extra)[None, :] + offset,
                            np.arange(rows + extra)[:, None] + offset)
        return project.transform(x, y)

    centres = grid(.5, 0)
    vertices = grid(0, 1)
    result = {}
    for name, centre, v in zip(("longitude", "latitude"), centres, vertices):
        result[name] = xr.DataArray(centre, dims=("y", "x"))
        corners = np.stack((v[:-1, :-1], v[:-1, 1:], v[1:, 1:], v[1:, :-1]), axis=-1)
        result["footprint_" + name] = xr.DataArray(corners, dims=("y", "x", "vertex"))
    return result
