"""TCS image composition service.

Three endpoints:

- POST /composite — original: two images (background + foreground) → centered
  Instagram-ready composite. See :func:`composite`.
- POST /fit — one image → the same image made to fit a platform's limits
  (default X's: longest side 4,096 px, 5 MB). An image that already fits comes
  back byte for byte; a bigger one is scaled down and re-encoded as JPEG. Added
  for tcs-workflows#293 (X refused an 8,250 px NASA image). See :func:`fit`.
- POST /header — TCS-branded blog header images. Scales a source image to 600px
  wide, adds a 102px black bar on top with the stream title in Space Grotesk
  Bold 44px, and a 5px `#970000` accent line between them. Writes the JPEG to a
  volume-mounted output directory and returns a public URL. Design spec locked
  2026-09-16 in tcs-scripts#5; target width dropped from 800 → 600 on
  2026-09-17 to give thumbnails headroom against the WP grid without touching
  bar/font absolute pixel dimensions. Since tcs-scripts#21 the JPEG also
  carries a C2PA provenance manifest when signing material is mounted — see
  provenance.py; signing is fail-open and reported via `signed` in the response.

Bind: 127.0.0.1:3001 (localhost only — never expose to the public internet).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from flask import Flask, jsonify, request, send_file
from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

import provenance

SERVICE_VERSION = "1.2.1"  # bump on behaviour changes; recorded in every C2PA manifest

DEFAULT_PADDING_PX = 10
JPEG_QUALITY = 90
# 64 MB a request (tcs-workflows#340): on 2026-12-11 NASA's featured image was a 30.4 MB, 8,141 x 5,430 px JPEG.
# The old 25 MB cap refused it with a 413 at /fit and /composite, so X and Instagram both failed. 64 MB is twice
# that; Pillow's decompression-bomb limit (89.5 MP) still guards the pixel count.
MAX_UPLOAD_BYTES = 64 * 1024 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024  # /header source fetch cap — same ceiling as uploads

# /header endpoint config
HEADER_FONT_PATH = os.environ.get(
    "TCS_HEADER_FONT",
    "/app/fonts/SpaceGrotesk-VariableFont_wght.ttf",
)
HEADER_OUTPUT_ROOT = os.environ.get("TCS_OUTPUT_ROOT", "/output")
HEADER_ASSET_URL_BASE = os.environ.get(
    "TCS_ASSET_URL_BASE",
    "https://assets.thecanadian.space",
)

# Design spec — locked 2026-09-16 (tcs-scripts#5). Do not change without lock re-approval.
HEADER_TARGET_WIDTH = 600
HEADER_BAR_HEIGHT = 102
HEADER_LINE_HEIGHT = 5
HEADER_LINE_COLOR = (151, 0, 0)  # #970000 — TCS canonical red
HEADER_BAR_COLOR = (0, 0, 0)
HEADER_TEXT_COLOR = (255, 255, 255)
HEADER_FONT_SIZE = 44
HEADER_FONT_VARIATION = "Bold"  # Bold instance of the variable font (weight 700)
HEADER_LETTER_SPACING = 0.5
HEADER_PADDING_H = 24
HEADER_FETCH_TIMEOUT = 30

# /fit endpoint config (tcs-workflows#293). The defaults are X's: its docs give 5 MB for an image, and X shows
# images at most 4,096 px a side. It refused an 8,250 x 5,490 px image (third-party guides put the cap at 8,192 px),
# so 4,096 keeps a wide margin without losing anything X would show.
FIT_DEFAULT_MAX_SIDE = 4096
FIT_DEFAULT_MAX_BYTES = 5_000_000
FIT_MAX_SIDE_RANGE = (64, 8192)
FIT_MAX_BYTES_RANGE = (100_000, 15_000_000)
FIT_PASS_FORMATS = {"JPEG", "PNG", "WEBP", "GIF"}  # the formats X takes; anything else is re-encoded
FIT_MIN_QUALITY = 60  # below this the image shrinks instead of losing more quality
FIT_BG_COLOR = (255, 255, 255)  # what transparent areas become in the JPEG

_SAFE_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9_\-/]*$")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

logging.basicConfig(
    level=os.environ.get("TCS_IMAGE_PREP_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("tcs-image-prep")


@app.get("/healthz")
def healthz():
    return jsonify(status="ok", service="tcs-image-prep")


@app.post("/composite")
def composite():
    bg_file = request.files.get("background")
    fg_file = request.files.get("foreground")
    if not bg_file or not fg_file:
        return jsonify(error="Both 'background' and 'foreground' file fields are required"), 400

    try:
        bg = Image.open(bg_file.stream)
        bg.load()
        bg = bg.convert("RGBA")
        fg = Image.open(fg_file.stream)
        fg.load()
        fg = fg.convert("RGBA")
    except UnidentifiedImageError as e:
        return jsonify(error=f"Could not parse image: {e}"), 400
    except Exception as e:  # noqa: BLE001 — surface unexpected decode errors to client
        log.exception("Failed to decode input images")
        return jsonify(error=f"Image decode error: {e}"), 400

    try:
        padding = int(request.form.get("padding", DEFAULT_PADDING_PX))
    except (TypeError, ValueError):
        padding = DEFAULT_PADDING_PX
    if padding < 0:
        padding = 0

    bg_w, bg_h = bg.size
    fg_w_in, fg_h_in = fg.size

    # Max box the foreground may occupy, respecting padding on all sides.
    max_w = max(1, bg_w - 2 * padding)
    max_h = max(1, bg_h - 2 * padding)

    # Pillow's thumbnail() preserves aspect AND never enlarges — exactly the
    # behavior we want. If the foreground is already smaller than max_box it
    # is left at its native size.
    fg.thumbnail((max_w, max_h), Image.LANCZOS)
    fg_w, fg_h = fg.size

    # Center the foreground on the background.
    pos_x = (bg_w - fg_w) // 2
    pos_y = (bg_h - fg_h) // 2

    # Paste with alpha mask so any foreground transparency composites cleanly.
    bg.paste(fg, (pos_x, pos_y), fg)

    out = BytesIO()
    bg.convert("RGB").save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    out.seek(0)

    log.info(
        "composite ok: bg=%dx%d, fg_in=%dx%d, fg_out=%dx%d, pad=%d, pos=(%d,%d)",
        bg_w, bg_h, fg_w_in, fg_h_in, fg_w, fg_h, padding, pos_x, pos_y,
    )

    return send_file(
        out,
        mimetype="image/jpeg",
        as_attachment=False,
        download_name="instagram.jpg",
    )


class FitError(ValueError):
    pass


def _int_param(name: str, default: int, bounds: tuple[int, int]) -> int:
    """A whole-number query or form parameter, or `default` when it's absent. ValueError outside `bounds`."""
    raw = request.args.get(name)
    if raw is None:
        raw = request.form.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a whole number, got {raw!r}") from None
    lo, hi = bounds
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be between {lo} and {hi}, got {value}")
    return value


