"""Integration: HTTP-сервисы держат простаивающее соединение дольше своих клиентов.

Иначе сервер закрывает его в ту же секунду, когда клиент шлёт по нему запрос:
httpx отвечает RemoteProtocolError, а клиент банка получает 502. Проверка — без
контейнеров, по командам запуска в Dockerfile.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

SERVICES = Path(__file__).resolve().parents[2] / "services"
# Дольше всех держит соединение Traefik (90 с); nginx — 60 с, httpx — 5 с.
LONGEST_CLIENT_SECONDS = 90


def _uvicorn_commands() -> dict[str, list[str]]:
    commands = {}
    for dockerfile in sorted(SERVICES.glob("*/Dockerfile")):
        text = dockerfile.read_text(encoding="utf-8").replace("\\\n", " ")
        cmd = re.findall(r"^CMD\s+(\[.*\])\s*$", text, re.M)
        if cmd and json.loads(cmd[-1])[0] == "uvicorn":
            commands[dockerfile.parent.name] = json.loads(cmd[-1])
    return commands


def test_every_api_is_covered():
    assert {"campaign_manager", "mobile_api", "recommendation_api"} <= set(_uvicorn_commands())


@pytest.mark.parametrize("service, command", _uvicorn_commands().items())
def test_server_outlives_idle_connections_of_its_clients(service, command):
    assert "--timeout-keep-alive" in command, f"{service}: по умолчанию uvicorn держит 5 с"
    seconds = int(command[command.index("--timeout-keep-alive") + 1])
    assert seconds > LONGEST_CLIENT_SECONDS
