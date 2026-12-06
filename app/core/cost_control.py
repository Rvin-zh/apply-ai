from datetime import date

from app.core.config import settings
from app.core.logging import logger

# Approximate USD per 1M tokens (input, output) for budget estimation
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "google:gemini-4-hydrogen": (0.30, 1.20),
    "google:gemini-3.8-flash": (0.10, 0.40),
    "openai:gpt-6.1-terra": (2.50, 10.00),
    "openai:gpt-5.4-mini": (0.40, 1.60),
    "openai:gpt-5.4": (2.50, 10.00),
}


class BudgetExceededError(RuntimeError):
    """Raised when a user or global daily LLM spend cap is reached."""


class CostTracker:
    """Lightweight daily per-user and global LLM cost controller."""

    def __init__(self) -> None:
        self._day: date = date.today()
        self._user_spend: dict[str, float] = {}
        self._global_spend: float = 0.0

    def _rollover_if_needed(self) -> None:
        today = date.today()
        if today != self._day:
            self._day = today
            self._user_spend.clear()
            self._global_spend = 0.0

    def check_budget(self, user_id: str) -> None:
        self._rollover_if_needed()
        if self._global_spend >= settings.max_daily_usd_global:
            raise BudgetExceededError("Global daily LLM budget exceeded.")
        if settings.is_free_user(user_id):
            return
        if self._user_spend.get(user_id, 0.0) >= settings.max_daily_usd_per_user:
            raise BudgetExceededError(f"Daily LLM budget exceeded for user '{user_id}'.")

    def record_usage(self, user_id: str, model: str, input_tokens: int, output_tokens: int) -> float:
        self._rollover_if_needed()
        in_rate, out_rate = MODEL_PRICING_PER_1M.get(model, (0.50, 2.00))
        cost = (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0
        self._user_spend[user_id] = self._user_spend.get(user_id, 0.0) + cost
        self._global_spend += cost
        logger.info(
            "llm_usage user=%s model=%s in_tok=%d out_tok=%d cost_usd=%.6f user_total=%.6f",
            user_id,
            model,
            input_tokens,
            output_tokens,
            cost,
            self._user_spend[user_id],
        )
        return cost

    def get_user_spend(self, user_id: str) -> float:
        self._rollover_if_needed()
        return round(self._user_spend.get(user_id, 0.0), 6)


cost_tracker = CostTracker()
