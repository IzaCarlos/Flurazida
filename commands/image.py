# Standard Library Imports
import asyncio
import functools
import io
import json
import logging
import math
import os
import re
import shutil
import time
import zipfile
import urllib.parse
import tempfile
import subprocess
from typing import Dict, Optional, Tuple, List, Literal

# Third-Party Imports
import aiohttp
import discord
import qrcode
from PIL import (
    Image, ImageChops, ImageDraw, ImageFont, ImageEnhance, ImageSequence, ImageFilter, ImageOps
)
from discord import app_commands
from discord.ext import commands
from discord.ui import View, Button
try:
    from pyzbar.pyzbar import decode
    ZBAR_AVAILABLE = True
except ImportError:
    ZBAR_AVAILABLE = False
    decode = None  # Prevent NameError if accidentally called

# Local Imports
from config import cooldown
from logging_modules.custom_logger import get_logger
from utils.hosting import upload_to_litterbox

log = get_logger()

# Global image selection memory
USER_SELECTED: Dict[int, Tuple[str, float]] = {}

# Import config from extraconfig
from extraconfig import EXT_BLACKLIST, MAX_JPEG_RECURSIONS, MAX_JPEG_QUALITY

DISCORD_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
DISCORD_SAFE_UPLOAD_BYTES = int(19.5 * 1024 * 1024)
FFMPEG_BIN = shutil.which("ffmpeg")
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMPACT_FONT_PATH = os.path.join(BASE_DIR, "resources", "impact.ttf")


@functools.lru_cache(maxsize=32)
def _get_impact_font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(IMPACT_FONT_PATH, size)


@functools.lru_cache(maxsize=4)
def _get_bubble_template(position: str) -> Optional[Image.Image]:
    """Load speech bubble template as RGBA with transparent exterior below the tail."""
    path = os.path.join(BASE_DIR, "resources", "bubbles", f"{position}.png")
    if not os.path.exists(path):
        return None
    im = Image.open(path).convert("RGBA")
    alpha = im.split()[3]
    if alpha.getextrema()[0] < 255:
        return im

    # Template lacks an alpha channel (e.g. right.png saved as L): flood-fill exterior from bottom corners
    rgb = im.convert("RGB")
    sentinel = (255, 0, 255)
    ImageDraw.floodfill(rgb, (0, rgb.height - 1), sentinel, thresh=30)
    ImageDraw.floodfill(rgb, (rgb.width - 1, rgb.height - 1), sentinel, thresh=30)
    px = rgb.load()
    mask = Image.new("L", rgb.size, 255)
    mpx = mask.load()
    for y in range(rgb.height):
        for x in range(rgb.width):
            if px[x, y] == sentinel:
                mpx[x, y] = 0
    im.putalpha(mask)
    return im


# View for selecting an image from multiple attachments
class ImageSelectView(View):
    def __init__(self, interaction: discord.Interaction, attachments: list[discord.Attachment]):
        super().__init__(timeout=30)
        self.interaction = interaction
        self.attachments = attachments
        self.selected_url = None
        self.selected_index = None

        for i, att in enumerate(attachments[:5]):
            button = Button(label=f"Image {i+1}", custom_id=f"img_{i}")
            async def button_callback(inter, index=i, att=att):
                # Only allow the original user to press these buttons
                if inter.user.id != self.interaction.user.id:
                    await inter.response.send_message("🚫 Not your selection!", ephemeral=True)
                    return

                # store selection for 30 minutes
                USER_SELECTED[self.interaction.user.id] = (att.url, time.time() + 30 * 60)

                self.selected_url = att.url
                self.selected_index = index + 1
                # Update the ephemeral message to confirm and remove buttons
                await inter.response.edit_message(
                    content=f"✅ Image #{index+1} selected ({att.filename})",
                    view=None
                )
                self.stop()
            button.callback = button_callback
            self.add_item(button)

        # Add cancel button
        cancel = Button(label="Cancel", style=discord.ButtonStyle.danger)
        async def cancel_callback(inter):
            if inter.user.id != self.interaction.user.id:
                await inter.response.send_message("🚫 Not your selection!", ephemeral=True)
                return
            await inter.response.edit_message(content="❌ Selection canceled.", view=None)
            self.stop()
        cancel.callback = cancel_callback
        self.add_item(cancel)


