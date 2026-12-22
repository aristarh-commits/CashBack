"""B44: метрики batch-джоба добавляются в группу, а не заменяют её."""
from __future__ import annotations

from app import metrics_push


def _names(registry) -> set[str]:
    return {m.name for m in registry.collect()}


def test_push_uses_pushadd_so_absent_metrics_survive(monkeypatch):
    calls: list[tuple[str, str, set[str]]] = []
    monkeypatch.setattr(metrics_push, "pushadd_to_gateway",
                        lambda url, job, registry: calls.append((url, job, _names(registry))))
    monkeypatch.setattr(metrics_push, "push_to_gateway",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("PUT")),
                        raising=False)

    assert metrics_push.push_ml_metrics(max_psi=None, promoted=False,
                                        gateway_url="http://gw:9091")
    # Без PSI и версии модели — только вердикт; прежние ml_last_psi и
    # ml_production_model_version в Pushgateway не трогаются (POST).
    assert calls == [("http://gw:9091", "ml_training", {"ml_last_promotion_result"})]


def test_push_failure_does_not_raise(monkeypatch):
    def boom(*a, **k):
        raise OSError("gateway down")

    monkeypatch.setattr(metrics_push, "pushadd_to_gateway", boom)
    assert metrics_push.push_ml_metrics(max_psi=0.1, promoted=True,
                                        model_version="3") is False
