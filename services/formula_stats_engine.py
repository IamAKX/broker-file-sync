"""
Recomputes a list of formula columns over historic LmvDailySnapshot days,
aggregating per stock. Two entry points:

  - compute_stats(): powers the Data menu's Formula Stats screen
    (screens/formula_stats.py) via components/formula_stats_panel.py — pick
    a strategy and a day count, see Min/Max/Average/etc. for every column,
    right-click a cell for the day-by-day values behind it. A formula
    referencing VALUE_DAYS_AGO/VALUE_ON_DATE/a _DAYS aggregate resolves
    self-contained straight from the same fetched range (see
    _self_contained_day_history) — this screen has no "live tick" for a
    real-today-anchored day_history to make sense against; every day being
    analyzed is its own "today" instead. Without this, such a formula
    (e.g. VALUE_DAYS_AGO([High], 1) > VALUE_DAYS_AGO([High], 0)) silently
    evaluated to None for every single stock/day, blanking the whole
    results table with no error.

  - compute_day_history(): powers the AVG_DAYS/MIN_DAYS/... formula
    functions and the VALUE_DAYS_AGO/VALUE_ON_DATE point lookups
    (services/strategy_engine.py's "Historic (N days) aggregates" /
    "Historic value (point lookup)") for a LIVE Master View row, where
    "today" is real/fixed and a single shared lookback genuinely is
    correct — one value per stock per (column, window) request, looked up
    by evaluate() while rendering. Callers (live_viewer.py) call this once
    per strategy load/toggle/manual refresh, never per tick.

Fetching "which dates/values" lives in api/lmv_snapshot_api.get_range();
this module is pure logic (no Qt, no network calls) so it's directly
unit-testable. fetch_range_response() is what lets a single fixed date
(VALUE_ON_DATE) reuse that same "N most recent days" endpoint (fetch enough
days, filter client-side) instead of needing a dedicated date-lookup API.
"""
from datetime import date
import math
import statistics

from services.strategy_engine import (
    STREAK_REQUEST_PREFIX, SYMBOL_COLUMN, build_symbol_index, evaluate_compiled, get_compiled,
)


def _average(values: list) -> float:
    return sum(values) / len(values)


def _variance(values: list):
    """Sample variance (n-1), like statistics.variance, in plain float
    arithmetic. statistics.variance works in exact Fractions: on a live
    N-Day refresh (one Std Dev/Variance per stock per column per window)
    that was ~20% of the whole compute (issue #132). A single data point
    has no spread to measure, so below n=2 this returns None (rendered as
    "-")."""
    n = len(values)
    if n < 2:
        return None
    mean = math.fsum(values) / n
    return math.fsum((v - mean) ** 2 for v in values) / (n - 1)


def _std_dev(values: list):
    var = _variance(values)
    return math.sqrt(var) if var is not None else None


def _range_span(values: list) -> float:
    return max(values) - min(values)


# Order here is the display order in screens/formula_stats.py's aggregate
# checkbox row and the results table's column grouping.
AGGREGATES = {
    "Min": min,
    "Max": max,
    "Average": _average,
    "Sum": sum,
    "Count": len,
    "Std Dev": _std_dev,
    "Median": statistics.median,
    "Variance": _variance,
    "Range": _range_span,
}

DEFAULT_AGGREGATES = ["Min", "Max", "Average", "Count"]


def _needed_int_day_specs(compiled_by_name: dict) -> list:
    """Distinct (agg_key, col_name, window) triples — every VALUE_DAYS_AGO
    or _DAYS-family function referenced by any compiled column's day_specs
    (see services.strategy_engine._Compiled) with an int (relative
    "N days back") window. Feeds _self_contained_day_history — see that
    function and compute_stats' own docstring for why these need a
    per-evaluation-day history rather than the real-"today"-anchored one
    compute_day_history builds."""
    seen: set = set()
    out = []
    for compiled in compiled_by_name.values():
        if compiled is None:
            continue
        for _, agg_key, col_name, window in compiled.day_specs:
            key = (agg_key, col_name, window)
            if isinstance(window, int) and key not in seen:
                seen.add(key)
                out.append(key)
    return out


