"""
Stateful live data reader + merger for the Live Master View.

Pulls the three broker sources and merges them exactly like
``master_generator.generate_master`` (same join keys and column layout), but
optimised for the live polling loop:

  * Sharekhan is the fast-moving source (live DDE prices) — re-read every tick.
  * ReliableSoftware and NiftyInvest change slowly — re-read only every
    ``slow_interval_s`` seconds and cached in between.
  * On Windows a cached-handle :class:`~services.com_reader.ExcelLiveReader`
    avoids re-acquiring the Excel COM handle on every tick.

This object is designed to run on a worker thread.  Call :meth:`start` once on
that thread (initialises COM), :meth:`read_merged` per tick, and :meth:`stop`
when finished.  It carries no Qt dependency so it is trivially testable.
"""

import time


def merge_broker_sources(
    sk_headers: list, sk_rows: list,
    rs_headers: list, rs_rows: list,
    ni_headers: list, ni_rows: list,
    ext_headers: list, ext_rows: list,
    mp_headers: list, mp_rows: list,
    name_to_symbol: dict,
    ext_row_hook=None,
) -> tuple[list, list]:
    """The one true join/merge — same join keys and column layout as
    master_generator.generate_master, shared by LiveDataReader.read_merged()
    (live LMV) and services.historic_lmv_merge.read_merged_static (one-shot
    historical LMV) so both produce byte-identical headers for the same
    inputs. Sharekhan rows are the backbone; every other source is looked up
    by its resolved symbol and left blank where missing.

    ``ext_row_hook(pk, sk_row, ext_row) -> ext_row``, if given, runs once per
    matched Sharekhan row before its ExternalImport columns are extracted —
    used only by the live reader to blend in today's live tick
    (see apply_live_overlay); the static historical path leaves it None and
    takes ext_row as-is.
    """
    from services.master_generator import (
        _MP_DATA_INDICES, _MP_FK_IDX, _NI_DATA_INDICES, _NI_FK_IDX,
        _RS_DATA_INDICES, _RS_FK_IDX, _SK_PK_IDX, _normalise, _strip_rolling_suffix,
    )

    rs_lookup: dict = {}
    for row in rs_rows:
        full_name = _strip_rolling_suffix(_normalise(row[_RS_FK_IDX]))
        sym = name_to_symbol.get(full_name.lower())
        # File-mode ReliableSoftware rows carry a full company name that must
        # resolve through the Script Name config table first. DB-mode rows
        # (services.broker_db_source.read_reliable_software_db) carry the
        # already-resolved symbol directly instead — that never matches a
        # config full-name key, so it falls through to here and is used as
        # the join key as-is, same as NiftyInvest/MarketProfile/ExternalImport.
        key = _normalise(sym).upper() if sym else full_name.upper()
        if key:
            rs_lookup[key] = row

    ni_lookup: dict = {}
    for row in ni_rows:
        ni_lookup[_normalise(row[_NI_FK_IDX]).upper()] = row

    # External import: column A (index 0) is already the resolved symbol
    # (same shape in both "file" and "database" source modes — see
    # screens.data_import._validate_external_import_headers and
    # services.external_import_source._fetch), column B is Display Name,
    # column C onward (index 2+) are the data columns.
    ext_data_indices = list(range(2, len(ext_headers))) if len(ext_headers) > 2 else []
    ext_lookup: dict = {}
    if ext_rows and ext_headers:
        for row in ext_rows:
            if not row:
                continue
            key = _normalise(row[0]).upper()
            if key:
                ext_lookup[key] = row

    mp_lookup: dict = {}
    for row in mp_rows:
        key = _normalise(row[_MP_FK_IDX]).upper()
        if key:
            mp_lookup[key] = row

    out_headers = list(sk_headers)
    for i in _RS_DATA_INDICES:
        out_headers.append(rs_headers[i] if i < len(rs_headers) else "")
    for i in _NI_DATA_INDICES:
        out_headers.append(ni_headers[i] if i < len(ni_headers) else "")
    for i in ext_data_indices:
        out_headers.append(ext_headers[i] if i < len(ext_headers) else "")
    for i in _MP_DATA_INDICES:
        out_headers.append(mp_headers[i] if i < len(mp_headers) else "")

    merged = []
    for sk_row in sk_rows:
        pk = _normalise(sk_row[_SK_PK_IDX]).upper()
        out_row = list(sk_row)
        rs_row = rs_lookup.get(pk)
        for i in _RS_DATA_INDICES:
            out_row.append(rs_row[i] if rs_row and i < len(rs_row) else None)
        ni_row = ni_lookup.get(pk)
        for i in _NI_DATA_INDICES:
            out_row.append(ni_row[i] if ni_row and i < len(ni_row) else None)
        ext_row = ext_lookup.get(pk)
        if ext_row and ext_row_hook is not None:
            ext_row = ext_row_hook(pk, sk_row, ext_row)
        for i in ext_data_indices:
            out_row.append(ext_row[i] if ext_row and i < len(ext_row) else None)
        mp_row = mp_lookup.get(pk)
        for i in _MP_DATA_INDICES:
            out_row.append(mp_row[i] if mp_row and i < len(mp_row) else None)
        merged.append(out_row)

    return out_headers, merged


