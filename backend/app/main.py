"""Initial HTTP application; product routes will be added incrementally."""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from .config import load_settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail at startup if deployment configuration is invalid.
    app.state.settings = load_settings()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="Lavoisier", lifespan=lifespan)

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
