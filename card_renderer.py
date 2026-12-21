"""Render Best / Mid / Underrated sticker picks into a PNG or looping MP4 card."""

from __future__ import annotations

import io
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageDraw, ImageFont

# Canvas layout constants (even dimensions required by H.264 yuv420p)
CARD_W = 1200
CARD_H = 620
PAD_X = 44
GAP = 28
TILE_W = (CARD_W - PAD_X * 2 - GAP * 2) // 3
TILE_Y = 152
TILE_H = 398
STICKER_AREA_W = TILE_W - 48
STICKER_AREA_H = TILE_H - 102
STICKER_TOP_OFFSET = 76
MAX_VIDEO_DURATION = 3.0  # Telegram video stickers are max 3s

BG_COLOR = (23, 33, 43)          # Telegram dark-slate base
TILE_BG = (32, 43, 54)           # Subtle elevated tile surface
TILE_BORDER = (52, 68, 84)       # Crisp hairline border
TEXT_PRIMARY = (242, 245, 248)
TEXT_MUTED = (148, 163, 184)
BAR_TRACK = (46, 59, 72)

TIER_STYLE = (
    ("best", "BEST", (250, 204, 21), (58, 50, 24)),              # Soft gold
    ("mid", "MID", (203, 213, 225), (48, 58, 70)),               # Soft white/slate
    ("underrated", "UNDERRATED", (56, 189, 248), (22, 50, 68)),  # Soft sky
)

