"""
status.py - Drop-in client for Discord bots to report telemetry.

Usage (discord.py / Pycord):
    from status import StatusReporter, BotMonitor

    reporter = StatusReporter(
        api_url=os.getenv("DASHBOARD_URL"),          # Railway internal link
        private_key_pem=os.getenv("RSA_PRIVATE_KEY"), # PEM string
        bot_id="flurazide",
    )

    # Inside your bot's on_ready or setup_hook:
    monitor = BotMonitor(reporter, bot)
    asyncio.create_task(monitor.run_forever())

The monitor will NOT crash your bot on failure — every send is wrapped
in try/except with exponential backoff (3 attempts, then silent skip).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import platform
import time
import os
from typing import TYPE_CHECKING, Any, Dict, Optional

import aiohttp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

if TYPE_CHECKING:
    import discord

logger = logging.getLogger(__name__)


class StatusReporter:
    """Signs and sends status payloads to the dashboard server."""

    def __init__(self, api_url: Optional[str], private_key_pem: Optional[str], bot_id: str, *, session: Optional[aiohttp.ClientSession] = None):
        self.bot_id = bot_id
        self._is_shared_session = session is not None
        self._session = session
        self._private_key = None
        self.api_url = ""
        self.last_status: Optional[int] = None
        self.non_retryable_error: bool = False

        if not api_url or not private_key_pem:
            self.enabled = False
            logger.warning("StatusReporter disabled: missing DASHBOARD_URL or RSA_PRIVATE_KEY.")
            return

        api_url = api_url.rstrip("/")
        if not api_url.startswith(("http://", "https://")):
            api_url = f"http://{api_url}"
        self.api_url = api_url
        self._private_key = serialization.load_pem_private_key(
            private_key_pem.encode() if isinstance(private_key_pem, str) else private_key_pem,
            password=None,
        )
        self.enabled = True

    async def _get_session(self) -> aiohttp.ClientSession:
        """Re-use a single session for connection pooling."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10),
            )
        return self._session

    def _sign(self, data: dict) -> str:
        """RSA-PSS sign the deterministic JSON of `data`."""
        message = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        sig = self._private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.MAX_LENGTH,
            ),
            hashes.SHA256(),
        )
        return base64.b64encode(sig).decode()

    async def send(self, data: dict, *, max_retries: int = 3) -> bool:
        """
        Send a status update. Returns True on success, False on failure.
        Never raises — safe to fire-and-forget.
        """
        if not self.enabled:
            return False

        self.last_status = None
        self.non_retryable_error = False

        payload = {
            "bot_id": self.bot_id,
            "timestamp": time.time(),
            "data": data,
            "signature": self._sign(data),
        }

        for attempt in range(max_retries):
            try:
                session = await self._get_session()
                async with session.post(
                    f"{self.api_url}/status/update", json=payload,
                ) as resp:
                    self.last_status = resp.status
                    if resp.status == 200:
                        logger.debug("Status sent for %s", self.bot_id)
                        return True
                    body = await resp.text()
                    # Don't retry permanent client/auth/404 errors
                    if 400 <= resp.status < 500 and resp.status != 429:
                        self.non_retryable_error = True
                        logger.warning(
                            "Status update rejected (%d, non-retryable): %s",
                            resp.status, body,
                        )
                        return False
                    logger.warning(
                        "Attempt %d/%d failed (%d): %s",
                        attempt + 1, max_retries, resp.status, body,
                    )
            except Exception as exc:
                logger.warning(
                    "Attempt %d/%d connection error: %s",
                    attempt + 1, max_retries, exc,
                )

            if attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)  # 1s, 2s

        logger.error("All %d attempts failed for %s — skipping.", max_retries, self.bot_id)
        return False

    async def close(self):
        if not self._is_shared_session and self._session and not self._session.closed:
            await self._session.close()