def _flatten_rgb(img: Image.Image) -> Image.Image:
    """RGB for a JPEG. Transparent areas become FIT_BG_COLOR, not the black a plain convert("RGB") gives."""
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        flat = Image.new("RGB", rgba.size, FIT_BG_COLOR)
        flat.paste(rgba, mask=rgba.getchannel("A"))
        return flat
    return img if img.mode == "RGB" else img.convert("RGB")


def _fit_image(data: bytes, max_side: int, max_bytes: int) -> tuple[bytes, str, dict]:
    """Make `data` fit within max_side x max_side pixels and max_bytes. Returns (bytes, mimetype, info).

    An image that already fits, in a format X takes, comes back unchanged (EXIF and all). Anything else is decoded
    (a JPEG at a reduced DCT scale: fast and light on memory), turned the way its EXIF orientation says (the EXIF
    is dropped), flattened onto white, scaled down with LANCZOS (never up) and saved as a JPEG. If that is still
    over max_bytes, the quality drops in steps to FIT_MIN_QUALITY, then the image shrinks by 20% a step.
    """
    src = Image.open(BytesIO(data))
    fmt = src.format
    src_w, src_h = src.size
    info = {"source_width": src_w, "source_height": src_h, "source_bytes": len(data), "source_format": fmt}
    if fmt in FIT_PASS_FORMATS and max(src_w, src_h) <= max_side and len(data) <= max_bytes:
        return data, Image.MIME.get(fmt, "application/octet-stream"), {
            **info, "fit": "as-is", "width": src_w, "height": src_h, "bytes": len(data), "format": fmt,
        }

    # An RGB profile still describes the pixels after the re-encode; a grey or CMYK one wouldn't.
    icc = src.info.get("icc_profile") if src.mode in ("RGB", "RGBA") else None
    scale = min(1.0, max_side / src_w, max_side / src_h)
    if fmt == "JPEG" and scale < 1.0:
        src.draft("RGB", (max(1, int(src_w * scale)), max(1, int(src_h * scale))))
    img = _flatten_rgb(ImageOps.exif_transpose(src))
    img.thumbnail((max_side, max_side), Image.LANCZOS)

    quality = JPEG_QUALITY
    while True:
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True, **({"icc_profile": icc} if icc else {}))
        out = buf.getvalue()
        if len(out) <= max_bytes:
            break
        if quality > FIT_MIN_QUALITY:
            quality = max(FIT_MIN_QUALITY, quality - 10)
            continue
        w, h = img.size
        if max(w, h) <= FIT_MAX_SIDE_RANGE[0]:
            raise FitError(f"could not get the image under {max_bytes} bytes")
        img = img.resize((max(1, round(w * 0.8)), max(1, round(h * 0.8))), Image.LANCZOS)

    kind = "resized" if max(img.size) < max(src_w, src_h) else "re-encoded"
    return out, "image/jpeg", {
        **info, "fit": kind, "width": img.width, "height": img.height, "bytes": len(out), "format": "JPEG",
        "quality": quality,
    }


