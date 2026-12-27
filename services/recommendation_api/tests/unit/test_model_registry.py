"""B41: реестр моделей rec_api.

* порядок признаков — из модели (fingerprint — запасной, ни того ни
  другого — версия не грузится);
* holdout — предшественник текущей Production, а не «новейшая Archived»
  (после отката это откаченная версия);
* генератор кандидатов — только FINISHED-раны, с обновлением.
"""

from __future__ import annotations

import asyncio
import importlib
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import faiss
import numpy as np
import pandas as pd
import pytest
from app.candidate_gen import (
    NOT_OFFERED_MCC,
    OFFERED_MCC,
    CandidateGenerator,
    latest_finished_run_id,
)
from app.model_registry import LoadedModel, ModelWatcher, model_feature_names


# ---------------------------------------------------------------------------
# feature columns
# ---------------------------------------------------------------------------
def _lgbm(columns, width: int = 2):
    from lightgbm import LGBMClassifier

    rng = np.random.default_rng(0)
    X = rng.random((60, len(columns) if columns else width))
    y = (X[:, 0] > 0.5).astype(int)
    if not columns:  # массив без имён → Booster с Column_0… (как модель из numpy)
        import lightgbm as lgb

        return lgb.train(
            {"objective": "binary", "verbose": -1}, lgb.Dataset(X, y), num_boost_round=3
        )
    model = LGBMClassifier(n_estimators=3, verbose=-1)
    model.fit(pd.DataFrame(X, columns=columns), y)
    return model


def _watcher(fingerprint: list[str] | None) -> ModelWatcher:
    w = ModelWatcher("uri", "m")
    w._fingerprint_columns = lambda version: list(fingerprint or [])  # type: ignore[method-assign]
    return w


VERSION = SimpleNamespace(version="3", run_id="r3")


def test_model_feature_names_from_lightgbm():
    assert model_feature_names(_lgbm(["recency_days", "mcc_code_int"])) == [
        "recency_days",
        "mcc_code_int",
    ]


def test_columns_come_from_the_model_even_without_fingerprint():
    """Раньше без training_fingerprint.json брались ключи признаков клиента
    в случайном порядке — shape error на каждом запросе."""
    model = _lgbm(["recency_days", "frequency_total", "mcc_code_int"])
    assert _watcher(None)._feature_columns(model, VERSION) == [
        "recency_days",
        "frequency_total",
        "mcc_code_int",
    ]


def test_score_is_the_acceptance_probability_in_one_thread(monkeypatch):
    """Настоящая модель: оценка — та же вероятность, что у predict_proba, а
    n_jobs=-1 обучения (поток на ядро машины) не действует."""
    columns = ["recency_days", "mcc_code_int"]
    trained = _lgbm(columns).set_params(n_jobs=-1)
    # Сам модуль: `mlflow.lightgbm` до импорта — ленивая заглушка.
    flavor = importlib.import_module("mlflow.lightgbm")
    monkeypatch.setattr(flavor, "load_model", lambda uri: trained)
    loaded = _watcher(None)._load_version(VERSION)

    X = np.random.default_rng(1).random((20, 2)).astype(np.float32)
    expected = trained.predict_proba(pd.DataFrame(X, columns=columns))[:, 1]
    threads: list[int] = []
    predict = type(trained.booster_).predict

    def spy(self, *args, **kwargs):
        threads.append(kwargs.get("num_threads"))
        return predict(self, *args, **kwargs)

    monkeypatch.setattr(type(trained.booster_), "predict", spy)
    np.testing.assert_allclose(loaded.score(X), expected, rtol=1e-12)
    assert threads == [1]
    # SHAP принимает тот же массив.
    assert np.asarray(loaded.explainer.shap_values(X)).shape[-2:] == (20, 2)


def test_model_order_wins_over_a_differing_fingerprint():
    model = _lgbm(["b", "a", "mcc_code_int"])
    assert _watcher(["a", "b", "mcc_code_int"])._feature_columns(model, VERSION) == [
        "b",
        "a",
        "mcc_code_int",
    ]


