"""mc_exit_search_coverage: MC-passing approved strategies have a live exit
search for their current primary run. Fake rows only — no DB."""
from src.system_checks.checks import mc_exit_search_coverage as chk
from src.system_checks.types import Status


def test_pass_when_every_eligible_strategy_searched():
    st, d = chk.evaluate([("S_ZZA", "r1", True), ("S_ZZB", "r2", True)])
    assert st is Status.PASS and "2/2" in d


def test_pass_when_nothing_eligible():
    st, d = chk.evaluate([])
    assert st is Status.PASS and "0/0" in d


def test_warn_not_fail_names_unsearched():
    st, d = chk.evaluate([("S_ZZA", "r1", True), ("S_ZZB", "r2", False)])
    assert st is Status.WARN and "S_ZZB" in d and "1/2" in d
    assert "--exit-search-backlog" in d and "S_ZZA" not in d.split(":", 1)[1]


def test_warn_list_is_bounded():
    st, d = chk.evaluate([(f"S_ZZ{i}", f"r{i}", False) for i in range(30)])
    assert st is Status.WARN and "30/30" in d and len(d) < 400


def test_check_skips_when_db_unreadable(monkeypatch):
    def boom():
        raise RuntimeError("no db")
    monkeypatch.setattr(chk, "_query", boom)
    st, _ = chk._mc_exit_search_coverage()
    assert st is Status.SKIP


def test_check_uses_query(monkeypatch):
    monkeypatch.setattr(chk, "_query", lambda: [("S_ZZA", "r1", False)])
    st, _ = chk._mc_exit_search_coverage()
    assert st is Status.WARN


def test_sql_semantics():
    sql = " ".join(chk._SQL_COVERAGE.split())
    assert sql.upper().startswith("WITH") and "DELETE" not in sql.upper()
    for frag in ("status = 'approved'", "benchmark_sleeve", "v.verdict = 'pass'",
                 "'enforced') = 'true'", "primary_window", "s.stage = 'exit'",
                 "NOT s.superseded", "s.base_run_id = pr.run_id OR s.new_run_id = pr.run_id"):
        assert frag in sql, frag


def test_query_is_read_only_one_select(monkeypatch):
    seen = []

    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            seen.append(sql)

        def fetchall(self):
            return [("S_ZZA", "r1", True)]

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
    assert chk._query() == [("S_ZZA", "r1", True)]
    assert len(seen) == 1 and seen[0].lstrip().upper().startswith("WITH")


def test_check_is_registered():
    import src.system_checks.checks  # noqa: F401
    from src.system_checks.registry import all_checks
    c = all_checks()["mc_exit_search_coverage"]
    assert "strategies" in c["tags"]


def test_any_live_row_covers_incl_candidate_at_edge():
    """C1: a recorded `candidate_at_edge` (never applied) covers the run; the
    coverage SQL must not filter on decision."""
    sql = " ".join(chk._SQL_COVERAGE.split())
    assert "decision" not in sql
