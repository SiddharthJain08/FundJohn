"""strategy_lint.py — AST import allowlist for LLM-written strategies (QD §5 E4).

NOT A SANDBOX. This is a guardrail against a generated strategy reaching the
network or the filesystem by accident or prompt drift. It is trivially
defeatable by anyone trying: `backtest` is allowlisted (30 fleet files import
`backtest.quick_backtest` or a sibling of it, as of the 2026-09-22 census
below) and transitively reaches the whole repo. Treat a clean lint as "no
obvious I/O", never as "safe to run untrusted code".

ALLOWED_ROOTS is the MEASURED import census of src/strategies/implementations/
(AST walk over the live fleet — 168 files as of 2026-09-22; the count moves
as strategies are added, this docstring won't be updated every time) — not a
wish list. The test `TestFleetIsClean` re-derives it every run: widening the
allowlist is a deliberate, reviewed act, and narrowing it fails loudly instead
of silently rejecting the next candidate the strategycoder prompt produces.

`os` and `sys` are allowed as MODULES but restricted by ATTRIBUTE. 147 fleet
files import sys and 30 import os (2026-09-22 census), and the strategycoder
prompt itself mandates `print(..., file=sys.stderr)` on every strategy.
Rejecting the module would reject the fleet; rejecting `os.system` /
`os.remove` / `sys.modules` is the part that actually matters.

This is a PROMOTION-TIME gate: it runs inside `validate_strategy.validate()`
and the research-orchestrator pre-flight, both on the path a candidate file
takes on its way to being promoted — `strategies.registry.load_strategy_class`
(used to instantiate an already-promoted strategy at runtime) never calls
this lint and is unlinted by design.

Kind `intraday` (2026-10-19) is a static check on the session-simulator opt-in
(docs/specs/2026-10-19-intraday-session-simulator-spec.md s2): a dict literal
with `'exit_on': 'session_close'` must carry a string-literal `entry_bar_et`
naming an RTH 30-minute bar, and `session_close_params(...)` must be called
with such a literal; still a pure AST walk, the candidate is never imported.
"""
from __future__ import annotations

import ast
import json
import re
import sys
from collections import namedtuple
from pathlib import Path

# Script mode (`python3 src/strategies/strategy_lint.py <file>`, as the research
# orchestrator spawns it) puts src/strategies on sys.path, not src — make the
# `strategies` package importable either way (same shim as validate_strategy.py).
_SRC_DIR = str(Path(__file__).resolve().parents[1])
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)
from strategies.intraday import RTH_BAR_STARTS_ET  # noqa: E402  pure constants; the candidate is never imported
from strategies.signal_expr import SignalExprError, validate_expr_syntax  # noqa: E402  stdlib-only module: no sympy/pandas in the lint process

Violation = namedtuple('Violation', 'line kind detail')

# ── The measured census (see the module docstring) ───────────────────────────
# Re-run 2026-09-22 against the live fleet (168 files, up from the 156-file
# 2026-09-13 census this list was originally drawn from): 27 absolute roots
# found, all already present below — zero additions required. `collections`
# and `re` remain in the allowlist even though neither census shows them at
# module level in src/strategies/implementations/: both are pure stdlib with
# no I/O, both appear in the spec's own list, and `re` is used inside
# function bodies across the fleet. Widening for a root that ISN'T in the
# measured census (as opposed to these two, deliberately over-allowed
# stdlib modules) must be recorded as a reviewed decision, not silently.
ALLOWED_ROOTS = frozenset({
    # repo packages
    'strategies', 'src', 'backtest', 'lib', 'base', '_extra_panels',
    # scientific stack
    'pandas', 'numpy', 'scipy', 'sklearn', 'statsmodels', 'pyarrow',
    # stdlib the fleet actually uses
    '__future__', 'typing', 'sys', 'os', 'json', 'pathlib', 'traceback',
    'math', 'datetime', 'itertools', 'functools', 'logging', 'dataclasses',
    'enum', 'statistics', 'collections', 're',
})

# Attribute-level policy for the two modules whose ROOT is allowed only
# because the fleet needs a narrow slice of them. The 2026-09-22 census only
# attests os.{path, environ} and sys.{stderr, path, exit} in live use; the
# wider set below (getenv/sep/pathsep/linesep/name, stdout/argv/
# version_info/maxsize/platform) is inherited from the original QD spec §5 E4
# resolution rather than freshly measured — all are read-only / no-I/O
# attributes, so keeping them cannot make TestFleetIsClean fail.
ALLOWED_ATTRS = {
    'os':  frozenset({'environ', 'getenv', 'path', 'sep', 'pathsep', 'linesep', 'name'}),
    'sys': frozenset({'stderr', 'stdout', 'path', 'exit', 'argv',
                      'version_info', 'maxsize', 'platform'}),
}

