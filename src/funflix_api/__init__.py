"""funflix-api 后端服务包。"""

from __future__ import annotations

import importlib.metadata

try:
    __version__ = importlib.metadata.version("funflix-api")
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0-dev"
