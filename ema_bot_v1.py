import os, sys, json, time, fcntl
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import requests
import pandas as pd

# ---------------------------------------------------------------
# Папка с данными бота на сервере: токен (.env), состояние, журнал
# ---------------------------------------------------------------
DATA_DIR = os.path.expanduser(os.environ.get("RSI_DATA", "~/rsi-data"))
os.makedirs(DATA_DIR, exist_ok=True)


def load_env():
    path = os.path.join(DATA_DIR, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_env()
TOKEN = os.environ.get("TG_TOKEN", "")
CHAT = os.environ.get("TG_CHAT", "")
STATE_FILE = os.path.join(DATA_DIR, "ema_state.json")
LOCK_FILE = os.path.join(DATA_DIR, "ema.lock")
LOG_FILE = os.path.join(DATA_DIR, "ema.log")

# ---------------------------------------------------------------
# ЧТО ОТСЛЕЖИВАЕМ: имя -> (источник, тикер)
# Запасные варианты, которые можно добавить:
#   "GBPUSD": ("yahoo", "GBPUSD=X"),   "USDJPY": ("yahoo", "USDJPY=X"),
#   "ETHUSD": ("binance", "ETHUSDT"),  "SILVER": ("yahoo", "SI=F"),
# ---------------------------------------------------------------
INSTRUMENTS = {
    "XAUUSD": ("yahoo", "GC=F"),
    "BTCUSD": ("binance", "BTCUSDT"),
    "EURUSD": ("yahoo", "EURUSD=X"),
    "USDCAD": ("yahoo", "USDCAD=X"),
}

# Таймфрейм: "15m", "1h" или "4h". Для отдельного инструмента можно задать свой:
# TF_OVERRIDE = {"BTCUSD": "1h"}
TIMEFRAME = "4h"
TF_OVERRIDE = {}
TF_MIN = {"15m": 15, "1h": 60, "4h": 240}

# ---------------------------------------------------------------
# СКОЛЬЗЯЩИЕ СРЕДНИЕ И СИГНАЛЫ
# ---------------------------------------------------------------
EMA_FAST, EMA_MID, EMA_SLOW = 9, 21, 50
SEND = {
    "9x21": True,      # быстрая пересекла среднюю: основной сигнал
    "21x50": True,     # средняя пересекла медленную: возможная смена тренда
    "9x50": False,     # быстрая пересекла медленную (обычно лишнее)
}
ONLY_WITH_TREND = True   # 9x21 присылать, только если EMA21 уже на нужной стороне от EMA50

# --- отправка ---
LATE_MINUTES = 10        # после скольких минут опоздания добавлять пометку
MAX_CATCHUP = 6          # сколько пропущенных свечей проверять, если бот был недоступен

# --- тихие часы по времени Штутгарта ---
QUIET_START = (23, 30)   # с 23:30
QUIET_END = (6, 0)       # до 6:00
QUIET_MODE = "drop"      # "drop" = не отправлять, "silent" = отправлять без звука

# --- дневная сводка ---
SUMMARY_HOUR = 8         # час отправки по времени Штутгарта


def tg(text, silent=False):
    for attempt in range(3):
        try:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                              json={"chat_id": CHAT, "text": text,
                                    "disable_notification": silent}, timeout=20)
            if r.status_code == 429:
                time.sleep(int(r.json().get("parameters", {}).get("retry_after", 5)))
                continue
            r.raise_for_status()
            return
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(3)


def is_quiet():
    t = datetime.now(ZoneInfo("Europe/Berlin"))
    now = (t.hour, t.minute)
    return now >= QUIET_START or now < QUIET_END


# ---------------------------------------------------------------
# Данные
# ---------------------------------------------------------------
def fx_offset_4h():
    # Как у MetaTrader и TradingView на форексе: сутки начинаются в 17:00 по Нью-Йорку,
    # 4-часовые свечи идут от этого времени. Зимой смещение 2h, летом 1h.
    off = datetime.now(ZoneInfo("America/New_York")).utcoffset().total_seconds() / 3600
    start_hour_utc = int((17 - off) % 24)
    return f"{start_hour_utc % 4}h"


