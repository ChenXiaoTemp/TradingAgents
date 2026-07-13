"""Tushare Pro data vendor for mainland China A-shares.

The adapter talks to Tushare's HTTP API directly so the project does not need
the optional ``tushare`` Python package. Public tool functions return the same
string-oriented shapes as the existing vendors; ``get_ohlcv_dataframe`` is the
internal normalized frame used by local indicators and verification paths.
"""

from __future__ import annotations

import os
from datetime import datetime
from functools import lru_cache

import pandas as pd
import requests
from dateutil.relativedelta import relativedelta
from stockstats import wrap

from .errors import NoMarketDataError, VendorNotConfiguredError, VendorRateLimitError

API_BASE_URL = "https://api.tushare.pro"
REQUEST_TIMEOUT = 30


class TushareNotConfiguredError(VendorNotConfiguredError):
    """Raised when Tushare is selected without a token."""


class TushareRateLimitError(VendorRateLimitError):
    """Raised when Tushare reports a request-frequency limit."""


def get_api_token() -> str:
    token = os.getenv("TUSHARE_TOKEN") or os.getenv("TUSHARE_API_TOKEN")
    if not token:
        raise TushareNotConfiguredError(
            "TUSHARE_TOKEN environment variable is not set."
        )
    return token


def normalize_tushare_symbol(symbol: str) -> str:
    """Convert common/Yahoo A-share symbols to Tushare's ``000001.SZ`` form."""
    raw = symbol.strip().upper()
    if raw.endswith(".SS"):
        return raw[:-3] + ".SH"
    if raw.endswith((".SH", ".SZ", ".BJ")):
        return raw
    if raw.isdigit() and len(raw) == 6:
        if raw.startswith(("4", "8", "9")):
            suffix = ".BJ"
        elif raw.startswith(("5", "6", "68")):
            suffix = ".SH"
        else:
            suffix = ".SZ"
        return raw + suffix
    raise NoMarketDataError(
        symbol,
        raw,
        "Tushare provider currently supports mainland A-share .SH/.SZ/.BJ symbols only",
    )


def _compact_date(value: str) -> str:
    return datetime.strptime(value, "%Y-%m-%d").strftime("%Y%m%d")


