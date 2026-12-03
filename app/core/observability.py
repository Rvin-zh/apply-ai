from app.core.config import settings
from app.core.logging import logger


def init_phoenix_tracing() -> bool:
    """
    Initialize Arize Phoenix OpenTelemetry tracing if PHOENIX_COLLECTOR_ENDPOINT is configured.
    Returns True if tracing was enabled, False otherwise.
    """
    if not settings.phoenix_collector_endpoint:
        return False

    try:
        from openinference.instrumentation.pydantic_ai import OpenInferenceSpanProcessor  # type: ignore
        from phoenix.otel import register  # type: ignore

        tracer_provider = register(
            project_name=settings.phoenix_project_name,
            endpoint=settings.phoenix_collector_endpoint,
        )
        tracer_provider.add_span_processor(OpenInferenceSpanProcessor())
        logger.info("Phoenix tracing enabled -> %s", settings.phoenix_collector_endpoint)
        return True
    except Exception as exc:
        logger.warning("Phoenix tracing skipped (%s)", exc)
        return False