BANNED_CALLS = frozenset({'open', 'eval', 'exec', 'compile', '__import__'})

# Method NAMES that write or reach out. Every one verified to have zero hits
# across the live fleet. `rename` is deliberately absent: the fleet's few
# uses are all Series.rename / DataFrame.rename, and a name-based ban there
# would reject legitimate code.
BANNED_METHODS = frozenset({
    'write_text', 'write_bytes', 'unlink', 'rmdir', 'mkdir', 'chmod',
    'symlink_to', 'hardlink_to', 'touch',
    'to_csv', 'to_parquet', 'to_pickle', 'to_hdf', 'to_sql',
    'system', 'popen', 'remove', 'makedirs',
    'urlopen', 'check_output', 'Popen',
})

# A string literal passed straight to a call that looks like a URL — the
# fleet has zero legitimate uses of this (docstrings/comments never match:
# they aren't Call arguments).
_URL_RE = re.compile(r'^(https?|ftp)://')


def _root(dotted: str) -> str:
    return (dotted or '').split('.')[0]


def _call_repr(fn) -> str:
    """Best-effort human name for a Call's func, for the violation detail."""
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return f'{_call_repr(fn.value)}.{fn.attr}'
    return '<call>'


def _str_const(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _lint_intraday(tree) -> list:
    """kind='intraday': see the module docstring. Pure AST, no imports of the candidate."""
    out = []
    allowed = ', '.join(RTH_BAR_STARTS_ET)
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            pairs = [(_str_const(k), v) for k, v in zip(node.keys, node.values)]  # `**x` keys are None
            vals = {k: v for k, v in pairs if k is not None}
            bar = vals.get('entry_bar_et')
            if _str_const(vals.get('exit_on')) == 'session_close':
                if bar is None:
                    out.append(Violation(node.lineno, 'intraday',
                                         "exit_on='session_close' requires entry_bar_et 'HH:MM' "
                                         "(RTH 30-min bar start)"))
                elif _str_const(bar) is None:
                    out.append(Violation(node.lineno, 'intraday',
                                         "entry_bar_et must be a string literal (RTH 30-min bar start)"))
            bad = _str_const(bar) if bar is not None else None
            if bad is not None and bad not in RTH_BAR_STARTS_ET:
                out.append(Violation(node.lineno, 'intraday',
                                     f"entry_bar_et {bad!r} is not an RTH 30-min bar start ({allowed})"))
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
            if name != 'session_close_params':
                continue
            arg = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg == 'entry_bar_et'), None)
            lit = _str_const(arg) if arg is not None else None
            if lit is None:
                out.append(Violation(node.lineno, 'intraday',
                                     "session_close_params(...) first argument must be a string literal "
                                     "(RTH 30-min bar start)"))
            elif lit not in RTH_BAR_STARTS_ET:
                out.append(Violation(node.lineno, 'intraday',
                                     f"session_close_params({lit!r}) is not an RTH 30-min bar start ({allowed})"))
    return out


# ── Kind 'intraday_unsupported' (operator ruling 2026-12-02) ────────────────
# "Reject intraday candidates at coding time, not a longer timeout." A
# sub-daily strategy (session-simulator opt-in, 30-minute bars) cannot be
# executed by the live chain (no entry-bar scheduler, no flatten-at-close —
# promotion_service refuses intraday_trades > 0) and its per-bar intraday
# simulation blows the approval backtest budget regardless of panel size
# (S_five_min_orb_sp500: 24 min on a 554-ticker panel). So the research
# orchestrator rejects it at the lint gate, before validate/backtest ever run.
# OPT-IN (`reject_intraday=True` / CLI --reject-intraday): the fleet census and
# the already-live S_intraday_first_half_hour_momentum_etf are untouched.
INTRADAY_MODULES = ('strategies.intraday', 'src.strategies.intraday')
INTRADAY_NAMES = ('session_close_params', 'tag_rth_30m')
INTRADAY_DATA_KEYS = ('prices_30m', 'intraday_30m_bars')