def get_binance(sym, interval, limit):
    for host in ("data-api.binance.vision", "api.binance.com"):
        try:
            r = requests.get(f"https://{host}/api/v3/klines",
                             params={"symbol": sym, "interval": interval, "limit": limit},
                             timeout=20)
            r.raise_for_status()
            d = r.json()
            idx = pd.to_datetime([k[0] for k in d], unit="ms", utc=True)
            return pd.DataFrame({"open": [float(k[1]) for k in d],
                                 "high": [float(k[2]) for k in d],
                                 "low": [float(k[3]) for k in d],
                                 "close": [float(k[4]) for k in d]}, index=idx)
        except Exception:
            continue
    raise RuntimeError("Binance недоступен")


def get_yahoo(ticker, interval, rng):
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                     params={"interval": interval, "range": rng},
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    idx = pd.to_datetime(res["timestamp"], unit="s", utc=True)
    q = res["indicators"]["quote"][0]
    return pd.DataFrame({"open": q["open"], "high": q["high"],
                         "low": q["low"], "close": q["close"]},
                        index=idx, dtype="float64").dropna()


def to_4h(df):
    out = df.resample("4h", offset=fx_offset_4h()).agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"})
    return out.dropna()


def fetch(spec, tf):
    kind, ticker = spec
    if kind == "binance":
        if tf == "4h":
            return to_4h(get_binance(ticker, "1h", 1000))
        return get_binance(ticker, tf, 500)
    if tf == "4h":
        return to_4h(get_yahoo(ticker, "1h", "180d"))
    return get_yahoo(ticker, tf, "30d" if tf == "15m" else "60d")


# ---------------------------------------------------------------
# Скользящие средние и пересечения
# ---------------------------------------------------------------
def emas(close):
    return tuple(close.ewm(span=n, adjust=False).mean()
                 for n in (EMA_FAST, EMA_MID, EMA_SLOW))


def cross(a, b, k):
    d1 = a.iloc[k - 1] - b.iloc[k - 1]
    d0 = a.iloc[k] - b.iloc[k]
    if d1 <= 0 < d0:
        return "up"
    if d1 >= 0 > d0:
        return "down"
    return None


def alignment(e, k):
    a, b, c = (float(x.iloc[k]) for x in e)
    if a > b > c:
        return "Строй линий: 9 > 21 > 50 (вверх)"
    if a < b < c:
        return "Строй линий: 9 < 21 < 50 (вниз)"
    return "Линии перепутаны: чёткого тренда нет"


def detect(e, k):
    e9, e21, e50 = e
    found = []
    for key, a, b, na, nb in (("9x21", e9, e21, EMA_FAST, EMA_MID),
                              ("21x50", e21, e50, EMA_MID, EMA_SLOW),
                              ("9x50", e9, e50, EMA_FAST, EMA_SLOW)):
        if not SEND[key]:
            continue
        d = cross(a, b, k)
        if d is None:
            continue
        with_trend = (e21.iloc[k] > e50.iloc[k]) if d == "up" else (e21.iloc[k] < e50.iloc[k])
        if key == "9x21" and ONLY_WITH_TREND and not with_trend:
            continue
        found.append((key, d, na, nb, bool(with_trend)))
    return found


# ---------------------------------------------------------------
# Сообщения
# ---------------------------------------------------------------
def stamp(bar, mins):
    berlin = ZoneInfo("Europe/Berlin")
    b = bar.astimezone(berlin)
    e = (bar + pd.Timedelta(minutes=mins)).astimezone(berlin)
    return f"{b.strftime('%d.%m %H:%M')}–{e.strftime('%H:%M')}"


