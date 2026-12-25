"""Arguments of ``python -m app.unpaid``: what to pay is always said explicitly."""

from __future__ import annotations

import pytest
from app.unpaid import parse_args


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["pay", "--by", "ivanov"],
        ["pay", "--all", "tx-1", "--by", "ivanov"],
        ["pay", "tx-1"],  # the journal has to say who
        ["pay", "tx-1", "--by", "  "],
        ["pay", "tx-1", "--by", "x" * 201],
    ],
)
def test_ambiguous_commands_are_rejected(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        parse_args(argv)
    assert exc.value.code == 2
    assert "usage: python -m app.unpaid" in capsys.readouterr().err


def test_ids_or_all():
    assert parse_args(["pay", "tx-1", "tx-2", "--by", "i"]).transaction_ids == ["tx-1", "tx-2"]
    chosen = parse_args(["pay", "--all", "--by", " ivanov "])
    assert (chosen.all, chosen.by) == (True, "ivanov")
    assert parse_args(["list"]).command == "list"
