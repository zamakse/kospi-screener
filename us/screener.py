"""미국 S&P 100 연속 음봉 스크리너 (일봉·주봉) — 코스피 스크리너와 같은 원리

- 음봉: 종가 < 시가
- 조건: 가장 최근 봉부터 거꾸로 세어 음봉이 THRESHOLD개 이상 연속
- 기준 시세: Yahoo Finance 일봉(정규장, 분할 반영), 실패 시 Stooq. 프리·애프터마켓 미반영
- 장중(미국 정규장 마감 전)에 실행하면 진행 중인 오늘 봉은 빼고 직전 확정 봉까지만 봅니다
"""
import csv
import io
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

HERE = Path(__file__).parent
CONFIG = {
    "연속_음봉_최소": 6,
    "누적등락률_상한_퍼센트": 0,
    "평균거래대금_하한_달러": 100_000_000,
    "구간_봉수": 10,
    "구간_음봉_최소": None,
}
_cfg = HERE / "config.json"
if _cfg.exists():
    CONFIG.update(json.loads(_cfg.read_text(encoding="utf-8")))
THRESHOLD = int(CONFIG["연속_음봉_최소"])
MAX_DROP = CONFIG["누적등락률_상한_퍼센트"]
MIN_TRADING_VALUE = int(CONFIG["평균거래대금_하한_달러"])
AVG_DAYS = 20
WINDOW = int(CONFIG["구간_봉수"])
WINDOW_MIN = CONFIG["구간_음봉_최소"]
WORKERS = 6

KST = timezone(timedelta(hours=9))
NY = ZoneInfo("America/New_York")
S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36"

# 종목 목록·상장시장: us/universe.json (S&P 100 구성종목, 편입·편출 시 이 파일만 고치면 됨)
UNIVERSE = json.loads((HERE / "universe.json").read_text(encoding="utf-8"))


def get(url, **kw):
    for i in range(3):
        try:
            r = S.get(url, timeout=20, **kw)
            r.raise_for_status()
            return r
        except Exception:
            if i == 2:
                raise
            time.sleep(2 * (i + 1))


