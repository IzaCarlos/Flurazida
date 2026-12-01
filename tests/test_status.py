import importlib.util
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("_real_status", os.path.join(_ROOT, "status.py"))
status = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(status)

BotMonitor = status.BotMonitor
ConfigSync = status.ConfigSync
StatusReporter = status.StatusReporter


def _make_test_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


class _FakeResp:
    def __init__(self, status_code: int, body: str = "err"):
        self.status = status_code
        self._body = body
        self.headers = {}

    async def text(self):
        return self._body

    async def json(self):
        return {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def test_status_reporter_disabled_when_missing_config():
    rep = StatusReporter(api_url=None, private_key_pem=None, bot_id="flurazide")
    assert rep.enabled is False


@pytest.mark.asyncio
async def test_status_reporter_does_not_retry_4xx():
    session = MagicMock()
    session.closed = False
    calls = 0

    def fake_post(*args, **kwargs):
        nonlocal calls
        calls += 1
        return _FakeResp(401, "unauthorized")

    session.post = fake_post
    rep = StatusReporter("https://dash.example", _make_test_pem(), "flurazide", session=session)

    ok = await rep.send({"uptime": 1}, max_retries=3)
    assert ok is False
    assert calls == 1


@pytest.mark.asyncio
async def test_bot_monitor_stops_after_max_consecutive_failures(monkeypatch):
    monkeypatch.setattr(status.asyncio, "sleep", AsyncMock())

    rep = MagicMock()
    rep.enabled = True
    rep.non_retryable_error = False
    rep.send = AsyncMock(return_value=False)

    bot = MagicMock()
    bot.user = MagicMock(name="Flurazide")
    bot.user.name = "Flurazide"
    bot.user.avatar = None
    bot.guilds = []
    bot.shards = None
    bot.latency = 0.05
    bot.is_closed.return_value = False

    monitor = BotMonitor(rep, bot, interval=60, max_consecutive_failures=3, max_backoff=120)
    await monitor.run_forever()

    assert rep.send.call_count == 3


@pytest.mark.asyncio
async def test_bot_monitor_stops_immediately_on_404(monkeypatch):
    monkeypatch.setattr(status.asyncio, "sleep", AsyncMock())

    session = MagicMock()
    session.closed = False
    calls = 0

    def fake_post(*args, **kwargs):
        nonlocal calls
        calls += 1
        return _FakeResp(404, '{"code":404,"message":"Application not found"}')

    session.post = fake_post
    rep = StatusReporter("https://dash.example", _make_test_pem(), "flurazide", session=session)

    bot = MagicMock()
    bot.user = MagicMock(name="Flurazide")
    bot.user.name = "Flurazide"
    bot.user.avatar = None
    bot.guilds = []
    bot.shards = None
    bot.latency = 0.05
    bot.is_closed.return_value = False

    monitor = BotMonitor(rep, bot, interval=60, max_consecutive_failures=5)
    await monitor.run_forever()

    assert calls == 1
    assert rep.non_retryable_error is True


@pytest.mark.asyncio
async def test_config_sync_stops_after_max_consecutive_failures(monkeypatch):
    monkeypatch.setattr(status.asyncio, "sleep", AsyncMock())

    bot = MagicMock()
    bot.is_ready.return_value = True

    sync = ConfigSync("https://dash.example", "flurazide", bot, interval=60, max_consecutive_failures=3)
    sync.sync_all = AsyncMock(return_value=False)

    await sync.run_forever()

    assert sync.sync_all.call_count == 3


@pytest.mark.asyncio
async def test_config_sync_stops_immediately_on_404(monkeypatch):
    monkeypatch.setattr(status.asyncio, "sleep", AsyncMock())

    session = MagicMock()
    session.closed = False
    calls = 0

    def fake_get(*args, **kwargs):
        nonlocal calls
        calls += 1
        return _FakeResp(404, '{"code":404,"message":"Application not found"}')

    session.get = fake_get
    bot = MagicMock()
    bot.is_ready.return_value = True

    sync = ConfigSync("https://dash.example", "flurazide", bot, interval=60, max_consecutive_failures=5, session=session)
    await sync.run_forever()

    assert calls == 1
    assert sync.enabled is False
