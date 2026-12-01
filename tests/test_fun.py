import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from commands.fun import FunCommands, _is_urban_entry_safe


@pytest.fixture(autouse=True)
def reset_cooldowns():
    config._user_command_cooldowns.clear()


def test_urban_filter_blocks_slurs_and_allows_clean():
    assert _is_urban_entry_safe({"word": "yeet", "definition": "to throw something", "example": "yeet it"}) is True
    assert _is_urban_entry_safe({"word": "slang", "definition": "what my [nigga] said", "example": ""}) is False
    assert _is_urban_entry_safe({"word": "test", "definition": "n1gga energy", "example": ""}) is False
    assert _is_urban_entry_safe({"word": "snicker", "definition": "a quiet laugh", "example": "don't snicker"}) is True


@pytest.mark.asyncio
async def test_urban_filters_bad_entries_and_keeps_clean():
    bot = MagicMock()
    cmd = FunCommands(bot)
    cmd.cog_unload()

    class _FakeResp:
        status = 200

        async def json(self):
            return {
                "list": [
                    {"word": "test", "definition": "bad nigga word", "example": "", "thumbs_up": 1, "thumbs_down": 0, "author": "a"},
                    {"word": "test", "definition": "clean [meaning]", "example": "clean [example]", "thumbs_up": 5, "thumbs_down": 1, "author": "b"},
                ]
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    bot.http_session = MagicMock()
    bot.http_session.get = MagicMock(return_value=_FakeResp())

    interaction = AsyncMock()
    interaction.user.id = 8888
    await cmd.urban.callback(cmd, interaction, term="test")

    embed = interaction.followup.send.call_args.kwargs["embed"]
    assert embed.fields[0].value == "clean meaning"
    assert embed.fields[1].value == "clean example"
