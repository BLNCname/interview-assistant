"""Optional release notification for the graphical application."""

import asyncio
import re

import httpx
from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QPushButton, QWidget

from interview_assistant import __version__
from .theme import GRAPHITE


_REPOSITORY = "BLNCname/interview-assistant"
_LATEST = f"https://api.github.com/repos/{_REPOSITORY}/releases/latest"
_DOWNLOAD = f"https://github.com/{_REPOSITORY}/releases/latest"


def newer_release(data: object) -> str | None:
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not re.fullmatch(r"v?[0-9]{1,6}(\.[0-9]{1,6}){1,2}", tag):
        return None
    version = tag.removeprefix("v")
    normalized = version + ".0" if version.count(".") == 1 else version
    if tuple(map(int, normalized.split("."))) > tuple(map(int, __version__.split("."))):
        return version
    return None


def _download_icon() -> QIcon:
    pixmap = QPixmap(32, 32)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(GRAPHITE.accent), 1.6)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.drawLine(8, 2, 8, 10)
    painter.drawLine(4, 6, 8, 10)
    painter.drawLine(8, 10, 12, 6)
    painter.drawLine(3, 14, 13, 14)
    painter.end()
    return QIcon(pixmap)


class UpdateButton(QPushButton):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("updateButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setIcon(_download_icon())
        self.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(_DOWNLOAD)))
        self.hide()

    async def watch_updates(self) -> None:
        while True:
            try:
                async with httpx.AsyncClient(timeout=8) as client:
                    response = await client.get(_LATEST, headers={"Accept": "application/vnd.github+json"})
                    response.raise_for_status()
                    version = newer_release(response.json())
            except (httpx.HTTPError, OSError, ValueError, ImportError):
                pass  # Keep the last known release if GitHub is unreachable.
            else:
                if version:
                    self.setText(f"Update {version}")
                    self.setAccessibleName(f"Download Interview Assistant {version} from GitHub")
                    self.setToolTip(f"Version {version} is available. Open GitHub to download it.")
                self.setVisible(version is not None)
            await asyncio.sleep(6 * 60 * 60)
