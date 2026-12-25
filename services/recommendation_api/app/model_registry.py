"""ModelWatcher — polls the MLflow registry for the @Production version
and atomically swaps the in-memory model + SHAP explainer.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from prometheus_client import Gauge
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

log = logging.getLogger(__name__)

# Тег версии, который ставит ml_training при промоушене (B44): какая версия
# была Production до неё — предшественник для holdout (B41).
PREVIOUS_TAG = "previous_production_version"

# По ней срабатывает алерт ProductionModelMissing.
MODEL_MISSING = Gauge(
    "ml_production_model_missing",
    "The registry has no Production version although a model has already served customers (1 - yes)",
)
_SERVED_SQL = text("SELECT EXISTS (SELECT 1 FROM recommendations WHERE model_version IS NOT NULL)")


@dataclass
class LoadedModel:
    model: Any  # lightgbm.LGBMClassifier
    explainer: Any  # shap.TreeExplainer
    version: str
    feature_columns: list[str]

    def score(self, X: Any) -> Any:
        """Вероятность принятия на каждую строку ``X`` (массив float32).

        Напрямую booster, а не ``predict_proba``: обёртка перепроверяет вход
        дольше, чем считает модель, а массив не принимает вовсе (её
        ``check_array`` не знает нашей версии scikit-learn). Один поток: в
        модели записан ``n_jobs=-1`` обучения — поток на ядро машины, а не на
        CPU пода; они выбирают лимит сразу, и под замирает до следующего
        периода (p95 — 79 мс вместо 3)."""
        return self.model.booster_.predict(X, num_threads=1)


def in_holdout(user_id: str, *, ratio: float, salt: str) -> bool:
    """Детерминированный сплит: одни и те же пользователи всегда в holdout.

    md5(salt|user_id) → [0,1); попадание в первые ``ratio`` — holdout.
    Та же механика, что в A/B-модуле campaign_manager.
    """
    if ratio <= 0.0:
        return False
    digest = hashlib.md5(f"{salt}|{user_id}".encode()).hexdigest()
    bucket = int(digest[:8], 16) / 0xFFFFFFFF
    return bucket < ratio


class ModelWatcher:
    """Background asyncio task that keeps the live model up-to-date.

    Держит ДВЕ модели: Production и предыдущую (Archived) для holdout-сплита
    (beyond-plan). ~holdout_ratio пользователей ранжируются предшественником.
    """

    PRODUCTION_STAGE: str = "Production"
    ARCHIVED_STAGE: str = "Archived"

    def __init__(
        self,
        mlflow_uri: str,
        model_name: str,
        *,
        poll_interval_seconds: int = 60,
        holdout_enabled: bool = False,
        holdout_ratio: float = 0.05,
        holdout_salt: str = "cashback-holdout-v1",
    ) -> None:
        self._uri = mlflow_uri
        self._name = model_name
        self._poll = poll_interval_seconds
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._loaded: LoadedModel | None = None
        self._registry_empty = False
        self._holdout_model: LoadedModel | None = None
        self._holdout_enabled = holdout_enabled
        self._holdout_ratio = holdout_ratio
        self._holdout_salt = holdout_salt

    # ------------------------------------------------------------------
    async def start(self) -> None:
        """Initial load + spawn the polling task."""
        try:
            await self._refresh()
        except Exception as exc:  # noqa: BLE001
            log.warning("initial_model_load_failed: %s", exc)
        self._task = asyncio.create_task(self._loop(), name="model-watcher")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    @property
    def loaded(self) -> bool:
        return self._loaded is not None

    @property
    def no_model_yet(self) -> bool:
        """Реестр ответил, что Production-версии нет: первый запуск системы.

        Модель учится на ответах клиентов, поэтому первые предложения выдаются
        без неё. Недоступный реестр и версия, которая не загрузилась, — другое:
        модель есть, и показывать вместо неё популярное нельзя."""
        return self._loaded is None and self._registry_empty

    @property
    def registry_empty(self) -> bool:
        """Последний ответ реестра — Production-версии нет."""
        return self._registry_empty

    @property
    def version(self) -> str | None:
        return None if self._loaded is None else self._loaded.version

    async def get(self) -> LoadedModel | None:
        async with self._lock:
            return self._loaded

    async def get_for_user(self, user_id: str) -> tuple[LoadedModel | None, str]:
        """Вернуть модель для пользователя + метку serving-группы.

        holdout-пользователь + загруженная Archived-модель → предшественник
        (group="holdout"); иначе Production (group="prod"). Нет holdout-модели
        → все на Production (грациозная деградация)."""
        async with self._lock:
            prod = self._loaded
            holdout = self._holdout_model
        if (
            self._holdout_enabled
            and holdout is not None
            and in_holdout(user_id, ratio=self._holdout_ratio, salt=self._holdout_salt)
        ):
            return holdout, "holdout"
        return prod, "prod"

    # ------------------------------------------------------------------
    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._poll)
                return  # stop requested
            except TimeoutError:
                pass
            try:
                await self._refresh()
            except Exception as exc:  # noqa: BLE001
                log.warning("model_refresh_failed: %s", exc)

    async def _refresh(self) -> None:
        latest = await asyncio.to_thread(self._fetch_production_version)
        self._registry_empty = latest is None
        if latest is not None and (
            self._loaded is None or str(latest.version) != self._loaded.version
        ):
            log.info("model_refresh starting load version=%s", latest.version)
            loaded = await asyncio.to_thread(self._load_version, latest)
            async with self._lock:
                self._loaded = loaded
            log.info("model_refresh done version=%s", loaded.version)

        # Holdout: предшественник текущей Production.
        if self._holdout_enabled and latest is not None:
            await self._refresh_holdout(latest)

    async def _refresh_holdout(self, production) -> None:
        prev = await asyncio.to_thread(self._fetch_holdout_version, production)
        if prev is None:
            # B41: предшественника нет (первая модель или откат) — holdout
            # выключается, а не остаётся на прежней модели: после отката
            # там была бы только что откаченная версия.
            if self._holdout_model is not None:
                log.info("holdout_model cleared (no predecessor of version %s)", production.version)
            async with self._lock:
                self._holdout_model = None
            return
        if self._holdout_model is not None and str(prev.version) == self._holdout_model.version:
            return
        try:
            loaded = await asyncio.to_thread(self._load_version, prev)
        except Exception as exc:  # noqa: BLE001 — нет предшественника → без holdout
            log.warning("holdout_model_load_failed: %s", exc)
            async with self._lock:
                self._holdout_model = None
            return
        async with self._lock:
            self._holdout_model = loaded
        log.info("holdout_model loaded version=%s", loaded.version)

    # ------------------------------------------------------------------
    def _client(self):
        import mlflow
        from mlflow.tracking import MlflowClient

        mlflow.set_tracking_uri(self._uri)
        return MlflowClient()

    def _fetch_production_version(self):
        from mlflow.exceptions import MlflowException

        client = self._client()
        try:
            versions = client.get_latest_versions(self._name, stages=[self.PRODUCTION_STAGE])
        except MlflowException as exc:
            # До первого обучения в реестре нет и самой модели.
            if exc.error_code == "RESOURCE_DOES_NOT_EXIST":
                return None
            raise
        return versions[0] if versions else None

    def _fetch_holdout_version(self, production):
        """Предшественник ``production`` — версия, которую она вытеснила.

        B41: раньше — «самая свежая Archived», а после отката это как раз
        откаченная (плохая) версия: holdout-клиенты получали её. Теперь —
        версия из тега ``previous_production_version`` (ставит промоушен),
        иначе — самая свежая Archived *старше* Production. Никогда не новее
        текущей Production."""
        client = self._client()
        prod_no = int(production.version)
        tagged = (getattr(production, "tags", None) or {}).get(PREVIOUS_TAG)
        if tagged is not None and int(tagged) < prod_no:
            try:
                v = client.get_model_version(self._name, str(tagged))
                if getattr(v, "current_stage", None) != self.PRODUCTION_STAGE:
                    return v
            except Exception as exc:  # noqa: BLE001
                log.warning("holdout_tagged_version_unavailable %s: %s", tagged, exc)
        older = [
            v
            for v in client.search_model_versions(f"name='{self._name}'")
            if getattr(v, "current_stage", None) == self.ARCHIVED_STAGE and int(v.version) < prod_no
        ]
        return max(older, key=lambda v: int(v.version)) if older else None

    def _load_version(self, version) -> LoadedModel:
        import mlflow.lightgbm
        import shap

        model_uri = f"models:/{self._name}/{version.version}"
        model = mlflow.lightgbm.load_model(model_uri)
        feature_columns = self._feature_columns(model, version)
        explainer = shap.TreeExplainer(model)
        return LoadedModel(
            model=model,
            explainer=explainer,
            version=str(version.version),
            feature_columns=feature_columns,
        )

    def _fingerprint_columns(self, version) -> list[str]:
        try:
            client = self._client()
            with tempfile.TemporaryDirectory() as tmp:
                local = client.download_artifacts(version.run_id, "training_fingerprint.json", tmp)
                import json

                payload = json.loads(Path(local).read_text(encoding="utf-8"))
                return list(payload.get("feature_columns", []))
        except Exception as exc:  # noqa: BLE001
            log.warning("fingerprint_unavailable: %s", exc)
            return []

    def _feature_columns(self, model, version) -> list[str]:
        """Порядок признаков — из самой модели (B41).

        Раньше — только из training_fingerprint.json, а без него — ключи
        признаков клиента «как попало»: shape error на каждом запросе.
        LightGBM хранит имена признаков; fingerprint — запасной источник
        (модель, обученная на массиве без имён: Column_0…). Ни того ни
        другого — версия не загружается (остаётся прежняя)."""
        names = list(model_feature_names(model))
        fingerprint = self._fingerprint_columns(version)
        if names and not all(n == f"Column_{i}" for i, n in enumerate(names)):
            if fingerprint and fingerprint != names:
                log.warning(
                    "fingerprint_differs_from_model version=%s; " "using the model's feature order",
                    version.version,
                )
            return names
        if fingerprint and (not names or len(fingerprint) == len(names)):
            return fingerprint
        raise RuntimeError(
            f"model version {version.version}: feature columns unknown "
            "(no names in the model, no usable training_fingerprint.json)"
        )


async def export_model_missing(watcher: ModelWatcher, db_engine: AsyncEngine) -> None:
    """Обновляет ``ml_production_model_missing``.

    Пустой реестр до первого обучения — обычное дело (``no_model_yet``), а после
    него — авария: новые копии сервиса молча перейдут на популярные категории.
    Различает их история показов в Postgres: она переживёт и потерю всей базы
    MLflow. Не прочиталась — остаётся прежнее значение."""
    missing = watcher.registry_empty
    if missing and not watcher.loaded:  # загруженная модель — сама доказательство
        try:
            async with db_engine.connect() as conn:
                missing = bool((await conn.execute(_SERVED_SQL)).scalar())
        except Exception as exc:  # noqa: BLE001
            log.warning("served_models_check_failed: %s", exc)
            return
    if missing:
        log.warning("production_model_missing serving_version=%s", watcher.version)
    MODEL_MISSING.set(missing)


def model_feature_names(model) -> list[str]:
    """Имена признаков LightGBM-модели (sklearn-обёртка или Booster)."""
    for attr in ("feature_name_", "feature_names_in_"):
        names = getattr(model, attr, None)
        if names is not None and len(names):
            return [str(n) for n in names]
    booster = getattr(model, "booster_", model)
    feature_name = getattr(booster, "feature_name", None)
    if callable(feature_name):
        try:
            return [str(n) for n in feature_name()]
        except Exception:  # noqa: BLE001
            return []
    return []
