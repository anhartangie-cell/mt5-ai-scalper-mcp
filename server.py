import json
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import MetaTrader5 as mt5
import requests
from bs4 import BeautifulSoup
from duckduckgo_search import DDGS
from mcp.server.fastmcp import FastMCP

# تهيئة خادم MCP
mcp = FastMCP("MT5-AI-Scalper-Trader")

# مسار قاعدة بيانات التعلم الذاتي (تُنشأ تلقائياً بجانب الملف)
DB_PATH = Path(__file__).parent / "ai_trading_memory.db"


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trade_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            symbol TEXT,
            timeframe TEXT,
            direction TEXT,
            lot REAL,
            entry_price REAL,
            spread_at_entry INTEGER,
            exit_price REAL,
            profit_usd REAL,
            ai_reasoning TEXT,
            market_context TEXT,
            lesson_learned TEXT
        )
    """)
    conn.commit()
    conn.close()


init_db()


def ensure_mt5_connected() -> tuple[bool, str]:
    """يتحقق من اتصال MT5 ويقوم بتهيئته عند الحاجة."""
    if not mt5.initialize():
        return False, f"فشل الاتصال بـ MT5: {mt5.last_error()}"
    return True, "متصل بنجاح"


# ==========================================
# 1. أدوات الاتصال وقراءة بيانات السوق الخام
# ==========================================

@mcp.tool()
def mt5_account_status() -> str:
    """جلب معلومات حساب MT5 الحالي (الرصيد، الإيكويتي، الرافعة، الصفقات المفتوحة)."""
    ok, msg = ensure_mt5_connected()
    if not ok:
        return json.dumps({"error": msg}, ensure_ascii=False)

    info = mt5.account_info()
    if info is None:
        return json.dumps({"error": "تعذر قراءة بيانات الحساب"}, ensure_ascii=False)

    positions = mt5.positions_get()
    open_pos = []
    if positions:
        for p in positions:
            open_pos.append({
                "ticket": p.ticket,
                "symbol": p.symbol,
                "type": "BUY" if p.type == 0 else "SELL",
                "volume": p.volume,
                "open_price": p.price_open,
                "current_price": p.price_current,
                "profit_usd": round(p.profit, 2),
                "comment": p.comment,
            })

    return json.dumps({
        "login": info.login,
        "server": info.server,
        "balance": info.balance,
        "equity": info.equity,
        "margin_free": info.margin_free,
        "leverage": info.leverage,
        "currency": info.currency,
        "open_positions_count": len(open_pos),
        "open_positions": open_pos,
    }, ensure_ascii=False, indent=2)


@mcp.tool()
def mt5_get_raw_candles(symbol: str = "XAUUSD", timeframe: str = "M1", count: int = 20) -> str:
    """
    قراءة بيانات الشموع الخام (OHLC + Tick Volume + Spread) بدون مؤشرات تقليدية
    لتحليل السلوك السعري اللحظي والزخم (Micro-Price Action) بواسطة الذكاء الاصطناعي.
    timeframe: 'M1' أو 'M5'
    """
    ok, msg = ensure_mt5_connected()
    if not ok:
        return json.dumps({"error": msg}, ensure_ascii=False)

    if not mt5.symbol_select(symbol, True):
        return json.dumps({"error": f"الرمز {symbol} غير متاح في Market Watch"}, ensure_ascii=False)

    tf_map = {
        "M1": mt5.TIMEFRAME_M1,
        "M5": mt5.TIMEFRAME_M5,
    }
    tf = tf_map.get(timeframe.upper(), mt5.TIMEFRAME_M1)
    rates = mt5.copy_rates_from_pos(symbol, tf, 0, count)
    tick = mt5.symbol_info_tick(symbol)
    sym_info = mt5.symbol_info(symbol)

    if rates is None or len(rates) == 0 or tick is None or sym_info is None:
        return json.dumps({"error": f"تعذر جلب بيانات الشموع للرمز {symbol}"}, ensure_ascii=False)

    candles = []
    for r in rates:
        body = round(r["close"] - r["open"], sym_info.digits)
        total_range = round(r["high"] - r["low"], sym_info.digits)
        candles.append({
            "time_utc": datetime.fromtimestamp(r["time"], tz=timezone.utc).strftime("%H:%M:%S"),
            "open": r["open"],
            "high": r["high"],
            "low": r["low"],
            "close": r["close"],
            "body_move": body,
            "range": total_range,
            "tick_volume": int(r["tick_volume"]),
            "spread_points": int(r["spread"]),
        })

    current_spread = int(round((tick.ask - tick.bid) / sym_info.point))

    return json.dumps({
        "symbol": symbol,
        "timeframe": timeframe.upper(),
        "digits": sym_info.digits,
        "point": sym_info.point,
        "live_bid": tick.bid,
        "live_ask": tick.ask,
        "current_spread_points": current_spread,
        "candles": candles,
    }, ensure_ascii=False, indent=2)


# ==========================================
# 2. أدوات التداول السريع (Scalping Execution)
# ==========================================

@mcp.tool()
def mt5_open_scalp_trade(
    symbol: str = "XAUUSD",
    direction: str = "BUY",
    lot: float = 0.01,
    tp_points: int = 80,
    sl_points: int = 120,
    max_spread_points: int = 35,
    ai_reasoning: str = "AI micro-structure entry",
) -> str:
    """
    فتح صفقة سكالبينج سريعة على MT5 مع فلتر سبريد لحماية الأرباح الصغيرة.
    """
    ok, msg = ensure_mt5_connected()
    if not ok:
        return json.dumps({"error": msg}, ensure_ascii=False)

    if not mt5.symbol_select(symbol, True):
        return json.dumps({"error": f"الرمز {symbol} غير موجود"}, ensure_ascii=False)

    sym_info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if sym_info is None or tick is None:
        return json.dumps({"error": "تعذر قراءة السعر اللحظي"}, ensure_ascii=False)

    spread_points = int(round((tick.ask - tick.bid) / sym_info.point))
    if spread_points > max_spread_points:
        return json.dumps({
            "status": "REJECTED_HIGH_SPREAD",
            "reason": f"السبريد الحالي ({spread_points} نقطة) أعلى من الحد المسموح ({max_spread_points} نقطة). تم إلغاء الصفقة لحماية الرصيد.",
        }, ensure_ascii=False)

    direction = direction.upper()
    if direction == "BUY":
        order_type = mt5.ORDER_TYPE_BUY
        price = tick.ask
        sl = round(price - sl_points * sym_info.point, sym_info.digits) if sl_points > 0 else 0.0
        tp = round(price + tp_points * sym_info.point, sym_info.digits) if tp_points > 0 else 0.0
    elif direction == "SELL":
        order_type = mt5.ORDER_TYPE_SELL
        price = tick.bid
        sl = round(price + sl_points * sym_info.point, sym_info.digits) if sl_points > 0 else 0.0
        tp = round(price - tp_points * sym_info.point, sym_info.digits) if tp_points > 0 else 0.0
    else:
        return json.dumps({"error": "direction يجب أن تكون BUY أو SELL"}, ensure_ascii=False)

    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": float(lot),
        "type": order_type,
        "price": price,
        "sl": sl,
        "tp": tp,
        "deviation": 20,
        "magic": 20261224,
        "comment": "AI_MCP_Scalp",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }

    result = mt5.order_send(request)
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        # تجربة FOK في حال لم يدعم البروكر IOC
        request["type_filling"] = mt5.ORDER_FILLING_FOK
        result = mt5.order_send(request)

    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        return json.dumps({
            "status": "FAILED",
            "retcode": result.retcode if result else None,
            "comment": result.comment if result else str(mt5.last_error()),
        }, ensure_ascii=False)

    return json.dumps({
        "status": "EXECUTED",
        "ticket": result.order,
        "symbol": symbol,
        "direction": direction,
        "lot": lot,
        "price": result.price,
        "sl": sl,
        "tp": tp,
        "spread_at_entry": spread_points,
        "ai_reasoning": ai_reasoning,
    }, ensure_ascii=False, indent=2)


@mcp.tool()
def mt5_close_profit_positions(min_profit_usd: float = 0.05) -> str:
    """
    إغلاق أي صفقة مفتوحة حققت ربحاً بالسنتات يساوي أو يتجاوز min_profit_usd (مثلاً 0.05 أو 0.15 دولار).
    """
    ok, msg = ensure_mt5_connected()
    if not ok:
        return json.dumps({"error": msg}, ensure_ascii=False)

    positions = mt5.positions_get()
    if not positions:
        return json.dumps({"status": "NO_OPEN_POSITIONS"}, ensure_ascii=False)

    closed = []
    for p in positions:
        if p.profit >= min_profit_usd:
            tick = mt5.symbol_info_tick(p.symbol)
            if not tick:
                continue
            close_type = mt5.ORDER_TYPE_SELL if p.type == 0 else mt5.ORDER_TYPE_BUY
            close_price = tick.bid if p.type == 0 else tick.ask
            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "position": p.ticket,
                "symbol": p.symbol,
                "volume": p.volume,
                "type": close_type,
                "price": close_price,
                "deviation": 20,
                "magic": 20261224,
                "comment": "AI_Cent_TP",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
            res = mt5.order_send(req)
            closed.append({
                "ticket": p.ticket,
                "symbol": p.symbol,
                "profit_usd": round(p.profit, 2),
                "closed": res is not None and res.retcode == mt5.TRADE_RETCODE_DONE,
            })

    return json.dumps({"closed_positions": closed}, ensure_ascii=False, indent=2)


# ==========================================
# 3. أدوات الإنترنت والأخبار العامة والتعلم الحر
# ==========================================

@mcp.tool()
def fetch_forex_economic_calendar() -> str:
    """
    جلب أجندة الأخبار الاقتصادية العامة اليومية من ForexFactory (FairEconomy JSON Feed).
    يستخدمها الوكيل لمعرفة أوقات الأخبار العالية التأثير (High Impact).
    """
    url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    try:
        resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        events = resp.json()
        # نعرض الأخبار المهمة (High / Medium) لكي لا تستهلك سياق الوكيل
        filtered = [
            {
                "title": e.get("title"),
                "country": e.get("country"),
                "date": e.get("date"),
                "impact": e.get("impact"),
                "forecast": e.get("forecast"),
                "previous": e.get("previous"),
            }
            for e in events
            if e.get("impact") in ("High", "Medium")
        ]
        return json.dumps({"events_count": len(filtered), "events": filtered[:25]}, ensure_ascii=False, indent=2)
    except Exception as e:
        return json.dumps({"error": f"تعذر جلب الأجندة الاقتصادية: {str(e)}"}, ensure_ascii=False)


@mcp.tool()
def fetch_live_forex_news_rss(query: str = "XAUUSD gold forex news") -> str:
    """
    جلب أحدث أخبار الفوركس والذهب من خلاصة الأخبار العامة (Google News RSS) بدون الحاجة لمفتاح API.
    """
    url = f"https://news.google.com/rss/search?q={requests.utils.quote(query)}&hl=en-US&gl=US&ceid=US:en"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        items = []
        for item in root.findall(".//item")[:10]:
            title = item.find("title").text if item.find("title") is not None else ""
            pub_date = item.find("pubDate").text if item.find("pubDate") is not None else ""
            link = item.find("link").text if item.find("link") is not None else ""
            items.append({"title": title, "published": pub_date, "link": link})
        return json.dumps({"query": query, "articles": items}, ensure_ascii=False, indent=2)
    except Exception as e:
        return json.dumps({"error": f"تعذر جلب الأخبار: {str(e)}"}, ensure_ascii=False)


@mcp.tool()
def ai_web_learn_search(topic: str, max_results: int = 5) -> str:
    """
    أداة بحث حر على الإنترنت ليتعلم وكيل الذكاء الاصطناعي أي بيانات، أبحاث تداول كمي،
    تدفق أوامر (Order Flow)، أو تحليلات لحظية متاحة للعموم.
    """
    try:
        with DDGS() as ddgs:
            results = list(ddgs.text(topic, max_results=max_results))
        return json.dumps({"topic": topic, "results": results}, ensure_ascii=False, indent=2)
    except Exception as e:
        return json.dumps({"error": f"خطأ في البحث الحر: {str(e)}"}, ensure_ascii=False)


# ==========================================
# 4. أدوات الذاكرة والتدريب الذاتي (Self-Training)
# ==========================================

@mcp.tool()
def log_trade_lesson(
    symbol: str,
    timeframe: str,
    direction: str,
    lot: float,
    entry_price: float,
    spread_at_entry: int,
    exit_price: float,
    profit_usd: float,
    ai_reasoning: str,
    market_context: str,
    lesson_learned: str,
) -> str:
    """
    تسجيل تفاصيل الصفقة والدرس المستفاد في قاعدة بيانات SQLite ليتعلم الوكيل منها في الصفقات القادمة.
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO trade_journal
        (timestamp, symbol, timeframe, direction, lot, entry_price, spread_at_entry, exit_price, profit_usd, ai_reasoning, market_context, lesson_learned)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now(timezone.utc).isoformat(),
            symbol,
            timeframe,
            direction,
            lot,
            entry_price,
            spread_at_entry,
            exit_price,
            profit_usd,
            ai_reasoning,
            market_context,
            lesson_learned,
        ),
    )
    conn.commit()
    conn.close()
    return json.dumps({"status": "SAVED", "message": "تم حفظ الدرس في ذاكرة التدريب بنجاح."}, ensure_ascii=False)


@mcp.tool()
def get_training_lessons(limit: int = 15) -> str:
    """
    استرجاع آخر الدروس المسجلة من الصفقات السابقة لتحسين قرارات الوكيل وتجنب الأخطاء المتكررة.
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT * FROM trade_journal ORDER BY id DESC LIMIT ?", (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return json.dumps({"lessons_count": len(rows), "lessons": rows}, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
