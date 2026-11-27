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
    "NAS100": ("yahoo", "NQ=F"),
}

# ---------------------------------------------------------------
# ТАЙМФРЕЙМЫ: "5m", "15m", "1h", "4h".
# Чтобы отключить 5 минут, оставьте только ["4h"].
# Для отдельного инструмента можно задать свои, например {"EURUSD": ["4h"]}
# ---------------------------------------------------------------
TIMEFRAMES = ["4h", "5m"]
TF_OVERRIDE = {}
TF_MIN = {"5m": 5, "15m": 15, "1h": 60, "4h": 240}

# ---------------------------------------------------------------
# СКОЛЬЗЯЩИЕ СРЕДНИЕ И СИГНАЛЫ
# ---------------------------------------------------------------
EMA_FAST, EMA_MID, EMA_SLOW = 9, 21, 50
SEND = {
    "9x21": True,      # быстрая пересекла среднюю: основной сигнал
    "21x50": True,     # средняя пересекла медленную: возможная смена тренда
    "9x50": False,     # быстрая пересекла медленную (обычно лишнее)
}
# для отдельных таймфреймов можно задать свой набор. На 5 минутах только основной сигнал:
SEND_BY_TF = {
    "5m": {"9x21": True, "21x50": False, "9x50": False},
}
ONLY_WITH_TREND = True   # 9x21 присылать, только если EMA21 уже на нужной стороне от EMA50

# --- боковик: если рынок стоит на месте, пересечения не присылаются ---
SIDEWAYS_FILTER = True   # False = присылать и в боковике
ADX_LEN = 14             # период индикатора ADX
ADX_MIN = 20             # ADX ниже этого значения = боковик, сигналы не присылаются

# --- фильтр старшего таймфрейма: сигнал 5 минут только по тренду 4H ---
HTF_FILTER = {"5m": "4h"}

# --- слишком старые сигналы не присылаются (минут после закрытия свечи) ---
MAX_AGE_MIN = {"5m": 15}

LATE_MINUTES = 10        # после скольких минут опоздания добавлять пометку
MAX_CATCHUP = 6          # сколько пропущенных свечей проверять, если бот был недоступен

# --- время сервера MetaTrader 5 (для подписи в сообщениях) ---
# None = как у большинства брокеров: GMT+2 зимой и GMT+3 летом.
# Если у вас иначе, впишите число, например MT5_OFFSET = 3
MT5_OFFSET = None

# --- тихие часы по времени Штутгарта ---
QUIET_START = (23, 30)   # с 23:30
QUIET_END = (6, 0)       # до 6:00
QUIET_MODE = "drop"      # "drop" = не отправлять, "silent" = отправлять без звука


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
# Время
# ---------------------------------------------------------------
def ny_offset_hours():
    return datetime.now(ZoneInfo("America/New_York")).utcoffset().total_seconds() / 3600


def fx_offset_4h():
    # Как у MetaTrader и TradingView на форексе: сутки начинаются в 17:00 по Нью-Йорку,
    # 4-часовые свечи идут от этого времени. Зимой смещение 2h, летом 1h.
    start_hour_utc = int((17 - ny_offset_hours()) % 24)
    return f"{start_hour_utc % 4}h"


def mt5_offset():
    if MT5_OFFSET is not None:
        return int(MT5_OFFSET)
    return int(round(ny_offset_hours() + 7))     # GMT+2 зимой, GMT+3 летом


def expected_closed_start(tf, now):
    # Начало последней закрытой свечи на момент now (считается по часам, без загрузки данных)
    step = pd.Timedelta(minutes=TF_MIN[tf])
    off = pd.Timedelta(hours=int(fx_offset_4h()[:-1])) if tf == "4h" else pd.Timedelta(0)
    t = pd.Timestamp(now)
    epoch = pd.Timestamp(0, tz="UTC")
    cur = t - ((t - off - epoch) % step)
    return cur - step


# ---------------------------------------------------------------
# Данные
# ---------------------------------------------------------------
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
        return to_4h(get_yahoo(ticker, "1h", "3mo"))
    rng = {"5m": "5d", "15m": "1mo", "1h": "1mo"}[tf]
    return get_yahoo(ticker, tf, rng)


# ---------------------------------------------------------------
# Индикаторы
# ---------------------------------------------------------------
def emas(close):
    return tuple(close.ewm(span=n, adjust=False).mean()
                 for n in (EMA_FAST, EMA_MID, EMA_SLOW))