def late(bar, mins):
    m = int((datetime.now(timezone.utc) - (bar + pd.Timedelta(minutes=mins))).total_seconds() / 60)
    if m < LATE_MINUTES:
        return ""
    return f"\n⏱ найден с опозданием {m // 60} ч {m % 60} мин"


def fmt_price(p):
    if p >= 1000:
        return f"{p:,.1f}".replace(",", " ")
    if p >= 100:
        return f"{p:.2f}"
    if p >= 10:
        return f"{p:.3f}"
    return f"{p:.5f}"


def event_line(key, d, na, nb, with_trend):
    up = d == "up"
    s = f"{'🟢' if up else '🔴'} EMA{na} пересекла EMA{nb} {'вверх' if up else 'вниз'}"
    if key == "9x21":
        if with_trend:
            s += f"\n✅ по тренду: EMA{EMA_MID} {'выше' if up else 'ниже'} EMA{EMA_SLOW}"
        else:
            s += f"\n⚠️ против тренда: EMA{EMA_MID} {'ниже' if up else 'выше'} EMA{EMA_SLOW}"
    elif key == "21x50":
        s += "\n🔄 возможная смена тренда"
    return s


def build_message(name, tf, bar, events, e, k, df):
    mins = TF_MIN[tf]
    lines = "\n".join(event_line(*ev) for ev in events)
    price = float(df["close"].iloc[k])
    return (f"{name} · {tf.upper()}\n🕐 {stamp(bar, mins)} (Штутгарт)\n{lines}\n"
            f"{alignment(e, k)}\n"
            f"Цена {fmt_price(price)} | EMA9 {fmt_price(float(e[0].iloc[k]))}"
            f" | EMA21 {fmt_price(float(e[1].iloc[k]))} | EMA50 {fmt_price(float(e[2].iloc[k]))}"
            + late(bar, mins))


def summary_line(name, tf, df):
    close = df["close"]
    e = emas(close)
    k = len(df) - 1
    p = float(close.iloc[-1])
    old = close[close.index <= close.index[-1] - pd.Timedelta(hours=24)]
    ch = (p / float(old.iloc[-1]) - 1) * 100 if len(old) else 0.0
    return f"{name} {tf.upper()}  {fmt_price(p)} ({ch:+.1f}%)\n    {alignment(e, k)}"


def process(name, df, st, tf, init):
    # Возвращает список сообщений (время свечи, текст). Проверяются все закрытые свечи,
    # появившиеся с прошлого запуска, поэтому ничего не теряется, если бот был недоступен.
    mins = TF_MIN[tf]
    if len(df) < EMA_SLOW * 3:
        raise RuntimeError("мало данных")
    close = df["close"]
    forming = close.index[-1] + pd.Timedelta(minutes=mins) > datetime.now(timezone.utc)
    last_closed = len(df) - (2 if forming else 1)
    last = st.get("last_bar")
    out = []
    if last is not None and not init:
        last_ts = pd.Timestamp(last)
        e = emas(close)
        for k in range(max(last_closed - MAX_CATCHUP + 1, 1), last_closed + 1):
            bar = close.index[k]
            if bar <= last_ts:
                continue
            events = detect(e, k)
            if events:
                out.append((bar, build_message(name, tf, bar, events, e, k, df)))
    st["last_bar"] = str(close.index[last_closed])
    return out


# ---------------------------------------------------------------
# Проверка: python ema_bot.py --status
# ---------------------------------------------------------------
def last_cross(a, b, upto, limit=300):
    for k in range(upto, max(upto - limit, 1), -1):
        d = cross(a, b, k)
        if d:
            return d, upto - k, k
    return None