@app.post("/fit")
def fit():
    """One image -> the same image within a platform's limits (tcs-workflows#293).

    Form field `image` (the file). Optional `max_side` (px, default 4096) and `max_bytes` (default 5,000,000), as
    query or form parameters. Returns the image, with headers X-TCS-Fit (as-is | resized | re-encoded),
    X-TCS-Width/-Height/-Bytes and X-TCS-Source-Width/-Height/-Bytes. 400 with {"error": ...} on bad input.
    """
    file = request.files.get("image")
    if not file:
        return jsonify(error="The 'image' file field is required"), 400
    try:
        max_side = _int_param("max_side", FIT_DEFAULT_MAX_SIDE, FIT_MAX_SIDE_RANGE)
        max_bytes = _int_param("max_bytes", FIT_DEFAULT_MAX_BYTES, FIT_MAX_BYTES_RANGE)
    except ValueError as e:
        return jsonify(error=str(e)), 400

    data = file.read()
    try:
        out, mimetype, info = _fit_image(data, max_side, max_bytes)
    except (UnidentifiedImageError, Image.DecompressionBombError) as e:
        return jsonify(error=f"Could not parse image: {e}"), 400
    except FitError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:  # noqa: BLE001 — surface unexpected decode errors to the client, as /composite does
        log.exception("fit: failed to process the image")
        return jsonify(error=f"Image decode error: {e}"), 400

    log.info(
        "fit %s: src=%dx%d %dB %s -> out=%dx%d %dB %s (max_side=%d max_bytes=%d)",
        info["fit"], info["source_width"], info["source_height"], info["source_bytes"], info["source_format"],
        info["width"], info["height"], info["bytes"], info["format"], max_side, max_bytes,
    )
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}.get(mimetype, "bin")
    resp = send_file(BytesIO(out), mimetype=mimetype, as_attachment=False, download_name=f"fit.{ext}")
    resp.headers["X-TCS-Fit"] = info["fit"]
    for key in ("width", "height", "bytes"):
        resp.headers[f"X-TCS-{key.title()}"] = str(info[key])
        resp.headers[f"X-TCS-Source-{key.title()}"] = str(info[f"source_{key}"])
    return resp


def _validate_output_dir(path: str) -> None:
    """Sanity-check a caller-supplied relative output directory.

    Belt-and-suspenders for an internal-only service — n8n is the only expected
    caller, but a bad expression there shouldn't be able to write outside the
    configured output root.
    """
    if ".." in path.split("/") or path.startswith("/"):
        raise ValueError(f"invalid output_dir: {path!r}")
    if not _SAFE_DIR_RE.match(path):
        raise ValueError(f"output_dir must match ^[a-z0-9][a-z0-9_\\-/]*$: {path!r}")


class SourceTooLarge(ValueError):
    pass


