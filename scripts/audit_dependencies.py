#!/usr/bin/env python3
"""Ищет известные уязвимости в закреплённых версиях пакетов.

Проверяет lock-файлы сервисов, зависимости миграций и тестов (pip-audit) и
frontend/package-lock.json (npm audit). Находит уязвимость, которой нет в
ACCEPTED, — завершается с кодом 1.

    pip install pip-audit && python scripts/audit_dependencies.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Уязвимости, с которыми живём: исправления нет, а нам они не грозят. Когда
# исправление выйдет, пакет нужно обновить, а строку убрать.
ACCEPTED = {
    "CVE-2026-92786": "lightgbm: порча памяти при разборе подложенного файла модели. "
    "Модели берутся только из своего реестра MLflow, куда пишет своё же обучение.",
    "CVE-2026-137940": "pillow: ImageMath падает на подложенном TIFF. Пакет пришёл с "
    "matplotlib, картинок извне сервисы не открывают.",
}
# Airflow 2 и его веб-интерфейс: здесь будут появляться новые, а исправляют их
# только в Airflow 3. Почти все — о правах одних пользователей интерфейса перед
# другими. У нас там один администратор, и из интернета интерфейс закрыт.
AIRFLOW_2 = {"apache-airflow", "apache-airflow-providers-fab", "flask", "flask-appbuilder"}


def python_files() -> list[Path]:
    # requirements-dev.lock — это requirements.lock и инструменты тестов.
    return [
        *sorted(ROOT.glob("services/*/requirements-dev.lock")),
        ROOT / "db_migrations/requirements.txt",
        ROOT / "db_migrations/tests/requirements.txt",
        ROOT / "tests/requirements-integration.txt",
    ]


def run_json(command: list[str], cwd: Path = ROOT) -> dict:
    """Обе программы при находках выходят с кодом 1, поэтому сбой — это не JSON."""
    done = subprocess.run(command, cwd=cwd, capture_output=True, text=True)
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise SystemExit(f"{' '.join(command)}\n{done.stdout}{done.stderr}") from None


def audit_python(path: Path) -> list[tuple[str, str, str]]:
    report = run_json(
        [sys.executable, "-m", "pip_audit", "-r", str(path)]
        + ["--no-deps", "--disable-pip", "--progress-spinner=off", "-f", "json"]
    )
    skipped = [p["name"] for p in report["dependencies"] if "skip_reason" in p]
    if skipped:
        raise SystemExit(f"{path}: pip-audit не проверил {', '.join(skipped)}")
    return [
        (
            next((i for i in [vuln["id"], *vuln["aliases"]] if i in ACCEPTED), vuln["id"]),
            f"{package['name']} {package['version']}",
            ", ".join(vuln["fix_versions"]) or "исправления нет",
        )
        for package in report["dependencies"]
        if not (path.parent.name == "etl" and package["name"] in AIRFLOW_2)
        for vuln in package["vulns"]
    ]


def audit_frontend() -> list[tuple[str, str, str]]:
    report = run_json(
        # У зеркала из frontend/.npmrc нет базы уязвимостей.
        ["npm", "audit", "--json", "--package-lock-only"]
        + ["--registry=https://registry.npmjs.org"],
        cwd=ROOT / "frontend",
    )
    if "vulnerabilities" not in report:
        raise SystemExit(f"npm audit: {report}")
    return [
        (advisory["url"].rsplit("/", 1)[-1], f"{name} {found['range']}", "npm audit fix")
        for name, found in report["vulnerabilities"].items()
        for advisory in found["via"]
        if isinstance(advisory, dict)
    ]


def main() -> int:
    files = python_files()
    with ThreadPoolExecutor(4) as pool:
        frontend = pool.submit(audit_frontend)
        found = dict(zip(files, pool.map(audit_python, files), strict=True))
        found[ROOT / "frontend/package-lock.json"] = frontend.result()

    met, failed = set(), False
    for path, findings in found.items():
        new = sorted({f for f in findings if f[0] not in ACCEPTED})
        met |= {f[0] for f in findings} & set(ACCEPTED)
        failed |= bool(new)
        print(f"{path.relative_to(ROOT)}: {'уязвимости' if new else 'ok'}")
        for advisory, package, fix in new:
            print(f"  {package}: {advisory} — {fix}")
    for advisory in sorted(met):
        print(f"принято {advisory}: {ACCEPTED[advisory]}")
    for advisory in sorted(set(ACCEPTED) - met):
        print(f"{advisory} больше не находится — уберите из ACCEPTED")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