def _lint_intraday_unsupported(tree) -> list:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or '') in INTRADAY_MODULES:
            out.append(Violation(node.lineno, 'intraday_unsupported',
                                 f'from {node.module} import … — intraday (session-simulator) strategies are '
                                 'not accepted as candidates (operator 2026-12-02)'))
        elif isinstance(node, ast.ImportFrom) and any(a.name in INTRADAY_NAMES for a in node.names):
            out.append(Violation(node.lineno, 'intraday_unsupported',
                                 f'imports {[a.name for a in node.names if a.name in INTRADAY_NAMES]} — intraday helper'))
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
            if name in INTRADAY_NAMES:
                out.append(Violation(node.lineno, 'intraday_unsupported', f'{name}(...) — intraday session helper'))
        elif isinstance(node, ast.Dict):
            pairs = {_str_const(k): v for k, v in zip(node.keys, node.values) if _str_const(k) is not None}
            if _str_const(pairs.get('exit_on')) == 'session_close':
                out.append(Violation(node.lineno, 'intraday_unsupported',
                                     "exit_on='session_close' — same-session exits are not executable live"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in INTRADAY_DATA_KEYS:
            out.append(Violation(node.lineno, 'intraday_unsupported',
                                 f'reads {node.value!r} — sub-daily bars are not a candidate data source'))
    return out


def lint_source(source: str, filename: str = '<candidate>', *, reject_intraday: bool = False) -> list:
    """Return the list of Violations in `source`. Never imports, never execs.
    reject_intraday=True adds the kind 'intraday_unsupported' findings (the
    research orchestrator's coding-time gate; off for the fleet census)."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as e:
        return [Violation(getattr(e, 'lineno', 0) or 0, 'syntax', f'syntax error: {e.msg}')]

    # First pass: resolve every `import x as y` binding (y -> x) so the
    # os/sys attribute policy also applies through an alias — `import os as
    # _o; _o.execv(...)` binds a name that is never spelled `os` in the
    # source, so the second pass has to look it up. Applies to the FULL
    # dotted import name: `import os.path as osp` binds `osp` to the
    # `os.path` submodule, not to `os` itself, so `osp.join(...)` stays
    # clean — only an exact `import os`/`import sys` (with or without
    # `as ...`) resolves to a key in ALLOWED_ATTRS.
    alias_to_name = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                alias_to_name[alias.asname or alias.name] = alias.name

    out = []
    for node in ast.walk(tree):
        # import x, import x.y
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = _root(alias.name)
                if root not in ALLOWED_ROOTS:
                    out.append(Violation(node.lineno, 'import',
                                         f'import {alias.name!r} — root {root!r} is not on the allowlist'))
        # from x import y  /  from . import y
        elif isinstance(node, ast.ImportFrom):
            if node.level:                       # relative — inside the package, fine
                continue
            root = _root(node.module or '')
            if root not in ALLOWED_ROOTS:
                out.append(Violation(node.lineno, 'import',
                                     f'from {node.module!r} import … — root {root!r} is not on the allowlist'))
            elif root in ALLOWED_ATTRS and (node.module or '') == root:
                # `from os import system` would otherwise walk straight past the
                # attribute policy: the name is bound locally and never appears
                # as an ast.Attribute. Apply the same allowlist to the names.
                for alias in node.names:
                    if alias.name not in ALLOWED_ATTRS[root]:
                        out.append(Violation(node.lineno, 'import',
                                             f'from {root} import {alias.name} — only '
                                             f'{sorted(ALLOWED_ATTRS[root])} are permitted'))
        # os.<attr> / sys.<attr> — resolved through any `import ... as`
        # alias recorded in the first pass above (falls back to the literal
        # name when it wasn't bound by an `ast.Import`, e.g. a function
        # parameter or an unrelated local named `os`).
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            mod = alias_to_name.get(node.value.id, node.value.id)
            if mod in ALLOWED_ATTRS and node.attr not in ALLOWED_ATTRS[mod]:
                out.append(Violation(node.lineno, 'attribute',
                                     f'{mod}.{node.attr} — only '
                                     f'{sorted(ALLOWED_ATTRS[mod])} are permitted'))
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in BANNED_CALLS:
                out.append(Violation(node.lineno, 'call', f'{fn.id}(…) is not permitted'))
            elif isinstance(fn, ast.Attribute):
                if fn.attr in BANNED_CALLS:
                    out.append(Violation(node.lineno, 'call', f'.{fn.attr}(…) is not permitted'))
                elif fn.attr in BANNED_METHODS:
                    out.append(Violation(node.lineno, 'method',
                                         f'.{fn.attr}(…) writes or reaches out — not permitted '
                                         f'in a strategy file'))
            # kind='network': a URL string literal passed straight to any
            # call, positional or keyword. Docstrings/bare comments never
            # trigger this — they aren't ast.Call arguments.
            for arg in list(node.args) + [kw.value for kw in node.keywords]:
                if (isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                        and _URL_RE.match(arg.value)):
                    out.append(Violation(node.lineno, 'network',
                                         f'{_call_repr(fn)}(…) called with a network literal '
                                         f'{arg.value!r}'))

    out.extend(_lint_intraday(tree))
    if reject_intraday:
        out.extend(_lint_intraday_unsupported(tree))
    out.extend(_lint_signal_expr(tree))
    out.sort(key=lambda v: (v.line, v.kind, v.detail))
    return out


def _str_literals(node):
    """set of str from a set/list/tuple/frozenset(...)/set(...) literal, else None."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ('frozenset', 'set') and len(node.args) == 1
            and not node.keywords):
        node = node.args[0]
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        vals = [e.value for e in node.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        return set(vals) if len(vals) == len(node.elts) else None
    return None


def _assigned(stmt, name):
    """value node if `stmt` assigns `name` (Assign / AnnAssign), else None."""
    if isinstance(stmt, ast.Assign):
        if any(isinstance(t, ast.Name) and t.id == name for t in stmt.targets):
            return stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        if isinstance(stmt.target, ast.Name) and stmt.target.id == name:
            return stmt.value
    return None


def _lint_signal_expr(tree) -> list:
    """kind='signal_expr': a class-level `SIGNAL` must be a string literal that
    passes the signal_expr ast whitelist for the columns in the sibling
    `SIGNAL_COLUMNS` literal (default {'close'}). Pure AST — never compiles."""
    out = []
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        columns, cols_bad = {'close'}, None
        for stmt in cls.body:
            v = _assigned(stmt, 'SIGNAL_COLUMNS')
            if v is not None:
                columns = _str_literals(v)
                if columns is None:
                    cols_bad = stmt
        for stmt in cls.body:
            v = _assigned(stmt, 'SIGNAL')
            if v is None:
                continue
            if isinstance(v, ast.Constant) and v.value == '':
                continue  # empty SIGNAL = DSL off (base.py)
            if not (isinstance(v, ast.Constant) and isinstance(v.value, str)):
                out.append(Violation(stmt.lineno, 'signal_expr', 'SIGNAL must be a string literal'))
            elif cols_bad is not None:
                out.append(Violation(cols_bad.lineno, 'signal_expr',
                                     'SIGNAL_COLUMNS must be a set/list/tuple literal of strings'))
            else:
                try:
                    validate_expr_syntax(v.value, columns=columns)
                except SignalExprError as e:
                    out.append(Violation(stmt.lineno, 'signal_expr', f'SIGNAL {v.value!r}: {e}'))
    return out


def lint_file(path, *, reject_intraday: bool = False) -> list:
    p = Path(path)
    try:
        source = p.read_text(encoding='utf-8')
    except Exception as e:
        return [Violation(0, 'io', f'cannot read {p}: {e}')]
    return lint_source(source, filename=str(p), reject_intraday=reject_intraday)


def format_violations(violations) -> list:
    return [f'[import-lint] line {v.line}: {v.kind}: {v.detail}' for v in violations]


# ── WARN channel (C1, 2026-10-19) ────────────────────────────────────────────
# Mechanical rules that are advisory: they never change `ok`, `violations` or
# the exit code unless `--strict` is passed (nothing in the pipeline does).
# Pure AST — `strategies.asof` is matched as an import STATEMENT, never imported.
WARN_KINDS = ('negative_shift', 'unguarded_parquet_read',
              'rolling_without_min_periods', 'raw_epsilon_literal',
              'param_space_missing', 'param_space_unknown_key', 'param_space_malformed')

_MAIN_TAG = ' [__main__]'


def _neg_int(node) -> bool:
    if isinstance(node, ast.Constant):
        return type(node.value) is int and node.value < 0
    return (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
            and isinstance(node.operand, ast.Constant)
            and type(node.operand.value) is int and node.operand.value > 0)


def _call_name(fn):
    return fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None


def _imports_asof(tree) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name == 'strategies.asof' or a.name.startswith('strategies.asof.')
                   for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and not node.level:
            mod = node.module or ''
            if mod == 'strategies.asof' or mod.startswith('strategies.asof.'):
                return True
            if mod == 'strategies' and any(a.name == 'asof' for a in node.names):
                return True
    return False


def _is_main_guard(node) -> bool:
    if not isinstance(node, ast.If):
        return False
    t = node.test
    if not (isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], ast.Eq)
            and len(t.comparators) == 1):
        return False
    sides = (t.left, t.comparators[0])
    return (any(isinstance(x, ast.Name) and x.id == '__name__' for x in sides)
            and any(isinstance(x, ast.Constant) and x.value == '__main__' for x in sides))