def fetch_yahoo(sym):
    j = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=6mo&interval=1d").json()
    res = j["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    bars = []
    for t, o, h, l, c, v in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"], q["volume"]):
        if None in (o, c, v):
            continue
        d = datetime.fromtimestamp(t, NY).strftime("%Y%m%d")
        bars.append({"date": d, "open": o, "high": h, "low": l, "close": c, "volume": int(v)})
    reg_end = (res.get("meta", {}).get("currentTradingPeriod") or {}).get("regular", {}).get("end")
    return bars, reg_end


def fetch_stooq(sym):
    txt = get(f"https://stooq.com/q/d/l/?s={sym.lower().replace('-', '.')}.us&i=d").text
    rows = list(csv.DictReader(io.StringIO(txt)))[-130:]
    bars = [{"date": r["Date"].replace("-", ""), "open": float(r["Open"]), "high": float(r["High"]),
             "low": float(r["Low"]), "close": float(r["Close"]), "volume": int(float(r["Volume"]))} for r in rows]
    return bars, None


def fetch_daily(sym):
    errs = []
    for fn in (fetch_yahoo, fetch_stooq):
        try:
            bars, reg_end = fn(sym)
            if len(bars) > 30:
                return bars, reg_end, fn.__name__
            errs.append(f"{fn.__name__}: {len(bars)}봉")
        except Exception as e:
            errs.append(f"{fn.__name__}: {e!r}")
    raise RuntimeError(" / ".join(errs))


def drop_unfinished(bars, reg_end, now_utc):
    """미국 정규장 마감 전이면 진행 중인 오늘 봉 제거"""
    today_ny = now_utc.astimezone(NY)
    if bars and bars[-1]["date"] == today_ny.strftime("%Y%m%d"):
        close_at = today_ny.replace(hour=16, minute=0, second=0, microsecond=0)
        if reg_end:
            close_at = max(close_at, datetime.fromtimestamp(reg_end, NY)) if datetime.fromtimestamp(reg_end, NY).date() == today_ny.date() else close_at
        if today_ny < close_at + timedelta(minutes=20):
            return bars[:-1], True
    return bars, False


def to_weekly(bars):
    weeks = {}
    for b in bars:
        if b["volume"] == 0:
            continue
        y, w, _ = datetime.strptime(b["date"], "%Y%m%d").isocalendar()
        k = (y, w)
        if k not in weeks:
            weeks[k] = dict(b)
        else:
            wk = weeks[k]
            wk["high"] = max(wk["high"], b["high"])
            wk["low"] = min(wk["low"], b["low"])
            wk["close"] = b["close"]
            wk["volume"] += b["volume"]
            wk["date"] = b["date"]
    return [weeks[k] for k in sorted(weeks)]


def bearish_streak(bars):
    n = 0
    for b in reversed(bars):
        if b["volume"] > 0 and b["close"] < b["open"]:
            n += 1
        else:
            break
    return n


def bearish_in_window(bars, window):
    live = [b for b in bars if b["volume"] > 0]
    w = live[-window:]
    cnt = sum(1 for b in w if b["close"] < b["open"])
    prev = live[-window - 1:-window]
    base = prev[0]["close"] if prev else (w[0]["open"] if w else None)
    drop = round((w[-1]["close"] / base - 1) * 100, 2) if w and base else None
    return cnt, len(w), drop


def describe(bars, n):
    first = bars[-n]
    base = bars[-n - 1]["close"] if len(bars) > n else first["open"]
    last = bars[-1]["close"]
    return {"streak": n, "capped": n == len(bars), "start_date": first["date"],
            "drop_pct": round((last / base - 1) * 100, 2) if base else None, "close": round(last, 2)}


def fmt_date(d):
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


def main():
    now = datetime.now(timezone.utc)
    targets = {s["symbol"]: s for s in UNIVERSE["stocks"]}

    def work(sym):
        try:
            bars, reg_end, src = fetch_daily(sym)
            bars, dropped = drop_unfinished(bars, reg_end, now)
            return sym, bars, src, dropped, None
        except Exception as e:
            return sym, None, None, False, repr(e)

    with ThreadPoolExecutor(WORKERS) as ex:
        rows = list(ex.map(work, targets))

    ok = [r for r in rows if r[1]]
    if not ok:
        raise RuntimeError("시세 수집 전부 실패: " + "; ".join(f"{r[0]} {r[4]}" for r in rows[:5]))
    market_date = max(r[1][-1]["date"] for r in ok)
    intraday = any(r[3] for r in ok)
    sources = sorted({r[2] for r in ok})

    daily, weekly, daily_win, weekly_win, failed, stale = [], [], [], [], [], 0
    filtered_by_drop = 0
    near = {"daily": [], "weekly": []}
    for sym, bars, src, _, err in rows:
        if err or not bars:
            failed.append({"symbol": sym, "error": err})
            continue
        if bars[-1]["date"] != market_date or bars[-1]["volume"] == 0:
            stale += 1
            continue
        info = targets[sym]
        tv = int(bars[-1]["close"] * bars[-1]["volume"])
        hist = [b["close"] * b["volume"] for b in bars[:-1] if b["volume"] > 0][-AVG_DAYS:]
        avg_tv = int(sum(hist) / len(hist)) if hist else 0
        common = {"code": sym, "name": info["name"], "exchange": info["exchange"],
                  "nasdaq": info["exchange"] == "NASDAQ", "trading_value": tv, "avg_trading_value": avg_tv,
                  "low_liquidity": avg_tv < MIN_TRADING_VALUE}
        for dest, dest_win, series in ((daily, daily_win, bars), (weekly, weekly_win, to_weekly(bars))):
            cnt, wlen, wdrop = bearish_in_window(series, WINDOW)
            n = bearish_streak(series)
            if THRESHOLD - 2 <= n < THRESHOLD:
                near["daily" if series is bars else "weekly"].append({**common, **describe(series, n),
                    "recent_bars": [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in b.items()} for b in series[-n - 2:]]})
            if n >= THRESHOLD:
                d = describe(series, n)
                if MAX_DROP is not None and d["drop_pct"] is not None and d["drop_pct"] >= MAX_DROP:
                    filtered_by_drop += 1
                else:
                    dest.append({**common, **d, "bearish_in_window": cnt,
                                 "recent_bars": [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in b.items()} for b in series[-n - 2:]]})
            if WINDOW_MIN is not None and wlen == WINDOW and cnt >= int(WINDOW_MIN):
                dest_win.append({**common, "bearish_in_window": cnt, "window": WINDOW, "streak": n,
                                 "drop_pct": wdrop, "close": round(series[-1]["close"], 2)})

    key = lambda r: (r["low_liquidity"], -r["streak"], r["drop_pct"] if r["drop_pct"] is not None else 0)
    daily.sort(key=key)
    weekly.sort(key=key)
    wkey = lambda r: (r["low_liquidity"], -r["bearish_in_window"], -r["avg_trading_value"])
    daily_win.sort(key=wkey)
    weekly_win.sort(key=wkey)

    if len(failed) > len(targets) * 0.2:
        raise RuntimeError(f"시세 수집 실패 {len(failed)}/{len(targets)}건 — 중단. 예: {failed[:3]}")

    result = {
        "generated_at": now.astimezone(KST).isoformat(timespec="seconds"),
        "market_date": fmt_date(market_date),
        "intraday_bar_dropped": intraday,
        "threshold": THRESHOLD,
        "config": CONFIG,
        "universe": UNIVERSE.get("name"),
        "universe_as_of": UNIVERSE.get("as_of"),
        "excluded_by_drop_filter": filtered_by_drop,
        "basis": "Yahoo Finance 일봉(미국 정규장, 분할 반영, 배당 미조정). 프리·애프터마켓 미반영. 날짜는 미국 동부 기준. 주봉 마지막 봉은 진행 중인 이번 주",
        "sources": sources,
        "universe_count": len(targets),
        "skipped_stale": stale,
        "failed_count": len(failed),
        "failed": failed,
        "daily": daily,
        "weekly": weekly,
        "near_daily": sorted(near["daily"], key=key),
        "near_weekly": sorted(near["weekly"], key=key),
        "daily_window": daily_win,
        "weekly_window": weekly_win,
    }

    out = HERE.parent / "results" / "us"
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, ensure_ascii=False, indent=1)
    (out / "latest.json").write_text(text, encoding="utf-8")
    (out / f"{result['market_date']}.json").write_text(text, encoding="utf-8")
    print(f"{result['market_date']} 대상 {len(targets)} / 일봉 {len(daily)} / 주봉 {len(weekly)} / 실패 {len(failed)} / 출처 {sources}")


if __name__ == "__main__":
    sys.exit(main())