def adx(df, n=None):
    n = n or ADX_LEN
    high, low, close = df["high"], df["low"], df["close"]
    up = high.diff()
    dn = -low.diff()
    plus_dm = ((up > dn) & (up > 0)) * up
    minus_dm = ((dn > up) & (dn > 0)) * dn
    tr = pd.concat([high - low, (high - close.shift()).abs(),
                    (low - close.shift()).abs()], axis=1).max(axis=1)
    a = 1 / n
    atr = tr.ewm(alpha=a, adjust=False).mean()
    plus_di = 100 * plus_dm.ewm(alpha=a, adjust=False).mean() / atr
    minus_di = 100 * minus_dm.ewm(alpha=a, adjust=False).mean() / atr
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di)
    return dx.ewm(alpha=a, adjust=False).mean()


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


def detect(e, k, tf):
    e9, e21, e50 = e
    send = SEND_BY_TF.get(tf, SEND)
    found = []
    for key, a, b, na, nb in (("9x21", e9, e21, EMA_FAST, EMA_MID),
                              ("21x50", e21, e50, EMA_MID, EMA_SLOW),
                              ("9x50", e9, e50, EMA_FAST, EMA_SLOW)):
        if not send.get(key):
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
def stamps(bar, mins):
    berlin = ZoneInfo("Europe/Berlin")
    b = bar.astimezone(berlin)
    e = (bar + pd.Timedelta(minutes=mins)).astimezone(berlin)
    mo = mt5_offset()
    bm = bar + pd.Timedelta(hours=mo)
    em = bm + pd.Timedelta(minutes=mins)
    return (f"🕐 Штутгарт: {b.strftime('%H:%M')}–{e.strftime('%H:%M')} ({b.strftime('%d.%m')})\n"
            f"🖥 MT5 (GMT+{mo}): {bm.strftime('%H:%M')}–{em.strftime('%H:%M')}")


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


def build_message(name, tf, bar, events, e, k, df, adx_val, htf_line):
    mins = TF_MIN[tf]
    lines = "\n".join(event_line(*ev) for ev in events)
    price = float(df["close"].iloc[k])
    extra = f"\n{htf_line}" if htf_line else ""
    return (f"{name} · {tf.upper()}\n{stamps(bar, mins)}\n{lines}{extra}\n"
            f"{alignment(e, k)}\n"
            f"ADX {adx_val:.0f}: " + ("есть тренд" if adx_val >= ADX_MIN else "боковик") + "\n"
            f"Цена {fmt_price(price)} | EMA9 {fmt_price(float(e[0].iloc[k]))}"
            f" | EMA21 {fmt_price(float(e[1].iloc[k]))} | EMA50 {fmt_price(float(e[2].iloc[k]))}"
            + late(bar, mins))


