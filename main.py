from __future__ import annotations

import math
import os
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

APP_TZ = ZoneInfo("Asia/Taipei")
CACHE_TTL_SECONDS = 5 * 60
DEFAULT_SYMBOLS = ["0050.TW", "2330.TW", "00878.TW", "VOO"]
HISTORY_DAYS = 30
HISTORY_FETCH_PERIOD = "3mo"

# symbol -> {"expires_at": float, "payload": dict}
QUOTE_CACHE: dict[str, dict[str, Any]] = {}

app = FastAPI(title="Stock & ETF Dashboard API")
app.mount("/static", StaticFiles(directory="static"), name="static")


def now_taipei() -> datetime:
    return datetime.now(APP_TZ)


def iso_now() -> str:
    return now_taipei().isoformat(timespec="seconds")


def normalize_symbol(raw: str) -> tuple[str | None, str | None]:
    symbol = (raw or "").strip().upper()
    if not symbol:
        return None, "代碼不能空白，請輸入例如 0050、2330.TW、VOO、QQQ。"
    if len(symbol) > 20:
        return None, f"代碼「{raw}」格式不正確，長度過長。"

    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-^=")
    if any(ch not in allowed for ch in symbol):
        return None, f"代碼「{raw}」格式不正確，請輸入例如 0050、2330.TW、VOO、QQQ。"

    if symbol.isdigit():
        symbol = f"{symbol}.TW"

    # Basic sanity: must contain at least one alphanumeric.
    if not any(ch.isalnum() for ch in symbol):
        return None, f"代碼「{raw}」格式不正確，請輸入例如 0050、2330.TW、VOO、QQQ。"

    return symbol, None


def detect_market(symbol: str) -> str:
    return "TW" if symbol.endswith(".TW") else "US"


def safe_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        if isinstance(value, float) and math.isnan(value):
            return None
        num = float(value)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except Exception:
        return None


def round_price(value: float | None) -> float | None:
    if value is None:
        return None
    return round(value, 2)


def make_error_item(symbol: str | None, message: str, source: str = "none") -> dict[str, Any]:
    return {
        "ok": False,
        "symbol": symbol,
        "name": None,
        "market": detect_market(symbol) if symbol else None,
        "currency": None,
        "latest_close": None,
        "change_amount": None,
        "change_percent": None,
        "ma5": None,
        "ma20": None,
        "history_30d": [],
        "history_days": 0,
        "updated_at": iso_now(),
        "source": source,
        "message": message,
    }


def get_cache(symbol: str) -> dict[str, Any] | None:
    entry = QUOTE_CACHE.get(symbol)
    if not entry:
        return None
    if entry.get("expires_at", 0) <= time.time():
        return None
    payload = dict(entry["payload"])
    payload["source"] = "cache"
    # Keep original updated_at to reflect when data was actually fetched.
    return payload


def set_cache(symbol: str, payload: dict[str, Any]) -> None:
    QUOTE_CACHE[symbol] = {
        "expires_at": time.time() + CACHE_TTL_SECONDS,
        "payload": payload,
    }


def extract_close_series(history: pd.DataFrame) -> pd.Series:
    if history is None or history.empty:
        return pd.Series(dtype="float64")

    if "Close" not in history.columns:
        # yfinance usually returns Close, but be defensive.
        return pd.Series(dtype="float64")

    close = history["Close"]
    # In some cases yfinance may return a DataFrame for Close.
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]

    close = pd.to_numeric(close, errors="coerce").dropna()
    close.index = pd.to_datetime(close.index)
    close = close.sort_index()
    return close


def fetch_name_and_currency(symbol: str) -> tuple[str, str | None]:
    ticker = yf.Ticker(symbol)
    name = symbol
    currency = None

    # Best-effort metadata. Quote calculation does not depend on this.
    try:
        info = ticker.get_info()
        if isinstance(info, dict):
            name = (
                info.get("shortName")
                or info.get("longName")
                or info.get("displayName")
                or name
            )
            currency = info.get("currency") or info.get("financialCurrency")
    except Exception:
        pass

    return str(name), (str(currency).upper() if currency else None)


