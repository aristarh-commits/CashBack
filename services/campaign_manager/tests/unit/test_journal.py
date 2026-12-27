"""Журнал действий сотрудников: ни одного изменяющего маршрута без записи,
у каждого кода и поля есть слова."""

from __future__ import annotations

import inspect
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import app as campaign_manager
import pytest
from app import journal
from app.main import app
from app.models import StaffAction
from fastapi.routing import iter_route_contexts

from tests.unit.fakes import EMPLOYEE, FakeSession

SOURCES = "\n".join(
    path.read_text(encoding="utf-8")
    for path in Path(campaign_manager.__file__).parent.rglob("*.py")
)

# Маршруты, которые что-то меняют, но в журнал не пишут, — и почему.
NOT_RECORDED = {
    "/auth/refresh": "продление сеанса",
    "/auth/logout": "выход",
    "/auth/code/setup": "действует только после /auth/code/confirm",
    "/events/token": "разовый токен потока событий",
    "/experiments/{experiment_id}/assign/{user_id}": "вариант выбирает хеш, а не сотрудник",
}
# Чтения, которые записываются: личные данные и файл для банка.
RECORDED_READS = {"/customers/card", "/payouts/registers/{register_id}/file"}
RECORDS = re.compile(r"\b(?:journal\.record|_journal|_record|_decide)\(")


def test_every_action_of_an_employee_is_recorded():
    silent, reads = set(), set()
    for route in iter_route_contexts(app.routes):
        endpoint = getattr(route, "endpoint", None)
        methods = (getattr(route, "methods", None) or set()) - {"HEAD", "OPTIONS"}
        if endpoint is None or not endpoint.__module__.startswith("app."):
            continue
        records = bool(RECORDS.search(inspect.getsource(endpoint)))
        if methods == {"GET"}:
            reads |= {route.path} if records else set()
        elif not records:
            silent.add(route.path)
    assert silent == set(NOT_RECORDED)
    assert reads == RECORDED_READS


def test_every_code_has_words_and_a_group():
    kinds = [kind for group in journal.GROUPS.values() for kind in group]
    assert len(kinds) == len(set(kinds))
    assert {code.split(".")[0] for code in journal.ACTIONS} == set(kinds)
    written = set(re.findall(rf'"((?:{"|".join(kinds)})\.[a-z_]+)"', SOURCES))
    assert written == set(journal.ACTIONS)


@pytest.mark.parametrize(
    ("was", "now", "expected"),
    [
        (
            {},
            {"budget_total": Decimal("5.50"), "daily_limit": None},
            [("budget_total", None, "5.50")],
        ),
        ({"cashback_rate": Decimal("5")}, {"cashback_rate": Decimal("5.00")}, []),
        ({"users": False}, {"users": True}, [("users", False, True)]),
        (
            {"end_date": datetime(2026, 12, 1, tzinfo=UTC)},
            {"end_date": datetime(2027, 1, 1, tzinfo=UTC)},
            [("end_date", "2026-12-01T00:00:00+00:00", "2027-01-01T00:00:00+00:00")],
        ),
        (
            {"min_tx_amounts": {"5411": Decimal("1")}},
            {"min_tx_amounts": {"5411": Decimal("2")}},
            [("min_tx_amounts", {"5411": "1"}, {"5411": "2"})],
        ),
    ],
)
def test_diff_names_only_what_changed(was, now, expected):
    got = journal.diff(was, now)
    assert [(change["field"], change["was"], change["now"]) for change in got] == expected


def test_command_is_recorded_without_an_employee():
    session = FakeSession()
    journal.record(session, None, "user.code_reset", "anna@bank.ru")
    journal.record(session, EMPLOYEE, "session.login")
    command, login = session.added
    assert isinstance(command, StaffAction)
    assert (command.actor_id, command.actor_email, command.changes) == (None, "командой", [])
    assert (str(login.actor_id), login.actor_email) == (EMPLOYEE.user_id, EMPLOYEE.email)
