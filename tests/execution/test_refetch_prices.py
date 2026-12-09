import types
import scripts.refetch_prices as rp

class FakeRedis:
    def __init__(self): self.kv = {}
    def get(self, k): return self.kv.get(k)
    def set(self, k, v, ex=None, nx=False):
        if nx and k in self.kv: return None
        self.kv[k] = v; return True
    def delete(self, k): self.kv.pop(k, None)

def test_refetch_success_writes_done(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(rp, '_redis', lambda: r)
    monkeypatch.setattr(rp, '_run_price_fill', lambda date: 0)
    monkeypatch.setattr(rp, '_freshness_ok', lambda date, **kw: (True, 503))
    rc = rp.run('2026-06-09')
    assert rc == 0
    import src.execution.intraday_prefetch as p
    s = p.read_prefetch(r, '2026-06-09')
    assert s['status'] == 'done' and s['n_tickers'] == 503

def test_refetch_collector_failure_writes_failed(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(rp, '_redis', lambda: r)
    monkeypatch.setattr(rp, '_run_price_fill', lambda date: 1)
    monkeypatch.setattr(rp, '_freshness_ok', lambda date, **kw: (False, 0))
    rc = rp.run('2026-06-09')
    assert rc == 1
    import src.execution.intraday_prefetch as p
    assert p.read_prefetch(r, '2026-06-09')['status'] == 'failed'

def test_refetch_stale_after_success_writes_failed(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(rp, '_redis', lambda: r)
    monkeypatch.setattr(rp, '_run_price_fill', lambda date: 0)
    monkeypatch.setattr(rp, '_freshness_ok', lambda date, **kw: (False, 0))
    rc = rp.run('2026-06-09')
    assert rc == 1
    import src.execution.intraday_prefetch as p
    assert p.read_prefetch(r, '2026-06-09')['status'] == 'failed'

def test_refetch_timeout_writes_failed(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(rp, '_redis', lambda: r)
    monkeypatch.setattr(rp, '_run_price_fill', lambda date: 124)
    monkeypatch.setattr(rp, '_freshness_ok', lambda date, **kw: (False, 0))
    rc = rp.run('2026-06-09')
    assert rc == 1
    import src.execution.intraday_prefetch as p
    assert p.read_prefetch(r, '2026-06-09')['status'] == 'failed'

def test_run_with_episode_force_sets_running(monkeypatch):
    """An episode-bound refetch FORCE-overwrites a stale sentinel (even a prior
    `done`) so the final done sentinel carries THIS episode."""
    r = FakeRedis()
    import src.execution.intraday_prefetch as p
    # Pre-seed a stale done sentinel from a prior episode.
    p.set_prefetch_running(r, '2026-06-09', target_state='(t)', episode='OLD')
    p.set_prefetch_done(r, '2026-06-09', n_tickers=111)
    assert p.read_prefetch(r, '2026-06-09')['episode'] == 'OLD'

    monkeypatch.setattr(rp, '_redis', lambda: r)
    monkeypatch.setattr(rp, '_run_price_fill', lambda date: 0)
    monkeypatch.setattr(rp, '_freshness_ok', lambda date, **kw: (True, 5))
    rc = rp.run('2026-06-09', episode='E1')
    assert rc == 0
    s = p.read_prefetch(r, '2026-06-09')
    assert s['status'] == 'done'
    assert s['episode'] == 'E1', f"episode-bound refetch must stamp E1; got {s.get('episode')}"


# ── snapshot sentinel = the freshness signal (2026-12-09) ────────────────────
# The intraday snapshot no longer advances data_coverage (a partial bar is not
# coverage), so freshness is read from the sentinel the snapshot run writes
# after a durable flush. No DB, temp files only.
import datetime as _dt
import json as _json


def _sentinel(tmp_path, monkeypatch, **payload):
    f = tmp_path / 'intraday_snapshot_last.json'
    if payload:
        payload.setdefault('requested', {'equity': 5000, 'crypto': 34, 'index': 11, 'forex': 3})
        payload.setdefault('built', {'equity': 4950, 'crypto': 33, 'index': 11, 'forex': 3})
        f.write_text(_json.dumps(payload))
    monkeypatch.setenv('OPENCLAW_SNAPSHOT_SENTINEL', str(f))
    return f


def test_freshness_ok_reads_the_sentinel(tmp_path, monkeypatch):
    _sentinel(tmp_path, monkeypatch, date='2026-12-09', rows=5002,
              source='alpaca-snapshot', finished_at='2026-12-09T15:04:05.123Z')
    assert rp._freshness_ok('2026-12-09') == (True, 5002)


def test_freshness_fails_on_missing_other_day_empty_or_corrupt(tmp_path, monkeypatch):
    f = _sentinel(tmp_path, monkeypatch)
    assert rp._freshness_ok('2026-12-09') == (False, 0)            # no sentinel
    f.write_text(_json.dumps({'date': '2026-12-08', 'rows': 5002,
                              'finished_at': '2026-12-08T15:00:00Z'}))
    assert rp._freshness_ok('2026-12-09') == (False, 0)            # yesterday's
    f.write_text(_json.dumps({'date': '2026-12-09', 'rows': 0,
                              'finished_at': '2026-12-09T15:00:00Z'}))
    assert rp._freshness_ok('2026-12-09') == (False, 0)            # wrote nothing
    f.write_text('{not json')
    assert rp._freshness_ok('2026-12-09') == (False, 0)


def test_freshness_rejects_a_sentinel_older_than_this_run(tmp_path, monkeypatch):
    _sentinel(tmp_path, monkeypatch, date='2026-12-09', rows=5002,
              finished_at='2026-12-09T15:04:05.123Z')
    utc = _dt.timezone.utc
    before = _dt.datetime(2026, 12, 9, 15, 0, 0, tzinfo=utc)
    after = _dt.datetime(2026, 12, 9, 17, 0, 0, tzinfo=utc)
    assert rp._freshness_ok('2026-12-09', not_before=before) == (True, 5002)
    assert rp._freshness_ok('2026-12-09', not_before=after) == (False, 0)


def test_run_fails_when_the_snapshot_left_only_an_earlier_sentinel(tmp_path, monkeypatch):
    """Collector rc=0 but no durable rows this run (e.g. OPENCLAW_DRY_RUN): the
    morning's sentinel must not make this episode look fresh."""
    _sentinel(tmp_path, monkeypatch, date='2026-12-09', rows=5002,
              finished_at='2026-12-09T14:00:00Z')
    r = FakeRedis()
    monkeypatch.setattr(rp, '_redis', lambda: r)
    monkeypatch.setattr(rp, '_run_price_fill', lambda date: 0)
    assert rp.run('2026-12-09', episode='E2') == 1
    import src.execution.intraday_prefetch as p
    assert p.read_prefetch(r, '2026-12-09')['status'] == 'failed'


def test_run_succeeds_on_a_sentinel_written_by_this_run(tmp_path, monkeypatch):
    f = _sentinel(tmp_path, monkeypatch)
    r = FakeRedis()
    monkeypatch.setattr(rp, '_redis', lambda: r)

    def _fill(date):
        f.write_text(_json.dumps({
            'date': date, 'rows': 4969,
            'requested': {'equity': 5000}, 'built': {'equity': 4930},
            'finished_at': _dt.datetime.now(_dt.timezone.utc).isoformat().replace('+00:00', 'Z')}))
        return 0
    monkeypatch.setattr(rp, '_run_price_fill', _fill)
    assert rp.run('2026-12-09', episode='E3') == 0
    import src.execution.intraday_prefetch as p
    s = p.read_prefetch(r, '2026-12-09')
    assert s['status'] == 'done' and s['n_tickers'] == 4969 and s['episode'] == 'E3'


def test_freshness_does_not_touch_the_database(tmp_path, monkeypatch):
    _sentinel(tmp_path, monkeypatch, date='2026-12-09', rows=1,
              finished_at='2026-12-09T15:00:00Z')
    monkeypatch.setenv('POSTGRES_URI', 'postgresql://invalid.invalid:1/none')
    assert rp._freshness_ok('2026-12-09') == (True, 1)


def test_freshness_needs_a_minimum_share_of_the_requested_equity_tickers(tmp_path, monkeypatch):
    """The equity call failed soft and only crypto / index rows landed: rows > 0
    but the redeploy must not size on it."""
    base = dict(date='2026-12-09', rows=47, finished_at='2026-12-09T15:00:00Z')
    f = _sentinel(tmp_path, monkeypatch, **base,
                  requested={'equity': 5000, 'crypto': 34, 'index': 11, 'forex': 3},
                  built={'equity': 0, 'crypto': 33, 'index': 11, 'forex': 3})
    assert rp._freshness_ok('2026-12-09') == (False, 0)
    w = lambda n, req=5000: f.write_text(_json.dumps(
        dict(base, rows=n + 47, requested={'equity': req}, built={'equity': n})))
    w(2499)
    assert rp._freshness_ok('2026-12-09') == (False, 0)            # just under half
    w(2500)
    assert rp._freshness_ok('2026-12-09') == (True, 2547)          # exactly half
    monkeypatch.setenv('OPENCLAW_SNAPSHOT_MIN_EQUITY_FRAC', '0.9')
    assert rp._freshness_ok('2026-12-09') == (False, 0)
    monkeypatch.setenv('OPENCLAW_SNAPSHOT_MIN_EQUITY_FRAC', 'junk')
    assert rp._freshness_ok('2026-12-09') == (True, 2547)          # junk -> default 0.5
    w(0, req=0)                                                    # crypto-only universe
    assert rp._freshness_ok('2026-12-09') == (True, 47)


def test_freshness_rejects_a_sentinel_without_per_class_counts(tmp_path, monkeypatch):
    f = _sentinel(tmp_path, monkeypatch)
    f.write_text(_json.dumps({'date': '2026-12-09', 'rows': 5002,
                              'finished_at': '2026-12-09T15:00:00Z'}))
    assert rp._freshness_ok('2026-12-09') == (False, 0)