def _fetch_source_bytes(url: str) -> bytes:
    """Download a remote image and return the raw bytes.

    Raw bytes (not a decoded Image) so the exact fetched file can be hashed
    into the C2PA manifest as an ingredient. Capped at MAX_SOURCE_BYTES: the
    whole body is held in memory and then hashed, so an oversized (or
    mis-pointed) URL must fail fast rather than exhaust the container.
    """
    req = Request(url, headers={"User-Agent": f"TCS-image-prep/{SERVICE_VERSION}"})
    with urlopen(req, timeout=HEADER_FETCH_TIMEOUT) as response:
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > MAX_SOURCE_BYTES:
            raise SourceTooLarge(f"source image is {declared} bytes; limit is {MAX_SOURCE_BYTES}")
        data = response.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise SourceTooLarge(f"source image exceeds {MAX_SOURCE_BYTES} bytes")
    return data


def _draw_text_with_letter_spacing(draw, xy, text, font, fill, letter_spacing):
    """Pillow has no CSS-style letter-spacing param; we render char-by-char and
    add spacing between characters manually. Matches the 0.5px letter-spacing in
    the design lock."""
    x, y = xy
    for char in text:
        draw.text((x, y), char, font=font, fill=fill, anchor="lm")
        x += font.getlength(char) + letter_spacing


