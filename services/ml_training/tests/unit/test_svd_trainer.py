"""SVD++ (ALS): матрица уверенности и артефакты рана, которые читает rec_api."""

from __future__ import annotations

import faiss
import mlflow
import numpy as np
import pandas as pd
import pytest
from app.svd_trainer import SVDPPTrainer
from mlflow.tracking import MlflowClient


def _rfm(n: int = 30) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    return pd.DataFrame(
        {
            "user_id": [f"u{i}" for i in range(n)],
            "freq_5411": rng.integers(0, 5, n),
            "amt_5411": rng.integers(0, 3000, n),
            "freq_5812": rng.integers(0, 5, n),
            "amt_5812": rng.integers(0, 3000, n),
            "freq_5541": rng.integers(0, 5, n),  # amt_5541 нет — не берётся
        }
    )


def test_matrix_is_freq_times_log_amount():
    df = pd.DataFrame(
        {
            "user_id": ["a", "b"],
            "freq_5411": [2, 0],
            "amt_5411": [99, 500],
            "freq_5812": [None, 1],
            "amt_5812": [10, 0],
        }
    )
    matrix, users, codes = SVDPPTrainer.build_matrix(df)
    assert (users, codes) == (["a", "b"], ["5411", "5812"])
    # нет покупок (freq 0/NaN) или нулевая сумма — пустая ячейка
    assert matrix.toarray() == pytest.approx(np.array([[2 * np.log(100), 0], [0, 0]]))


def test_matrix_needs_users_and_feature_columns():
    with pytest.raises(ValueError, match="empty"):
        SVDPPTrainer.build_matrix(pd.DataFrame())
    with pytest.raises(ValueError, match="no freq_/amt_"):
        SVDPPTrainer.build_matrix(pd.DataFrame({"user_id": ["a"], "freq_5411": [1]}))


def test_train_logs_consistent_artifacts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # артефакты без сервера MLflow пишет в ./mlruns
    uri = f"sqlite:///{tmp_path}/mlflow.db"
    run_id = SVDPPTrainer(factors=4, iterations=2, mlflow_tracking_uri=uri).train(_rfm())

    client = MlflowClient(uri)
    run = client.get_run(run_id)
    assert run.info.status == "FINISHED"  # rec_api берёт только такие
    assert run.data.params["factors"] == "4"
    emb = mlflow.artifacts.download_artifacts(
        run_id=run_id, artifact_path="embeddings", tracking_uri=uri, dst_path=str(tmp_path / "a")
    )
    idx = mlflow.artifacts.download_artifacts(
        run_id=run_id, artifact_path="index", tracking_uri=uri, dst_path=str(tmp_path / "b")
    )
    users = np.load(f"{emb}/user_embeddings.npy")
    items = np.load(f"{emb}/item_embeddings.npy")
    ids = open(f"{emb}/user_ids.txt", encoding="utf-8").read().split("\n")
    codes = open(f"{emb}/item_codes.txt", encoding="utf-8").read().split("\n")
    index = faiss.read_index(f"{idx}/items.index")
    assert users.shape == (30, 4) and len(ids) == 30
    assert items.shape == (2, 4) and codes == ["5411", "5812"]
    assert (index.ntotal, index.d) == (2, 4)
    # Индекс — косинусная близость: ближайший к категории — она сама.
    query = items.copy()
    faiss.normalize_L2(query)
    assert index.search(query, 1)[1].ravel().tolist() == [0, 1]