def test_unnamed_model_uses_fingerprint_of_the_same_width():
    model = _lgbm(None)  # Column_0, Column_1
    assert model_feature_names(model) == ["Column_0", "Column_1"]
    assert _watcher(["x", "y"])._feature_columns(model, VERSION) == ["x", "y"]
    assert _watcher(["x", "y"])._feature_columns(_lgbm_like(2), VERSION) == ["x", "y"]
    with pytest.raises(RuntimeError, match="feature columns unknown"):
        _watcher(["x", "y", "z"])._feature_columns(model, VERSION)
    with pytest.raises(RuntimeError, match="feature columns unknown"):
        _watcher(None)._feature_columns(model, VERSION)


def _lgbm_like(width: int):
    return SimpleNamespace(feature_name_=[f"Column_{i}" for i in range(width)])


# ---------------------------------------------------------------------------
# holdout predecessor
# ---------------------------------------------------------------------------
@dataclass
class V:
    version: str
    current_stage: str
    tags: dict = field(default_factory=dict)
    run_id: str = ""


class FakeClient:
    def __init__(self, versions: list[V]) -> None:
        self.versions = {v.version: v for v in versions}

    def get_model_version(self, name, version):
        return self.versions[str(version)]

    def search_model_versions(self, flt):
        return list(self.versions.values())


def _holdout_of(versions: list[V], prod_version: str):
    w = ModelWatcher("uri", "m", holdout_enabled=True)
    w._client = lambda: FakeClient(versions)  # type: ignore[method-assign]
    prod = next(v for v in versions if v.version == prod_version)
    found = w._fetch_holdout_version(prod)
    return None if found is None else found.version


def test_holdout_is_the_version_production_replaced():
    versions = [
        V("1", "Archived"),
        V("2", "Archived"),
        V("3", "Production", {"previous_production_version": "1"}),
    ]
    assert _holdout_of(versions, "3") == "1"  # по тегу, не «новейшая» v2


def test_without_tag_the_newest_older_archived_version():
    versions = [V("1", "Archived"), V("2", "Archived"), V("3", "Production")]
    assert _holdout_of(versions, "3") == "2"


def test_after_rollback_the_rolled_back_version_is_never_holdout():
    """v3 откатили к v2: «новейшая Archived» — v3 (плохая). Холдаут — v1."""
    versions = [
        V("1", "Archived"),
        V("2", "Production", {"previous_production_version": "1"}),
        V("3", "Archived", {"previous_production_version": "2"}),
    ]
    assert _holdout_of(versions, "2") == "1"
    versions[0].current_stage = "None"  # предшественника нет
    versions[1].tags = {}
    assert _holdout_of(versions, "2") is None


def test_holdout_model_is_cleared_when_there_is_no_predecessor():
    w = ModelWatcher("uri", "m", holdout_enabled=True)
    w._holdout_model = LoadedModel(model=None, explainer=None, version="3", feature_columns=["a"])
    w._fetch_holdout_version = lambda prod: None  # type: ignore[method-assign]
    asyncio.run(w._refresh_holdout(SimpleNamespace(version="2")))
    assert w._holdout_model is None


# ---------------------------------------------------------------------------
# candidate generator
# ---------------------------------------------------------------------------
def _write_artifacts(root: Path, users: list[str], items: list[str], dim: int = 4) -> None:
    rng = np.random.default_rng(len(users))
    (root / "embeddings").mkdir(parents=True)
    (root / "index").mkdir()
    np.save(root / "embeddings" / "user_embeddings.npy", rng.random((len(users), dim)))
    item_emb = rng.random((len(items), dim)).astype(np.float32)
    np.save(root / "embeddings" / "item_embeddings.npy", item_emb)
    (root / "embeddings" / "user_ids.txt").write_text("\n".join(users))
    (root / "embeddings" / "item_codes.txt").write_text("\n".join(items))
    index = faiss.IndexFlatIP(dim)
    index.add(item_emb)
    faiss.write_index(index, str(root / "index" / "items.index"))


class FakeMlflow:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.finished: list[str] = []
        self.searches: list[dict] = []
        self.broken: set[str] = set()

    def get_experiment_by_name(self, name):
        return SimpleNamespace(experiment_id="7")

    def search_runs(self, ids, filter_string="", order_by=None, max_results=1):
        self.searches.append({"filter": filter_string, "order_by": order_by})
        return [SimpleNamespace(info=SimpleNamespace(run_id=r)) for r in reversed(self.finished)][
            :max_results
        ]

    def download_artifacts(self, run_id, path, dst):
        root = Path(dst) / run_id
        if run_id in self.broken:
            root.mkdir()
            return str(root)  # артефактов нет
        users = ["u1", "u2"] if run_id == "run-1" else ["u1", "u2", "u3"]
        _write_artifacts(root, users, ["5411", "5812", "5541"])
        return str(root)


