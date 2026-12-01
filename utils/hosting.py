# Hosting utility for large files

import aiohttp
import io
import os
from typing import Optional
from logging_modules.custom_logger import get_logger

log = get_logger()

LITTERBOX_API = "https://litterbox.catbox.moe/resources/internals/api.php"

async def upload_to_litterbox(
    data: bytes,
    filename: str,
    duration: str = "12h",
    session: Optional[aiohttp.ClientSession] = None,
) -> Optional[str]:
    """
    Uploads a file to Litterbox for temporal hosting.
    duration can be: "1h", "12h", "24h", "72h"
    Returns the URL if successful, else None.
    """
    try:
        form = aiohttp.FormData()
        form.add_field("reqtype", "fileupload")
        form.add_field("time", duration)
        form.add_field("fileToUpload", data, filename=filename)

        own_session = session is None or session.closed
        active_session = aiohttp.ClientSession() if own_session else session
        try:
            async with active_session.post(LITTERBOX_API, data=form) as resp:
                if resp.status == 200:
                    url = await resp.text()
                    log.info(f"Uploaded {filename} to Litterbox ({duration}): {url}")
                    return url.strip()
                else:
                    text = await resp.text()
                    log.error(f"Litterbox upload failed ({resp.status}): {text}")
                    return None
        finally:
            if own_session:
                await active_session.close()
    except Exception as e:
        log.exception(f"Litterbox upload error: {e}")
        return None