class BotMonitor:
    """
    Collects real metrics from a discord.py / Pycord Bot instance
    and feeds them to a StatusReporter on a single 60s cadence.
    """

    def __init__(
        self,
        reporter: StatusReporter,
        bot: "discord.Bot | discord.AutoShardedBot",
        *,
        interval: int = 60,
        max_consecutive_failures: int = 5,
        max_backoff: int = 3600,
        custom_metrics_callback=None,
    ):
        self.reporter = reporter
        self.bot = bot
        self.interval = interval
        self.max_consecutive_failures = max_consecutive_failures
        self.max_backoff = max_backoff
        self._consecutive_failures = 0
        self._start_time = time.monotonic()
        self.custom_metrics_callback = custom_metrics_callback

    async def run_forever(self):
        """Launch the metric loop. Never raises."""
        if not self.reporter.enabled:
            logger.info("BotMonitor disabled (StatusReporter not configured).")
            return

        await asyncio.sleep(15)  # Warm up cache
        while True:
            if not self.bot.user:
                await asyncio.sleep(5)
                continue

            ok = False
            try:
                ok = await self.reporter.send(self._collect_all())
            except Exception as exc:
                logger.error("Metric loop error: %s", exc)

            if ok:
                self._consecutive_failures = 0
                await asyncio.sleep(self.interval)
                continue

            if getattr(self.reporter, "non_retryable_error", False):
                logger.error(
                    "Stopping BotMonitor: dashboard returned non-retryable status %s.",
                    getattr(self.reporter, "last_status", "unknown"),
                )
                return

            self._consecutive_failures += 1
            if self.max_consecutive_failures > 0 and self._consecutive_failures >= self.max_consecutive_failures:
                logger.error(
                    "Dashboard unreachable after %d consecutive cycles — stopping BotMonitor.",
                    self._consecutive_failures,
                )
                return

            delay = min(self.interval * (2 ** self._consecutive_failures), self.max_backoff)
            logger.warning(
                "BotMonitor cycle %d/%d failed; retrying in %ds.",
                self._consecutive_failures, self.max_consecutive_failures, delay,
            )
            await asyncio.sleep(delay)

    def _collect_all(self) -> Dict[str, Any]:
        uptime = time.monotonic() - self._start_time
        import math
        def safe_latency(lat):
            if lat is None or math.isnan(lat) or math.isinf(lat):
                return -1.0
            return round(lat * 1000, 1)

        guilds = self.bot.guilds
        guilds_by_shard = {}
        for g in guilds:
            sid = getattr(g, "shard_id", 0)
            guilds_by_shard[sid] = guilds_by_shard.get(sid, 0) + 1

        shards = []
        if hasattr(self.bot, "shards") and self.bot.shards:
            for sid, shard in self.bot.shards.items():
                shards.append({
                    "id": sid,
                    "latency_ms": safe_latency(shard.latency),
                    "is_closed": shard.is_closed(),
                    "guild_count": guilds_by_shard.get(sid, 0),
                })
        else:
            shards.append({
                "id": 0,
                "latency_ms": safe_latency(self.bot.latency),
                "is_closed": self.bot.is_closed(),
                "guild_count": guilds_by_shard.get(0, len(guilds)),
            })

        custom_data = {}
        if self.custom_metrics_callback:
            try:
                custom_data = self.custom_metrics_callback()
            except Exception as exc:
                logger.error("Custom metrics error: %s", exc)

        payload = {
            "type": "all",
            "name": self.bot.user.name,
            "avatar_url": str(self.bot.user.display_avatar.url) if self.bot.user.avatar else None,
            "uptime_seconds": round(uptime),
            "shards": shards,
            "host": {
                "python": platform.python_version(),
                "os": platform.system(),
            },
            "guild_count": len(guilds),
            "guild_ids": [str(g.id) for g in guilds],
            "member_count": sum(g.member_count or 0 for g in guilds),
            "channel_count": sum(len(g.channels) for g in guilds),
        }
        payload.update(custom_data)
        return payload