@app.post("/header")
def header():
    payload = request.get_json(silent=True) or {}
    source_url = payload.get("source_url")
    stream_title = payload.get("stream_title")
    output_dir = payload.get("output_dir")
    post_id = payload.get("post_id")
    force = bool(payload.get("force", False))

    # Required-fields check — post_id may be an int, 0 is treated as missing.
    missing = [
        k for k, v in [
            ("source_url", source_url),
            ("stream_title", stream_title),
            ("output_dir", output_dir),
            ("post_id", post_id),
        ]
        if v is None or v == ""
    ]
    if missing:
        return jsonify(error=f"Required fields missing: {', '.join(missing)}"), 400

    try:
        _validate_output_dir(output_dir)
    except ValueError as e:
        return jsonify(error=str(e)), 400

    # Deterministic output filename: {post_id}-{sha1(source_url)[:8]}.jpg
    src_hash = hashlib.sha1(source_url.encode("utf-8")).hexdigest()[:8]
    filename = f"{post_id}-{src_hash}.jpg"
    output_root = Path(HEADER_OUTPUT_ROOT)
    output_full_dir = output_root / output_dir
    output_path = output_full_dir / filename
    output_url = f"{HEADER_ASSET_URL_BASE.rstrip('/')}/{output_dir}/{filename}"

    # Cache hit — skip regeneration when the deterministic file already exists
    if output_path.exists() and not force:
        with Image.open(output_path) as cached:
            width, height = cached.size
        signed = provenance.has_manifest(output_path)
        log.info("header cache hit: %s (%dx%d, signed=%s)", output_url, width, height, signed)
        return jsonify(
            output_url=output_url,
            dimensions={"width": width, "height": height},
            bytes=output_path.stat().st_size,
            cached=True,
            signed=signed,
        )

    # Fetch + decode source. Keep the raw bytes and the container format: the
    # manifest attaches exactly what was fetched as an ingredient.
    try:
        src_bytes = _fetch_source_bytes(source_url)
        src = Image.open(BytesIO(src_bytes))
        src_format = src.format
        src.load()
        src = src.convert("RGB")
    except (URLError, HTTPError) as e:
        return jsonify(error=f"Could not fetch source image: {e}"), 400
    except SourceTooLarge as e:
        return jsonify(error=f"Could not fetch source image: {e}"), 400
    except UnidentifiedImageError as e:
        return jsonify(error=f"Could not decode source image: {e}"), 400
    except Exception as e:  # noqa: BLE001
        log.exception("Unexpected error fetching/decoding source image")
        return jsonify(error=f"Source image error: {e}"), 400

    # Scale source to HEADER_TARGET_WIDTH wide, aspect-preserved
    src_w_in, src_h_in = src.size
    new_source_h = round(src_h_in * HEADER_TARGET_WIDTH / src_w_in)
    src_scaled = src.resize((HEADER_TARGET_WIDTH, new_source_h), Image.LANCZOS)

    # Build composite: black bar (top) + red accent line + scaled source (bottom)
    total_h = HEADER_BAR_HEIGHT + HEADER_LINE_HEIGHT + new_source_h
    composite_img = Image.new("RGB", (HEADER_TARGET_WIDTH, total_h), HEADER_BAR_COLOR)
    draw = ImageDraw.Draw(composite_img)

    # Red accent line: 5px block between the bar and the source image
    draw.rectangle(
        (0, HEADER_BAR_HEIGHT, HEADER_TARGET_WIDTH, HEADER_BAR_HEIGHT + HEADER_LINE_HEIGHT - 1),
        fill=HEADER_LINE_COLOR,
    )

    # Paste scaled source image below the accent line
    composite_img.paste(src_scaled, (0, HEADER_BAR_HEIGHT + HEADER_LINE_HEIGHT))

    # Font: Space Grotesk variable font, set to Bold (weight 700 via named instance)
    try:
        font = ImageFont.truetype(HEADER_FONT_PATH, HEADER_FONT_SIZE)
    except OSError as e:
        log.exception("Failed to load header font at %s", HEADER_FONT_PATH)
        return jsonify(error=f"Header font unavailable: {e}"), 500
    try:
        font.set_variation_by_name(HEADER_FONT_VARIATION)
    except (OSError, AttributeError):
        # Static font or the named instance isn't there — render at whatever
        # weight the font ships as, and log so we notice.
        log.warning(
            "Font variation %r not applied — rendering at default weight",
            HEADER_FONT_VARIATION,
        )

    # Draw title, left-aligned + vertically centered on the black bar
    text_y = HEADER_BAR_HEIGHT // 2
    _draw_text_with_letter_spacing(
        draw,
        (HEADER_PADDING_H, text_y),
        stream_title,
        font,
        HEADER_TEXT_COLOR,
        HEADER_LETTER_SPACING,
    )

    # Fit-check log (informational — text still renders, gets clipped by the bar)
    if len(stream_title) > 0:
        char_widths = sum(font.getlength(c) for c in stream_title)
        total_text = char_widths + HEADER_LETTER_SPACING * max(0, len(stream_title) - 1)
        inner_w = HEADER_TARGET_WIDTH - 2 * HEADER_PADDING_H
        if total_text > inner_w:
            log.warning(
                "header text overflow: %r needs %.1fpx, inner width is %dpx (clipped)",
                stream_title, total_text, inner_w,
            )

    # Atomic write: temp file → (sign) → rename, avoids readers seeing a
    # half-written JPEG. Signing is fail-open: on any failure the unsigned
    # composite is installed instead and `signed` reports false — a missing
    # manifest is a logged defect, a missing header is a broken blog post.
    # Per-request temp name: two concurrent requests for the same header
    # (caller retry, duplicate source) must not truncate each other's temp —
    # last os.replace wins with a complete file either way.
    output_full_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f"{output_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    composite_img.save(tmp_path, "JPEG", quality=JPEG_QUALITY, optimize=True)

    signed = False
    if provenance.enabled():
        try:
            provenance.sign_to(
                tmp_path, output_path,
                output_name=filename,
                service_version=SERVICE_VERSION,
                target_width=HEADER_TARGET_WIDTH,
                bar_height=HEADER_BAR_HEIGHT,
                line_height=HEADER_LINE_HEIGHT,
                stream_title=stream_title,
                source_url=source_url,
                source_bytes=src_bytes,
                source_format=src_format,
            )
            signed = True
        except Exception:  # noqa: BLE001 — any signing failure falls back to unsigned
            log.exception("provenance signing failed for %s — installing unsigned header", filename)
    else:
        log.warning("provenance signing disabled (no cert/key at %s / %s)",
                    provenance.CERT_PATH, provenance.KEY_PATH)

    if signed:
        tmp_path.unlink(missing_ok=True)
    else:
        os.replace(tmp_path, output_path)

    file_bytes = output_path.stat().st_size
    log.info(
        "header ok: post_id=%s src=%dx%d out=%dx%d bytes=%d signed=%s title=%r",
        post_id, src_w_in, src_h_in, HEADER_TARGET_WIDTH, total_h, file_bytes, signed, stream_title,
    )

    return jsonify(
        output_url=output_url,
        dimensions={"width": HEADER_TARGET_WIDTH, "height": total_h},
        bytes=file_bytes,
        cached=False,
        signed=signed,
    )


if __name__ == "__main__":
    # Dev runner only — production uses gunicorn via systemd.
    # Bind to 127.0.0.1 to keep the service unreachable from the public internet.
    app.run(host="127.0.0.1", port=3001, debug=False)
