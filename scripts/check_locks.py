#!/usr/bin/env python3
"""Сверяет lock-файлы сервисов с их pyproject.toml.

Образ сервиса ставит requirements.lock, тесты в CI — requirements-dev.lock.
Если pyproject.toml поправили, а lock-файлы нет (так делает и Dependabot),
сборка образа упадёт, но только после слияния. Эта проверка говорит раньше:

* каждая зависимость из pyproject.toml есть в lock-файле, и её версия подходит;
* тесты идут на тех же версиях, что стоят в образе.

Полноту дерева проверяет `pip check` при сборке образа.

    pip install packaging && python scripts/check_locks.py
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

SERVICES = Path(__file__).resolve().parents[1] / "services"
# etl ставится поверх образа Airflow и закреплён его constraints-файлом.
WITHOUT_LOCK = {"etl"}


def pins(lock: Path) -> dict[str, str]:
    found = re.findall(r"^([A-Za-z0-9._-]+)==([^\s;]+)", lock.read_text(encoding="utf-8"), re.M)
    return {canonicalize_name(name): version for name, version in found}


def unmet(requirements: list[str], pinned: dict[str, str]) -> list[str]:
    problems = []
    for requirement in map(Requirement, requirements):
        version = pinned.get(canonicalize_name(requirement.name))
        if version is None:
            problems.append(f"нет {requirement.name}")
        elif not requirement.specifier.contains(version, prereleases=True):
            problems.append(f"{requirement.name}=={version}, а нужно {requirement.specifier}")
    return problems


def check(service: Path) -> list[str]:
    image, dev = service / "requirements.lock", service / "requirements-dev.lock"
    missing = [f"нет файла {lock.name}" for lock in (image, dev) if not lock.exists()]
    if missing:
        return missing
    project = tomllib.loads((service / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    in_image, in_dev = pins(image), pins(dev)
    return [
        *(f"{image.name}: {p}" for p in unmet(project["dependencies"], in_image)),
        *(f"{dev.name}: {p}" for p in unmet(project["optional-dependencies"]["dev"], in_dev)),
        *(
            f"{dev.name}: {name}=={in_dev.get(name)}, а в образе {version}"
            for name, version in in_image.items()
            if in_dev.get(name) != version
        ),
    ]


def main() -> int:
    failed = False
    for pyproject in sorted(SERVICES.glob("*/pyproject.toml")):
        service = pyproject.parent
        if service.name in WITHOUT_LOCK:
            continue
        problems = check(service)
        failed |= bool(problems)
        print(f"{service.name}: {'не сходится' if problems else 'ok'}")
        for problem in problems:
            print(f"  {problem}")
    if failed:
        print("Перегенерируйте lock-файлы: команды — в pyproject.toml сервиса.")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
