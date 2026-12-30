from __future__ import annotations

import os
import sys

# Windows 기본 미디어 백엔드 강제 (QtMultimedia 로드 전에 설정)
os.environ.setdefault("QT_MEDIA_BACKEND", "windows")

from PySide6.QtWidgets import QApplication

from gui.launcher import LauncherWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("BassSync")
    app.setStyle("Fusion")

    window = LauncherWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
