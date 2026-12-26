"""promote_if_better — chapter 3.1, listing 3.8.

Decides whether to transition a freshly trained run to the
``Production`` stage of the MLflow Model Registry, based on the AUC
delta and a feature-level PSI ceiling.

B44 — fail-closed:

* a registry error is raised, never read as «no Production model yet»
  (that read used to promote with ``archive_existing_versions=False`` and
  leave two Production versions);
* a gate that cannot be evaluated (no metric, no feature quantiles of the
  candidate or of Production) refuses the promotion;
* every promotion archives the other Production versions and is then
  verified: exactly the candidate must be in Production. If the
  transition fails or the check does not hold, the previous Production
  version is restored and the error is raised. Rollback happens only
  here — after a promotion attempt — never because some earlier step
  (export, training) failed.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import mlflow
import structlog
from mlflow.tracking import MlflowClient

from app.metrics_push import push_ml_metrics
from app.psi import compute_psi_per_feature_from_quantiles

log = structlog.get_logger("ml.promote")


MODEL_NAME: str = "cashback_lgbm_ranker"
AUC_DELTA_MIN: float = 0.005
# Absolute floor: a candidate no better than random is never promoted, not
# even as the first Production model. 0.5 by default — the demo data's
# Bayes-optimal AUC is ≈0.79 (labels depend on the segment and the
# category), and a few hundred answers give ≈0.65; a real deployment raises it
# with ML_MIN_CV_AUC.
MIN_CV_AUC: float = 0.5
PSI_THRESHOLD: float = 0.2
PRODUCTION_STAGE: str = "Production"
ARCHIVED_STAGE: str = "Archived"
METRIC_KEY: str = "cv_roc_auc"
QUANTILES_ARTIFACT: str = "feature_quantiles.json"
# Version tag: which version was Production when this one was promoted —
# the rollback target (the «latest Archived» version is not always it).
PREVIOUS_TAG: str = "previous_production_version"


class PromotionError(RuntimeError):
    """The transition failed or left the registry inconsistent; the
    previous Production version has been restored (if there was one)."""


@dataclass(frozen=True)
class PromotionDecision:
    promoted: bool
    reason: str
    version: str | None = None
    previous_version: str | None = None
    max_psi: float | None = None


# ---------------------------------------------------------------------------
def _client(tracking_uri: str | None) -> MlflowClient:
    if tracking_uri:
        mlflow.set_tracking_uri(tracking_uri)
    return MlflowClient()


def _versions(client: MlflowClient, model_name: str) -> list[Any]:
    return list(client.search_model_versions(f"name='{model_name}'"))


def _find_version_for_run(
    client: MlflowClient,
    run_id: str,
    model_name: str = MODEL_NAME,
) -> Optional[Any]:
    """The version of *this* model registered from ``run_id`` (a version of
    another model must never be transitioned under ``model_name``)."""
    for v in client.search_model_versions(f"run_id='{run_id}'"):
        if v.name == model_name:
            return v
    return None


def _production_versions(client: MlflowClient, model_name: str) -> list[Any]:
    """Every version in Production, newest first. Registry errors propagate.

    ``get_latest_versions`` returns one version per stage, so it cannot see
    a second Production version — hence the search."""
    prod = [
        v
        for v in _versions(client, model_name)
        if getattr(v, "current_stage", None) == PRODUCTION_STAGE
    ]
    return sorted(prod, key=lambda v: int(v.version), reverse=True)


def _load_quantiles(client: MlflowClient, run_id: str) -> Optional[dict]:
    """feature_quantiles.json (фаза 18) — перцентильные сводки признаков."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            local = client.download_artifacts(run_id, QUANTILES_ARTIFACT, tmp)
            return json.loads(Path(local).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        log.warning("quantiles_fetch_failed", run_id=run_id, error=str(exc))
        return None


def _refuse(reason: str, *, max_psi: float | None = None, **ctx: Any) -> PromotionDecision:
    log.info("promotion_refused", reason=reason, max_psi=max_psi, **ctx)
    push_ml_metrics(max_psi=max_psi, promoted=False)
    return PromotionDecision(promoted=False, reason=reason, max_psi=max_psi)


# ---------------------------------------------------------------------------
def evaluate_and_promote(
    new_run_id: str,
    *,
    tracking_uri: str | None = None,
    model_name: str = MODEL_NAME,
    auc_delta_min: float = AUC_DELTA_MIN,
    min_auc: float = MIN_CV_AUC,
    psi_threshold: float = PSI_THRESHOLD,
) -> PromotionDecision:
    """Promote ``new_run_id`` to Production iff:

      1. its ``cv_roc_auc`` is at least ``min_auc``;
      2. with a Production model: it beats Production's ``cv_roc_auc`` by at
         least ``auc_delta_min``, AND no feature has PSI > ``psi_threshold``
         against Production's feature quantiles.

    Raises on registry errors and on a failed (rolled back) transition.
    """
    client = _client(tracking_uri)
    new_auc = client.get_run(new_run_id).data.metrics.get(METRIC_KEY)
    if new_auc is None:
        return _refuse("missing_metric", run_id=new_run_id)
    if new_auc < min_auc:
        return _refuse("below_auc_floor", run_id=new_run_id, cv_roc_auc=new_auc, floor=min_auc)

    candidate = _find_version_for_run(client, new_run_id, model_name)
    if candidate is None:
        return _refuse("no_registered_version", run_id=new_run_id)

    new_q = _load_quantiles(client, new_run_id)
    if not new_q:
        return _refuse("candidate_quantiles_missing", run_id=new_run_id)

    prod_all = _production_versions(client, model_name)
    if len(prod_all) > 1:
        log.error("several_production_versions", versions=[v.version for v in prod_all])
    prod = prod_all[0] if prod_all else None

    max_psi: float | None = None
    if prod is not None:
        if str(prod.version) == str(candidate.version):
            return _refuse("already_production", version=candidate.version)
        prod_auc = client.get_run(prod.run_id).data.metrics.get(METRIC_KEY)
        prod_q = _load_quantiles(client, prod.run_id)
        if prod_auc is None or not prod_q:
            # Сравнить не с чем — не продвигаем (fail-closed); оператор
            # переводит версию вручную, если базовая модель устарела.
            return _refuse("production_baseline_incomplete", production_version=prod.version)

        # PSI считается до AUC-гейта: дрейф — сигнал и тогда, когда
        # кандидат не лучше (метрика ml_last_psi не устаревает).
        psi = compute_psi_per_feature_from_quantiles(prod_q, new_q)
        max_psi = max(psi.values()) if psi else 0.0
        worst = sorted(psi.items(), key=lambda kv: kv[1], reverse=True)[:5]
        delta = new_auc - prod_auc
        log.info(
            "promotion_gates",
            new=new_auc,
            prod=prod_auc,
            delta=delta,
            auc_delta_min=auc_delta_min,
            max_psi=max_psi,
            psi_threshold=psi_threshold,
            worst_features=worst,
        )
        if delta < auc_delta_min:
            return _refuse("auc_delta_too_small", max_psi=max_psi, delta=delta)
        if max_psi > psi_threshold:
            return _refuse("psi_above_threshold", max_psi=max_psi)

    _transition_verified(client, model_name, candidate, prod)
    log.info(
        "promoted",
        run_id=new_run_id,
        version=candidate.version,
        previous_version=getattr(prod, "version", None),
        cv_roc_auc=new_auc,
    )
    push_ml_metrics(max_psi=max_psi, promoted=True, model_version=str(candidate.version))
    return PromotionDecision(
        promoted=True,
        reason="promoted",
        version=str(candidate.version),
        previous_version=None if prod is None else str(prod.version),
        max_psi=max_psi,
    )


def _transition_verified(
    client: MlflowClient, model_name: str, candidate: Any, prod: Any | None
) -> None:
    """Candidate → Production (others archived), then check exactly it is
    there; otherwise restore ``prod`` and raise :class:`PromotionError`."""
    try:
        if prod is not None:
            client.set_model_version_tag(
                model_name, candidate.version, PREVIOUS_TAG, str(prod.version)
            )
        client.transition_model_version_stage(
            name=model_name,
            version=candidate.version,
            stage=PRODUCTION_STAGE,
            archive_existing_versions=True,
        )
        now = [str(v.version) for v in _production_versions(client, model_name)]
        if now != [str(candidate.version)]:
            raise PromotionError(
                f"after promotion Production is {now}, expected [{candidate.version}]"
            )
    except Exception as exc:
        log.error(
            "promotion_failed_restoring",
            version=candidate.version,
            previous_version=getattr(prod, "version", None),
            error=str(exc),
        )
        _restore(client, model_name, candidate, prod)
        if isinstance(exc, PromotionError):
            raise
        raise PromotionError(f"promotion of version {candidate.version} failed: {exc}") from exc


def _restore(client: MlflowClient, model_name: str, candidate: Any, prod: Any | None) -> None:
    """Previous version back to Production; the candidate out of it —
    explicitly, not via ``archive_existing_versions`` (that may be what
    failed)."""
    if prod is not None:
        client.transition_model_version_stage(
            name=model_name,
            version=prod.version,
            stage=PRODUCTION_STAGE,
            archive_existing_versions=False,
        )
    client.transition_model_version_stage(
        name=model_name,
        version=candidate.version,
        stage=ARCHIVED_STAGE,
        archive_existing_versions=False,
    )


def promote_if_better(new_run_id: str, **kwargs: Any) -> bool:
    """Back-compat wrapper: ``True`` iff the run was promoted."""
    return evaluate_and_promote(new_run_id, **kwargs).promoted


def rollback_to_previous(
    *,
    tracking_uri: str | None = None,
    model_name: str = MODEL_NAME,
) -> Optional[str]:
    """Return Production to the version that preceded the current one.

    The target is the current version's ``previous_production_version`` tag
    (set at promotion); without it — the newest Archived version."""
    client = _client(tracking_uri)
    prod = _production_versions(client, model_name)
    target: str | None = None
    if prod:
        target = (getattr(prod[0], "tags", None) or {}).get(PREVIOUS_TAG)
    if target is None:
        archived = sorted(
            (
                v
                for v in _versions(client, model_name)
                if getattr(v, "current_stage", None) == ARCHIVED_STAGE
            ),
            key=lambda v: int(v.version),
            reverse=True,
        )
        if not archived:
            log.warning("no_rollback_target", model=model_name)
            return None
        target = str(archived[0].version)
    client.transition_model_version_stage(
        name=model_name,
        version=target,
        stage=PRODUCTION_STAGE,
        archive_existing_versions=True,
    )
    log.info(
        "rolled_back",
        model=model_name,
        version=target,
        from_version=prod[0].version if prod else None,
    )
    push_ml_metrics(max_psi=None, promoted=False, model_version=target)
    return target