_FONT_CANDIDATES_BOLD = (
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\calibrib.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)
_FONT_CANDIDATES_REGULAR = (
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\calibri.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


@dataclass
class TierMedia:
    """Decoded sticker media for one tier: either a static RGBA image or WebM bytes."""

    kind: str  # "image" or "video"
    image: Image.Image | None = None
    video_bytes: bytes | None = None


def is_webm_bytes(data: bytes) -> bool:
    """Check if raw bytes begin with the EBML header used by WebM video stickers."""
    return len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3"


def is_tgs_bytes(data: bytes) -> bool:
    """Check if raw bytes begin with the gzip header used by .tgs animated stickers."""
    return len(data) >= 2 and data[:2] == b"\x1f\x8b"


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates: Iterable[str] = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REGULAR
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _truncate_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> str:
    if draw.textlength(text, font=font) <= max_width:
        return text
    ellipsis = "..."
    trimmed = text
    while trimmed and draw.textlength(trimmed + ellipsis, font=font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed.rstrip() + ellipsis) if trimmed else ellipsis


def format_score_value(score: float | int) -> str:
    """Format 8.0 as '8' and 7.5 as '7.5' (up to 2 decimal places)."""
    return f"{round(float(score), 2):.2f}".rstrip("0").rstrip(".")


def _score_accent(score: float) -> tuple[int, int, int]:
    if score >= 8:
        return (52, 211, 153)   # Soft emerald
    if score >= 5:
        return (96, 165, 250)   # Soft blue
    return (251, 191, 36)       # Soft amber


def _probe_video_duration(ffmpeg_exe: str, path: Path) -> float:
    """Best-effort duration lookup via ffmpeg stderr (works without ffprobe)."""
    result = subprocess.run(
        [ffmpeg_exe, "-i", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=5,
        check=False,
    )
    match = _DURATION_RE.search(result.stderr or "")
    if not match:
        return MAX_VIDEO_DURATION
    hours, minutes, seconds = match.groups()
    total = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return max(0.8, min(MAX_VIDEO_DURATION, total))


def decode_tier_media(data: bytes) -> TierMedia | None:
    """Parse raw Telegram sticker/thumbnail bytes into TierMedia."""
    if not data:
        return None
    if is_webm_bytes(data):
        return TierMedia(kind="video", video_bytes=data)
    if is_tgs_bytes(data):
        return None
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
        return TierMedia(kind="image", image=img.convert("RGBA"))
    except Exception:
        return None


def _fit_contain(img: Image.Image, max_w: int, max_h: int) -> Image.Image:
    """Scale image to fit inside (max_w, max_h) while keeping aspect ratio."""
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return img
    scale = min(max_w / src_w, max_h / src_h)
    new_w = max(1, int(round(src_w * scale)))
    new_h = max(1, int(round(src_h * scale)))
    return img.resize((new_w, new_h), Image.Resampling.LANCZOS)


def _tile_origin_x(idx: int) -> int:
    return PAD_X + idx * (TILE_W + GAP)


def _build_base_canvas(
    *,
    pack_title: str,
    pack_name: str,
    reviewer: str,
    score: float,
) -> Image.Image:
    """Draw the card background, header, score badge, 3 empty tiles, and footer."""
    canvas = Image.new("RGBA", (CARD_W, CARD_H), BG_COLOR + (255,))
    draw = ImageDraw.Draw(canvas)

    font_eyebrow = _load_font(16, bold=True)
    font_title = _load_font(36, bold=True)
    font_score = _load_font(30, bold=True)
    font_tier = _load_font(17, bold=True)
    font_footer = _load_font(18, bold=False)

    accent = _score_accent(score)

    # Header text
    draw.text((PAD_X, 32), "STICKER PACK RATING", fill=TEXT_MUTED, font=font_eyebrow)
    score_label = f"{format_score_value(score)}/10"
    badge_w = max(136, int(draw.textlength(score_label, font=font_score)) + 44)
    badge_h = 56
    badge_x = CARD_W - PAD_X - badge_w
    badge_y = 44

    title_text = _truncate_text(
        draw, pack_title, font_title, CARD_W - PAD_X * 2 - badge_w - 28
    )
    draw.text((PAD_X, 56), title_text, fill=TEXT_PRIMARY, font=font_title)

    # Score badge on top-right
    draw.rounded_rectangle(
        (badge_x, badge_y, badge_x + badge_w, badge_y + badge_h),
        radius=16,
        fill=(34, 46, 58),
        outline=accent,
        width=2,
    )
    draw.text(
        (badge_x + badge_w / 2, badge_y + badge_h / 2),
        score_label,
        fill=accent,
        font=font_score,
        anchor="mm",
    )

    # Progress bar under header
    bar_x = PAD_X
    bar_y = 118
    bar_w = CARD_W - PAD_X * 2
    bar_h = 8
    draw.rounded_rectangle(
        (bar_x, bar_y, bar_x + bar_w, bar_y + bar_h),
        radius=4,
        fill=BAR_TRACK,
    )
    filled_w = max(bar_h, int(bar_w * max(0, min(10, score)) / 10))
    draw.rounded_rectangle(
        (bar_x, bar_y, bar_x + filled_w, bar_y + bar_h),
        radius=4,
        fill=accent,
    )

    # Three equal rounded tiles with tier pills
    for idx, (_, label, fg_color, pill_bg) in enumerate(TIER_STYLE):
        tx = _tile_origin_x(idx)
        draw.rounded_rectangle(
            (tx, TILE_Y, tx + TILE_W, TILE_Y + TILE_H),
            radius=24,
            fill=TILE_BG,
            outline=TILE_BORDER,
            width=2,
        )

        tw = draw.textlength(label, font=font_tier)
        pill_w = int(tw) + 34
        pill_h = 34
        px = tx + (TILE_W - pill_w) // 2
        py = TILE_Y + 22
        draw.rounded_rectangle(
            (px, py, px + pill_w, py + pill_h),
            radius=17,
            fill=pill_bg,
            outline=fg_color,
            width=1,
        )
        draw.text(
            (px + pill_w / 2, py + pill_h / 2),
            label,
            fill=fg_color,
            font=font_tier,
            anchor="mm",
        )

    # Footer metadata
    footer_y = 570
    left_footer = _truncate_text(draw, f"Rated by {reviewer}", font_footer, 520)
    right_footer = _truncate_text(
        draw, f"t.me/addstickers/{pack_name}", font_footer, 520
    )
    draw.text((PAD_X, footer_y), left_footer, fill=TEXT_MUTED, font=font_footer)
    rw = draw.textlength(right_footer, font=font_footer)
    draw.text((CARD_W - PAD_X - rw, footer_y), right_footer, fill=TEXT_MUTED, font=font_footer)

    return canvas


def render_rating_card_png(
    *,
    pack_title: str,
    pack_name: str,
    reviewer: str,
    score: float,
    images: dict[str, Image.Image],
) -> io.BytesIO:
    """Build a single PNG card for static sticker picks."""
    canvas = _build_base_canvas(
        pack_title=pack_title,
        pack_name=pack_name,
        reviewer=reviewer,
        score=score,
    )

    for idx, (key, _, _, _) in enumerate(TIER_STYLE):
        sticker_img = images.get(key)
        if sticker_img is not None:
            tx = _tile_origin_x(idx)
            fitted = _fit_contain(sticker_img, STICKER_AREA_W, STICKER_AREA_H)
            sx = tx + (TILE_W - fitted.width) // 2
            sy = TILE_Y + STICKER_TOP_OFFSET + (STICKER_AREA_H - fitted.height) // 2
            canvas.alpha_composite(fitted, dest=(sx, sy))

    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    out.seek(0)
    return out


def render_rating_card_mp4(
    *,
    pack_title: str,
    pack_name: str,
    reviewer: str,
    score: float,
    media: dict[str, TierMedia],
) -> tuple[io.BytesIO, float] | None:
    """Composite live WebM video stickers (with VP9 alpha) into a looping H.264 MP4 card."""
    try:
        import imageio_ffmpeg
    except ImportError:
        return None

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    canvas = _build_base_canvas(
        pack_title=pack_title,
        pack_name=pack_name,
        reviewer=reviewer,
        score=score,
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        inputs: list[str] = []
        filter_parts: list[str] = []
        durations: list[float] = []

        # Track dynamic video inputs starting at index 1 (index 0 is base card PNG)
        input_idx = 1
        overlay_specs: list[tuple[int, int]] = []  # (stream_idx, tile_idx)

        for idx, (key, _, _, _) in enumerate(TIER_STYLE):
            item = media.get(key)
            if item is None:
                continue
            if item.kind == "image" and item.image is not None:
                # Stamp static stickers directly onto the base card PNG for speed & crispness
                tx = _tile_origin_x(idx)
                fitted = _fit_contain(item.image, STICKER_AREA_W, STICKER_AREA_H)
                sx = tx + (TILE_W - fitted.width) // 2
                sy = TILE_Y + STICKER_TOP_OFFSET + (STICKER_AREA_H - fitted.height) // 2
                canvas.alpha_composite(fitted, dest=(sx, sy))
            elif item.kind == "video" and item.video_bytes:
                vid_path = tmp_dir / f"{key}.webm"
                vid_path.write_bytes(item.video_bytes)
                durations.append(_probe_video_duration(ffmpeg_exe, vid_path))
                # IMPORTANT: -c:v libvpx-vp9 BEFORE -i preserves VP9 alpha transparency!
                inputs.extend(["-c:v", "libvpx-vp9", "-stream_loop", "-1", "-i", str(vid_path)])
                overlay_specs.append((input_idx, idx))
                input_idx += 1

        if not overlay_specs:
            return None

        base_path = tmp_dir / "base.png"
        canvas.convert("RGBA").save(base_path, format="PNG")
        out_path = tmp_dir / "card.mp4"
        duration = round(max(durations, default=MAX_VIDEO_DURATION), 2)

        # Build ffmpeg filter graph
        filter_parts.append("[0:v]format=rgba[bg0]")
        prev_label = "bg0"
        for step, (stream_idx, tile_idx) in enumerate(overlay_specs):
            tx = _tile_origin_x(tile_idx)
            s_label = f"s{step}"
            next_label = f"bg{step + 1}"
            filter_parts.append(
                f"[{stream_idx}:v]scale={STICKER_AREA_W}:{STICKER_AREA_H}:"
                f"force_original_aspect_ratio=decrease,format=rgba,setsar=1[{s_label}]"
            )
            ox = f"{tx}+({TILE_W}-w)/2"
            oy = f"{TILE_Y + STICKER_TOP_OFFSET}+({STICKER_AREA_H}-h)/2"
            filter_parts.append(
                f"[{prev_label}][{s_label}]overlay=x={ox}:y={oy}:"
                f"format=auto:shortest=0[{next_label}]"
            )
            prev_label = next_label

        filter_parts.append(f"[{prev_label}]format=yuv420p[outv]")

        cmd = [
            ffmpeg_exe,
            "-y",
            "-loop",
            "1",
            "-i",
            str(base_path),
            *inputs,
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[outv]",
            "-t",
            f"{duration:.2f}",
            "-r",
            "24",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-movflags",
            "+faststart",
            str(out_path),
        ]

        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0 or not out_path.is_file():
            raise RuntimeError(f"ffmpeg failed ({result.returncode}): {result.stderr[-400:]}")

        buf = io.BytesIO(out_path.read_bytes())
        buf.seek(0)
        return buf, duration
