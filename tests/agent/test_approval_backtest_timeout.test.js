// Operator 2026-12-02 "align the cap": the coding/approval-chain backtest budget
// is 30 min by default (was a hard 900 s while the lane budgets 100 min/job) and
// overridable via OPENCLAW_APPROVAL_BACKTEST_TIMEOUT_MINS (positive integer).
const test = require('node:test');
const assert = require('node:assert');
const { approvalBacktestTimeoutMs } = require('../../src/agent/research/research-orchestrator');

test('default is 30 minutes', () => {
  delete process.env.OPENCLAW_APPROVAL_BACKTEST_TIMEOUT_MINS;
  assert.equal(approvalBacktestTimeoutMs(), 30 * 60_000);
});

test('env override in minutes; garbage / non-positive falls back to 30', () => {
  process.env.OPENCLAW_APPROVAL_BACKTEST_TIMEOUT_MINS = '45';
  assert.equal(approvalBacktestTimeoutMs(), 45 * 60_000);
  for (const bad of ['0', '-5', 'abc', '']) {
    process.env.OPENCLAW_APPROVAL_BACKTEST_TIMEOUT_MINS = bad;
    assert.equal(approvalBacktestTimeoutMs(), 30 * 60_000, bad);
  }
  delete process.env.OPENCLAW_APPROVAL_BACKTEST_TIMEOUT_MINS;
});
