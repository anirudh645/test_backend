"""Start the Local Desktop Assistant HTTP + WebSocket API server with Swagger UI."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import uvicorn

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from assistant.api import AppContainer, create_app  # noqa: E402
from assistant.config import SettingsManager, load_settings  # noqa: E402
from assistant.db import Database  # noqa: E402
from assistant.db.migrate import upgrade_db  # noqa: E402
from assistant.logging_setup import (  # noqa: E402
    apply_logging_settings,
    configure_logging,
)
from assistant.observability import (  # noqa: E402
    apply_observability_settings,
    configure_observer,
)


def build_live_app():
    """Bootstrap settings, migrations, default LLM catalog, observability, and FastAPI app."""
    settings = load_settings(ensure_dirs=True)
    manager = SettingsManager(settings)
    logger = configure_logging(settings)
    configure_observer(settings)
    manager.add_listener(apply_logging_settings)
    manager.add_listener(apply_observability_settings)

    db_path = settings.paths.db_dir / "assistant.db"
    upgrade_db(db_path)
    db = Database(db_path)
    container = AppContainer.build(manager, db)

    app = create_app(container)

    @app.on_event("startup")
    async def _seed_defaults() -> None:
        await container.llm_repo.seed_default_models()

    @app.on_event("shutdown")
    async def _shutdown_db() -> None:
        await container.db.dispose()

    host = settings.api_host
    port = settings.api_port
    logger.info("Swagger UI ready at http://%s:%s/docs", host, port)
    logger.info("ReDoc ready at http://%s:%s/redoc", host, port)
    logger.info("Observability dir: %s", settings.paths.observability_dir)
    if not settings.api_token:
        logger.warning(
            "ASSISTANT_API_TOKEN is empty — /api/* routes will return 503 until set in Server/.env"
        )
    if not settings.has_llm_key():
        logger.warning(
            "No LLM API key set — add PORTKEY_API_KEY or ANTHROPIC_API_KEY in Server/.env for live AI calls"
        )
    return app, settings


def main() -> None:
    app, settings = build_live_app()
    uvicorn.run(
        app,
        host=settings.api_host,
        port=settings.api_port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