def _needed_date_specs(compiled_by_name: dict) -> list:
    """Distinct (agg_key, col_name, (date_from, date_to)) triples — every
    VALUE_ON_DATE ("First") or AVG_DATES/MAX_DATES/... aggregate referenced
    by any compiled column's day_specs (see services.strategy_engine.
    _build_compiled). A
    fixed calendar date/range needs no per-day lookback padding (unlike an
    int window it isn't relative to whichever day is currently being
    evaluated), so it's resolved directly against a stock's history-so-far,
    same as the int windows, by _self_contained_day_history."""
    seen: set = set()
    out = []
    for compiled in compiled_by_name.values():
        if compiled is None:
            continue
        for _, agg_key, col_name, window in compiled.day_specs:
            key = (agg_key, col_name, window)
            if isinstance(window, tuple) and key not in seen:
                seen.add(key)
                out.append(key)
    return out


def _as_number(value):
    """A snapshot metric as a number — LMV daily snapshots carry many metrics
    as numeric strings ("1163.85"); evaluate() converts those itself, so the
    look-back history must too (issue #128: every VAH string was dropped and
    AVG_DAYS([VAH], 20) inside VALUE_DAYS_AGO came back blank)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return float(value.replace(",", ""))
        except ValueError:
            return None
    return None


def _self_contained_day_history(hist: list, int_specs: list, date_specs: list, symbol: str) -> dict:
    """Builds the {(col_name, window): {symbol: {agg_key: value}}} shape
    evaluate_compiled expects for VALUE_DAYS_AGO/VALUE_ON_DATE/_DAYS-family
    functions, entirely from *hist* — one stock's own [(trade_date,
    row_dict), ...] accumulated so far (oldest first, the day currently
    being evaluated last) within this same compute_stats() call, rather
    than a separate historic fetch anchored to real "today" — every day in
    a Formula Stats range is its own "today" for VALUE_DAYS_AGO's purposes,
    so a single shared, today-anchored history would give every day the
    SAME lookback value instead of each day's own. A window reaching before
    the first day actually fetched just isn't included here, so it
    resolves to None the same "missing input" way evaluate() already
    treats any other absent day_history entry — the day is simply too
    early in the picked range for that lookback to be answerable from what
    was fetched, not a crash.
    """
    out: dict = {}
    for agg_key, col_name, window in int_specs:
        if window <= 0 or len(hist) < window:
            continue
        window_vals = [_as_number(row.get(col_name)) for _, row in hist[-window:]]
        if agg_key == "First":
            value = window_vals[0]
        else:
            numeric = [v for v in window_vals if v is not None]
            agg_fn = AGGREGATES.get(agg_key)
            value = agg_fn(numeric) if agg_fn and numeric else None
        # Merged, not replaced: AVG_DAYS([VAH], 20) + STDDEV_DAYS([VAH], 20)
        # share this (col, window) key — the second used to wipe the first
        # (issue #128).
        out.setdefault((col_name, window), {}).setdefault(symbol, {})[agg_key] = value
    for agg_key, col_name, date_window in date_specs:
        date_from, date_to = date_window[0], date_window[-1]
        if agg_key == "First":
            # VALUE_ON_DATE: date_from == date_to
            value = None
            for trade_date, row in hist:
                if trade_date == date_from:
                    value = _as_number(row.get(col_name))
                    break
        else:
            # AVG_DATES/MAX_DATES/... (issue #114): aggregate every day of
            # the range seen so far.
            numeric = [n for trade_date, row in hist
                       if date_from <= trade_date <= date_to
                       and (n := _as_number(row.get(col_name))) is not None]
            agg_fn = AGGREGATES.get(agg_key)
            value = agg_fn(numeric) if agg_fn and numeric else None
        out.setdefault((col_name, date_window), {}).setdefault(symbol, {})[agg_key] = value
    return out


def compute_stats(columns: list, range_response: dict, day_history: dict | None = None) -> dict:
    """Evaluate every formula in *columns* (a list of {"name", "formula"}
    dicts — a strategy's saved columns, or any ad-hoc one-off formula built
    just for this test, e.g. from the Expression Editor's "Test Last N
    Days…" button) for every stock on every day in range_response["days"]
    (the shape returned by api/lmv_snapshot_api.get_range), then aggregate
    per stock per column.

    A formula referencing VALUE_DAYS_AGO/VALUE_ON_DATE or a _DAYS
    historic-aggregate function is resolved SELF-CONTAINED, straight from
    range_response itself (see _self_contained_day_history) — no separate
    fetch, and no explicit *day_history* needed from the caller for this,
    unlike services.strategy_engine.evaluate_compiled's other callers.
    This has to be built fresh per day being evaluated rather than once:
    every day in a Formula Stats range stands in as its own "today", so
    "N days ago" means N days before THAT day, not N days before real
    today — a single today-anchored day_history (what compute_day_history
    below builds, for the live-tick case where "today" really is fixed)
    would give every historic day the exact same lookback value instead of
    each one's own. A day early enough in the picked range that its own
    window reaches before the first day actually fetched just comes back
    blank for that function — not enough history was fetched to answer it,
    same "blank rather than wrong" fallback as any other missing input.
    VALUE_AT_MAX_DAYS/VALUE_AT_MIN_DAYS/VALUE_AT_MAX_DATES/VALUE_AT_MIN_DATES
    aren't covered by this yet (still blank here, same as before this fix)
    — pass an explicit *day_history* (real-"today"-anchored; see
    compute_day_history) if a caller needs those to resolve instead.

    *day_history*, when the caller passes one explicitly, is used as-is for
    EVERY day instead of the self-contained per-day one above — this is
    what compute_day_history's own recursive call below does (a _DAYS-of-
    _DAYS reference resolves via nesting there, not this self-contained
    path) and what any future caller wanting classic "real today" semantics
    within a Formula Stats-shaped call would opt into.

    Returns:
        {symbol: {"display_name": str,
                  "columns": {column_name: {"daily": [(trade_date, value), ...],
                                             **{agg_name: float | None}}}}}

    "daily" backs the right-click day-by-day popup; the aggregate keys back
    the results table. A day whose row is missing a column the formula
    references (e.g. Sector/OR.High aren't in historic storage) evaluates to
    None for that stock/day via evaluate()'s own dict.get() fallback — still
    recorded in "daily" (so the popup can show it as missing), but excluded
    from every aggregate, so Count directly reports how many of the requested
    days actually had usable data.
    """
    by_symbol: dict = {}

    # Pre-compile every column's formula ONCE, outside the day/stock loop
    # below, rather than calling evaluate() (which re-derives a cache-key
    # signature from the token list on every single call) once per day per
    # stock. Profiling a realistic 215-stock/7-strategy/60-day batch found
    # that per-call signature rebuild costing more than the actual formula
    # evaluation combined — this loop can run tens of thousands of times for
    # a single Formula Stats/day-history request, so the saving is real, not
    # theoretical. See services.strategy_engine.evaluate_compiled.
    compiled_by_name = {c["name"]: get_compiled(c["formula"]) for c in columns}

    # Only figure out what the self-contained path needs to track when the
    # caller hasn't already supplied its own day_history (see this
    # function's own docstring) — skips the bookkeeping below entirely for
    # every column set that doesn't reference these functions at all.
    build_self_contained = day_history is None
    int_specs = _needed_int_day_specs(compiled_by_name) if build_self_contained else []
    date_specs = _needed_date_specs(compiled_by_name) if build_self_contained else []
    build_self_contained = build_self_contained and (int_specs or date_specs)
    symbol_history: dict = {}   # symbol -> [(trade_date, row_dict), ...], oldest first

    for day in range_response.get("days", []):
        trade_date = day["trade_date"]
        stocks = day.get("stocks", [])

        # One row_data dict per stock, keyed the same way live LMV rows are
        # (raw metric columns plus a "Scrip Name" entry) so evaluate()'s
        # dict.get() calls resolve identically to how they do against live
        # data. The historic snapshot's "symbol" (the canonical resolved
        # identifier, not the raw broker display name) is what's used for
        # "Scrip Name" here — closer to what a "[Col of X]" formula token
        # would actually name.
        all_dicts = []
        for stock in stocks:
            row_dict = dict(stock.get("metrics", {}))
            row_dict[SYMBOL_COLUMN] = stock.get("symbol")
            all_dicts.append(row_dict)

        agg_cache: dict = {}
        sym_index = build_symbol_index(all_dicts)

        for stock, row_dict in zip(stocks, all_dicts):
            symbol = stock.get("symbol")
            if not symbol:
                continue
            entry = by_symbol.setdefault(symbol, {
                "display_name": stock.get("display_name") or symbol,
                "columns": {c["name"]: {"daily": []} for c in columns},
            })
            this_day_history = day_history
            if build_self_contained:
                hist = symbol_history.setdefault(symbol, [])
                hist.append((trade_date, row_dict))
                this_day_history = _self_contained_day_history(hist, int_specs, date_specs, symbol)
            for col in columns:
                value = evaluate_compiled(compiled_by_name[col["name"]], row_dict, all_dicts,
                                          agg_cache=agg_cache, sym_index=sym_index,
                                          day_history=this_day_history)
                entry["columns"][col["name"]]["daily"].append((trade_date, value))

    for entry in by_symbol.values():
        for col_data in entry["columns"].values():
            numeric_values = [v for _, v in col_data["daily"] if isinstance(v, (int, float))]
            for agg_name, agg_fn in AGGREGATES.items():
                col_data[agg_name] = agg_fn(numeric_values) if numeric_values else None
            # Not one of the user-facing AGGREGATES checkboxes (Formula Stats
            # screen ignores it) — "daily" is chronological ascending (see
            # this function's own iteration over range_response["days"]), so
            # the first entry is the OLDEST day actually fetched. This is
            # what powers VALUE_DAYS_AGO/VALUE_ON_DATE (services.
            # strategy_engine's "Historic value (point lookup)" functions):
            # both fetch a window sized/dated so the oldest day IS the exact
            # day they want, then read this key instead of aggregating.
            numeric_daily = [(d, v) for d, v in col_data["daily"] if isinstance(v, (int, float))]
            col_data["First"] = numeric_daily[0][1] if numeric_daily else None

    return by_symbol


def _days_needed_for_date(target: date) -> int:
    """Calendar-day upper bound on how many *available* trade dates could
    exist between target and today, inclusive. get_range(N) returns the N
    most recent dates WITH data — requesting this many calendar days' worth
    guarantees the response reaches back through target (weekends/holidays
    just mean most of those N slots come back with no matching date, which
    is fine, if target isn't in the future). Clamped to at least 1."""
    return max((date.today() - target).days + 1, 1)


def fetch_range_response(range_fetcher, window) -> dict:
    """Resolve one *window* — a plain int (last N days) or a (date_from,
    date_to) ISO-date-string tuple (a fixed range, date_from == date_to for
    a single specific date — see VALUE_ON_DATE) — into the same
    {"days": [...]} shape api/lmv_snapshot_api.get_range returns, so every
    caller downstream (compute_stats via compute_day_history below, and
    components/formula_stats_panel.py's click-through history popup) can
    treat both window kinds identically.

    An int just calls range_fetcher(window) directly, unchanged. A tuple
    fetches enough days to cover date_from..today via the same
    range_fetcher, then filters the response down to date_from <=
    trade_date <= date_to — no separate "fetch a date range" API needed.
    """
    if isinstance(window, tuple):
        date_from_str, date_to_str = window
        days = _days_needed_for_date(date.fromisoformat(date_from_str))
        response = range_fetcher(days)
        filtered_days = [
            d for d in response.get("days", [])
            if date_from_str <= d.get("trade_date", "") <= date_to_str
        ]
        return {**response, "days": filtered_days}
    return range_fetcher(window)


def _window_day_count(window) -> int:
    """Largest number of most-recent trade dates *window* could need — a
    plain int is itself; a (date_from, date_to) tuple needs back through
    date_from (same bound fetch_range_response uses)."""
    if isinstance(window, tuple):
        return _days_needed_for_date(date.fromisoformat(window[0]))
    return int(window)


def _slice_window(full_response: dict, window) -> dict:
    """Carve one *window*'s {"days": [...]} out of a single larger
    get_range response. ``days`` is chronological ascending (oldest first —
    see compute_stats), so an int window is just the last N entries and a
    tuple window is the date-filtered subset — identical to what a
    dedicated fetch_range_response(range_fetcher, window) call would return,
    without the extra network round trip."""
    all_days = full_response.get("days", [])
    if isinstance(window, tuple):
        date_from_str, date_to_str = window
        days = [
            d for d in all_days
            if date_from_str <= d.get("trade_date", "") <= date_to_str
        ]
    else:
        n = int(window)
        days = all_days[-n:] if n > 0 else []
    return {**full_response, "days": days}


def _fetch_windows_single_pass(range_fetcher, windows, extra_by_window: dict | None = None) -> dict:
    """Resolve every distinct *window* with ONE range_fetcher call, sized to
    the largest window, then sliced per window (see _slice_window). See
    compute_day_history's docstring for why a fetch-per-window is a
    live-update-freezing liability on the LMV worker thread.

    *extra_by_window*: {window: N} — that window's slice also gets the N
    trading days BEFORE it (for an inner look-back, see
    compute_day_history); its "_window_dates" key then lists the dates of
    the window proper."""
    windows = list(windows)
    if not windows:
        return {}
    extra_by_window = extra_by_window or {}
    max_days = max(_window_day_count(w) + extra_by_window.get(w, 0) for w in windows)
    full_response = range_fetcher(max_days) if max_days > 0 else {"days": []}
    out = {}
    for w in windows:
        sliced = _slice_window(full_response, w)
        extra = extra_by_window.get(w, 0)
        if extra:
            all_days = full_response.get("days", [])
            window_dates = [d.get("trade_date") for d in sliced.get("days", [])]
            first = window_dates[0] if window_dates else None
            before = [d for d in all_days if first is None or d.get("trade_date", "") < first]
            sliced = {**sliced, "days": before[-extra:] + sliced.get("days", []), "_window_dates": window_dates}
        out[w] = sliced
    return out


def _inner_lookback_days(formula: list) -> int:
    """How many trading days of history *formula*'s own look-back functions
    need before the day it is evaluated on (largest int window; a date
    range needs back to its start). 0 when it has none."""
    from services.strategy_engine import get_compiled
    compiled = get_compiled(formula)
    if compiled is None:
        return 0
    needed = 0
    for _var, _agg, _col, window in compiled.day_specs:
        if isinstance(window, int):
            needed = max(needed, window)
        elif isinstance(window, tuple) and window and isinstance(window[0], str):
            try:
                needed = max(needed, _window_day_count(window))
            except ValueError:
                pass
    for _var, _col, _driver, window, _want_max in compiled.extreme_specs:
        needed = max(needed, window if isinstance(window, int) else _window_day_count(window))
    return needed


def _trim_to_window(computed: dict, window_dates) -> dict:
    """compute_stats output restricted to *window_dates* — the extra
    earlier days only fed the inner look-backs; aggregates and "First" are
    rebuilt over the window proper."""
    keep = set(window_dates or [])
    for entry in computed.values():
        for col_data in entry["columns"].values():
            col_data["daily"] = [(d, v) for d, v in col_data["daily"] if d in keep]
            numeric = [v for _, v in col_data["daily"] if isinstance(v, (int, float))]
            for agg_name, agg_fn in AGGREGATES.items():
                col_data[agg_name] = agg_fn(numeric) if numeric else None
            numeric_daily = [(d, v) for d, v in col_data["daily"] if isinstance(v, (int, float))]
            col_data["First"] = numeric_daily[0][1] if numeric_daily else None
    return computed


def compute_day_history(requests: list, range_fetcher) -> dict:
    """Resolve every (col_name, window, formula_tokens) request — as built
    by services.strategy_engine.collect_day_requests — into the lookup
    evaluate() needs for _DAYS functions and the VALUE_DAYS_AGO/VALUE_ON_DATE
    point lookups:

        {(col_name, window): {symbol: {agg_name: float | None}}}

    ``window`` is an int (_DAYS family, and VALUE_DAYS_AGO — both "last N
    days ending today") or a (date_from, date_to) tuple (VALUE_ON_DATE — a
    single fixed date, date_from == date_to) — see fetch_range_response,
    which resolves either into the same {"days": [...]} shape.

    *range_fetcher* is api/lmv_snapshot_api.get_range (injected so this stays
    network-free/unit-testable) — called ONCE total, for the single largest
    day count any window needs, with every window then sliced client-side
    from that one response (get_range(N) is just the N most recent days, so
    the last W days of a 60-day fetch == get_range(W)). This used to be one
    fetch per distinct ``window`` value: with a slow/unreachable backend
    that stalled the caller's thread (the LMV worker thread, which also
    drives live updates) for the HTTP timeout once PER window — a 3-strategy
    set with a _DAYS window plus a 60-day row-filter streak = two back-to-
    back 60s stalls and LMV "not responding" (issue #40).
    """
    by_window: dict = {}
    for col_name, window, formula in requests:
        by_window.setdefault(window, []).append((col_name, formula))

    # A requested formula can carry its OWN look-back — VALUE_DAYS_AGO(
    # [UPPER SD 1], 1) where UPPER SD 1 = AVG_DAYS([VAH], 20) + STDDEV_DAYS(
    # [VAH], 20). Evaluated over just the 2-day window, the inner 20-day
    # aggregates had no history and the whole value came back blank (issue
    # #128). Such a window is evaluated over that many extra earlier days
    # and its results then trimmed back to the window itself.
    extra_by_window = {
        window: max((_inner_lookback_days(formula) for _, formula in entries), default=0)
        for window, entries in by_window.items()
    }
    range_by_window = _fetch_windows_single_pass(range_fetcher, by_window.keys(), extra_by_window)

    out: dict = {}
    for window, entries in by_window.items():
        range_response = range_by_window[window]
        streaks = [(c, f) for c, f in entries if c.startswith(STREAK_REQUEST_PREFIX)]
        entries = [(c, f) for c, f in entries if not c.startswith(STREAK_REQUEST_PREFIX)]
        if streaks:
            out.update({
                (col_name, window): daily_by_symbol
                for col_name, daily_by_symbol in _compute_streak_dailies(streaks, range_response).items()
            })
        if not entries:
            continue
        columns = [{"name": col_name, "formula": formula} for col_name, formula in entries]
        computed = compute_stats(columns, range_response)
        if extra_by_window.get(window):
            computed = _trim_to_window(computed, range_response.get("_window_dates"))
        for col_name, _formula in entries:
            out[(col_name, window)] = {
                symbol: entry["columns"].get(col_name, {})
                for symbol, entry in computed.items()
            }
    return out


def _compute_streak_dailies(entries: list, range_response: dict) -> dict:
    """{col_name: {symbol: {"daily": [(trade_date, value), ...]}}} for row-
    filter streak requests (see services.strategy_engine.compute_streak).

    compute_streak only counts the run of truthy days that ends on the most
    recent day, so each stock is evaluated newest day first and stops at its
    first falsy day: "daily" holds that day plus the run after it, oldest
    first, which gives compute_streak the same Days True / Since / "≥N" as
    the full window. A stock true on every window day still gets every day.
    This replaces evaluating every row filter on every day for every stock
    (compute_stats), which was nearly all of an N-Day refresh's time once a
    few dozen row-filtered strategies were active: most stocks fail most
    filters, so they now cost one evaluation instead of 60-90 (issue #132).

    Each day is evaluated exactly as compute_stats would on the same
    *range_response*: that day's rows for "[Col of X]" and _ALL aggregates,
    and the stock's own history up to that day (within *range_response*)
    for look-back functions. Only days in the window proper
    (range_response["_window_dates"] when padded for an inner look-back)
    are evaluated; earlier days only feed those look-backs.
    """
    days = range_response.get("days", [])
    window_dates = range_response.get("_window_dates")
    keep = set(window_dates) if window_dates is not None else None

    # Per day, built only when some stock first needs that day.
    day_ctx: dict = {}

    def _ctx(i):
        ctx = day_ctx.get(i)
        if ctx is None:
            all_dicts = []
            for stock in days[i].get("stocks", []):
                row_dict = dict(stock.get("metrics", {}))
                row_dict[SYMBOL_COLUMN] = stock.get("symbol")
                all_dicts.append(row_dict)
            ctx = (all_dicts, build_symbol_index(all_dicts), {})
            day_ctx[i] = ctx
        return ctx

    # symbol -> [(trade_date, day_index, position in that day's stocks)], oldest first
    by_symbol: dict = {}
    for i, day in enumerate(days):
        for pos, stock in enumerate(day.get("stocks", [])):
            symbol = stock.get("symbol")
            if symbol:
                by_symbol.setdefault(symbol, []).append((day["trade_date"], i, pos))

    out: dict = {}
    for col_name, formula in entries:
        compiled = get_compiled(formula)
        int_specs = _needed_int_day_specs({col_name: compiled})
        date_specs = _needed_date_specs({col_name: compiled})
        needs_hist = bool(int_specs or date_specs)
        result: dict = {}
        for symbol, appearances in by_symbol.items():
            daily = []
            full_hist = None
            for k in range(len(appearances) - 1, -1, -1):
                trade_date, i, pos = appearances[k]
                if keep is not None and trade_date not in keep:
                    break
                all_dicts, sym_index, agg_cache = _ctx(i)
                row_dict = all_dicts[pos]
                this_day_history = None
                if needs_hist:
                    if full_hist is None:
                        full_hist = [(d, _ctx(j)[0][p]) for d, j, p in appearances]
                    this_day_history = _self_contained_day_history(
                        full_hist[:k + 1], int_specs, date_specs, symbol)
                value = evaluate_compiled(compiled, row_dict, all_dicts,
                                          agg_cache=agg_cache, sym_index=sym_index,
                                          day_history=this_day_history)
                daily.append((trade_date, value))
                if not value:
                    break
            daily.reverse()
            result[symbol] = {"daily": daily}
        out[col_name] = result
    return out
