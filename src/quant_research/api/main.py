from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from quant_research.api.paper_execution_routes import router as paper_execution_router
from quant_research.api.system_routes import router as system_router

app = FastAPI(
    title="Event-Driven Quant Research API",
    version="0.1.0",
    description="Paper execution and system health views, and the paper stop switch.",
)
app.include_router(system_router)
app.include_router(paper_execution_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3001", "http://127.0.0.1:3001"],
    allow_credentials=True,
    allow_methods=["GET"],
    allow_headers=["*"],
)
# Blocks DNS-rebinding pages from reaching 127.0.0.1:8000: only the hosts the console, the deploy
# script and the health checks use (`api` is the compose service the web container calls on both
# machines; `testserver` is Starlette's test client and resolves nowhere).
app.add_middleware(
    TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "api", "testserver"]
)
