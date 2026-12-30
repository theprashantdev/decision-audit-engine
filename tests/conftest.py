from pathlib import Path
from typing import Any, Callable, Optional

import pytest
from sqlalchemy import Engine

from app.core.config import Settings
from app.db.session import create_sqlite_engine, run_migrations
from app.engine.decider import DeterministicOfflineProvider, ProviderResult
from app.engine.schemas import ProviderDecisionOutput
from app.main import create_app

TEST_API_KEY = "test-api-key-1234567890"
AUTH_HEADERS = {"X-API-Key": TEST_API_KEY}


class StubProvider:
    def __init__(
        self,
        output: Optional[ProviderDecisionOutput] = None,
        error: Optional[Exception] = None,
        model_used: str = "stub/model-v1",
    ) -> None:
        self.output = output
        self.error = error
        self.model_used = model_used
        self.calls: int = 0

    async def decide(self, prompt: str, context: Optional[dict[str, Any]]) -> ProviderResult:
        self.calls += 1
        if self.error is not None:
            raise self.error
        assert self.output is not None
        return ProviderResult(output=self.output, model_used=self.model_used)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test_audit.db"


@pytest.fixture
def db_url(db_path: Path) -> str:
    return f"sqlite:///{db_path}"


@pytest.fixture
def migrated_engine(db_url: str):
    run_migrations(db_url, "head")
    engine = create_sqlite_engine(db_url)
    yield engine
    engine.dispose()


@pytest.fixture
def make_settings(db_url: str) -> Callable[..., Settings]:
    def _factory(**overrides: Any) -> Settings:
        defaults: dict[str, Any] = {
            "api_key": TEST_API_KEY,
            "app_env": "test",
            "database_url": db_url,
            "provider_mode": "deterministic",
            "escalation_threshold": 0.75,
            "store_raw_prompt": False,
            "store_raw_context": False,
        }
        defaults.update(overrides)
        return Settings(**defaults)

    return _factory


@pytest.fixture
def make_app(migrated_engine: Engine, make_settings: Callable[..., Settings]):
    def _factory(
        provider: Any = None,
        **settings_overrides: Any,
    ):
        cfg = make_settings(**settings_overrides)
        active_provider = provider if provider is not None else DeterministicOfflineProvider()
        return create_app(cfg, engine=migrated_engine, provider=active_provider)

    return _factory