def build_quote_payload(symbol: str) -> dict[str, Any]:
    ticker = yf.Ticker(symbol)
    try:
        history = ticker.history(period=HISTORY_FETCH_PERIOD, interval="1d", auto_adjust=False)
    except Exception as e:
        return make_error_item(
            symbol,
            f"目前連線不穩或資料來源暫時無法使用（{symbol}），請稍後再試。",
            source="none",
        )

    close_series = extract_close_series(history)
    if close_series.empty:
        return make_error_item(
            symbol,
            f"找不到代碼「{symbol}」的價格資料，請確認代碼是否正確（台股可輸入 0050，美股可輸入 VOO）。",
            source="none",
        )

    # Need at least latest close.
    latest_close_raw = safe_float(close_series.iloc[-1])
    if latest_close_raw is None:
        return make_error_item(
            symbol,
            f"找不到代碼「{symbol}」的有效收盤價資料，請稍後再試。",
            source="none",
        )

    prev_close_raw = safe_float(close_series.iloc[-2]) if len(close_series) >= 2 else None

    change_amount_raw = None
    change_percent_raw = None
    if prev_close_raw is not None and prev_close_raw != 0:
        change_amount_raw = latest_close_raw - prev_close_raw
        change_percent_raw = (change_amount_raw / prev_close_raw) * 100

    ma5_series = close_series.rolling(window=5).mean()
    ma20_series = close_series.rolling(window=20).mean()

    ma5_latest = safe_float(ma5_series.iloc[-1]) if len(close_series) >= 5 else None
    ma20_latest = safe_float(ma20_series.iloc[-1]) if len(close_series) >= 20 else None

    history_slice = close_series.tail(HISTORY_DAYS)
    ma5_slice = ma5_series.reindex(history_slice.index)

    history_30d: list[dict[str, Any]] = []
    for idx, close_value in history_slice.items():
        date_str = pd.Timestamp(idx).strftime("%Y-%m-%d")
        ma5_value = safe_float(ma5_slice.get(idx))
        history_30d.append(
            {
                "date": date_str,
                "close": round_price(safe_float(close_value)),
                "ma5": round_price(ma5_value),
            }
        )

    name, currency = fetch_name_and_currency(symbol)

    message = None
    notes: list[str] = []
    if ma5_latest is None:
        notes.append("MA5 資料不足")
    if ma20_latest is None:
        notes.append("MA20 資料不足")
    if change_amount_raw is None or change_percent_raw is None:
        notes.append("缺少前一交易日資料，無法計算漲跌")
    if len(history_30d) < HISTORY_DAYS:
        notes.append(f"僅取得 {len(history_30d)} 個交易日資料")
    if notes:
        message = "；".join(notes) + "。"

    payload: dict[str, Any] = {
        "ok": True,
        "symbol": symbol,
        "name": name,
        "market": detect_market(symbol),
        "currency": currency,
        "latest_close": round_price(latest_close_raw),
        "change_amount": round_price(change_amount_raw),
        "change_percent": round_price(change_percent_raw),
        "ma5": round_price(ma5_latest),
        "ma20": round_price(ma20_latest),
        "history_30d": history_30d,
        "history_days": len(history_30d),
        "updated_at": iso_now(),
        "source": "live",
        "message": message,
    }
    return payload


def get_quote(symbol_input: str) -> dict[str, Any]:
    symbol, err = normalize_symbol(symbol_input)
    if err:
        return make_error_item(symbol_input.strip().upper() if symbol_input else None, err)

    assert symbol is not None

    cached = get_cache(symbol)
    if cached is not None:
        return cached

    try:
        payload = build_quote_payload(symbol)
    except Exception:
        # Last-resort safety net: never crash the API.
        stale = QUOTE_CACHE.get(symbol)
        if stale and "payload" in stale:
            payload = dict(stale["payload"])
            payload["source"] = "cache"
            payload["message"] = (
                (payload.get("message") + " " if payload.get("message") else "")
                + "暫時使用快取資料，剛剛更新失敗。"
            ).strip()
            return payload
        return make_error_item(
            symbol,
            f"查詢「{symbol}」時發生暫時性問題，請稍後再試。",
            source="none",
        )

    # Cache only successful payloads. (Errors are not cached to allow quick retry.)
    if payload.get("ok"):
        set_cache(symbol, payload)
    else:
        # If fetch failed but we have stale cache, serve stale cache as rescue.
        stale = QUOTE_CACHE.get(symbol)
        if stale and "payload" in stale:
            rescued = dict(stale["payload"])
            rescued["source"] = "cache"
            rescued["message"] = (
                (rescued.get("message") + " " if rescued.get("message") else "")
                + "暫時使用快取資料，剛剛更新失敗。"
            ).strip()
            return rescued

    return payload


def parse_symbols(symbols: str | None) -> list[str]:
    if not symbols:
        return []
    # Support comma-separated input; ignore empty segments.
    parts = [p for p in (s.strip() for s in symbols.split(",")) if p]
    # Deduplicate while preserving order (after normalization key).
    seen: set[str] = set()
    result: list[str] = []
    for p in parts:
        normalized, _ = normalize_symbol(p)
        key = normalized or p.strip().upper()
        if key in seen:
            continue
        seen.add(key)
        result.append(p)
    return result


@app.get("/api/quotes")
def api_quotes(symbols: str = Query(default="", description="逗號分隔代碼，例如 0050,2330.TW,VOO")):
    requested = parse_symbols(symbols)
    if not requested:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "requested_at": iso_now(),
                "results": [],
                "errors": [
                    {
                        "symbol": None,
                        "message": "請提供至少一個代碼，例如：/api/quotes?symbols=0050,VOO",
                    }
                ],
            },
        )

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str | None]] = []

    for raw in requested:
        item = get_quote(raw)
        if item.get("ok"):
            results.append(item)
        else:
            # Keep a compact error entry and also allow frontend to render card-level error if desired.
            errors.append({"symbol": item.get("symbol") or raw, "message": item.get("message")})
            # Also include the failed item in results? Spec shows errors array; keep both clear by
            # returning failed item only in errors. Frontend can map by symbol.
            # (No extra action.)

    return {
        "ok": True,
        "requested_at": iso_now(),
        "results": results,
        "errors": errors,
    }


@app.get("/api/dashboard")
def api_dashboard():
    # Fixed default set per SPEC.
    return api_quotes(",".join(DEFAULT_SYMBOLS))


@app.get("/")
def index():
    index_path = "static/index.html"
    try:
        return FileResponse(index_path)
    except Exception:
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "message": "後端已啟動。請將前端檔案放在 static/index.html 後再由瀏覽器開啟首頁。",
            },
        )


@app.get("/health")
def health():
    return {"ok": True, "time": iso_now()}
