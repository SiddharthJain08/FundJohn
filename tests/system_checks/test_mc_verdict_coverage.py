"""mc_verdict_coverage: approved non-sleeve strategies have a current MC
verdict row for their current primary run. Fake rows only — no DB."""
from src.system_checks.checks import mc_verdict_coverage as chk
from src.system_checks.types import Status


def test_pass_when_every_primary_run_covered():
    rows = [("S_ZZA", "r1", True), ("S_ZZB", "r2", True)]
    st, d = chk.evaluate(rows, critical_present=True)
    assert st is Status.PASS and "2/2" in d


def test_fail_names_uncovered_strategy():
    rows = [("S_ZZA", "r1", True), ("S_ZZB", "r2", False)]
    st, d = chk.evaluate(rows, critical_present=True)
    assert st is Status.FAIL and "S_ZZB" in d and "S_ZZA" not in d.split("uncovered")[1]
    assert "run_mc_validation.py" in d


def test_warn_before_first_fleet_run():
    rows = [("S_ZZA", "r1", False)]
    st, d = chk.evaluate(rows, critical_present=False)
    assert st is Status.WARN and "mc_bh_critical_p" in d


def test_no_primary_run_is_not_uncovered():
    rows = [("S_ZZA", "r1", True), ("S_ZZN", None, False)]
    st, d = chk.evaluate(rows, critical_present=True)
    assert st is Status.PASS and "1 without a primary run" in d


def test_fail_list_is_bounded():
    rows = [(f"S_ZZ{i}", f"r{i}", False) for i in range(30)]
    st, d = chk.evaluate(rows, critical_present=True)
    assert st is Status.FAIL and "30/30" in d and len(d) < 400


def test_check_skips_when_db_unreadable(monkeypatch):
    def boom():
        raise RuntimeError("no db")
    monkeypatch.setattr(chk, "_query", boom)
    st, d = chk._mc_verdict_coverage()
    assert st is Status.SKIP


def test_check_uses_query(monkeypatch):
    monkeypatch.setattr(chk, "_query", lambda: ([("S_ZZA", "r1", False)], True))
    st, d = chk._mc_verdict_coverage()
    assert st is Status.FAIL


def test_query_is_read_only_two_selects(monkeypatch):
    seen = []

    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            seen.append(sql)
            self.sql = sql

        def fetchall(self):
            return [("S_ZZA", "r1", True)]

        def fetchone(self):
            return ("0.01",)

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return Cur()

        def close(self):
            pass

    import psycopg2
    monkeypatch.setenv("POSTGRES_URI", "postgresql://fake")
    monkeypatch.setattr(psycopg2, "connect", lambda *a, **k: Conn())
    rows, crit = chk._query()
    assert rows == [("S_ZZA", "r1", True)] and crit is True
    assert len(seen) == 2 and all(s.lstrip().upper().startswith(("SELECT", "WITH")) for s in seen)


def test_check_is_registered():
    import src.system_checks.checks  # noqa: F401
    from src.system_checks.registry import all_checks
    c = all_checks()["mc_verdict_coverage"]
    assert "strategies" in c["tags"]