def _is_klipy_host(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host == "klipy.com" or host.endswith(".klipy.com")


def _extract_klipy_gif_from_html(html: str) -> Optional[str]:
    """Extract a .gif URL (or fallback .webp) from a Klipy page's HTML."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
    if m:
        try:
            data = json.loads(m.group(1))
            gif_urls: List[str] = []

            def walk(obj):
                if isinstance(obj, dict):
                    # Prefer explicit gif/hd/md keys first
                    for k in ("gif", "hd", "md", "sm", "url"):
                        if k in obj:
                            walk(obj[k])
                    for k, v in obj.items():
                        if k not in ("gif", "hd", "md", "sm", "url"):
                            walk(v)
                elif isinstance(obj, list):
                    for item in obj:
                        walk(item)
                elif isinstance(obj, str) and obj.startswith("http"):
                    path = urllib.parse.urlparse(obj).path.lower()
                    if path.endswith(".gif"):
                        gif_urls.append(obj)

            walk(data)
            if gif_urls:
                return gif_urls[0]
        except Exception:
            pass

    for pattern in (
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
    ):
        m2 = re.search(pattern, html, re.IGNORECASE)
        if m2:
            candidate = m2.group(1)
            if urllib.parse.urlparse(candidate).path.lower().endswith(".gif"):
                return candidate

    m3 = re.search(r'(https?://[^"\'\s<>]*klipy\.com/[^"\'\s<>]+\.gif(?:\?[^"\'\s<>]*)?)', html, re.IGNORECASE)
    if m3:
        return m3.group(1)

    # Fallback: og:image even if .webp (caller will try upgrading .webp -> .gif)
    m4 = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
    if m4:
        return m4.group(1)
    return None


async def _upgrade_klipy_webp_to_gif(session: aiohttp.ClientSession, url: str) -> str:
    """If a Klipy CDN URL ends in .webp, probe its .gif sibling and return it when valid."""
    if not _is_klipy_host(url):
        return url
    parsed = urllib.parse.urlparse(url)
    if not parsed.path.lower().endswith(".webp"):
        return url

    gif_path = re.sub(r"\.webp$", ".gif", parsed.path, flags=re.IGNORECASE)
    gif_url = urllib.parse.urlunparse(parsed._replace(path=gif_path))
    try:
        async with session.head(gif_url, allow_redirects=True, timeout=6) as h:
            ctype = h.headers.get("Content-Type", "").lower()
            if h.status == 200 and ("gif" in ctype or str(h.url).lower().endswith(".gif")):
                return str(h.url)
    except Exception:
        pass
    try:
        async with session.get(gif_url, allow_redirects=True, headers={"Range": "bytes=0-63"}, timeout=6) as g:
            ctype = g.headers.get("Content-Type", "").lower()
            if g.status in (200, 206) and ("gif" in ctype or str(g.url).lower().endswith(".gif")):
                return str(g.url)
    except Exception:
        pass
    return url


async def _resolve_media_url(session: Optional[aiohttp.ClientSession], url: str) -> Optional[str]:
    """Return a direct media URL (or same URL) if it appears to be image/video."""
    if not session:
        return None

    if _is_klipy_host(url):
        path = urllib.parse.urlparse(url).path.lower()
        if path.endswith(".gif"):
            return url
        if path.endswith(".webp"):
            return await _upgrade_klipy_webp_to_gif(session, url)
        try:
            async with session.get(
                url,
                allow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=8,
            ) as g:
                ctype = g.headers.get("Content-Type", "").lower()
                final = str(g.url)
                if "gif" in ctype:
                    return final
                if "webp" in ctype:
                    return await _upgrade_klipy_webp_to_gif(session, final)
                if "html" in ctype or not ctype:
                    html = await g.text(errors="ignore")
                    extracted = _extract_klipy_gif_from_html(html)
                    if extracted:
                        return await _upgrade_klipy_webp_to_gif(session, extracted)
        except Exception:
            pass

    try:
        async with session.head(url, allow_redirects=True, timeout=6) as h:
            ctype = h.headers.get("Content-Type", "").lower()
            if ctype.startswith("image/") or "gif" in ctype or "webp" in ctype or ctype.startswith("video/"):
                final = str(h.url)
                return await _upgrade_klipy_webp_to_gif(session, final)
    except Exception:
        pass

    try:
        headers = {"Range": "bytes=0-8191"}
        async with session.get(url, allow_redirects=True, headers=headers, timeout=8) as g:
            ctype = g.headers.get("Content-Type", "").lower()
            final = str(g.url)
            if ctype.startswith("image/") or "gif" in ctype or "webp" in ctype or ctype.startswith("video/"):
                return await _upgrade_klipy_webp_to_gif(session, final)

            path = urllib.parse.urlparse(final).path.lower()
            if any(path.endswith(ext) for ext in ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.mp4', '.webm')):
                return await _upgrade_klipy_webp_to_gif(session, final)

            if "tenor.com" in final:
                text = await g.text()
                m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.DOTALL)
                if m:
                    try:
                        data = json.loads(m.group(1))
                        media = (
                            data.get("props", {})
                                .get("pageProps", {})
                                .get("post", {})
                                .get("media")
                        )
                        if media and isinstance(media, list) and media:
                            main = media[0]
                            for key in ("gif", "mediumgif", "mp4", "preview", "tinygif"):
                                if isinstance(main.get(key), dict) and main[key].get("url"):
                                    return main[key]["url"]
                            for key in ("url",):
                                if main.get(key):
                                    return main.get(key)
                    except Exception:
                        pass

                m2 = re.search(r'<meta[^>]+property=["\']og:(?:image|video)["\'][^>]+content=["\']([^"\']+)["\']', text)
                if m2:
                    return m2.group(1)
    except Exception:
        pass

    return None


@app_commands.context_menu(name="Select image")
async def select_image(interaction: discord.Interaction, message: discord.Message):
    """Context menu: choose an image/gif/link from a message and store it for 30 minutes."""
    await interaction.response.defer(ephemeral=True)

    valid_attachments: List[Tuple[str, str]] = []
    session = interaction.client.http_session

    # 1) Direct attachments (Discord-hosted) - highest priority
    for a in message.attachments:
        if a.filename and a.filename.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp')):
            valid_attachments.append((a.url, a.filename))

    # 2) URLs in message content (resolve Tenor/Klipy/direct links before embed thumbnails)
    url_pattern = r"(https?://[^\s<>]+)"
    found_links = re.findall(url_pattern, message.content or "")
    if session:
        for link in found_links:
            try:
                resolved = await _resolve_media_url(session, link)
                if resolved:
                    fname = os.path.basename(urllib.parse.urlparse(resolved).path) or resolved
                    valid_attachments.append((resolved, fname))
            except Exception:
                pass

    # 3) Embeds (resolve Klipy/Tenor embed page URLs first, upgrade Klipy .webp previews to .gif)
    for e in message.embeds:
        embed_url = getattr(e, "url", None)
        embed_resolved_klipy = False
        if embed_url and session and _is_klipy_host(embed_url):
            try:
                resolved = await _resolve_media_url(session, embed_url)
                if resolved:
                    fname = os.path.basename(urllib.parse.urlparse(resolved).path) or resolved
                    valid_attachments.append((resolved, fname))
                    embed_resolved_klipy = True
            except Exception:
                pass

        for media_obj in (getattr(e, "image", None), getattr(e, "thumbnail", None)):
            if media_obj and getattr(media_obj, "url", None):
                url = media_obj.url
                if _is_klipy_host(url):
                    if embed_resolved_klipy and url.lower().split("?")[0].endswith(".webp"):
                        continue
                    if session:
                        url = await _upgrade_klipy_webp_to_gif(session, url)
                valid_attachments.append((url, os.path.basename(urllib.parse.urlparse(url).path) or url))

        if embed_url and not embed_resolved_klipy:
            if embed_url.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp')):
                valid_attachments.append((embed_url, os.path.basename(urllib.parse.urlparse(embed_url).path) or embed_url))

    # Drop Klipy .webp duplicates if a .gif was resolved for the same message
    has_klipy_gif = any(_is_klipy_host(u) and urllib.parse.urlparse(u).path.lower().endswith(".gif") for u, _ in valid_attachments)
    if has_klipy_gif:
        valid_attachments = [
            (u, f) for u, f in valid_attachments
            if not (_is_klipy_host(u) and urllib.parse.urlparse(u).path.lower().endswith(".webp"))
        ]

    seen = set()
    filtered = []
    for url, fname in valid_attachments:
        if url in seen:
            continue
        seen.add(url)
        filtered.append((url, fname))
    valid_attachments = filtered

    if not valid_attachments:
        await interaction.followup.send("❌ No valid images or GIFs found in that message.", ephemeral=True)
        return None, None

    if len(valid_attachments) == 1:
        url, fname = valid_attachments[0]
        USER_SELECTED[interaction.user.id] = (url, time.time() + 30 * 60)
        await interaction.followup.send(f"✅ Image selected automatically: `{fname}`", ephemeral=True)
        return url, fname

    class MultiImageSelectView(View):
        def __init__(self, interaction: discord.Interaction, attachments: List[Tuple[str,str]]):
            super().__init__(timeout=60)
            self.interaction = interaction
            self.attachments = attachments
            self.selected_url = None
            self.selected_index = None

            for idx, (url, fname) in enumerate(attachments[:5], start=1):
                btn = Button(label=f"{idx}: {fname[:40]}", custom_id=f"img_{idx}")
                async def make_cb(inter, b_url=url, b_idx=idx, b_fname=fname):
                    if inter.user.id != self.interaction.user.id:
                        await inter.response.send_message("🚫 Not your selection!", ephemeral=True)
                        return
                    USER_SELECTED[self.interaction.user.id] = (b_url, time.time() + 30 * 60)
                    self.selected_url = b_url
                    self.selected_index = b_idx
                    await inter.response.edit_message(content=f"✅ Image #{b_idx} selected ({b_fname})", view=None)
                    self.stop()
                btn.callback = make_cb
                self.add_item(btn)

            cancel = Button(label="Cancel", style=discord.ButtonStyle.danger)
            async def cancel_cb(inter):
                if inter.user.id != self.interaction.user.id:
                    await inter.response.send_message("🚫 Not your selection!", ephemeral=True)
                    return
                await inter.response.edit_message(content="❌ Selection canceled.", view=None)
                self.stop()
            cancel.callback = cancel_cb
            self.add_item(cancel)

    view = MultiImageSelectView(interaction, valid_attachments)
    await interaction.followup.send("🖼️ Multiple images found — pick one:", view=view, ephemeral=True)
    await view.wait()

    if not view.selected_url:
        await interaction.followup.send("❌ No image selected (timed out or cancelled).", ephemeral=True)
        return None, None

    return view.selected_url, valid_attachments[view.selected_index - 1][1]


class ImageCommands(app_commands.Group):
    def __init__(self, bot):
        super().__init__(name="image", description="Image manipulation commands")
        self.bot = bot

    def _get_user_selection(self, user_id: int) -> Optional[str]:
        entry = USER_SELECTED.get(user_id)
        if not entry:
            return None
        url, expiry = entry
        if time.time() > expiry:
            del USER_SELECTED[user_id]
            return None
        return url

    async def _fetch_bytes(self, attachment: Optional[discord.Attachment], url: Optional[str]) -> Optional[bytes]:
        """Fetch bytes from either an attachment or URL."""
        if attachment:
            try:
                return await attachment.read()
            except Exception as e:
                log.exception("Failed to read attachment: %s", e)
                return None
        if not url:
            return None
        session = self.bot.http_session
        if not session:
            log.error("HTTP session not available")
            return None
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                return await resp.read()
        except Exception as e:
            log.exception("Failed to fetch URL: %s", e)
            return None

    async def _send_image_bytes(self, interaction: discord.Interaction, data: bytes, filename: str):
        """Send image bytes as a Discord file, falling back to Litterbox if over 20 MB."""
        size_kb = len(data) / 1024
        size_str = f"{size_kb:.1f} KB" if size_kb < 1024 else f"{size_kb/1024:.2f} MB"

        if len(data) > DISCORD_MAX_UPLOAD_BYTES:
            url = await upload_to_litterbox(
                data,
                filename,
                session=getattr(self.bot, "http_session", None),
            )
            if url:
                await interaction.followup.send(
                    content=f"`{filename}` | **{size_str}** (over 20 MB Discord limit)\n{url}"
                )
            else:
                await interaction.followup.send(
                    content=f"❌ `{filename}` is **{size_str}** (over Discord's 20 MB limit) and fallback hosting failed.",
                    ephemeral=True,
                )
            return

        bio = io.BytesIO(data)
        file = discord.File(bio, filename=filename)
        await interaction.followup.send(content=f"`{filename}` | **{size_str}**", file=file)

    def _load_frames_from_bytes(self, data: bytes) -> Tuple[List[Image.Image], int]:
        """Return list of PIL frames and a default duration (ms) with proper GIF reconstruction."""
        bio = io.BytesIO(data)
        im = Image.open(bio)
        frames: List[Image.Image] = []
        duration = 80
        try:
            try:
                duration = im.info.get("duration", duration)
            except Exception:
                pass

            if getattr(im, "is_animated", False):
                current = Image.new("RGBA", im.size)
                for frame in ImageSequence.Iterator(im):
                    dispose = frame.info.get("disposal", 0)
                    if dispose == 2:
                        current = Image.new("RGBA", im.size)
                    
                    rgba_frame = frame.convert("RGBA")
                    if frame.tile:
                        try:
                            crop_box = frame.tile[0][1]
                            current.paste(rgba_frame.crop(crop_box), crop_box, rgba_frame.crop(crop_box))
                        except Exception:
                            current.alpha_composite(rgba_frame)
                    else:
                        current.alpha_composite(rgba_frame)
                    
                    frames.append(current.copy())
            else:
                frames = [im.convert("RGBA")]
        except Exception as e:
            log.error(f"Error loading frames: {e}", exc_info=True)
            try:
                im.seek(0)
                frames = [im.convert("RGBA")]
            except Exception:
                frames = []
        return frames, duration

    def _encode_gif_pillow(
        self,
        frames: List[Image.Image],
        duration_ms: int = 80,
        loop: int = 0,
        *,
        max_colors: int = 256,
    ) -> bytes:
        """Encode one or more PIL frames to GIF using a shared global palette."""
        if not frames:
            return b""

        first_rgba = frames[0].convert("RGBA")
        extrema = first_rgba.getextrema()
        has_transparency = len(extrema) == 4 and extrema[3][0] < 255
        palette_limit = min(255 if has_transparency else 256, max_colors)

        # Build one shared global palette from up to 4 evenly spaced frames
        sample_indices = sorted({int(i * (len(frames) - 1) / max(1, min(3, len(frames) - 1))) for i in range(min(4, len(frames)))})
        thumb_w = min(160, frames[0].width)
        thumb_h = max(1, int(frames[0].height * (thumb_w / max(1, frames[0].width))))
        strip = Image.new("RGB", (thumb_w, thumb_h * len(sample_indices)))
        for idx, fi in enumerate(sample_indices):
            strip.paste(frames[fi].convert("RGB").resize((thumb_w, thumb_h), Image.Resampling.BILINEAR), (0, idx * thumb_h))
        global_palette = strip.quantize(colors=palette_limit, method=Image.Quantize.MEDIANCUT)

        processed_frames = []
        for f in frames:
            rgb = f.convert("RGB")
            p_frame = rgb.quantize(palette=global_palette, dither=Image.Dither.FLOYDSTEINBERG)
            if has_transparency:
                alpha = f.convert("RGBA").split()[3]
                mask = Image.eval(alpha, lambda a: 255 if a < 128 else 0)
                p_frame.paste(255, mask)
            processed_frames.append(p_frame)

        bio = io.BytesIO()
        save_kwargs = {
            "format": "GIF",
            "loop": loop,
            "optimize": True,
        }
        if len(processed_frames) > 1:
            save_kwargs.update({
                "save_all": True,
                "append_images": processed_frames[1:],
                "duration": max(20, int(duration_ms or 80)),
                "disposal": 2 if has_transparency else 1,
            })
        if has_transparency:
            save_kwargs["transparency"] = 255

        processed_frames[0].save(bio, **save_kwargs)
        return bio.getvalue()

    def _encode_raw_frames_ffmpeg(
        self,
        frames: List[Image.Image],
        duration_ms: int = 80,
        loop: int = 0,
        *,
        max_colors: int = 256,
    ) -> Optional[bytes]:
        """Encode PIL RGBA frames via ffmpeg palettegen/paletteuse. Returns None if unavailable/failed."""
        if not FFMPEG_BIN or not frames:
            return None

        w, h = frames[0].size
        fps = max(1.0, min(50.0, 1000.0 / max(20, int(duration_ms or 80))))
        single = len(frames) == 1
        stats_mode = "single" if single else "diff"
        dither = "floyd_steinberg" if single else "bayer:bayer_scale=3:diff_mode=rectangle"
        vf = (
            f"split[s0][s1];"
            f"[s0]palettegen=max_colors={max_colors}:reserve_transparent=on:stats_mode={stats_mode}[p];"
            f"[s1][p]paletteuse=dither={dither}:alpha_threshold=128"
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "out.gif")
            cmd = [
                FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "rgba",
                "-s", f"{w}x{h}", "-r", f"{fps:.3f}",
                "-i", "pipe:0",
                "-vf", vf,
                "-loop", str(loop),
                out_path,
            ]
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                assert proc.stdin is not None
                for f in frames:
                    rgba = f if f.mode == "RGBA" else f.convert("RGBA")
                    if rgba.size != (w, h):
                        rgba = rgba.resize((w, h), Image.Resampling.LANCZOS)
                    proc.stdin.write(rgba.tobytes())
                proc.stdin.close()
                proc.wait(timeout=45)
            except Exception as e:
                proc.kill()
                proc.wait()
                log.warning(f"ffmpeg raw frame encoding failed: {e}")
                return None

            if proc.returncode != 0 or not os.path.exists(out_path):
                err = proc.stderr.read().decode(errors="ignore") if proc.stderr else ""
                log.warning(f"ffmpeg exited {proc.returncode}: {err[-300:]}")
                return None

            with open(out_path, "rb") as f:
                return f.read()

    def _stream_webp_to_gif_ffmpeg(
        self,
        data: bytes,
        max_dim: int = 900,
        fps_cap: Optional[int] = None,
        max_colors: int = 256,
    ) -> Optional[bytes]:
        """Stream animated WebP frames one-by-one into ffmpeg to keep Python RAM flat."""
        if not FFMPEG_BIN:
            return None

        im = Image.open(io.BytesIO(data))
        w, h = im.size
        scale = min(1.0, max_dim / max(1, max(w, h)))
        tw = max(1, int(round(w * scale)))
        th = max(1, int(round(h * scale)))
        duration_ms = max(20, int(im.info.get("duration") or 80))
        src_fps = 1000.0 / duration_ms
        fps = min(src_fps, float(fps_cap)) if fps_cap else min(src_fps, 50.0)
        step = max(1, int(round(src_fps / fps))) if fps_cap and src_fps > fps_cap else 1

        vf = (
            f"split[s0][s1];"
            f"[s0]palettegen=max_colors={max_colors}:reserve_transparent=on:stats_mode=diff[p];"
            f"[s1][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle:alpha_threshold=128"
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "out.gif")
            cmd = [
                FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "rgba",
                "-s", f"{tw}x{th}", "-r", f"{fps:.3f}",
                "-i", "pipe:0",
                "-vf", vf,
                "-loop", "0",
                out_path,
            ]
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                assert proc.stdin is not None
                canvas = Image.new("RGBA", (w, h))
                for idx, frame in enumerate(ImageSequence.Iterator(im)):
                    dispose = frame.info.get("disposal", 0)
                    if dispose == 2:
                        canvas = Image.new("RGBA", (w, h))
                    rgba_frame = frame.convert("RGBA")
                    if frame.tile:
                        try:
                            crop_box = frame.tile[0][1]
                            canvas.paste(rgba_frame.crop(crop_box), crop_box, rgba_frame.crop(crop_box))
                        except Exception:
                            canvas.alpha_composite(rgba_frame)
                    else:
                        canvas.alpha_composite(rgba_frame)
                    if idx % step != 0:
                        continue
                    out_frame = canvas if (tw, th) == (w, h) else canvas.resize((tw, th), Image.Resampling.LANCZOS)
                    proc.stdin.write(out_frame.tobytes())
                proc.stdin.close()
                proc.wait(timeout=45)
            except Exception as e:
                proc.kill()
                proc.wait()
                log.warning(f"ffmpeg animated webp stream failed: {e}")
                return None

            if proc.returncode != 0 or not os.path.exists(out_path):
                return None
            with open(out_path, "rb") as f:
                return f.read()

    def _force_gif_sync(self, data: bytes) -> bytes:
        """Convert image/animation bytes into an optimized GIF, fitting under 20 MB when possible."""
        im = Image.open(io.BytesIO(data))
        is_animated = getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1
        is_anim_webp = im.format == "WEBP" and is_animated
        im.close()

        presets = [(900, None, 256), (640, 20, 256), (480, 15, 256), (360, 12, 128)]
        best_bytes: Optional[bytes] = None

        if FFMPEG_BIN:
            if is_anim_webp:
                for max_dim, fps_cap, max_colors in presets:
                    res = self._stream_webp_to_gif_ffmpeg(data, max_dim=max_dim, fps_cap=fps_cap, max_colors=max_colors)
                    if res:
                        best_bytes = res
                        if len(res) <= DISCORD_SAFE_UPLOAD_BYTES:
                            return res
            else:
                with tempfile.TemporaryDirectory() as tmpdir:
                    in_path = os.path.join(tmpdir, "input")
                    out_path = os.path.join(tmpdir, "out.gif")
                    with open(in_path, "wb") as f:
                        f.write(data)

                    for max_dim, fps_cap, max_colors in presets:
                        filters = [f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease:flags=lanczos"]
                        if fps_cap and is_animated:
                            filters.append(f"fps={fps_cap}")
                        stats_mode = "diff" if is_animated else "single"
                        dither = "bayer:bayer_scale=3:diff_mode=rectangle" if is_animated else "floyd_steinberg"
                        vf = (
                            f"{','.join(filters)},split[s0][s1];"
                            f"[s0]palettegen=max_colors={max_colors}:reserve_transparent=on:stats_mode={stats_mode}[p];"
                            f"[s1][p]paletteuse=dither={dither}:alpha_threshold=128"
                        )
                        cmd = [
                            FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error",
                            "-i", in_path, "-vf", vf,
                        ]
                        if is_animated:
                            cmd += ["-loop", "0"]
                        cmd.append(out_path)
                        proc = subprocess.run(cmd, capture_output=True, timeout=45)
                        if proc.returncode == 0 and os.path.exists(out_path):
                            with open(out_path, "rb") as f:
                                res = f.read()
                            best_bytes = res
                            if len(res) <= DISCORD_SAFE_UPLOAD_BYTES:
                                return res

        if best_bytes:
            return best_bytes

        # Pillow fallback if ffmpeg is missing or failed
        frames, duration = self._load_frames_from_bytes(data)
        for max_dim, fps_cap, max_colors in presets:
            scaled = self._resize_if_needed(frames, max_dim=max_dim)
            dur = duration
            if fps_cap and len(scaled) > 1:
                src_fps = 1000.0 / max(20, int(duration or 80))
                if src_fps > fps_cap:
                    step = max(2, int(round(src_fps / fps_cap)))
                    scaled = scaled[::step]
                    dur = int(duration * step)
            res = self._encode_gif_pillow(scaled, duration_ms=dur, max_colors=max_colors)
            best_bytes = res
            if len(res) <= DISCORD_SAFE_UPLOAD_BYTES:
                return res
        return best_bytes or b""

    def _frames_to_gif_bytes(self, frames: List[Image.Image], duration_ms: int = 80, loop: int = 0) -> bytes:
        """
        Saves frames to bytes.
        - Single frame: PNG (lossless)
        - Multiple: GIF via ffmpeg palettegen/paletteuse (or shared-palette Pillow fallback).
        """
        if len(frames) > 200:
            log.info(f"Optimizing {len(frames)} frames for performance.")
            w, h = frames[0].size
            if max(w, h) > 500:
                frames = self._resize_if_needed(frames, max_dim=480)
            if len(frames) > 200:
                frames = frames[::2]
                duration_ms *= 2
            if len(frames) > 300:
                frames = frames[:300]

        if len(frames) == 1:
            bio = io.BytesIO()
            frame = frames[0]
            if frame.mode != "RGBA":
                frame = frame.convert("RGBA")
            frame.save(bio, format="PNG", optimize=True)
            return bio.getvalue()

        res = self._encode_raw_frames_ffmpeg(frames, duration_ms=duration_ms, loop=loop)
        if res:
            return res
        return self._encode_gif_pillow(frames, duration_ms=duration_ms, loop=loop)

    def wrap_text(self, text: str, font: ImageFont.ImageFont, max_width: int) -> List[str]:
        max_width = max(1, int(max_width))
        lines = []
        for word in text.split():
            while font.getlength(word) > max_width and len(word) > 1:
                split_idx = 1
                for i in range(2, len(word) + 1):
                    if font.getlength(word[:i]) > max_width:
                        break
                    split_idx = i
                lines.append(word[:split_idx])
                word = word[split_idx:]
            lines.append(word)

        wrapped_lines = []
        current_line = ""
        for word in lines:
            test_line = f"{current_line} {word}".strip() if current_line else word
            if font.getlength(test_line) <= max_width:
                current_line = test_line
            else:
                if current_line:
                    wrapped_lines.append(current_line)
                current_line = word
        if current_line:
            wrapped_lines.append(current_line)
        return wrapped_lines or [""]

    def _draw_text_centered(
        self,
        img: Image.Image,
        wrapped_lines: List[str],
        font: ImageFont.ImageFont,
        box_h: int,
        *,
        bottom: bool = False,
        padding: int = 10,
        bg_color: Tuple[int,int,int,int] = (255, 255, 255, 255)
    ) -> Image.Image:
        """Pastes the image onto a larger canvas containing a centered text caption block."""
        is_transparent = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
        target_mode = "RGBA" if is_transparent else "RGB"
        
        if img.mode != target_mode:
             img = img.convert(target_mode)

        w, h = img.size
        new_h = h + box_h
        
        bg_canvas_col = (255, 255, 255, 0) if target_mode == "RGBA" else (255, 255, 255)
        new_img = Image.new(target_mode, (w, new_h), bg_canvas_col)

        if bottom:
            new_img.paste(img, (0, 0))
            box_y = h
        else:
            new_img.paste(img, (0, box_h))
            box_y = 0

        draw = ImageDraw.Draw(new_img)
        draw.rectangle([0, box_y, w, box_y + box_h], fill=bg_color)

        bbox = font.getbbox("Ay")
        lh = max(1, (bbox[3] - bbox[1]) + max(2, int((bbox[3] - bbox[1]) * 0.18)))
        total_h = len(wrapped_lines) * lh
        start_y = box_y + max(padding, (box_h - total_h) // 2) - bbox[1]
        for i, line in enumerate(wrapped_lines):
            lb = draw.textbbox((0, 0), line, font=font)
            tw = lb[2] - lb[0]
            tx = (w - tw) // 2 - lb[0]
            ty = start_y + i * lh
            draw.text((tx, ty), line, font=font, fill=(0, 0, 0))

        return new_img

    def _flip_frame(self, frame: Image.Image, axis: Literal["horizontal", "vertical", "both"]) -> Image.Image:
        if axis == "horizontal":
            return frame.transpose(Image.FLIP_LEFT_RIGHT)
        elif axis == "vertical":
            return frame.transpose(Image.FLIP_TOP_BOTTOM)
        else:
            return frame.transpose(Image.FLIP_LEFT_RIGHT).transpose(Image.FLIP_TOP_BOTTOM)

    def _jpegify_bytes(self, frames: List[Image.Image], recursions: int = 1, quality: int = 10, scale_down: bool = True) -> List[Image.Image]:
        """Apply jpeg artifact recursion to each frame with optional downscale/upscale to amplify artifacts."""
        out_frames = []
        for frame in frames:
            w, h = frame.size
            img = frame.convert("RGB")
            
            if scale_down:
                factor = 3
                dw = max(64, w // factor)
                dh = max(64, h // factor)
                img = img.resize((dw, dh), Image.Resampling.BILINEAR)
                
            for _ in range(max(1, recursions)):
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality)
                buf.seek(0)
                img = Image.open(buf).convert("RGB")
                
            if scale_down:
                img = img.resize((w, h), Image.Resampling.NEAREST)
                
            out_frames.append(img.convert("RGBA"))
        return out_frames

    def _motion_blur_frame(self, img: Image.Image, radius: float, angle: float) -> Image.Image:
        """Applies directional motion blur by averaging symmetric shifted samples."""
        R = int(round(radius))
        if R <= 1:
            return img

        rad = math.radians(angle)
        dx = math.cos(rad)
        dy = math.sin(rad)

        src = img.convert("RGBA")
        # Pad edge pixels by repeating border via resize/crop? Keeping affine with uniform running mean
        steps = max(3, min(40, R))
        if steps % 2 == 0:
            steps += 1
        half = steps // 2
        step_dist = (R * 2.0) / max(1, steps - 1)

        acc = None
        for idx, k in enumerate(range(-half, half + 1)):
            offset_x = dx * k * step_dist
            offset_y = dy * k * step_dist
            shifted = src.transform(
                src.size,
                Image.Transform.AFFINE,
                (1, 0, offset_x, 0, 1, offset_y),
                resample=Image.Resampling.BILINEAR,
            )
            if acc is None:
                acc = shifted
            else:
                acc = Image.blend(acc, shifted, 1.0 / (idx + 1))

        assert acc is not None
        return acc.convert(img.mode)

    def _resize_if_needed(self, frames: List[Image.Image], max_dim: int = 900) -> List[Image.Image]:
        """Resize frames so largest side <= max_dim to avoid massive processing."""
        w, h = frames[0].size
        max_side = max(w, h)
        if max_side <= max_dim:
            return frames
        ratio = max_dim / max_side
        new_size = (int(w * ratio), int(h * ratio))
        resized = [f.resize(new_size, Image.LANCZOS) for f in frames]
        return resized

    async def _resolve_image_bytes(
        self,
        interaction: discord.Interaction,
        attachment: Optional[discord.Attachment],
        image_url: Optional[str],
    ) -> Optional[bytes]:
        """Combine sources: explicit attachment -> explicit url -> user's selection -> referenced message attachment."""
        if attachment:
            b = await self._fetch_bytes(attachment, None)
            if b:
                return b

        if image_url:
            b = await self._fetch_bytes(None, image_url)
            if b:
                return b

        sel = self._get_user_selection(interaction.user.id)
        if sel:
            b = await self._fetch_bytes(None, sel)
            if b:
                return b

        msg = getattr(interaction, "message", None)
        if msg and getattr(msg, "reference", None):
            try:
                ref_msg = await interaction.channel.fetch_message(msg.reference.message_id)
                if ref_msg.attachments:
                    return await self._fetch_bytes(ref_msg.attachments[0], None)
            except Exception:
                pass

        return None

    @app_commands.command(name="forcegif", description="Convert an image (or gif) to a forced GIF output.")
    @cooldown(cl=10, tm=25.0, ft=3)
    async def force_gif(
        self,
        interaction: discord.Interaction,
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        log.info(f"ForceGIF invoked by {interaction.user.id}")
        await interaction.response.defer()
        if image and (image.filename.lower().endswith(EXT_BLACKLIST)):
            return await interaction.followup.send("❌ Invalid image extension! Try using a PNG, WEBP or JPEG.")
        elif image_url and image_url.split("?")[0].lower().endswith(EXT_BLACKLIST):
            return await interaction.followup.send("❌ Invalid url extension! Try using a PNG, WEBP or JPEG.")        
        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        gif = await asyncio.to_thread(self._force_gif_sync, data)
        if not gif:
            return await interaction.followup.send("❌ Failed to convert image to GIF.", ephemeral=True)
        log.successtrace(f"ForceGIF success for {interaction.user.id}")
        await self._send_image_bytes(interaction, gif, "forced.gif")

    def _caption_sync(self, data: bytes, caption: str, bottom: bool) -> Tuple[bytes, str]:
        frames, duration = self._load_frames_from_bytes(data)
        if not frames:
            return b"", ""
        frames = self._resize_if_needed(frames, max_dim=900)

        w, h = frames[0].size
        font_size = max(24, min(96, int(w * 0.11)))
        min_font = 16
        padding = max(8, int(font_size * 0.25))

        font = _get_impact_font(font_size)
        wrapped_lines = []
        for para in caption.split("\n"):
            wrapped_lines.extend(self.wrap_text(para, font, w - 2 * padding))

        bbox = font.getbbox("Ay")
        lh = max(1, (bbox[3] - bbox[1]) + max(2, int((bbox[3] - bbox[1]) * 0.18)))
        box_h = len(wrapped_lines) * lh + 2 * padding

        while box_h > h * 0.45 and font_size > min_font:
            font_size -= 2
            padding = max(6, int(font_size * 0.25))
            font = _get_impact_font(font_size)
            wrapped_lines = []
            for para in caption.split("\n"):
                wrapped_lines.extend(self.wrap_text(para, font, w - 2 * padding))
            bbox = font.getbbox("Ay")
            lh = max(1, (bbox[3] - bbox[1]) + max(2, int((bbox[3] - bbox[1]) * 0.18)))
            box_h = len(wrapped_lines) * lh + 2 * padding

        out_frames = [
            self._draw_text_centered(
                f,
                wrapped_lines,
                font,
                box_h,
                bottom=bottom,
                padding=padding,
            )
            for f in frames
        ]

        if len(frames) == 1:
            bio = io.BytesIO()
            out_frames[0].save(bio, format="PNG", optimize=True)
            return bio.getvalue(), "captioned.png"
        return self._frames_to_gif_bytes(out_frames, duration_ms=duration), "captioned.gif"

    @app_commands.command(name="caption", description="Add a caption at the top or bottom of an image (accepts gifs).")
    @cooldown(cl=15, tm=30.0, ft=3)
    async def caption_image(
        self,
        interaction: discord.Interaction,
        caption: str,
        bottom: bool = False,
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        log.info(f"Caption invoked by {interaction.user.id}: {caption}")
        await interaction.response.defer()
        if image and (image.filename.lower().endswith(EXT_BLACKLIST)):
            return await interaction.followup.send("❌ Invalid image extension! Try using a PNG, WEBP or JPEG.")
        elif image_url and image_url.split("?")[0].lower().endswith(EXT_BLACKLIST):
            return await interaction.followup.send("❌ Invalid url extension! Try using a PNG, WEBP or JPEG.")        
        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        out_bytes, fname = await asyncio.to_thread(self._caption_sync, data, caption, bottom)
        if not out_bytes:
            return await interaction.followup.send("❌ Failed to process image.", ephemeral=True)
        await self._send_image_bytes(interaction, out_bytes, fname)

    @app_commands.command(name="jpegify", description="Apply JPEG artifacting. Set recursions to repeat the effect.")
    @app_commands.describe(
        recursions="Number of times to save as JPEG (default: 1)",
        quality="JPEG quality from 1 (worst) to 100 (best) (default: 10)",
        scale_down="Whether to downscale first to amplify artifacts (default: True)"
    )
    @cooldown(cl=10, tm=25.0, ft=3)
    async def jpegify(
        self,
        interaction: discord.Interaction,
        recursions: int = 1,
        quality: int = 10,
        scale_down: bool = True,
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        await interaction.response.defer()
        if image and (image.filename.lower().endswith(EXT_BLACKLIST)):
            return await interaction.followup.send("❌ Invalid image extension! Try using a PNG, WEBP or JPEG.")
        elif image_url and image_url.split("?")[0].lower().endswith(EXT_BLACKLIST):
            return await interaction.followup.send("❌ Invalid url extension! Try using a PNG, WEBP or JPEG.")

        if recursions > MAX_JPEG_RECURSIONS:
            return await interaction.followup.send(f"❌ Recursions too high! Max is {MAX_JPEG_RECURSIONS}.", ephemeral=True)
        
        log.info(f"Jpegify invoked by {interaction.user.id} (recursions: {recursions})")
        recursions = max(1, min(25, recursions))
        quality = max(1, min(100, quality))
        
        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        def _work():
            frames, duration = self._load_frames_from_bytes(data)
            frames = self._resize_if_needed(frames, max_dim=900)
            out_frames = self._jpegify_bytes(frames, recursions=recursions, quality=quality, scale_down=scale_down)
            return self._frames_to_gif_bytes(out_frames, duration_ms=duration)

        gif = await asyncio.to_thread(_work)
        await self._send_image_bytes(interaction, gif, f"jpegified_q{quality}_x{recursions}.gif")

    @app_commands.command(name="avatar", description="Get a user's avatar (or your own by default).")
    @cooldown(cl=5, tm=25.0, ft=3)
    async def avatar(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.Member] = None,
    ):
        log.info(f"Avatar invoked by {interaction.user.id}")
        await interaction.response.defer()
        target = user or interaction.user
        url = target.display_avatar.replace(size=1024).url
        session = self.bot.http_session
        if not session:
            return await interaction.followup.send("❌ HTTP session not available.")
        async with session.get(url) as r:
            if r.status != 200:
                return await interaction.followup.send("❌ Failed to fetch avatar.")
            data = await r.read()
        await self._send_image_bytes(interaction, data, f"{target.id}_avatar.png")

    @app_commands.command(name="banner", description="Get a user's banner (or your own by default).")
    @cooldown(cl=5, tm=25.0, ft=3)
    async def banner(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.Member] = None,
    ):
        log.info(f"Banner invoked by {interaction.user.id}")
        await interaction.response.defer()
        target = user or interaction.user
        banner = target.banner
        if not banner:
            return await interaction.followup.send("❌ This user has no banner.", ephemeral=True)
        url = banner.replace(size=1024).url
        session = self.bot.http_session
        if not session:
            return await interaction.followup.send("❌ HTTP session not available.")
        async with session.get(url) as r:
            if r.status != 200:
                return await interaction.followup.send("❌ Failed to fetch banner.")
            data = await r.read()
        await self._send_image_bytes(interaction, data, f"{target.id}_banner.png")

    @app_commands.command(name="serverbanner", description="Get the server (guild) banner.")
    @cooldown(cl=5, tm=25.0, ft=3)
    async def serverbanner(self, interaction: discord.Interaction):
        log.info(f"ServerBanner invoked by {interaction.user.id}")
        await interaction.response.defer()
        if not interaction.guild:
            return await interaction.followup.send("❌ This command must be used in a guild.", ephemeral=True)
        banner = interaction.guild.banner
        if not banner:
            return await interaction.followup.send("❌ This server has no banner.", ephemeral=True)
        url = interaction.guild.banner.replace(size=1024).url
        session = self.bot.http_session
        if not session:
            return await interaction.followup.send("❌ HTTP session not available.")
        async with session.get(url) as r:
            if r.status != 200:
                return await interaction.followup.send("❌ Failed to fetch server banner.")
            data = await r.read()
        await self._send_image_bytes(interaction, data, f"{interaction.guild.id}_banner.png")

    @app_commands.command(name="emote", description="Gets raw emote image by its name.")
    @cooldown(cl=5, tm=25.0, ft=3)
    async def emote(
        self,
        interaction: discord.Interaction,
        emote_name: str,
    ):
        log.info(f"Emote invoked by {interaction.user.id}: {emote_name}")
        await interaction.response.defer()
        if not interaction.guild:
            return await interaction.followup.send("❌ This command must be used in a guild.", ephemeral=True)
        emote = discord.utils.get(interaction.guild.emojis, name=emote_name)
        if not emote:
            return await interaction.followup.send(f"❌ No emote named '{emote_name}' found in this server.", ephemeral=True)

        url = emote.url.with_size(1024)
        session = self.bot.http_session
        if not session:
            return await interaction.followup.send("❌ HTTP session not available.")
        async with session.get(str(url)) as r:
            if r.status != 200:
                return await interaction.followup.send("❌ Failed to fetch emote image.")
            data = await r.read()

        ext = "gif" if emote.animated else "png"
        await self._send_image_bytes(interaction, data, f"{emote.id}_emote.{ext}")

    @app_commands.command(name="serveravatar", description="Get the server (guild) icon.")
    @cooldown(cl=5, tm=25.0, ft=3)
    async def serveravatar(self, interaction: discord.Interaction):
        log.info(f"ServerAvatar invoked by {interaction.user.id}")
        await interaction.response.defer()
        if not interaction.guild:
            return await interaction.followup.send("❌ This command must be used in a guild.", ephemeral=True)
        icon = interaction.guild.icon
        if not icon:
            return await interaction.followup.send("❌ This server has no icon.", ephemeral=True)
        url = interaction.guild.icon.replace(size=1024).url
        session = self.bot.http_session
        if not session:
            return await interaction.followup.send("❌ HTTP session not available.")
        async with session.get(url) as r:
            if r.status != 200:
                return await interaction.followup.send("❌ Failed to fetch server icon.")
            data = await r.read()
        await self._send_image_bytes(interaction, data, f"{interaction.guild.id}_icon.png")

    @app_commands.command(name="flip", description="Flip an image horizontally/vertically or both.")
    @cooldown(cl=10, tm=25.0, ft=3)
    async def flip(
        self,
        interaction: discord.Interaction,
        axis: Literal["horizontal", "vertical", "both"] = "horizontal",
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        await interaction.response.defer()
        if image and (image.filename.lower().endswith(EXT_BLACKLIST)):
            return await interaction.followup.send("❌ Invalid image extension! Try using a PNG, WEBP or JPEG.")
        elif image_url and image_url.split("?")[0].lower().endswith(EXT_BLACKLIST):
            return await interaction.followup.send("❌ Invalid url extension! Try using a PNG, WEBP or JPEG.")        
        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)
        def _work():
            frames, duration = self._load_frames_from_bytes(data)
            frames = self._resize_if_needed(frames, max_dim=1200)
            out = [self._flip_frame(f, axis) for f in frames]
            return self._frames_to_gif_bytes(out, duration_ms=duration)

        gif = await asyncio.to_thread(_work)
        await self._send_image_bytes(interaction, gif, f"flipped_{axis}.gif")

    def _sphere_project_frame(self, src: Image.Image, phase: float, out_size: Tuple[int, int]) -> Image.Image:
        src_w, src_h = src.size
        w, h = out_size
        src_rgba = src.convert("RGBA")

        tiled = Image.new("RGBA", (src_w * 2, src_h))
        tiled.paste(src_rgba, (0, 0))
        tiled.paste(src_rgba, (src_w, 0))

        cx = w / 2.0
        cy = h / 2.0
        rx = w / 2.0
        ry = h / 2.0
        step = max(8, min(16, w // 24))
        phase_mod = phase % (2 * math.pi)
        meshes = []

        def map_pt(px: int, py: int) -> Tuple[float, float]:
            nx = (px - cx) / rx
            ny = (py - cy) / ry
            r2 = nx * nx + ny * ny
            if r2 >= 1.0:
                scale = 0.999 / math.sqrt(max(r2, 1e-9))
                nx *= scale
                ny *= scale
                r2 = nx * nx + ny * ny
            z = math.sqrt(max(0.0, 1.0 - r2))
            lon = math.atan2(nx, z) + phase_mod
            lat = math.asin(max(-1.0, min(1.0, ny)))
            sx = (lon / (2 * math.pi) + 0.5) * src_w
            sy = max(0.0, min(src_h - 1.0, (0.5 - lat / math.pi) * src_h))
            return sx, sy

        for y0 in range(0, h, step):
            y1 = min(h, y0 + step)
            for x0 in range(0, w, step):
                x1 = min(w, x0 + step)
                pts = [(x0, y0), (x0, y1), (x1, y1), (x1, y0)]
                if all(((px - cx) / rx) ** 2 + ((py - cy) / ry) ** 2 > 1.3 for px, py in pts):
                    continue
                uvs = [map_pt(px, py) for px, py in pts]
                base_u = uvs[0][0]
                fixed: List[float] = []
                for u, v in uvs:
                    while u - base_u > src_w * 0.5:
                        u -= src_w
                    while base_u - u > src_w * 0.5:
                        u += src_w
                    if u < 0:
                        u += src_w
                    fixed.extend((u, v))
                meshes.append(((x0, y0, x1, y1), tuple(fixed)))

        warped = tiled.transform((w, h), Image.Transform.MESH, meshes, resample=Image.Resampling.BILINEAR)
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, w - 1, h - 1), fill=255)
        warped.putalpha(ImageChops.multiply(warped.split()[3], mask))
        return warped

    @app_commands.command(name="globe", description="Wrap an image onto a rotating globe (exports a GIF).")
    @cooldown(cl=20, tm=30.0, ft=3)
    async def globe(
        self,
        interaction: discord.Interaction,
        rotations: int = 1,
        frames_count: int = 24,
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        await interaction.response.defer()
        frames_count = max(8, min(64, frames_count))
        rotations = max(1, min(10, rotations))

        if image and (image.filename.lower().endswith(EXT_BLACKLIST)):
            return await interaction.followup.send("❌ Invalid image extension! Try using a PNG, WEBP or JPEG.")
        elif image_url and image_url.split("?")[0].lower().endswith(EXT_BLACKLIST):
            return await interaction.followup.send("❌ Invalid url extension! Try using a PNG, WEBP or JPEG.")

        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        def _work():
            src_frames, _ = self._load_frames_from_bytes(data)
            base = src_frames[0].convert("RGBA")
            out_w = min(480, max(128, base.width))
            out_h = out_w
            base_small = base.resize((out_w * 2, out_h), Image.Resampling.LANCZOS)
            globe_frames = [
                self._sphere_project_frame(base_small, 2 * math.pi * (i / frames_count) * rotations, (out_w, out_h))
                for i in range(frames_count)
            ]
            return self._frames_to_gif_bytes(globe_frames, duration_ms=80)

        gif = await asyncio.to_thread(_work)
        await self._send_image_bytes(interaction, gif, "globe.gif")

    @app_commands.command(name="blur", description="Apply a blur effect (Gaussian, Box, or Motion) to an image.")
    @app_commands.describe(
        type="Type of blur to apply",
        radius="Intensity of the blur (default: 5.0)",
        angle="Angle in degrees for motion blur (default: 0.0)"
    )
    @app_commands.choices(type=[
        app_commands.Choice(name="Gaussian Blur", value="gaussian"),
        app_commands.Choice(name="Box Blur", value="box"),
        app_commands.Choice(name="Motion Blur", value="motion"),
    ])
    @cooldown(cl=10, tm=25.0, ft=3)
    async def blur(
        self,
        interaction: discord.Interaction,
        type: str = "gaussian",
        radius: float = 5.0,
        angle: float = 0.0,
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        await interaction.response.defer()
        # Handle prefix usage like `f!blur 20` where the number lands in `type`
        blur_type = str(type).lower().strip()
        if blur_type not in ("gaussian", "box", "motion"):
            try:
                radius = float(blur_type)
                blur_type = "gaussian"
            except ValueError:
                blur_type = "gaussian"

        radius = max(0.1, min(50.0, radius))

        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        def _work():
            frames, duration = self._load_frames_from_bytes(data)
            frames = self._resize_if_needed(frames, max_dim=900)
            out_frames = []
            for f in frames:
                if blur_type == "gaussian":
                    blurred = f.filter(ImageFilter.GaussianBlur(radius=radius))
                elif blur_type == "box":
                    blurred = f.filter(ImageFilter.BoxBlur(radius=radius))
                else:
                    blurred = self._motion_blur_frame(f, radius=radius, angle=angle)
                out_frames.append(blurred)
            return self._frames_to_gif_bytes(out_frames, duration_ms=duration)

        gif = await asyncio.to_thread(_work)
        await self._send_image_bytes(interaction, gif, f"blurred_{blur_type}.gif")

    @app_commands.command(name="hueshift", description="Shift the hue of an image (degrees 0-360 or fraction 0.0-1.0).")
    @cooldown(cl=10, tm=25.0, ft=3)
    async def hueshift(
        self,
        interaction: discord.Interaction,
        shift: float = 0.1,
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        await interaction.response.defer()
        
        if abs(shift) > 1.0:
            shift = shift / 360.0
        shift = shift % 1.0

        if image and (image.filename.lower().endswith(EXT_BLACKLIST)):
            return await interaction.followup.send("❌ Invalid image extension! Try using a PNG, WEBP or JPEG.")
        elif image_url and image_url.split("?")[0].lower().endswith(EXT_BLACKLIST):
            return await interaction.followup.send("❌ Invalid url extension! Try using a PNG, WEBP or JPEG.")

        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        shift_amount = int(round(shift * 256)) % 256

        def _work():
            frames, duration = self._load_frames_from_bytes(data)
            frames = self._resize_if_needed(frames, max_dim=900)
            lut = [(i + shift_amount) % 256 for i in range(256)]
            out_frames = []
            for f in frames:
                rgba = f if f.mode == "RGBA" else f.convert("RGBA")
                h_ch, s_ch, v_ch = rgba.convert("RGB").convert("HSV").split()
                h_ch = h_ch.point(lut)
                shifted = Image.merge("HSV", (h_ch, s_ch, v_ch)).convert("RGBA")
                shifted.putalpha(rgba.split()[3])
                out_frames.append(shifted)
            return self._frames_to_gif_bytes(out_frames, duration_ms=duration)

        gif = await asyncio.to_thread(_work)
        await self._send_image_bytes(interaction, gif, "hueshifted.gif")
    
    @app_commands.command(name="invert", description="Invert the colors of an image.")
    @cooldown(cl=10, tm=25.0, ft=3)
    async def invert(
        self,
        interaction: discord.Interaction,
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        await interaction.response.defer()

        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        def _work():
            frames, duration = self._load_frames_from_bytes(data)
            frames = self._resize_if_needed(frames, max_dim=1200)
            inv_lut = [255 - i for i in range(256)]
            out_frames = []
            for f in frames:
                r, g, b, a = f.convert("RGBA").split()
                out_frames.append(Image.merge("RGBA", (r.point(inv_lut), g.point(inv_lut), b.point(inv_lut), a)))
            return self._frames_to_gif_bytes(out_frames, duration_ms=duration)

        gif = await asyncio.to_thread(_work)
        await self._send_image_bytes(interaction, gif, "inverted.gif")
    
    @app_commands.command(name="speechbubble", description="Add a speech bubble caption to an image (caption is optional).")
    @app_commands.describe(
        position="Where the bubble tail points (left, right)",
        caption="Text to put in the bubble (optional)",
        style="Bubble style: 'overlay' (floating bubble) or 'cutout' (transparent top cutout)",
        text_color="Color of the text (default: black)",
        bubble_color="Color of the bubble (default: white)"
    )
    @app_commands.choices(
        position=[
            app_commands.Choice(name="Left", value="left"),
            app_commands.Choice(name="Right", value="right"),
        ],
        style=[
            app_commands.Choice(name="Opaque Overlay", value="overlay"),
            app_commands.Choice(name="Transparent Cutout", value="cutout"),
        ]
    )
    @cooldown(cl=15, tm=30.0, ft=3)
    async def speechbubble(
        self,
        interaction: discord.Interaction,
        position: app_commands.Choice[str],
        caption: Optional[str] = None,
        style: str = "overlay",
        text_color: str = "black",
        bubble_color: str = "white",
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        await interaction.response.defer()

        if image and (image.filename.lower().endswith(EXT_BLACKLIST)):
            return await interaction.followup.send("❌ Invalid image extension! Try using a PNG, WEBP or JPEG.")
        elif image_url and image_url.split("?")[0].lower().endswith(EXT_BLACKLIST):
            return await interaction.followup.send("❌ Invalid url extension! Try using a PNG, WEBP or JPEG.")

        bubble_base = _get_bubble_template(position.value)
        if bubble_base is None:
            return await interaction.followup.send(f"❌ Missing bubble template for '{position.value}'!", ephemeral=True)

        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        colors = {
            "white": (255, 255, 255, 255),
            "black": (0, 0, 0, 255),
            "red": (231, 76, 60, 255),
            "blue": (52, 152, 219, 255),
            "green": (46, 204, 113, 255),
            "yellow": (241, 196, 15, 255),
            "purple": (155, 89, 182, 255),
            "pink": (254, 156, 181, 255),
            "grey": (127, 140, 141, 255),
            "gray": (127, 140, 141, 255),
        }
        c_text = colors.get(text_color.lower().strip(), (0, 0, 0, 255))
        c_bubble = colors.get(bubble_color.lower().strip(), (255, 255, 255, 255))

        def _work():
            frames, duration = self._load_frames_from_bytes(data)
            frames = self._resize_if_needed(frames, max_dim=900)
            w, h = frames[0].size

            bubble_w, bubble_h = bubble_base.size
            aspect_ratio = bubble_w / bubble_h
            target_w = w
            max_h = int(h * (0.34 if caption else 0.28))
            target_h = max(32, min(max_h, int(round(target_w / aspect_ratio))))

            # Tint bubble while keeping dark border outline
            b_alpha = bubble_base.split()[3]
            if c_bubble[:3] == (0, 0, 0):
                tinted_rgb = Image.new("RGB", bubble_base.size, (0, 0, 0))
            else:
                tinted_rgb = ImageChops.multiply(
                    bubble_base.convert("RGB"),
                    Image.new("RGB", bubble_base.size, c_bubble[:3]),
                )
            bubble = tinted_rgb.convert("RGBA")
            bubble.putalpha(b_alpha)
            bubble = bubble.resize((target_w, target_h), Image.Resampling.LANCZOS)
            scaled_alpha = bubble.split()[3]

            # Fit caption font once inside the upper bubble body (above tail)
            font = None
            lines: List[str] = []
            line_height = 0
            centered_y = 0
            if caption:
                body_h = max(20, int(target_h * 0.62))
                text_box_w = max(20, int(target_w * 0.80))
                font_size = max(12, min(48, int(body_h * 0.45)))
                while font_size >= 12:
                    font = _get_impact_font(font_size)
                    lines = []
                    for para in caption.split("\n"):
                        lines.extend(self.wrap_text(para, font, text_box_w))
                    bbox = font.getbbox("Ay")
                    line_height = max(1, (bbox[3] - bbox[1]) + 2)
                    if len(lines) * line_height <= body_h or font_size == 12:
                        break
                    font_size -= 2
                centered_y = max(4, (body_h - len(lines) * line_height) // 2) - font.getbbox("Ay")[1]

            inv_mask = Image.eval(scaled_alpha, lambda a: 255 - a)
            stroke_w = 2 if style == "cutout" else 0
            stroke_fill = (255, 255, 255, 255) if c_text == (0, 0, 0, 255) else (0, 0, 0, 255)

            out_frames = []
            for frame in frames:
                tmp = frame.copy().convert("RGBA")
                if style == "cutout":
                    # Erase the speech bubble shape from the top of the image
                    top_alpha = tmp.split()[3]
                    full_mask = Image.new("L", (w, h), 255)
                    full_mask.paste(inv_mask, (0, 0))
                    tmp.putalpha(ImageChops.multiply(top_alpha, full_mask))
                else:
                    tmp.alpha_composite(bubble, (0, 0))

                if caption and font is not None:
                    draw = ImageDraw.Draw(tmp)
                    for i, line in enumerate(lines):
                        lb = draw.textbbox((0, 0), line, font=font)
                        lw = lb[2] - lb[0]
                        tx = (w - lw) // 2 - lb[0]
                        ty = centered_y + i * line_height
                        draw.text(
                            (tx, ty),
                            line,
                            font=font,
                            fill=c_text,
                            stroke_width=stroke_w,
                            stroke_fill=stroke_fill,
                        )
                out_frames.append(tmp)

            return self._frames_to_gif_bytes(out_frames, duration_ms=duration)

        gif = await asyncio.to_thread(_work)
        await self._send_image_bytes(interaction, gif, "speechbubble.gif")

    @app_commands.command(name="swirl", description="Apply a swirl effect to an image.")
    @cooldown(cl=15, tm=30.0, ft=3)
    async def swirl(
        self,
        interaction: discord.Interaction,
        strength: float = 2.0,
        radius: float = 100.0,
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        await interaction.response.defer()
        strength = max(0.1, min(10.0, strength))
        radius = max(10.0, min(500.0, radius))

        if image and (image.filename.lower().endswith(EXT_BLACKLIST)):
            return await interaction.followup.send("❌ Invalid image extension! Try using a PNG, WEBP or JPEG.")
        elif image_url and image_url.split("?")[0].lower().endswith(EXT_BLACKLIST):
            return await interaction.followup.send("❌ Invalid url extension! Try using a PNG, WEBP or JPEG.")
        
        data = await self._resolve_image_bytes(interaction, image, image_url)
        if not data:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        def _work():
            frames, duration = self._load_frames_from_bytes(data)
            frames = self._resize_if_needed(frames, max_dim=900)
            w, h = frames[0].size
            cx, cy = w / 2.0, h / 2.0
            step = max(8, min(12, min(w, h) // 20))
            meshes = []

            def swirl_pt(px: int, py: int) -> Tuple[float, float]:
                dx = px - cx
                dy = py - cy
                dist = math.sqrt(dx * dx + dy * dy)
                if dist < radius:
                    ang = strength * (radius - dist) / radius
                    s = math.sin(ang)
                    c = math.cos(ang)
                    sx = cx + c * dx - s * dy
                    sy = cy + s * dx + c * dy
                    return max(0.0, min(w - 1.0, sx)), max(0.0, min(h - 1.0, sy))
                return float(px), float(py)

            for y0 in range(0, h, step):
                y1 = min(h, y0 + step)
                for x0 in range(0, w, step):
                    x1 = min(w, x0 + step)
                    pts = [(x0, y0), (x0, y1), (x1, y1), (x1, y0)]
                    uvs = []
                    for px, py in pts:
                        uvs.extend(swirl_pt(px, py))
                    meshes.append(((x0, y0, x1, y1), tuple(uvs)))

            out_frames = [
                f.convert("RGBA").transform((w, h), Image.Transform.MESH, meshes, resample=Image.Resampling.BILINEAR)
                for f in frames
            ]
            return self._frames_to_gif_bytes(out_frames, duration_ms=duration)

        gif = await asyncio.to_thread(_work)
        await self._send_image_bytes(interaction, gif, "swirled.gif")

    @app_commands.command(name="imagefy", description="Convert last image sent by bot to PNG or JPG.")
    @cooldown(cl=10, tm=25.0, ft=3)
    async def imagefy(
        self,
        interaction: discord.Interaction,
        format: Literal["png", "jpg"] = "png",
    ):
        await interaction.response.defer(thinking=True)

        channel = interaction.channel
        if not channel:
            return await interaction.followup.send("❌ Could not access channel.", ephemeral=True)

        last_msg = None
        async for msg in channel.history(limit=50):
            if msg.author.id == self.bot.user.id and msg.attachments:
                last_msg = msg
                break

        if not last_msg:
            return await interaction.followup.send(
                "❌ No recent bot message with an attachment found.",
                ephemeral=True,
            )

        attachment = last_msg.attachments[0]
        data = await self._fetch_bytes(attachment, None)
        if not data:
            return await interaction.followup.send(
                "❌ Failed to fetch the attachment.", ephemeral=True
            )

        frames, duration = self._load_frames_from_bytes(data)
        frames = self._resize_if_needed(frames, max_dim=1200)

        out_frames = []
        for f in frames:
            if format == "png":
                out_frames.append(f.convert("RGBA"))
            else:
                out_frames.append(f.convert("RGB"))

        if format == "png":
            bio = io.BytesIO()
            if len(out_frames) == 1:
                out_frames[0].save(bio, format="PNG")
            else:
                out_frames[0].save(
                    bio,
                    format="PNG",
                    save_all=True,
                    append_images=out_frames[1:],
                    loop=0,
                    duration=duration,
                )
            bio.seek(0)
            await interaction.followup.send(file=discord.File(bio, "converted.png"))
            return

        bio = io.BytesIO()
        if len(out_frames) == 1:
            out_frames[0].save(bio, format="JPEG", quality=90)
            bio.seek(0)
            await interaction.followup.send(file=discord.File(bio, "converted.jpg"))
        else:
            zip_bio = io.BytesIO()
            with zipfile.ZipFile(zip_bio, "w", zipfile.ZIP_DEFLATED) as zipf:
                for i, frame in enumerate(out_frames):
                    frame_bio = io.BytesIO()
                    frame.convert("RGB").save(frame_bio, format="JPEG", quality=90)
                    frame_bio.seek(0)
                    zipf.writestr(f"frame_{i+1}.jpg", frame_bio.read())
            zip_bio.seek(0)
            await interaction.followup.send(
                "🗜️ Multiple frames detected! Exported as ZIP of JPGs:",
                file=discord.File(zip_bio, "frames.zip"),
            )
    
    @app_commands.command(name="qrcode", description="Generate or read a QR code.")
    @cooldown(cl=10, tm=25.0, ft=3)
    async def qrcode(
        self,
        interaction: discord.Interaction,
        data: Optional[str] = None,
        image: Optional[discord.Attachment] = None,
        image_url: Optional[str] = None,
    ):
        await interaction.response.defer()
        if data:
            qr = qrcode.QRCode(
                version=1,
                error_correction=qrcode.constants.ERROR_CORRECT_L,
                box_size=10,
                border=4
            )
            qr.add_data(data)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            bio = io.BytesIO()
            img.save(bio, format="PNG")
            bio.seek(0)
            await interaction.followup.send(file=discord.File(bio, "qrcode.png"))
            return

        if image and (image.filename.lower().endswith(EXT_BLACKLIST)):
            return await interaction.followup.send("❌ Invalid image extension! Try using a PNG, WEBP or JPEG.")
        elif image_url and image_url.split("?")[0].lower().endswith(EXT_BLACKLIST):
            return await interaction.followup.send("❌ Invalid url extension! Try using a PNG, WEBP or JPEG.")

        if not ZBAR_AVAILABLE:
            return await interaction.followup.send("❌ QR code scanning is unavailable on this host (missing zbar library). Generation is still available.", ephemeral=True)

        data_bytes = await self._resolve_image_bytes(interaction, image, image_url)
        if not data_bytes:
            return await interaction.followup.send("❌ No image provided or selection found.", ephemeral=True)

        def _scan_qr():
            frames, _ = self._load_frames_from_bytes(data_bytes)
            for frame in frames:
                rgba = frame.convert("RGBA")
                # Composite onto white so transparent QR PNGs don't turn solid black
                white_bg = Image.new("RGB", rgba.size, (255, 255, 255))
                white_bg.paste(rgba, mask=rgba.split()[3])
                gray = ImageOps.grayscale(white_bg)
                if min(gray.size) < 200:
                    scale = max(2, 200 // max(1, min(gray.size)))
                    gray = gray.resize((gray.width * scale, gray.height * scale), Image.Resampling.NEAREST)
                found = decode(gray)
                if found:
                    return found
                found = decode(ImageOps.invert(gray))
                if found:
                    return found
            return []

        decoded_objs = await asyncio.to_thread(_scan_qr)

        if not decoded_objs:
            return await interaction.followup.send("❌ No QR code detected in the image.", ephemeral=True)

        messages = []
        long_texts = []
        for i, obj in enumerate(decoded_objs, 1):
            qr_type = obj.type or "Unknown"
            coords = obj.rect
            data_str = obj.data.decode("utf-8", errors="ignore").strip() or "(empty)"

            if len(data_str) > 800:
                filename = f"qrcode_{i}.txt"
                long_texts.append((filename, data_str))
                preview = f"[Content too long → exported as `{filename}`]"
            else:
                preview = f"`{data_str}`"

            messages.append(
                f"**QR #{i}**\n"
                f"📦 Type: `{qr_type}`\n"
                f"🗺️ Position: (x={coords.left}, y={coords.top}, w={coords.width}, h={coords.height})\n"
                f"💬 Data: {preview}"
            )

        files = []
        for filename, text in long_texts:
            bio = io.BytesIO(text.encode("utf-8"))
            bio.seek(0)
            files.append(discord.File(bio, filename=filename))

        embed = discord.Embed(
            title=f"🧾 QR Scan Results ({len(decoded_objs)} found)",
            color=0x2ECC71,
        )
        embed.description = "\n\n".join(messages)[:4000]
        await interaction.followup.send(embed=embed, files=files, ephemeral=False)


class ImageCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._cleanup_task: Optional[asyncio.Task] = None

    async def _periodic_cleanup(self):
        while True:
            now = time.time()
            expired = [uid for uid, (_, exp) in USER_SELECTED.items() if exp < now]
            for uid in expired:
                del USER_SELECTED[uid]
            await asyncio.sleep(300)

    async def cog_load(self):
        self.bot.tree.add_command(ImageCommands(self.bot))
        self.bot.tree.add_command(select_image)
        self._cleanup_task = asyncio.create_task(self._periodic_cleanup())

    async def cog_unload(self):
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()


async def setup(bot):
    await bot.add_cog(ImageCog(bot))