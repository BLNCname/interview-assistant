import asyncio

import httpx
import pytest
import respx
from PyQt6.QtWidgets import QWidget

from interview_assistant.ui import updates


@pytest.mark.parametrize("release,expected", [
    ({"tag_name": "v0.1.9"}, "0.1.9"),
    ({"tag_name": "v0.1.10"}, "0.1.10"),
    ({"tag_name": "v0.2"}, "0.2"),
    ({"tag_name": "0.2.0"}, "0.2.0"),
    ({"tag_name": "v0.1"}, None),
    ({"tag_name": "v0.1.8"}, None),
    ({"tag_name": "1.0.0"}, "1.0.0"),
    ({"tag_name": "v0.1.7"}, None),
    ({"tag_name": "0.1.6"}, None),
    ({"tag_name": "v1.0.0", "prerelease": True}, None),
    ({"tag_name": "v1.0.0", "draft": True}, None),
    ({"tag_name": "v1.0.0-rc1"}, None),
    ({"tag_name": []}, None),
    (None, None),
])
def test_stable_release_comparison(monkeypatch, release, expected):
    monkeypatch.setattr(updates, "__version__", "0.1.8")
    assert updates.newer_release(release) == expected


@respx.mock
async def test_release_check_recovers_and_opens_only_the_project_page(qtbot, monkeypatch):
    window = QWidget()
    qtbot.addWidget(window)
    button = updates.UpdateButton(window)
    window.show()
    assert not button.isVisible()
    route = respx.get("https://api.github.com/repos/BLNCname/interview-assistant/releases/latest")
    route.side_effect = [
        httpx.ConnectError("offline"), httpx.Response(403), httpx.Response(200, text="bad"),
        httpx.Response(200, json={"tag_name": "v9.0.0", "html_url": "https://example.org/"}),
    ]
    opened = []
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))

    async def tick(seconds):
        assert seconds > 0
        if route.call_count == 4:
            raise asyncio.CancelledError
        assert not button.isVisible()

    monkeypatch.setattr(updates.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        await button.watch_updates()
    assert button.isVisible() and not button.icon().isNull()
    assert "9.0.0" in button.accessibleName() and not opened
    button.click()
    assert opened == ["https://github.com/BLNCname/interview-assistant/releases/latest"]
