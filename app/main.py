from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.routes import router
from app.core.config import settings
from app.core.logging import logger
from app.core.observability import init_phoenix_tracing
from app.db.session import init_db


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    init_phoenix_tracing()
    logger.info("ApplyAI API started (model=%s, fallback=%s, openai=%s)", settings.llm_default_model, settings.llm_fast_model, settings.openai_model)
    yield


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
app.include_router(router)