# How long a failed live Excel read may be bridged with the last good live read.
_COM_GRACE_SECONDS = 20.0


class LiveDataReader:
    def __init__(self, sharekhan_path, reliable_path, nifty_paths,
                 script_name_data, expiry_date=None,
                 use_com=False, slow_interval_s: float = 1.0,
                 clock=time.monotonic, external_path=None,
                 market_profile_path=None, external_mode: str = "file",
                 reliable_mode: str = "file", nifty_mode: str = "file",
                 market_profile_mode: str = "file"):
        self._sharekhan_path   = sharekhan_path
        self._reliable_path    = reliable_path
        # nifty_paths may be a single path (str) or a list — NiftyInvest is
        # the one broker that supports multiple files (see
        # services.file_reader.read_nifty_invest_multi).
        self._nifty_paths      = (
            [nifty_paths] if isinstance(nifty_paths, str) else list(nifty_paths or [])
        )
        self._external_path    = external_path
        # "file" reads external_path via read_external_import; "database"
        # instead computes the same (headers, rows) shape from stored
        # historic uploads via services.external_import_source — see
        # _read_slow_sources. Either way the output shape is identical, so
        # the ext-join logic below never needs to know which mode is active.
        self._external_mode    = external_mode
        self._market_profile_path = market_profile_path
        # Independent File/DB mode per source — screens.data_import currently
        # drives all three (plus external_mode above) with a single combined
        # UI toggle, but each is its own flag here so this reader stays
        # testable/usable per-source in isolation. "database" reads
        # services.broker_db_source instead of the source's own file — see
        # _read_reliable / _read_nifty / _read_market_profile.
        self._reliable_mode         = reliable_mode
        self._nifty_mode            = nifty_mode
        self._market_profile_mode   = market_profile_mode
        self._script_name_data = script_name_data
        self._expiry_date      = expiry_date
        self._use_com          = use_com
        self._slow_interval_s  = slow_interval_s
        self._clock            = clock   # injectable for tests

        # Cached slow-source results: (headers, rows)
        self._rs_cache = None
        self._ni_cache = None
        self._ext_cache = None
        self._mp_cache = None
        self._slow_stamp = None   # monotonic time of last slow refresh

        # Per-symbol live-overlay baseline (database mode only) — see
        # _read_external and the overlay step in read_merged.
        self._live_baseline_cache: dict = {}

        # Historic ExternalImport ("database" mode) snapshot-per-day cache,
        # scoped to this reader's lifetime (i.e. this LMV session) — avoids
        # re-fetching up to FORMULA_LOOKBACK_DAYS of already-finalized
        # historic snapshots over HTTP on every slow-source refresh.
        self._ext_snapshot_cache: dict = {}

        # services.broker_db_source cache for Reliable/Nifty/MarketProfile's
        # "database" mode — all three (when active) read the same last-
        # trading-day LMV snapshot, so this dict (keyed by that date) makes
        # the underlying GET fire once per session, not once per broker per
        # slow-source refresh. The date itself is resolved once and cached
        # too — it needs a holidays_api call, no reason to repeat that every
        # ~1s tick for a value that can't change mid-session.
        self._broker_db_snapshot_cache: dict = {}
        self._db_trade_date_cache = None

        # Cached symbol-resolution map (rebuilt only when script data changes).
        self._name_to_symbol = None

        # Cached COM reader (created lazily on the worker thread).
        self._excel = None

        # Non-empty while use_com is on but the Sharekhan read had to fall back
        # to the on-disk file — whose DDE prices are never flushed, i.e. stale.
        # Read by the UI thread for the status bar (plain str: atomic swap).
        self.sharekhan_warning = ""
        self._warned_reason = None

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Initialise COM on the calling thread, if available."""
        if self._use_com:
            from services.com_reader import ExcelLiveReader
            self._excel = ExcelLiveReader()
            self._excel.init_thread()

    def stop(self) -> None:
        """Release COM handles on the calling thread."""
        if self._excel is not None:
            self._excel.close()
            self._excel = None

    # ── Reading ───────────────────────────────────────────────────────────────

    def _read_sharekhan(self):
        from services.file_reader import (
            read_sharekhan, _SHAREKHAN_HEADERS, _SHAREKHAN_HEADER_ROW,
            _SHAREKHAN_OPTIONAL_HEADERS,
        )
        if self._use_com and self._excel is not None:
            result = self._excel.read_workbook_sheet(
                self._sharekhan_path, _SHAREKHAN_HEADERS, _SHAREKHAN_HEADER_ROW,
                _SHAREKHAN_OPTIONAL_HEADERS,
            )
            if result is not None:
                self.sharekhan_warning = ""
                self._warned_reason = None
                return result
            self._note_com_fallback(self._excel.last_failure)
            # A brief COM hiccup: keep serving the last live read rather than
            # re-parsing the (stale, slow-to-read) workbook file every tick.
            last_good = getattr(self._excel, "last_good", None)
            cached = last_good(self._sharekhan_path, _COM_GRACE_SECONDS) if last_good else None
            if cached is not None:
                return cached
        elif self._use_com:
            self._note_com_fallback("COM reader not started")
        return read_sharekhan(self._sharekhan_path)

    def _note_com_fallback(self, reason: str) -> None:
        """The live Excel read failed and the stale on-disk copy is about to
        be used — surface that instead of silently showing frozen prices.
        Logged once per distinct reason (not per ~200ms tick)."""
        reason = reason or "unknown reason"
        self.sharekhan_warning = reason
        if reason != self._warned_reason:
            self._warned_reason = reason
            try:
                from services.error_logging import error_logger
                error_logger.warning(
                    "LMV: live Excel (COM) read of the Sharekhan workbook failed, "
                    "falling back to the saved file (prices will be stale): %s", reason)
            except Exception:
                pass

    def _db_trade_date(self):
        if self._db_trade_date_cache is None:
            from services.broker_db_source import last_trading_day
            self._db_trade_date_cache = last_trading_day()
        return self._db_trade_date_cache

    def _read_reliable(self):
        if self._reliable_mode == "database":
            from services.broker_db_source import read_reliable_software_db
            return read_reliable_software_db(
                self._db_trade_date(), snapshot_cache=self._broker_db_snapshot_cache)
        from services.file_reader import (
            read_reliable_software, _RELIABLE_COLS, _RELIABLE_HEADER_ROW,
        )
        if self._use_com and self._excel is not None:
            result = self._excel.read_workbook_sheet(
                self._reliable_path, _RELIABLE_COLS, _RELIABLE_HEADER_ROW
            )
            if result is not None:
                return result
        return read_reliable_software(self._reliable_path)

    def _read_nifty(self):
        if self._nifty_mode == "database":
            from services.broker_db_source import read_nifty_invest_db
            return read_nifty_invest_db(
                self._db_trade_date(), snapshot_cache=self._broker_db_snapshot_cache)
        from services.file_reader import read_nifty_invest_multi
        return read_nifty_invest_multi(self._nifty_paths)

    def _read_market_profile(self):
        if self._market_profile_mode == "database":
            from services.broker_db_source import read_market_profile_db
            return read_market_profile_db(
                self._db_trade_date(), snapshot_cache=self._broker_db_snapshot_cache)
        from services.file_reader import read_market_profile
        return read_market_profile(self._market_profile_path) if self._market_profile_path else ([], [])

    def _read_slow_sources(self, force: bool = False):
        """Refresh Reliable + Nifty + External + MarketProfile if the slow
        interval has elapsed."""
        now = self._clock()
        due = (
            force
            or self._slow_stamp is None
            or (now - self._slow_stamp) >= self._slow_interval_s
        )
        if due:
            self._rs_cache  = self._read_reliable()
            self._ni_cache  = self._read_nifty()
            self._ext_cache = self._read_external()
            self._mp_cache  = self._read_market_profile()
            self._slow_stamp = now

    def _read_external(self):
        if self._external_mode == "database":
            from services.external_import_source import (
                read_external_import_db_with_live_baseline,
            )
            headers, rows, live_baselines = read_external_import_db_with_live_baseline(
                snapshot_cache=self._ext_snapshot_cache)
            self._live_baseline_cache = live_baselines
            return headers, rows
        self._live_baseline_cache = {}
        from services.file_reader import read_external_import
        return read_external_import(self._external_path) if self._external_path else ([], [])

    def read_merged(self, force_slow: bool = False) -> tuple[list, list[list]]:
        """
        Read the sources and return (headers, merged_rows).

        Sharekhan is always re-read; Reliable/Nifty come from the slow cache
        unless ``force_slow`` is set or the slow interval has elapsed.
        """
        from services.master_generator import _build_script_name_lookup, _normalise, _SK_PK_IDX
        from services.formula_engine import CODE_TO_INDEX, _to_float
        from services.live_formula import apply_live_overlay

        sk_headers, sk_rows = self._read_sharekhan()
        self._read_slow_sources(force=force_slow)
        rs_headers, rs_rows = self._rs_cache
        ni_headers, ni_rows = self._ni_cache
        ext_headers, ext_rows = self._ext_cache if self._ext_cache else ([], [])
        mp_headers, mp_rows = self._mp_cache if self._mp_cache else ([], [])

        # Strip expiry date suffix from Sharekhan Scrip Names
        if self._expiry_date is not None:
            expiry_str = self._expiry_date.strftime("%d-%b-%Y").upper()
            for sk_row in sk_rows:
                scrip = _normalise(sk_row[_SK_PK_IDX])
                if scrip.upper().endswith(expiry_str):
                    sk_row[_SK_PK_IDX] = scrip[:-len(expiry_str)].strip()

        if self._name_to_symbol is None:
            self._name_to_symbol = _build_script_name_lookup(self._script_name_data)
        name_to_symbol = self._name_to_symbol

        def _live_overlay_hook(pk, sk_row, ext_row):
            # ext_row[0] is the row's own "Symbol" column, i.e. the same
            # backend symbol string formula_engine's live baseline is keyed
            # by — NOT pk (Sharekhan's own resolved join key, a different
            # string space).
            if not (self._external_mode == "database" and self._live_baseline_cache):
                return ext_row
            baseline = self._live_baseline_cache.get(ext_row[0])
            if baseline is None:
                return ext_row
            live = {
                "diffpcnt": _to_float(sk_row[2]),
                "current":  _to_float(sk_row[3]),
                "open":     _to_float(sk_row[4]),
                "avg_rate": _to_float(sk_row[8]),
                "qty":      _to_float(sk_row[12]),
            }
            overlay = apply_live_overlay(baseline, live)
            if not overlay:
                return ext_row
            # Copy — ext_row is shared across every sk_row that resolves to
            # this symbol, and reused across ticks until the next slow
            # refresh; never mutate in place.
            ext_row = list(ext_row)
            for code, v in overlay.items():
                idx = 2 + CODE_TO_INDEX[code]
                if idx < len(ext_row):
                    ext_row[idx] = round(v, 4)
            return ext_row

        return merge_broker_sources(
            sk_headers, sk_rows, rs_headers, rs_rows, ni_headers, ni_rows,
            ext_headers, ext_rows, mp_headers, mp_rows, name_to_symbol,
            ext_row_hook=_live_overlay_hook,
        )