@lru_cache(maxsize=512)
def _request_cached(
    api_name: str,
    params_items: tuple[tuple[str, str], ...],
    fields: str,
) -> tuple[tuple[str, ...], tuple[tuple[object, ...], ...]]:
    payload = {
        "api_name": api_name,
        "token": get_api_token(),
        "params": dict(params_items),
        "fields": fields,
    }
    response = requests.post(API_BASE_URL, json=payload, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    body = response.json()
    code = body.get("code", -1)
    message = str(body.get("msg") or "unknown Tushare error")
    if code != 0:
        lowered = message.lower()
        if code == 40204 or any(
            term in message for term in ("每分钟", "频率", "访问次数", "IP数量超限")
        ) or any(
            term in lowered for term in ("rate limit", "too many requests")
        ):
            raise TushareRateLimitError(f"Tushare rate limit exceeded: {message}")
        if any(term in lowered for term in ("token", "api key", "apikey")):
            raise TushareNotConfiguredError(f"Tushare token rejected: {message}")
        raise ValueError(f"Tushare {api_name} request failed ({code}): {message}")

    data = body.get("data") or {}
    response_fields = tuple(data.get("fields") or ())
    items = tuple(tuple(row) for row in (data.get("items") or ()))
    return response_fields, items


def _request(api_name: str, params: dict | None = None, fields: list[str] | None = None) -> pd.DataFrame:
    clean_params = tuple(
        sorted((str(k), str(v)) for k, v in (params or {}).items() if v not in (None, ""))
    )
    field_string = ",".join(fields or [])
    response_fields, items = _request_cached(api_name, clean_params, field_string)
    return pd.DataFrame(items, columns=list(response_fields))


def get_ohlcv_dataframe(symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
    """Return normalized, ascending daily OHLCV for a mainland A-share."""
    ts_code = normalize_tushare_symbol(symbol)
    fields = ["ts_code", "trade_date", "open", "high", "low", "close", "vol", "amount"]
    api_name = "index_daily" if ts_code in {"000001.SH", "399001.SZ", "899050.BJ"} else "daily"
    frame = _request(
        api_name,
        {
            "ts_code": ts_code,
            "start_date": _compact_date(start_date),
            "end_date": _compact_date(end_date),
        },
        fields,
    )
    if frame.empty:
        raise NoMarketDataError(
            symbol, ts_code, f"no {api_name} rows between {start_date} and {end_date}"
        )

    frame = frame.rename(
        columns={
            "trade_date": "Date",
            "open": "Open",
            "high": "High",
            "low": "Low",
            "close": "Close",
            "vol": "Volume",
            "amount": "Amount",
        }
    )
    frame["Date"] = pd.to_datetime(frame["Date"], format="%Y%m%d", errors="coerce")
    numeric = ["Open", "High", "Low", "Close", "Volume", "Amount"]
    for column in numeric:
        if column in frame:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    # Tushare daily volume is in lots (手); normalize to shares like yfinance.
    frame["Volume"] = frame["Volume"] * 100
    frame = frame.dropna(subset=["Date", "Close"]).sort_values("Date").reset_index(drop=True)
    if frame.empty:
        raise NoMarketDataError(symbol, ts_code, "daily response contained no usable rows")
    return frame


def get_stock(symbol: str, start_date: str, end_date: str) -> str:
    frame = get_ohlcv_dataframe(symbol, start_date, end_date)
    printable = frame.copy()
    printable["Date"] = printable["Date"].dt.strftime("%Y-%m-%d")
    header = (
        f"# Tushare daily stock data for {normalize_tushare_symbol(symbol)} "
        f"from {start_date} to {end_date}\n"
        f"# Total records: {len(printable)}\n"
        "# Volume is normalized from lots to shares; prices are unadjusted.\n\n"
    )
    return header + printable.to_csv(index=False)


_INDICATOR_DESCRIPTIONS = {
    "close_50_sma": "50-day simple moving average",
    "close_200_sma": "200-day simple moving average",
    "close_10_ema": "10-day exponential moving average",
    "macd": "MACD line",
    "macds": "MACD signal line",
    "macdh": "MACD histogram",
    "rsi": "relative strength index",
    "boll": "Bollinger middle band",
    "boll_ub": "Bollinger upper band",
    "boll_lb": "Bollinger lower band",
    "atr": "average true range",
    "vwma": "volume-weighted moving average",
    "mfi": "money flow index",
}


def get_indicator(symbol: str, indicator: str, curr_date: str, look_back_days: int = 30) -> str:
    if indicator not in _INDICATOR_DESCRIPTIONS:
        raise ValueError(
            f"Indicator {indicator} is not supported. Choose from: {list(_INDICATOR_DESCRIPTIONS)}"
        )
    end = datetime.strptime(curr_date, "%Y-%m-%d")
    start = end - relativedelta(years=5)
    frame = get_ohlcv_dataframe(symbol, start.strftime("%Y-%m-%d"), curr_date)
    stock = wrap(frame.copy())
    stock[indicator]
    cutoff = end - relativedelta(days=look_back_days)
    selected = stock[stock["Date"] >= cutoff][["Date", indicator]].copy()
    selected["Date"] = pd.to_datetime(selected["Date"]).dt.strftime("%Y-%m-%d")
    selected[indicator] = selected[indicator].round(4)
    return (
        f"## {indicator} from Tushare OHLCV ({selected['Date'].min()} to {curr_date})\n\n"
        + selected.to_csv(index=False)
        + f"\n{_INDICATOR_DESCRIPTIONS[indicator]}."
    )


def get_instrument_identity(ticker: str) -> dict[str, str]:
    ts_code = normalize_tushare_symbol(ticker)
    fields = ["ts_code", "name", "industry", "market", "exchange", "list_status"]
    frame = _request("stock_basic", {"ts_code": ts_code}, fields)
    if frame.empty:
        raise NoMarketDataError(ticker, ts_code, "no stock_basic row")
    row = frame.iloc[0]
    return {
        "company_name": str(row.get("name") or ""),
        "industry": str(row.get("industry") or ""),
        "sector": str(row.get("market") or ""),
        "exchange": str(row.get("exchange") or ""),
        "quote_type": "EQUITY",
    }


def _latest_row(frame: pd.DataFrame, date_columns=("ann_date", "trade_date", "end_date")) -> dict:
    if frame.empty:
        return {}
    for column in date_columns:
        if column in frame:
            frame = frame.sort_values(column, ascending=False)
            break
    return frame.iloc[0].dropna().to_dict()


def get_fundamentals(ticker: str, curr_date: str | None = None) -> str:
    ts_code = normalize_tushare_symbol(ticker)
    curr_date = curr_date or datetime.now().strftime("%Y-%m-%d")
    compact = _compact_date(curr_date)
    identity = _request(
        "stock_basic",
        {"ts_code": ts_code},
        ["ts_code", "name", "area", "industry", "market", "exchange", "list_date"],
    )
    company = _request(
        "stock_company",
        {"ts_code": ts_code},
        ["ts_code", "com_name", "chairman", "manager", "province", "city", "employees", "main_business"],
    )
    daily = _request(
        "daily_basic",
        {"ts_code": ts_code, "end_date": compact, "start_date": _compact_date((datetime.strptime(curr_date, "%Y-%m-%d") - relativedelta(days=30)).strftime("%Y-%m-%d"))},
        ["ts_code", "trade_date", "close", "turnover_rate", "volume_ratio", "pe_ttm", "pb", "ps_ttm", "dv_ttm", "total_mv", "circ_mv"],
    )
    start = (datetime.strptime(curr_date, "%Y-%m-%d") - relativedelta(years=2)).strftime("%Y-%m-%d")
    indicators = _request(
        "fina_indicator",
        {"ts_code": ts_code, "start_date": _compact_date(start), "end_date": compact},
        ["ts_code", "ann_date", "end_date", "eps", "bps", "roe", "roa", "grossprofit_margin", "netprofit_margin", "current_ratio", "debt_to_assets", "netprofit_yoy", "tr_yoy", "ocfps"],
    )
    if "ann_date" in indicators:
        indicators = indicators[indicators["ann_date"].fillna("") <= compact]
    sections = {
        "Company identity": _latest_row(identity),
        "Company profile": _latest_row(company),
        "Latest daily valuation": _latest_row(daily),
        "Latest reported financial indicators": _latest_row(indicators),
    }
    if not any(sections.values()):
        raise NoMarketDataError(ticker, ts_code, "no fundamental rows")
    lines = [f"# Tushare fundamentals for {ts_code}", f"# As of {curr_date}"]
    for title, values in sections.items():
        lines.extend(["", f"## {title}"])
        lines.extend(f"- {key}: {value}" for key, value in values.items())
    return "\n".join(lines)


def _statement(api_name: str, ticker: str, freq: str, curr_date: str | None) -> str:
    ts_code = normalize_tushare_symbol(ticker)
    curr_date = curr_date or datetime.now().strftime("%Y-%m-%d")
    end = datetime.strptime(curr_date, "%Y-%m-%d")
    start = end - relativedelta(years=5)
    statement_fields = {
        "balancesheet": [
            "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type",
            "total_share", "money_cap", "accounts_receiv", "inventories", "total_cur_assets",
            "fix_assets", "total_nca", "total_assets", "st_borr", "lt_borr", "acct_payable",
            "total_cur_liab", "total_ncl", "total_liab", "total_hldr_eqy_exc_min_int",
            "total_hldr_eqy_inc_min_int", "update_flag",
        ],
        "cashflow": [
            "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type",
            "n_cashflow_act", "n_cashflow_inv_act", "n_cash_flows_fnc_act", "n_incr_cash_cash_equ",
            "c_cash_equ_beg_period", "c_cash_equ_end_period", "free_cashflow", "update_flag",
        ],
        "income": [
            "ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "comp_type",
            "basic_eps", "diluted_eps", "total_revenue", "revenue", "total_cogs", "oper_cost",
            "sell_exp", "admin_exp", "fin_exp", "rd_exp", "operate_profit", "total_profit",
            "income_tax", "n_income", "n_income_attr_p", "ebit", "ebitda", "update_flag",
        ],
    }
    frame = _request(
        api_name,
        {
            "ts_code": ts_code,
            "start_date": start.strftime("%Y%m%d"),
            "end_date": end.strftime("%Y%m%d"),
            "report_type": "1",
        },
        statement_fields[api_name],
    )
    if "ann_date" in frame:
        frame = frame[frame["ann_date"].fillna("") <= end.strftime("%Y%m%d")]
    if freq.lower() == "annual" and "end_date" in frame:
        frame = frame[frame["end_date"].astype(str).str.endswith("1231")]
    if frame.empty:
        raise NoMarketDataError(ticker, ts_code, f"no {api_name} rows before {curr_date}")
    if "end_date" in frame:
        frame = frame.sort_values(["end_date", "ann_date"], ascending=False)
    frame = frame.drop_duplicates(subset=[c for c in ("end_date", "report_type") if c in frame])
    return (
        f"# Tushare {api_name} for {ts_code} ({freq}), announcements through {curr_date}\n\n"
        + frame.to_csv(index=False)
    )


def get_balance_sheet(ticker: str, freq: str = "quarterly", curr_date: str | None = None) -> str:
    return _statement("balancesheet", ticker, freq, curr_date)


def get_cashflow(ticker: str, freq: str = "quarterly", curr_date: str | None = None) -> str:
    return _statement("cashflow", ticker, freq, curr_date)


def get_income_statement(ticker: str, freq: str = "quarterly", curr_date: str | None = None) -> str:
    return _statement("income", ticker, freq, curr_date)
