"""CandidateGenerator — FAISS-backed retrieval over the SVD++ artifacts.

Loads ``user_embeddings.npy``, ``item_embeddings.npy``, ``user_ids.txt``,
``item_codes.txt`` and ``items.index`` from the latest *finished* SVD++
MLflow run at startup and then on every poll (B41: before, the latest run
of any status, once — a running or failed training was picked, and a new
one was never seen without a restart).  At inference time, ``retrieve(user_id, k)``
returns the top-``k`` MCC codes whose item-embedding has the highest
inner product with the user's user-embedding.

A safe fall-back returns the ``POPULAR_FALLBACK`` MCC list for users not
seen during SVD++ training, ordered by how many of the bank's customers buy in
each category (``category_popularity``, counted by the nightly ETL).
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import faiss
import numpy as np
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

log = logging.getLogger(__name__)


# Alcohol, tobacco, gambling: never recommended to anyone, even when the model
# ranks them high. The same list is in mobile_api and campaign_manager
# (test_reference_mcc_vocabulary there compares the three).
NOT_OFFERED_MCC: tuple[str, ...] = ("5921", "5993", "7995")

_BUYERS_SQL = text("SELECT mcc_code, buyers FROM category_popularity")

# What cold-start users are offered. The order is only a default: it holds until
# the nightly ETL has counted the buyers, and between categories with as many.
# It overlaps with the explicit weights in the TX simulator.
POPULAR_FALLBACK: tuple[str, ...] = (
    "5411",
    "5812",
    "5541",
    "5912",
    "5732",
    "5311",
    "5814",
    "5651",
    "5942",
    "4111",
    "4121",
    "5462",
    "5499",
    "7011",
    "7832",
    "5611",
    "5641",
    "5722",
    "5712",
)


class CandidateGenerator:
    """Retrieves top-k candidate MCCs for a user."""

    def __init__(self, popular: tuple[str, ...] = POPULAR_FALLBACK) -> None:
        self._user_emb: np.ndarray | None = None
        self._item_emb: np.ndarray | None = None
        self._index: faiss.Index | None = None
        self._user_to_idx: dict[str, int] = {}
        self._items: list[str] = []
        self._offerable: tuple[str, ...] = popular
        self._popular: tuple[str, ...] = popular
        self._loaded: bool = False
        self._run_id: str | None = None

    # ------------------------------------------------------------------
    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def run_id(self) -> str | None:
        return self._run_id

    @property
    def n_users(self) -> int:
        return len(self._user_to_idx)

    @property
    def n_items(self) -> int:
        return len(self._items)

    # ------------------------------------------------------------------
    @staticmethod
    def _read_dir(root: Path) -> dict[str, Any]:
        user_emb = np.load(root / "embeddings" / "user_embeddings.npy")
        item_emb = np.load(root / "embeddings" / "item_embeddings.npy")
        users = (
            (root / "embeddings" / "user_ids.txt").read_text(encoding="utf-8").strip().splitlines()
        )
        items = (
            (root / "embeddings" / "item_codes.txt")
            .read_text(encoding="utf-8")
            .strip()
            .splitlines()
        )
        index = faiss.read_index(str(root / "index" / "items.index"))
        if len(users) != user_emb.shape[0] or len(items) != index.ntotal:
            raise ValueError(
                f"inconsistent SVD++ artefacts: {len(users)} user ids vs "
                f"{user_emb.shape[0]} embeddings, {len(items)} items vs "
                f"{index.ntotal} indexed"
            )
        return {
            "user_emb": user_emb.astype(np.float32, copy=False),
            "item_emb": item_emb.astype(np.float32, copy=False),
            "index": index,
            "user_to_idx": {u: i for i, u in enumerate(users)},
            "items": items,
        }

    def _swap(self, parts: dict[str, Any], run_id: str | None) -> None:
        """Replace every piece at once (no await in between)."""
        user_emb: np.ndarray = parts["user_emb"]
        self._user_emb = user_emb
        self._item_emb = parts["item_emb"]
        self._index = parts["index"]
        self._user_to_idx = parts["user_to_idx"]
        self._items = parts["items"]
        self._run_id = run_id
        self._loaded = True
        log.info(
            "candidate_gen_loaded users=%d items=%d dim=%d",
            len(self._user_to_idx),
            len(self._items),
            user_emb.shape[1],
        )

    def _load_from_dir(self, root: Path) -> None:
        self._swap(self._read_dir(root), self._run_id)

    async def load_from_mlflow(
        self,
        mlflow_client: Any,
        run_id: str,
    ) -> None:
        """Download the SVD++ artefacts of ``run_id`` off the event loop and
        swap them in; on any error the current index stays."""

        def _download_and_read() -> dict[str, Any]:
            with tempfile.TemporaryDirectory() as tmp:
                local = Path(mlflow_client.download_artifacts(run_id, "", tmp))
                return self._read_dir(local)

        parts = await asyncio.to_thread(_download_and_read)
        self._swap(parts, run_id)

    async def refresh(self, mlflow_client: Any, experiment: str) -> bool:
        """Load the latest finished run if it is not the current one.

        Returns ``True`` if a new index was swapped in. Errors are logged;
        the current index (or the popular fallback) stays."""
        try:
            run_id = await asyncio.to_thread(latest_finished_run_id, mlflow_client, experiment)
            if run_id is None or run_id == self._run_id:
                return False
            await self.load_from_mlflow(mlflow_client, run_id)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("candidate_gen_refresh_failed: %s", exc)
            return False

    # ------------------------------------------------------------------
    def set_buyers(self, buyers: Mapping[str, int]) -> bool:
        """Order the popular list by the number of buyers; True if it changed.

        Only the order: a category bought by everyone but unknown to the
        campaign directory must not push out one that can be offered."""
        ranked = tuple(sorted(self._offerable, key=lambda mcc: -buyers.get(mcc, 0)))
        changed = ranked != self._popular
        self._popular = ranked
        return changed

    async def refresh_popular(self, db_engine: AsyncEngine) -> bool:
        """Read the counts of the last nightly ETL; on any error keep the order."""
        try:
            async with db_engine.connect() as conn:
                rows = (await conn.execute(_BUYERS_SQL)).all()
        except Exception as exc:  # noqa: BLE001
            log.warning("popular_categories_refresh_failed: %s", exc)
            return False
        changed = self.set_buyers({row.mcc_code: row.buyers for row in rows})
        if changed:
            log.info("popular_categories_updated top=%s", ",".join(self._popular[:5]))
        return changed

    def popular(self, k: int = 20) -> list[str]:
        """Popular MCCs, most popular first — the cold-start list (B30)."""
        return list(self._popular[:k])

    def retrieve(self, user_id: str, k: int = 20) -> list[str]:
        """Return the top-``k`` candidate MCC codes for ``user_id``,
        without ``NOT_OFFERED_MCC``.

        Cold-start path: returns the configured popular fallback.
        """
        if not self._loaded or self._index is None or self._user_emb is None:
            return list(self._popular[:k])

        idx = self._user_to_idx.get(str(user_id))
        if idx is None:
            return list(self._popular[:k])

        vec = self._user_emb[idx : idx + 1].copy()
        # Normalise to match the FAISS index that uses inner-product search.
        faiss.normalize_L2(vec)
        n = min(k + len(NOT_OFFERED_MCC), self._index.ntotal)
        _scores, ids = self._index.search(vec, n)
        found = [self._items[i] for i in ids[0] if 0 <= i < len(self._items)]
        return [mcc for mcc in found if mcc not in NOT_OFFERED_MCC][:k]


def latest_finished_run_id(mlflow_client: Any, experiment: str) -> str | None:
    """Newest FINISHED run of ``experiment`` (B41: not RUNNING/FAILED)."""
    exp = mlflow_client.get_experiment_by_name(experiment)
    if exp is None:
        return None
    runs = mlflow_client.search_runs(
        [exp.experiment_id],
        filter_string="attributes.status = 'FINISHED'",
        order_by=["attributes.start_time DESC"],
        max_results=1,
    )
    return runs[0].info.run_id if runs else None


async def watch(
    refresh: Callable[[], Awaitable[Any]], *, interval: float, stop: asyncio.Event
) -> None:
    """Call ``refresh`` every ``interval`` seconds until ``stop`` is set."""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        await refresh()
