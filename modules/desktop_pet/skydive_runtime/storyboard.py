"""多帧重要度分级与智能拼图合成器（Storyboard）。

算法思想参考 dsh-see-now (Apache-2.0, SAOS-3624/dsh-see-now) 的 tiers/pack/sheet 流程：
- 按关键帧重要度（high / medium / low）分配差异化显示面积（最新关键帧和高变化帧更大）；
- 将多帧动态排布并合成为单张紧凑 JPEG 拼图发送给视觉模型，大幅降低持续观察的 token 成本；
- 严格标注 `allow_coordinates=False`，避免模型从拼图反推真实桌面像素坐标。
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import List, Tuple

from PIL import Image, ImageDraw


@dataclass
class StoryboardInput:
    image: Image.Image
    timestamp: float
    tier: str = "medium"   # "high" | "medium" | "low"
    label: str = ""


@dataclass
class PackedTile:
    index: int
    x: int
    y: int
    width: int
    height: int
    tier: str
    timestamp: float
    label: str = ""


@dataclass
class StoryboardResult:
    jpeg_bytes: bytes
    width: int
    height: int
    frame_count: int
    tiles: List[PackedTile] = field(default_factory=list)
    allow_coordinates: bool = False  # 双路视觉铁律：多帧拼图绝不允许输出操作坐标


_TIER_WEIGHT = {
    "high": 1.0,
    "medium": 0.65,
    "low": 0.45,
}


def assign_tile_sizes(
    items: List[StoryboardInput],
    *,
    canvas_width: int = 1280,
) -> List[Tuple[int, int]]:
    """按重要度分配每个关键帧的缩放尺寸（保持原图宽高比）。"""
    if not items:
        return []
    n = len(items)
    if n == 1:
        img = items[0].image
        scale = min(1.0, canvas_width / max(1, img.width))
        return [(max(160, int(img.width * scale)), max(90, int(img.height * scale)))]

    sizes: List[Tuple[int, int]] = []
    for idx, item in enumerate(items):
        # 最新一帧或 high 级关键帧给更大面积，便于看清当前画面细节
        is_latest = idx == n - 1
        base_w = 620 if (item.tier == "high" or is_latest) else (420 if item.tier == "medium" else 310)
        w_ratio = _TIER_WEIGHT.get(item.tier, 0.65)
        target_w = int(max(240, min(canvas_width // 2, base_w * (1.0 if is_latest else w_ratio + 0.3))))
        aspect = item.image.height / max(1, item.image.width)
        target_h = max(120, int(round(target_w * aspect)))
        sizes.append((target_w, target_h))
    return sizes


def pack_frames(
    items: List[StoryboardInput],
    *,
    canvas_width: int = 1280,
    padding: int = 6,
) -> Tuple[int, int, List[PackedTile]]:
    """基于行式 shelf packing 将差异化尺寸的多帧紧凑排版到不超过 canvas_width 的画布中。"""
    if not items:
        return 0, 0, []
    sizes = assign_tile_sizes(items, canvas_width=canvas_width)
    tiles: List[PackedTile] = []
    cursor_x = padding
    cursor_y = padding
    row_h = 0
    max_x = 0

    for idx, (item, (tw, th)) in enumerate(zip(items, sizes)):
        if cursor_x + tw + padding > canvas_width and cursor_x > padding:
            cursor_x = padding
            cursor_y += row_h + padding
            row_h = 0
        tiles.append(
            PackedTile(
                index=idx,
                x=cursor_x,
                y=cursor_y,
                width=tw,
                height=th,
                tier=item.tier,
                timestamp=item.timestamp,
                label=item.label or f"#{idx + 1}",
            )
        )
        cursor_x += tw + padding
        row_h = max(row_h, th)
        max_x = max(max_x, cursor_x)

    total_w = min(canvas_width, max(max_x, 320))
    total_h = max(cursor_y + row_h + padding, 180)
    return total_w, total_h, tiles


def build_storyboard_sheet(
    items: List[StoryboardInput],
    *,
    canvas_width: int = 1280,
    jpeg_quality: int = 78,
    max_frames: int = 8,
) -> StoryboardResult:
    """将多帧关键帧合成为单张带编号标记的多帧拼图 JPEG。"""
    selected = list(items[-max(1, int(max_frames)):])
    if not selected:
        raise ValueError("storyboard requires at least one frame")

    total_w, total_h, tiles = pack_frames(selected, canvas_width=canvas_width)
    canvas = Image.new("RGB", (total_w, total_h), (18, 22, 30))
    draw = ImageDraw.Draw(canvas)

    t0 = selected[0].timestamp
    for tile in tiles:
        src = selected[tile.index]
        resized = src.image.convert("RGB").resize((tile.width, tile.height), Image.Resampling.BILINEAR)
        canvas.paste(resized, (tile.x, tile.y))
        dt = max(0.0, src.timestamp - t0)
        tag = f"{tile.label} +{dt:.1f}s [{tile.tier[0].upper()}]"
        draw.rectangle([tile.x, tile.y, tile.x + min(tile.width, 130), tile.y + 18], fill=(15, 23, 42))
        draw.text((tile.x + 4, tile.y + 3), tag, fill=(241, 245, 249))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=max(40, min(95, int(jpeg_quality))))
    return StoryboardResult(
        jpeg_bytes=buf.getvalue(),
        width=total_w,
        height=total_h,
        frame_count=len(selected),
        tiles=tiles,
        allow_coordinates=False,
    )