def status():
    for name, spec in INSTRUMENTS.items():
        tf = TF_OVERRIDE.get(name, TIMEFRAME)
        try:
            df = fetch(spec, tf)
            close = df["close"]
            forming = close.index[-1] + pd.Timedelta(minutes=TF_MIN[tf]) > datetime.now(timezone.utc)
            k = len(df) - (2 if forming else 1)
            e = emas(close)
            print(f"\n{name} {tf.upper()}  последняя закрытая свеча {close.index[k]:%d.%m %H:%M} UTC"
                  f" (в Штутгарте {stamp(close.index[k], TF_MIN[tf])})")
            print(f"  закрытие {fmt_price(float(close.iloc[k]))} | EMA9 {fmt_price(float(e[0].iloc[k]))}"
                  f" | EMA21 {fmt_price(float(e[1].iloc[k]))} | EMA50 {fmt_price(float(e[2].iloc[k]))}")
            print("  " + alignment(e, k))
            for label, a, b in (("9 и 21", e[0], e[1]), ("21 и 50", e[1], e[2])):
                lc = last_cross(a, b, k)
                if lc:
                    d, ago, kk = lc
                    print(f"  последнее пересечение {label}: {'вверх' if d == 'up' else 'вниз'}, "
                          f"{ago} св. назад ({close.index[kk]:%d.%m %H:%M} UTC)")
        except Exception as ex:
            print(f"{name}: нет данных ({ex})")


# ---------------------------------------------------------------
def main():
    args = sys.argv[1:]
    if "--status" in args:
        return status()
    init = "--init" in args

    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Предыдущий запуск ещё работает, пропускаю")
        return

    if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 500_000:
        open(LOG_FILE, "w").close()

    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    quiet = is_quiet()
    can_send = (not quiet) or QUIET_MODE == "silent"
    rows, pending, failed = [], [], []
    for name, spec in INSTRUMENTS.items():
        tf = TF_OVERRIDE.get(name, TIMEFRAME)
        st = state.setdefault(name, {})
        try:
            df = fetch(spec, tf)
            for bar, m in process(name, df, st, tf, init):
                pending.append((bar, name, m))
            rows.append(summary_line(name, tf, df))
        except Exception as ex:
            failed.append(name)
            rows.append(f"{name}  нет данных")
            print(f"Ошибка {name}: {ex}")
            if st.get("err") != today and can_send and not init:
                tg(f"❗ Ошибка данных {name}: {str(ex)[:150]}", silent=quiet)
                st["err"] = today

    stamp_now = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%d.%m %H:%M")

    if init:
        ok = len(INSTRUMENTS) - len(failed)
        text_init = (f"✅ Бот скользящих средних запущен ({stamp_now}).\n"
                     f"EMA {EMA_FAST}/{EMA_MID}/{EMA_SLOW}, данные получены по {ok} из {len(INSTRUMENTS)} инструментов.")
        if failed:
            text_init += "\nНет данных: " + ", ".join(failed)
        tg(text_init, silent=quiet)
        json.dump(state, open(STATE_FILE, "w"), indent=1)
        print(text_init)
        return

    pending.sort(key=lambda x: (x[0], x[1]))
    sent = len(pending)
    if quiet and QUIET_MODE != "silent":
        print(f"Тихие часы: пропущено сообщений: {len(pending)}")
        pending = []
    for _, _, m in pending:
        tg(m, silent=quiet)
        time.sleep(1.2)

    berlin = datetime.now(ZoneInfo("Europe/Berlin"))
    day = berlin.strftime("%Y-%m-%d")
    if berlin.hour == SUMMARY_HOUR and state.get("_summary") != day:
        head = f"📊 Сводка EMA {EMA_FAST}/{EMA_MID}/{EMA_SLOW}, {berlin.strftime('%d.%m %H:%M')} (Штутгарт)\n"
        tg(head + "\n" + "\n".join(rows))
        state["_summary"] = day

    json.dump(state, open(STATE_FILE, "w"), indent=1)
    print(f"{stamp_now} ok: сигналов {sent}, ошибок данных {len(failed)}")


if __name__ == "__main__":
    main()
