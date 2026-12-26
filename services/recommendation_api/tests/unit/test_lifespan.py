"""Старт и остановка сервиса с настоящим реестром MLflow (файловым).

Redis, Postgres и ClickHouse подключаются лениво, поэтому lifespan проходит
и без них; Kafka подменена. Проверяется то, чего не видят тесты маршрутов
(они собирают app.state руками): что именно lifespan кладёт в app.state,
как подхватывается новая Production-модель и что всё закрыто при остановке.
"""

from __future__ import annotations

import asyncio
import contextlib
import types

import aiokafka
import pytest
from app.config import get_settings
from app.main import create_app
from app.model_registry import MODEL_MISSING, ModelWatcher, export_model_missing
from httpx import ASGITransport, AsyncClient

MODEL = "unit_ranker"
COLUMNS = ["recency_days", "mcc_code_int"]


class _Producer:
    made: list[_Producer] = []

    def __init__(self, **kw) -> None:
        self.kw, self.started, self.stopped = kw, False, False
        _Producer.made.append(self)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture()
def env(monkeypatch, tmp_path):
    """Настройки сервиса на реестр в SQLite; кэш get_settings сброшен."""
    monkeypatch.chdir(tmp_path)  # артефакты без сервера MLflow пишет в ./mlruns
    uri = f"sqlite:///{tmp_path}/mlflow.db"
    _Producer.made = []
    monkeypatch.setattr(aiokafka, "AIOKafkaProducer", _Producer)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.setenv("MODEL_NAME", MODEL)
    monkeypatch.setenv("MODEL_POLL_INTERVAL_SECONDS", "1")
    get_settings.cache_clear()
    yield uri
    get_settings.cache_clear()


def _publish(uri: str) -> str:
    """Обучить маленькую модель и сделать её Production; вернуть версию."""
    import lightgbm as lgb
    import mlflow
    import mlflow.lightgbm
    import numpy as np
    import pandas as pd
    from mlflow.tracking import MlflowClient

    mlflow.set_tracking_uri(uri)
    rng = np.random.default_rng(0)
    X = pd.DataFrame(rng.random((60, 2)), columns=COLUMNS)
    model = lgb.LGBMClassifier(n_estimators=3, verbose=-1)
    model.fit(X, (X["recency_days"] > 0.5).astype(int))
    mlflow.set_experiment("unit")
    with mlflow.start_run():
        mlflow.lightgbm.log_model(
            model, name="model", registered_model_name=MODEL, pip_requirements=["lightgbm"]
        )
    client = MlflowClient()
    version = max(
        client.search_model_versions(f"name='{MODEL}'"), key=lambda v: int(v.version)
    ).version
    client.transition_model_version_stage(
        MODEL, version, "Production", archive_existing_versions=True
    )
    return str(version)


async def _until(check, timeout: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.05)


async def test_serves_production_model_and_picks_up_the_next_one(env):
    first = await asyncio.to_thread(_publish, env)
    app = create_app()
    async with app.router.lifespan_context(app):
        st = app.state
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            root = await client.get("/", headers={"X-Request-ID": "req-1"})
            assert root.json()["model_version"] == first
            assert root.headers["X-Request-ID"] == root.json()["request_id"] == "req-1"
            assert (await client.get("/metrics")).status_code == 200

        loaded = await st.model_watcher.get()
        assert loaded.feature_columns == COLUMNS
        assert not st.candidate_gen.loaded  # ранов SVD++ нет → популярное
        assert st.candidate_gen.popular(3)
        assert st.kafka_producer is _Producer.made[0] and st.kafka_producer.started

        # Новая Production подхватывается опросом, без перезапуска; прежняя
        # становится holdout-моделью.
        second = await asyncio.to_thread(_publish, env)
        assert second != first
        await _until(
            lambda: st.model_watcher.version == second
            and st.model_watcher._holdout_model is not None
        )
        assert st.model_watcher._holdout_model.version == first

    assert _Producer.made[0].stopped
    leftovers = {t.get_name() for t in asyncio.all_tasks()}
    assert not leftovers & {"model-watcher", "retrieval-watcher", "postgres-watcher"}


