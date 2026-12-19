# -*- coding: utf-8 -*-
"""GCJ-02 ↔ WGS84 瓦片纠偏（同网格同分辨率，精确四角 QUAD 重采样）。

由旧 `gcj_rectify/rectify.py` 拆分而来：网格拉取/拼接/护栏移入
`domains.tiles.rectify.common.grid`，`_quad_warp` 移入同包 `common.quad`，
坐标数学移入 `common.{transform,geo}`；本文件只保留
gcj 双向编排与 gcj 特有的重采样核选择。
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Optional, Tuple

import httpx
from PIL import Image

from domains.tiles.rectify.common.geo import (
    TILE_SIZE,
    gcjbbox_to_wgs_corners,
    image_to_bytes,
    lonlat_to_global_px,
    wgsbbox_to_gcj_corners,
    xyz_to_bbox,
)
from domains.tiles.rectify.common.grid import (
    _fetch_tile_grid,
    _merge_tiles,
    _tile_cache_path,
    assess_pil_image_quality,
    load_output_cache,
    probe_source_tile,
    run_cpu,
    save_output_cache,
    transparent_pct,
)
from domains.tiles.rectify.common.quad import _quad_warp
from domains.tiles.rectify.common.url_template import TileUrlTemplate

logger = logging.getLogger(__name__)

# 纠偏重采样核：BILINEAR（同网格 1:1 下与 BICUBIC 肉眼无差、更快、
# 核半径更小 → 柔化更轻）。如需逐像素锐度优先（bit 级保留源像素），可改
# 为 Image.NEAREST，但几何残差回到 ≤0.5px（四舍五入量化）。
_GCJ_RESAMPLE = Image.BILINEAR


def _compose_and_warp_gcj(
    tiles,
    x_min: int,
    x_max: int,
    y_min: int,
    y_max: int,
    px_lt: Tuple[float, float],
    px_rt: Tuple[float, float],
    px_lb: Tuple[float, float],
    px_rb: Tuple[float, float],
    tile_size: int,
) -> Tuple[bytes, bool, str]:
    """同步合成、QUAD 重采样、不透明转 RGB 编码与内存质量评估（跑在 CPU 线程池）。"""
    source_bytes_total = sum(len(t) for t in tiles)
    source_pixels = len(tiles) * tile_size * tile_size
    composite = _merge_tiles(tiles, x_min, x_max, y_min, y_max, tile_size)

    def _to_composite(px: float, py: float) -> Tuple[float, float]:
        return (px - x_min * tile_size, py - y_min * tile_size)

    quad = (
        _to_composite(*px_lt),  # NW
        _to_composite(*px_lb),  # SW
        _to_composite(*px_rb),  # SE
        _to_composite(*px_rt),  # NE
    )
    src_trans = transparent_pct(composite)
    warped = _quad_warp(composite, quad, _GCJ_RESAMPLE, tile_size)
    is_opaque = (
        src_trans == 0.0 and warped.getchannel("A").getextrema()[0] == 255
    )
    out_bytes = image_to_bytes(warped, opaque=is_opaque)
    ok, why = assess_pil_image_quality(
        warped,
        len(out_bytes),
        source_bytes_total=source_bytes_total,
        source_pixels=source_pixels,
        source_transparent_pct=src_trans,
    )
    return out_bytes, ok, why


async def _build_rectified_tile(
    source_corners,
    z: int,
    template: TileUrlTemplate,
    cache_dir: Path,
    source_category: str,
    client: Optional[httpx.AsyncClient],
    force_refresh: bool = False,
    tile_size: int = TILE_SIZE,
) -> Tuple[bytes, bool, str]:
    """由源坐标系下的精确四角构造纠偏瓦片（QUAD 重采样，几何无缝）。

    Returns:
        (输出瓦片字节, 质量是否合格, 质量判定说明)
    """
    (lt_lon, lt_lat), (rt_lon, rt_lat), (lb_lon, lb_lat), (rb_lon, rb_lat) = source_corners
    px_lt = lonlat_to_global_px(lt_lon, lt_lat, z, tile_size)
    px_rt = lonlat_to_global_px(rt_lon, rt_lat, z, tile_size)
    px_lb = lonlat_to_global_px(lb_lon, lb_lat, z, tile_size)
    px_rb = lonlat_to_global_px(rb_lon, rb_lat, z, tile_size)
    all_px = (px_lt[0], px_rt[0], px_lb[0], px_rb[0])
    all_py = (px_lt[1], px_rt[1], px_lb[1], px_rb[1])
    limit = 2**z - 1
    x_min = max(0, min(math.floor(min(all_px) / tile_size), limit))
    x_max = max(0, min(math.floor(max(all_px) / tile_size), limit))
    y_min = max(0, min(math.floor(min(all_py) / tile_size), limit))
    y_max = max(0, min(math.floor(max(all_py) / tile_size), limit))

    tiles = await _fetch_tile_grid(
        x_min,
        x_max,
        y_min,
        y_max,
        z,
        template,
        cache_dir,
        source_category,
        client,
        force_refresh,
        tile_size=tile_size,
    )
    return await run_cpu(
        _compose_and_warp_gcj,
        tiles,
        x_min,
        x_max,
        y_min,
        y_max,
        px_lt,
        px_rt,
        px_lb,
        px_rb,
        tile_size,
    )


async def _build_with_quality(
    label: str,
    corners,
    z: int,
    template: TileUrlTemplate,
    cache_dir: Path,
    category: str,
    client: Optional[httpx.AsyncClient],
    x: int,
    y: int,
    tile_size: int = TILE_SIZE,
) -> Tuple[bytes, bool]:
    """构建纠偏瓦片并做有效性校验，不合格则强制重取一次。"""
    tile_bytes, ok, why = await _build_rectified_tile(
        corners, z, template, cache_dir, category, client, tile_size=tile_size
    )
    if ok:
        return tile_bytes, True

    logger.warning("%s 输出不合格(%s)，强制重取：z=%d x=%d y=%d", label, why, z, x, y)
    tile_bytes, ok, why = await _build_rectified_tile(
        corners, z, template, cache_dir, category, client,
        force_refresh=True, tile_size=tile_size,
    )
    if not ok:
        logger.error("%s 重取后仍不合格(%s)：z=%d x=%d y=%d", label, why, z, x, y)
    return tile_bytes, ok


async def get_gcj2wgs_tile(
    x: int,
    y: int,
    z: int,
    template: TileUrlTemplate,
    cache_dir: Path,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> Tuple[bytes, bool]:
    """Return a WGS tile built from GCJ tiles.

    GCJ-02 -> WGS84 纠偏流程：
    1. 检查输出缓存，命中则直接返回
    2. z <= 9 时直接返回源瓦片（低缩放级别偏差可忽略）
    3. z > 9 时执行像素级纠偏
    """
    output_path = _tile_cache_path(cache_dir, template, "gcj2wgs2", z, x, y)

    if output_path.exists():
        cached = await run_cpu(load_output_cache, output_path)
        if cached is not None:
            return cached, True

    probe_bytes, tile_size = await probe_source_tile(
        x, y, z, template, cache_dir, "source-gcj", client=client
    )

    if z <= 9:
        await run_cpu(save_output_cache, output_path, probe_bytes, validated=True)
        return probe_bytes, True

    wgs_bbox = xyz_to_bbox(x, y, z)
    gcj_corners = wgsbbox_to_gcj_corners(wgs_bbox)
    tile_bytes, ok = await _build_with_quality(
        "gcj2wgs", gcj_corners, z, template, cache_dir, "source-gcj", client,
        x, y, tile_size,
    )
    if ok:
        await run_cpu(save_output_cache, output_path, tile_bytes, validated=True)
    return tile_bytes, ok


async def get_wgs2gcj_tile(
    x: int,
    y: int,
    z: int,
    template: TileUrlTemplate,
    cache_dir: Path,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> Tuple[bytes, bool]:
    """Return a GCJ tile built from WGS tiles.

    WGS84 -> GCJ-02 纠偏流程：
    1. 检查输出缓存，命中则直接返回
    2. z <= 9 时直接返回源瓦片（低缩放级别偏差可忽略）
    3. z > 9 时执行像素级纠偏
    """
    output_path = _tile_cache_path(cache_dir, template, "wgs2gcj2", z, x, y)

    if output_path.exists():
        cached = await run_cpu(load_output_cache, output_path)
        if cached is not None:
            return cached, True

    probe_bytes, tile_size = await probe_source_tile(
        x, y, z, template, cache_dir, "source-wgs", client=client
    )

    if z <= 9:
        await run_cpu(save_output_cache, output_path, probe_bytes, validated=True)
        return probe_bytes, True

    gcj_bbox = xyz_to_bbox(x, y, z)
    wgs_corners = gcjbbox_to_wgs_corners(gcj_bbox)
    tile_bytes, ok = await _build_with_quality(
        "wgs2gcj", wgs_corners, z, template, cache_dir, "source-wgs", client,
        x, y, tile_size,
    )
    if ok:
        await run_cpu(save_output_cache, output_path, tile_bytes, validated=True)
    return tile_bytes, ok