def _default_params_keys(cls):
    """(fn, [literal str keys], {key: value node}) of `default_parameters()`'s
    returned dict, else None (cannot tell)."""
    for fn in cls.body:
        if isinstance(fn, ast.FunctionDef) and fn.name == 'default_parameters':
            dicts = [n.value for n in ast.walk(fn)
                     if isinstance(n, ast.Return) and isinstance(n.value, ast.Dict)]
            if len(dicts) != 1:
                return None
            keys = dicts[0].keys
            if not all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in keys):
                return None
            return fn, [k.value for k in keys], {k.value: v for k, v in zip(keys, dicts[0].values)}
    return None


def _class_space(cls):
    for st in cls.body:
        tgt, val = (st.targets, st.value) if isinstance(st, ast.Assign) else \
                   ([st.target], st.value) if isinstance(st, ast.AnnAssign) else ([], None)
        if any(isinstance(t, ast.Name) and t.id == 'PARAM_SPACE' for t in tgt):
            return st, val
    return None


def _num_literal(node):
    """int / float value of a numeric literal (incl. unary minus), bool → 'bool', else None."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        v = _num_literal(node.operand)
        return -v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    if isinstance(node, ast.Constant):
        if type(node.value) is bool:
            return 'bool'
        if type(node.value) in (int, float):
            return node.value
    return None


def _malformed(spec, default):
    """Why a PARAM_SPACE entry disagrees with param_search.parse_space, else None."""
    d = _num_literal(default) if default is not None else None
    if d == 'bool':
        return 'bool default (no bool parameters)'
    if isinstance(spec, ast.List) and len(spec.elts) == 2:
        vals = [_num_literal(e) for e in spec.elts]
        if all(isinstance(v, (int, float)) for v in vals) and isinstance(d, (int, float)) \
                and d not in vals:
            return ('two-number LIST whose default is not one of them '
                    '(bounds are a TUPLE (low, high); a list means choices)')
    if isinstance(spec, ast.Tuple) and len(spec.elts) == 2:
        lo, hi = (_num_literal(e) for e in spec.elts)
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
            if lo >= hi:
                return f'bounds low >= high ({lo!r}, {hi!r})'
            if type(d) is int and (type(lo) is float or type(hi) is float):
                return 'int default with float bounds (an int parameter needs int bounds)'
    return None


def _param_space_findings(tree):
    classes = [c for c in ast.walk(tree) if isinstance(c, ast.ClassDef)]
    with_space = {c.name for c in classes if _class_space(c) is not None}
    parents = {c.name: [b.id for b in c.bases if isinstance(b, ast.Name)] for c in classes}

    def _inherits_space(name, seen=()):
        for p in parents.get(name, []):
            if p in seen:
                continue
            if p in with_space or _inherits_space(p, seen + (name,)):
                return True
        return False

    for cls in classes:
        got = _default_params_keys(cls)
        if got is None:
            continue
        fn, keys, values = got
        space = _class_space(cls)
        if space is None:
            if keys and not _inherits_space(cls.name):
                yield fn, 'param_space_missing', 'default_parameters() has tunable keys but no class-level PARAM_SPACE'
            continue
        st, val = space
        if isinstance(val, ast.Dict):
            for k, spec in zip(val.keys, val.values):
                if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                    continue
                if k.value not in keys:
                    yield st, 'param_space_unknown_key', f'PARAM_SPACE key {k.value!r} is not in default_parameters()'
                    continue
                why = _malformed(spec, values.get(k.value))
                if why:
                    yield st, 'param_space_malformed', f'PARAM_SPACE[{k.value!r}]: {why}'


def lint_warnings(source: str, filename: str = '<candidate>') -> list:
    """WARN-channel findings (WARN_KINDS) for `source`. Syntax errors yield []."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return []
    main_lines = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and _is_main_guard(node):
            for stmt in node.body:
                main_lines.update(range(stmt.lineno, (stmt.end_lineno or stmt.lineno) + 1))
    guarded = _imports_asof(tree)

    out = []

    def add(node, kind, detail):
        out.append(Violation(node.lineno, kind,
                             detail + (_MAIN_TAG if node.lineno in main_lines else '')))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = _call_name(fn)
            if isinstance(fn, ast.Attribute) and fn.attr == 'shift':
                arg = node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == 'periods'), None)
                if arg is not None and _neg_int(arg):
                    add(node, 'negative_shift', 'shift with a negative period reads the future (look-ahead)')
            elif name == 'lag':
                cands = list(node.args) + [kw.value for kw in node.keywords if kw.arg in ('n', 'periods')]
                if any(_neg_int(a) for a in cands):
                    add(node, 'negative_shift', 'lag(...) with a negative period reads the future (look-ahead)')
            if name in ('read_parquet', 'read_csv') and not guarded:
                add(node, 'unguarded_parquet_read',
                    f'{name}(...) in a module that does not import strategies.asof')
            if isinstance(fn, ast.Attribute) and fn.attr == 'rolling' \
                    and not any(kw.arg in ('min_periods', None) for kw in node.keywords):  # **kw may carry it
                add(node, 'rolling_without_min_periods', '.rolling(...) without min_periods=')
        elif isinstance(node, ast.Constant) and type(node.value) is float \
                and 1e-12 <= abs(node.value) <= 1e-6:
            add(node, 'raw_epsilon_literal', f'float literal {node.value!r} (use a named epsilon)')
    for node, kind, detail in _param_space_findings(tree):
        add(node, kind, detail)
    out.sort(key=lambda v: (v.line, v.kind, v.detail))
    return out