def run_one(name, spec, tf, inst, init):
    # Проверяет один инструмент на одном таймфрейме. Данные загружаются, только если с прошлой
    # проверки появилась новая закрытая свеча. Возвращает список (время свечи, текст).
    st = inst.setdefault(tf, {})
    now = pd.Timestamp(datetime.now(timezone.utc))
    mins = TF_MIN[tf]
    step = pd.Timedelta(minutes=mins)
    if not init:
        if st.get("next_try") and now < pd.Timestamp(st["next_try"]):
            return []
        if st.get("last_bar") and pd.Timestamp(st["last_bar"]) >= expected_closed_start(tf, now):
            return []

    df = fetch(spec, tf)
    if len(df) < EMA_SLOW * 3:
        raise RuntimeError("мало данных")
    close = df["close"]
    forming = close.index[-1] + step > now
    last_closed = len(df) - (2 if forming else 1)
    e = emas(close)
    adx_s = adx(df)
    st["trend"] = "up" if e[1].iloc[last_closed] > e[2].iloc[last_closed] else "down"

    out = []
    last = st.get("last_bar")
    if last is not None and not init:
        last_ts = pd.Timestamp(last)
        for k in range(max(last_closed - MAX_CATCHUP + 1, 1), last_closed + 1):
            bar = close.index[k]
            if bar <= last_ts:
                continue
            if tf in MAX_AGE_MIN and now - (bar + step) > pd.Timedelta(minutes=MAX_AGE_MIN[tf]):
                continue
            events = detect(e, k, tf)
            if not events:
                continue
            adx_val = float(adx_s.iloc[k])
            if SIDEWAYS_FILTER and adx_val < ADX_MIN:
                continue
            htf_line = None
            htf_tf = HTF_FILTER.get(tf)
            if htf_tf:
                htf = inst.get(htf_tf, {}).get("trend")
                if htf in ("up", "down"):
                    events = [ev for ev in events if ev[1] == htf]
                    if not events:
                        continue
                    htf_line = (f"✅ тренд {htf_tf.upper()} совпадает: "
                                f"EMA{EMA_MID} {'выше' if htf == 'up' else 'ниже'} EMA{EMA_SLOW}")
            out.append((bar, build_message(name, tf, bar, events, e, k, df, adx_val, htf_line)))

    st["last_bar"] = str(close.index[last_closed])
    gap = (expected_closed_start(tf, now) - close.index[last_closed]) / step
    st["next_try"] = str(now + pd.Timedelta(minutes=15)) if gap >= 2 else None   # рынок закрыт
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
    now = pd.Timestamp(datetime.now(timezone.utc))
    print(f"Сейчас: {now.tz_convert('Europe/Berlin'):%d.%m %H:%M} Штутгарт, "
          f"{now:%H:%M} UTC. Сервер MT5 принят за GMT+{mt5_offset()}.")
    for name, spec in INSTRUMENTS.items():
        for tf in sorted(TF_OVERRIDE.get(name, TIMEFRAMES), key=lambda t: -TF_MIN[t]):
            try:
                df = fetch(spec, tf)
                close = df["close"]
                step = pd.Timedelta(minutes=TF_MIN[tf])
                forming = close.index[-1] + step > now
                k = len(df) - (2 if forming else 1)
                e = emas(close)
                a = float(adx(df).iloc[k])
                age = int((now - close.index[-1]).total_seconds() / 60)
                print(f"\n{name} {tf.upper()}")
                print("  " + stamps(close.index[k], TF_MIN[tf]).replace("\n", "\n  ")
                      + "  <- последняя закрытая свеча")
                print(f"  закрытие {fmt_price(float(close.iloc[k]))} | EMA9 {fmt_price(float(e[0].iloc[k]))}"
                      f" | EMA21 {fmt_price(float(e[1].iloc[k]))} | EMA50 {fmt_price(float(e[2].iloc[k]))}")
                print(f"  {alignment(e, k)}; ADX {a:.0f} ({'боковик' if a < ADX_MIN else 'есть тренд'})")
                print(f"  самая свежая свеча в данных началась {age} мин назад")
                for label, x, y in (("9 и 21", e[0], e[1]), ("21 и 50", e[1], e[2])):
                    lc = last_cross(x, y, k)
                    if lc:
                        d, ago, kk = lc
                        print(f"  последнее пересечение {label}: {'вверх' if d == 'up' else 'вниз'}, "
                              f"{ago} св. назад ({close.index[kk]:%d.%m %H:%M} UTC)")
            except Exception as ex:
                print(f"{name} {tf.upper()}: нет данных ({ex})")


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
    state.pop("_summary", None)                       # утренняя сводка отключена
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    quiet = is_quiet()
    can_send = (not quiet) or QUIET_MODE == "silent"
    pending, failed, checked = [], [], 0
    for name, spec in INSTRUMENTS.items():
        inst = state.setdefault(name, {})
        if "last_bar" in inst and "4h" not in inst:   # перенос из прежней версии
            inst["4h"] = {"last_bar": inst.pop("last_bar")}
        for tf in sorted(TF_OVERRIDE.get(name, TIMEFRAMES), key=lambda t: -TF_MIN[t]):
            checked += 1
            try:
                for bar, m in run_one(name, spec, tf, inst, init):
                    pending.append((bar, name, m))
            except Exception as ex:
                failed.append(f"{name} {tf.upper()}")
                print(f"Ошибка {name} {tf}: {ex}")
                if inst.get("err") != today and can_send and not init:
                    tg(f"❗ Ошибка данных {name} {tf.upper()}: {str(ex)[:150]}", silent=quiet)
                    inst["err"] = today

    stamp_now = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%d.%m %H:%M")

    if init:
        ok = checked - len(failed)
        tfs = ", ".join(t.upper() for t in TIMEFRAMES)
        text_init = (f"✅ Бот скользящих средних запущен ({stamp_now}).\n"
                     f"EMA {EMA_FAST}/{EMA_MID}/{EMA_SLOW}, таймфреймы {tfs}, "
                     f"данные получены по {ok} из {checked} проверок.")
        if failed:
            text_init += "\nНет данных: " + ", ".join(failed)
        tg(text_init, silent=quiet)
        json.dump(state, open(STATE_FILE, "w"), indent=1)
        print(text_init)
        return

    pending.sort(key=lambda x: (x[0], x[1]))
    sent = len(pending)
    if quiet and QUIET_MODE != "silent":
        print(f"{stamp_now} тихие часы: пропущено сообщений: {len(pending)}")
        pending = []
    for _, _, m in pending:
        tg(m, silent=quiet)
        time.sleep(1.2)

    json.dump(state, open(STATE_FILE, "w"), indent=1)
    if sent or failed or datetime.now(ZoneInfo("Europe/Berlin")).minute % 30 == 0:
        print(f"{stamp_now} ok: сигналов {sent}, ошибок данных {len(failed)}")


if __name__ == "__main__":
    main()
