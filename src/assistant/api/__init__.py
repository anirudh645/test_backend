"""Local FastAPI HTTP layer for the Desktop Assistant backend."""

from .app import API_VERSION, AppContainer, create_app

__all__ = ["API_VERSION", "AppContainer", "create_app"]