def test_only_finished_runs_are_considered(tmp_path):
    mc = FakeMlflow(tmp_path)
    mc.finished = ["run-1"]
    assert latest_finished_run_id(mc, "cashback_retrieval") == "run-1"
    assert mc.searches[0]["filter"] == "attributes.status = 'FINISHED'"


def test_refresh_picks_up_a_new_run_and_keeps_the_old_one_on_failure(tmp_path):
    mc = FakeMlflow(tmp_path)
    gen = CandidateGenerator()
    mc.finished = ["run-1"]
    assert asyncio.run(gen.refresh(mc, "exp")) is True
    assert (gen.run_id, gen.n_users) == ("run-1", 2)
    assert asyncio.run(gen.refresh(mc, "exp")) is False  # тот же ран

    mc.finished.append("run-2")
    assert asyncio.run(gen.refresh(mc, "exp")) is True
    assert (gen.run_id, gen.n_users) == ("run-2", 3)

    mc.finished.append("run-3")
    mc.broken.add("run-3")
    assert asyncio.run(gen.refresh(mc, "exp")) is False
    assert (gen.run_id, gen.n_users) == ("run-2", 3)  # прежний индекс
    assert gen.retrieve("u3", k=2)


def test_alcohol_tobacco_and_gambling_are_never_candidates(tmp_path):
    """Даже если модель ставит их выше всех; их места занимают следующие."""
    items = ["5921", "5411", "7995", "5812", "5993", "5541", "5732", "5311"]
    _write_artifacts(tmp_path, ["u1"], items)
    gen = CandidateGenerator()
    gen._load_from_dir(tmp_path)
    offered = {"5411", "5812", "5541", "5732", "5311"}
    assert set(gen.retrieve("u1", k=len(offered))) == offered
    for k in range(1, len(offered)):
        found = gen.retrieve("u1", k=k)
        assert len(found) == k and set(found) <= offered
    assert not set(NOT_OFFERED_MCC) & set(gen.popular())


def test_popular_categories_follow_the_number_of_buyers():
    """Меняется только порядок: набор категорий — те, что умеем предлагать."""
    gen = CandidateGenerator()
    default = gen.popular()
    assert default == list(OFFERED_MCC)

    bought = {"7011": 900, "5411": 800, "5942": 800, "6011": 5000, "5921": 5000}
    assert gen.set_buyers(bought) is True
    ranked = gen.popular()
    # Поровну — по порядку из кода; банкоматов (6011) нет в справочнике, алкоголь (5921) — никому.
    assert ranked[:3] == ["7011", "5411", "5942"]
    assert ranked[3:] == [m for m in default if m not in ("7011", "5411", "5942")]
    assert gen.set_buyers(bought) is False  # то же самое — не изменение

    assert gen.set_buyers({}) is True  # ETL ещё не считал
    assert gen.popular() == default


def test_a_new_customer_is_a_candidate_for_every_category(tmp_path):
    """О клиенте ничего не известно — отсекать категории не по чему: предел ``k`` спрятал бы
    от всех новых клиентов кампании в остальных."""
    gen = CandidateGenerator()
    assert len(OFFERED_MCC) == 47
    assert gen.retrieve("new", k=20) == list(OFFERED_MCC)  # модели отбора ещё нет

    _write_artifacts(tmp_path, ["u1"], list(OFFERED_MCC))
    gen._load_from_dir(tmp_path)
    assert gen.retrieve("new", k=20) == list(OFFERED_MCC)  # есть, но без этого клиента
    assert len(gen.retrieve("u1", k=20)) == 20  # известному — ближайшие


async def test_unread_popularity_keeps_the_order():
    class NoTable:
        def connect(self):
            raise ConnectionRefusedError(111, "postgres is down")

    gen = CandidateGenerator()
    gen.set_buyers({"7011": 1})
    assert await gen.refresh_popular(NoTable()) is False
    assert gen.popular(k=1) == ["7011"]