class ConfigSync:
    """
    Pulls guild configs from the dashboard API on a periodic cadence.
    Bots call config.get(guild_id) to get the latest settings dict.

    Usage:
        config_sync = ConfigSync(
            api_url=os.getenv("DASHBOARD_URL"),
            bot_id="my_bot",
            bot=bot,
        )
        asyncio.create_task(config_sync.run_forever())

        # Later, in a command or event:
        settings = config_sync.get(guild_id)
    """

    def __init__(
        self,
        api_url: Optional[str],
        bot_id: str,
        bot: "discord.Bot | discord.AutoShardedBot",
        *,
        interval: int = 60,
        max_consecutive_failures: int = 5,
        max_backoff: int = 3600,
        on_maintenance_cleared=None,
        session: Optional[aiohttp.ClientSession] = None,
    ):
        self.bot_id = bot_id
        self.bot = bot
        self.interval = int(os.getenv("DASHBOARD_SYNC_INTERVAL", str(interval)))
        self.max_consecutive_failures = max_consecutive_failures
        self.max_backoff = max_backoff
        self._consecutive_failures = 0
        self._cache: Dict[str, Dict[str, Any]] = {}  # guild_id -> settings
        self._is_shared_session = session is not None
        self._session = session
        self._last_sync: float = 0
        self.maintenance_mode: bool = False
        self._on_maintenance_cleared = on_maintenance_cleared
        self._config_etag: Optional[str] = None
        self._maintenance_etag: Optional[str] = None

        if not api_url:
            self.api_url = ""
            self.enabled = False
            logger.warning("ConfigSync disabled: missing DASHBOARD_URL.")
            return

        api_url = api_url.rstrip("/")
        if not api_url.startswith(("http://", "https://")):
            api_url = f"http://{api_url}"
        self.api_url = api_url
        self.enabled = True

    def _get_headers(self, custom_headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "X-Bot-Token": os.getenv("DASHBOARD_BOT_SECRET", "molecular_internal_secret")
        }
        if custom_headers:
            headers.update(custom_headers)
        return headers

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10),
            )
        return self._session

    def get(self, guild_id: int | str) -> Dict[str, Any]:
        """Get cached config for a guild. Returns empty dict if none or in maintenance."""
        if self.maintenance_mode:
            return {}
        return self._cache.get(str(guild_id), {})

    async def push_config(self, guild_id: int | str, settings: Dict[str, Any]):
        """Push internal state to the dashboard."""
        try:
            session = await self._get_session()
            url = f"{self.api_url}/config/push/{self.bot_id}/{guild_id}"
            async with session.post(url, json={"settings": settings}, headers=self._get_headers()) as resp:
                if resp.status == 200:
                    logger.info("ConfigSync: Successfully pushed state for guild %s", guild_id)
                    # Update local cache to match what we just pushed
                    self._cache[str(guild_id)] = settings
                    # Capture and store the new ETag immediately to prevent redundant pull in next sync loop
                    new_etag = resp.headers.get("X-Config-ETag")
                    if new_etag:
                        self._config_etag = new_etag
                    return True
                else:
                    logger.debug("Config push for guild %s returned %d", guild_id, resp.status)
        except Exception as exc:
            logger.warning("Config push failed for guild %s: %s", guild_id, exc)
        return False

    async def bulk_sync(self, guilds_data: Dict[str, Dict[str, Any]]):
        """Bulk push all guild settings to seed the dashboard's database."""
        try:
            session = await self._get_session()
            url = f"{self.api_url}/config/sync/{self.bot_id}"
            async with session.post(url, json={"guilds": guilds_data}, headers=self._get_headers()) as resp:
                if resp.status == 200:
                    res_data = await resp.json()
                    logger.info(
                        "ConfigSync: Successfully bulk synced %d guilds (%d created, %d skipped)",
                        len(guilds_data), res_data.get("created", 0), res_data.get("skipped", 0)
                    )
                    # Update local cache
                    for gid, settings in guilds_data.items():
                        if gid not in self._cache:
                            self._cache[str(gid)] = settings
                    return True
                else:
                    logger.debug("Bulk sync returned %d", resp.status)
        except Exception as exc:
            logger.warning("Bulk sync failed: %s", exc)
        return False

    async def pull_one(self, guild_id: int | str) -> Dict[str, Any]:
        """Pull config for a single guild from the dashboard."""
        try:
            session = await self._get_session()
            url = f"{self.api_url}/config/pull/{self.bot_id}/{guild_id}"
            async with session.get(url, headers=self._get_headers()) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    settings = data.get("settings", {})
                    self._cache[str(guild_id)] = settings
                    return settings
                else:
                    logger.debug("Config pull for guild %s returned %d", guild_id, resp.status)
        except Exception as exc:
            logger.warning("Config pull failed for guild %s: %s", guild_id, exc)
        return self._cache.get(str(guild_id), {})

    async def sync_all(self) -> Optional[bool]:
        """Bulk pull config for all guilds. Returns None if bot not ready, True on ok, False on failure."""
        if not self.enabled:
            return False
        if not self.bot.is_ready():
            return None

        was_in_maintenance = self.maintenance_mode

        try:
            session = await self._get_session()
            
            # Check maintenance status first with ETag support
            url_mt = f"{self.api_url}/config/maintenance"
            headers_mt = {}
            if self._maintenance_etag:
                headers_mt["If-None-Match"] = self._maintenance_etag
                
            async with session.get(url_mt, headers=self._get_headers(headers_mt)) as resp_mt:
                if resp_mt.status == 304:
                    pass
                elif resp_mt.status == 200:
                    mt_data = await resp_mt.json()
                    self.maintenance_mode = mt_data.get("maintenance", False)
                    self._maintenance_etag = resp_mt.headers.get("ETag")
                elif resp_mt.status == 418:
                    self.maintenance_mode = True
                    self._maintenance_etag = resp_mt.headers.get("ETag")
                elif resp_mt.status >= 400:
                    if 400 <= resp_mt.status < 500 and resp_mt.status != 429:
                        logger.error("Stopping ConfigSync: maintenance check returned %d (non-retryable).", resp_mt.status)
                        self.enabled = False
                        return False
                    logger.warning("Maintenance check returned %d", resp_mt.status)
                    return False
            
            if self.maintenance_mode:
                if self._last_sync != -1:
                    logger.warning("ConfigSync: Dashboard is in MAINTENANCE mode. Bypassing dashboard settings.")
                    self._last_sync = -1 
                return True

            url = f"{self.api_url}/config/pull_all/{self.bot_id}"
            headers_pull = {}
            if self._config_etag:
                headers_pull["If-None-Match"] = self._config_etag

            async with session.get(url, headers=self._get_headers(headers_pull)) as resp:
                if resp.status == 304:
                    self._last_sync = time.monotonic()
                    logger.debug("ConfigSync: ETag match (304) — local cache is already up-to-date.")
                    return True
                elif resp.status == 200:
                    data = await resp.json()
                    self._cache = data
                    self._config_etag = resp.headers.get("ETag")
                    
                    self._last_sync = time.monotonic()
                    logger.info(
                        "ConfigSync: Successfully synced config for %d guilds for bot '%s'",
                        len(data), self.bot_id,
                    )
                    
                    if was_in_maintenance and self._on_maintenance_cleared:
                        logger.info("ConfigSync: Maintenance cleared — triggering re-seed.")
                        try:
                            asyncio.create_task(self._on_maintenance_cleared())
                        except Exception as exc:
                            logger.error("ConfigSync: Re-seed callback failed: %s", exc)
                    return True
                elif resp.status == 418:
                    self.maintenance_mode = True
                    return True
                else:
                    if 400 <= resp.status < 500 and resp.status != 429:
                        logger.error("Stopping ConfigSync: config pull returned %d (non-retryable).", resp.status)
                        self.enabled = False
                        return False
                    logger.warning("Bulk config pull returned %d", resp.status)
                    return False
        except Exception as exc:
            logger.warning("Bulk config pull failed: %s", exc)
            return False

    async def run_forever(self):
        """Background loop. Never raises."""
        if not self.enabled:
            return

        await asyncio.sleep(5)  # Wait for bot to be ready
        while True:
            ok: Optional[bool] = False
            try:
                ok = await self.sync_all()
            except Exception as exc:
                logger.error("ConfigSync loop error: %s", exc)

            if ok is None:
                await asyncio.sleep(5)
                continue

            if ok:
                self._consecutive_failures = 0
                await asyncio.sleep(self.interval)
                continue

            if not self.enabled:
                return

            self._consecutive_failures += 1
            if self.max_consecutive_failures > 0 and self._consecutive_failures >= self.max_consecutive_failures:
                logger.error(
                    "ConfigSync unreachable after %d consecutive cycles — stopping ConfigSync.",
                    self._consecutive_failures,
                )
                return

            delay = min(self.interval * (2 ** self._consecutive_failures), self.max_backoff)
            logger.warning(
                "ConfigSync cycle %d/%d failed; retrying in %ds.",
                self._consecutive_failures, self.max_consecutive_failures, delay,
            )
            await asyncio.sleep(delay)

    async def close(self):
        if not self._is_shared_session and self._session and not self._session.closed:
            await self._session.close()
