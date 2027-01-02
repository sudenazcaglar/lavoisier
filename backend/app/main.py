"""HTTP application with a fail-closed private API."""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from .access import AccessDenied, AccessInputError, SqlAccessStore, Tokens
from .api import AuthThrottle, Services, router
from .catalog_sources import SourceValidationError
from .config import load_settings
from .ingestion_data import IngestionDenied, SqlIngestionStore
from .ingestion_service import MAX_BATCH_BYTES
from .private_storage import PrivateStorage, StorageError
from .product_review import ReviewError
from .review_data import SqlReviewStore
from .showrooms import SqlShowroomStore, ShareUnavailable
from .sql_data import SqlDatabase, SqlDataError, SqlQuotaLedger


class ApiBoundary:
    """Bound API request bodies, even if Content-Length is absent or false."""
    def __init__(self, app):
        self.app=app

    async def __call__(self, scope, receive, send):
        if scope["type"]!="http" or not scope["path"].startswith("/api/"):
            await self.app(scope,receive,send)
            return
        limit=MAX_BATCH_BYTES+1024*1024 if scope["path"]=="/api/ingestion" and scope["method"]=="POST" else 256*1024
        headers=dict(scope.get("headers",[]))
        length=headers.get(b"content-length")
        async def safe_send(message):
            if message["type"]=="http.response.start":
                headers=[(k,v) for k,v in message.get("headers",[]) if k.lower() not in
                         (b"cache-control",b"x-content-type-options",b"referrer-policy")]
                headers.extend([(b"cache-control",b"no-store"),(b"x-content-type-options",b"nosniff"),
                                (b"referrer-policy",b"no-referrer"),(b"x-robots-tag",b"noindex, nofollow")])
                message={**message,"headers":headers}
            await send(message)
        if length is not None and (not length.isdigit() or len(length)>12 or int(length)>limit):
            await JSONResponse({"detail":"Request is too large."},status_code=413)(scope,receive,safe_send)
            return
        received=0
        async def bounded_receive():
            nonlocal received
            message=await receive()
            if message["type"]=="http.request":
                received+=len(message.get("body",b""))
                if received>limit:
                    from fastapi import HTTPException
                    raise HTTPException(413,"Request is too large.")
            return message
        await self.app(scope,bounded_receive,safe_send)


def create_app(*, settings=None, services=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        configuration=settings if settings is not None else load_settings()
        app.state.settings=configuration
        db=storage=model=None
        app.state.services=None
        app.state.auth_throttle=AuthThrottle()
        app.state.visitor_throttle=AuthThrottle(total_limit=1200,peer_limit=180)
        app.state.inquiry_throttle=AuthThrottle(total_limit=60,peer_limit=5)
        app.state.assistant_throttle=AuthThrottle(total_limit=60,peer_limit=8)
        try:
            if services is not None:
                # Dependency injection for offline route tests; normal startup
                # constructs only the real adapters from injected configuration.
                app.state.services=services
            elif configuration.public_origin and configuration.azure_sql_server and configuration.session_signing_key:
                db=SqlDatabase(configuration)
                if configuration.azure_storage_account:
                    storage=PrivateStorage(configuration)
                access=SqlAccessStore(db,Tokens(configuration.session_signing_key.get_secret_value()))
                showrooms=SqlShowroomStore(db,storage=storage)
                assistant=None
                if configuration.showroom_assistant_enabled:
                    from .foundry import FoundryClient
                    from .catalog_generation import GenerationQuote
                    from .showroom_assistant import ShowroomAssistantService
                    model=FoundryClient(configuration)
                    quote=GenerationQuote(configuration.assistant_input_rate_microusd_per_million,
                        configuration.assistant_output_rate_microusd_per_million,configuration.assistant_input_token_ceiling)
                    assistant=ShowroomAssistantService(store=showrooms,ledger=SqlQuotaLedger(db),model=model,quote=quote)
                app.state.services=Services(access,SqlReviewStore(db,storage=storage),SqlIngestionStore(db),storage,
                                            showrooms=showrooms,assistant=assistant)
            yield
        finally:
            if model is not None:
                model.close()
            if storage is not None:
                storage.close()
            if db is not None:
                db.close()
    app=FastAPI(title="Lavoisier",lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
    app.add_middleware(ApiBoundary)
    app.include_router(router)

    web = Path(__file__).with_name("web")
    @app.get("/assets/app.css",include_in_schema=False)
    async def stylesheet():
        return FileResponse(web / "app.css", media_type="text/css",
                            headers={"Cache-Control":"no-cache","X-Content-Type-Options":"nosniff"})

    @app.get("/assets/app.js",include_in_schema=False)
    async def browser_script():
        return FileResponse(web / "app.js", media_type="text/javascript",
                            headers={"Cache-Control":"no-cache","X-Content-Type-Options":"nosniff"})

    @app.get("/",include_in_schema=False)
    async def index():
        return FileResponse(web / "index.html", headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'",
        })

    @app.get("/health",include_in_schema=False)
    async def health():
        return {"status":"ok"}

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request:Request,exc):
        # FastAPI's default may include the rejected token or original content.
        return JSONResponse({"detail":"Check the submitted information."},status_code=422)

    @app.exception_handler(AccessDenied)
    async def access_denied(request:Request,exc):
        return JSONResponse({"detail":"Access is unavailable or expired."},status_code=401)

    @app.exception_handler(AccessInputError)
    @app.exception_handler(SourceValidationError)
    async def bad_input(request:Request,exc):
        return JSONResponse({"detail":str(exc)},status_code=422)

    @app.exception_handler(ShareUnavailable)
    async def share_unavailable(request:Request,exc):
        return JSONResponse({"detail":str(exc)},status_code=404)

    @app.exception_handler(ReviewError)
    @app.exception_handler(IngestionDenied)
    async def rejected(request:Request,exc):
        return JSONResponse({"detail":str(exc)},status_code=409)

    @app.exception_handler(SqlDataError)
    @app.exception_handler(StorageError)
    async def unavailable(request:Request,exc):
        return JSONResponse({"detail":"The service is temporarily unavailable."},status_code=503)
    return app


app=create_app()