@pytest.mark.parametrize(("level", "printed"), [("INFO", False), ("DEBUG", True)])
async def test_log_level_applies_to_structlog(env, monkeypatch, capsys, level, printed):
    """Раньше LOG_LEVEL на structlog не действовал: отладочные строки по каждому
    кандидату писались бы всегда."""
    import structlog

    monkeypatch.setenv("LOG_LEVEL", level)
    get_settings.cache_clear()
    before = structlog.get_config()
    try:
        app = create_app()
        async with app.router.lifespan_context(app):
            structlog.get_logger("test").debug("per_candidate")
        assert ("per_candidate" in capsys.readouterr().out) is printed
    finally:
        structlog.configure(**before)


async def test_first_launch_serves_popular_until_the_first_model(env):
    """Пустой реестр — не повод не подняться: рекомендации по популярному."""
    app = create_app()
    async with app.router.lifespan_context(app):
        watcher = app.state.model_watcher
        assert watcher.version is None and watcher.no_model_yet
        assert await watcher.get_for_user("u") == (None, "prod")
        assert app.state.candidate_gen.popular(3)

        first = await asyncio.to_thread(_publish, env)
        await _until(lambda: watcher.version == first)
        assert not watcher.no_model_yet


async def test_unanswered_registry_is_not_a_first_launch(env, monkeypatch):
    """MLflow недоступен или версия не загрузилась: модель, возможно, есть."""
    from mlflow.exceptions import MlflowException

    def down(*_args, **_kw):
        raise MlflowException("mlflow is down")

    w = ModelWatcher(env, MODEL)
    with monkeypatch.context() as broken:
        broken.setattr("mlflow.tracking.MlflowClient.get_latest_versions", down)
        await w.start()
        assert not w.loaded and not w.no_model_yet
        await w.stop()

    await asyncio.to_thread(_publish, env)
    monkeypatch.setattr(ModelWatcher, "_load_version", down)
    w = ModelWatcher(env, MODEL)
    await w.start()
    assert not w.loaded and not w.no_model_yet
    await w.stop()


class _History:
    """Postgres, у которого спрашивают одно: показывала ли предложения модель."""

    def __init__(self, served: bool | None) -> None:
        self.served, self.asked = served, 0

    @contextlib.asynccontextmanager
    async def connect(self):
        self.asked += 1
        if self.served is None:
            raise ConnectionRefusedError(111, "postgres is down")
        yield self

    async def execute(self, _sql):
        return types.SimpleNamespace(scalar=lambda: self.served)


async def test_missing_model_is_told_from_the_first_launch(env):
    """Рабочую версию убрали из реестра. Загруженная модель работает дальше, а новая
    копия сервиса перешла бы на популярное молча: об этом говорит метрика алерта."""
    from mlflow.tracking import MlflowClient

    async def _missing(watcher: ModelWatcher, history: _History) -> float:
        await export_model_missing(watcher, history)  # type: ignore[arg-type]
        return MODEL_MISSING._value.get()

    async def _started() -> ModelWatcher:
        w = ModelWatcher(env, MODEL)
        await w._refresh()
        return w

    # Первый запуск: реестр пуст, но и модели ещё не было.
    assert await _missing(await _started(), _History(served=False)) == 0

    version = await asyncio.to_thread(_publish, env)
    running, history = await _started(), _History(served=True)
    assert await _missing(running, history) == 0

    client = MlflowClient(env)
    client.transition_model_version_stage(MODEL, version, "Archived")
    await running._refresh()
    assert running.version == version and not running.no_model_yet
    assert await _missing(running, history) == 1
    assert history.asked == 0  # модель в реестре была: спрашивать незачем

    fresh = await _started()
    assert fresh.no_model_yet
    assert await _missing(fresh, history) == 1
    assert await _missing(fresh, _History(served=None)) == 1  # не знаем — не гасим

    client.transition_model_version_stage(MODEL, version, "Production")
    await fresh._refresh()
    assert fresh.version == version
    assert await _missing(fresh, history) == 0


async def test_registry_failure_keeps_the_loaded_model(env):
    """Недоступный MLflow при опросе не выбивает уже загруженную модель."""
    version = await asyncio.to_thread(_publish, env)
    w = ModelWatcher(env, MODEL, poll_interval_seconds=0)
    await w.start()
    try:
        assert w.version == version
        calls = 0

        def down():
            nonlocal calls
            calls += 1
            raise ConnectionError("mlflow is down")

        w._fetch_production_version = down  # type: ignore[method-assign]
        await _until(lambda: calls >= 2)  # опрос пережил сбой и повторился
        assert w.version == version and w.loaded
    finally:
        await w.stop()