def lint_file_warnings(path) -> list:
    """Advisory channel: must never be able to break the gate, so any failure yields []."""
    try:
        source = Path(path).read_text(encoding='utf-8')
        return lint_warnings(source, filename=str(path))
    except Exception as e:  # lint_file reports io/syntax; a rule bug must not crash main()/validate()
        print(f'[lint] warnings channel failed: {type(e).__name__}', file=sys.stderr)
        return []


def format_warnings(violations) -> list:
    return [f'[strategy-lint-warn] line {v.line}: {v.kind}: {v.detail}' for v in violations]


def census(paths) -> dict:
    """Per-rule fleet counts: files with >=1 hit, total hits, hits inside `__main__`."""
    rules = {k: {'files': 0, 'hits': 0, 'hits_in_main': 0} for k in WARN_KINDS}
    for path in paths:
        seen = set()
        for v in lint_file_warnings(path):
            r = rules[v.kind]
            r['hits'] += 1
            if v.detail.endswith(_MAIN_TAG):
                r['hits_in_main'] += 1
            seen.add(v.kind)
        for k in seen:
            rules[k]['files'] += 1
    return {'files': len(paths), 'rules': rules}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog='strategy_lint.py', add_help=True, allow_abbrev=False)
    ap.add_argument('paths', nargs='*')
    ap.add_argument('--strict', action='store_true',
                    help='promote WARN findings to violations (exit 1)')
    ap.add_argument('--census', action='store_true',
                    help='print per-rule WARN counts over the fleet (or the given paths)')
    ap.add_argument('--reject-intraday', action='store_true',
                    help="add kind 'intraday_unsupported' violations (research orchestrator coding-time gate, "
                         "operator 2026-12-02); off for the fleet census")
    args = ap.parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.census:
        paths = args.paths or sorted(str(p) for p in (Path(__file__).parent / 'implementations').glob('*.py'))
        print(json.dumps(census(paths), indent=2))
        return 0
    if not args.paths:
        print('Usage: strategy_lint.py <file> [<file>...]', file=sys.stderr)
        return 2
    rows, warns = [], []
    for path in args.paths:
        for v in lint_file(path, reject_intraday=args.reject_intraday):
            rows.append({'file': path, 'line': v.line, 'kind': v.kind, 'detail': v.detail})
        for v in lint_file_warnings(path):
            warns.append({'file': path, 'line': v.line, 'kind': v.kind, 'detail': v.detail})
    if args.strict:
        rows, warns = rows + warns, []
    print(json.dumps({'ok': not rows, 'violations': rows, 'warnings': warns}, indent=2))
    return 1 if rows else 0


if __name__ == '__main__':
    sys.exit(main())
