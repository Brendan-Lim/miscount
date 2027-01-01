from importlib.metadata import version
from pathlib import Path

import pytest

from miscount.cli import main

SHOP = Path(__file__).parent.parent / "examples" / "shop"

def test_version_without_query(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == f"miscount {version('miscount')}\n"


def test_no_arguments_shows_usage(capsys):
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2
    assert "usage: miscount" in capsys.readouterr().err


def test_example(capsys):
    assert main([str(SHOP / "revenue_by_month.sql")]) == 1
    out = capsys.readouterr().out
    assert "!  SUM(total) = 10,777" in out
    assert "If each orders row should count once, the right total is 9,143." in out
    assert "If the value applies to each payments row, like a price or a fee, 10,777 is right." in out


def test_exit_codes(tmp_path, capsys):
    q = tmp_path / "q.sql"
    q.write_text("SELECT SUM(total) FROM orders")
    assert main([str(q), "--data", str(SHOP)]) == 0
    q.write_text("SELECT BIT_XOR(total) FROM orders")
    assert main([str(q), "--data", str(SHOP)]) == 2
    assert "I can't tell" in capsys.readouterr().out
    assert main([str(tmp_path / "missing.sql")]) == 2
    assert main([str(q), "--data", str(tmp_path)]) == 2
    assert "No .csv" in capsys.readouterr().err


def test_the_query_cannot_touch_other_files(tmp_path, capsys):
    q = tmp_path / "q.sql"
    secret = tmp_path / "secret.csv"
    secret.write_text("a\n1\n")
    q.write_text(f"SELECT SUM(total) FROM orders WHERE total IN (SELECT 1 FROM read_text('{secret}'))")
    assert main([str(q), "--data", str(SHOP)]) == 2
    assert "disabled" in capsys.readouterr().err
