#!/usr/bin/env python3
"""
Report giornaliero dei ticker in trend (Reddit + StockTwits) -> report.html

Installazione:   pip install praw yfinance requests
Variabili:       REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET
                 (crea una app "script" su https://www.reddit.com/prefs/apps)
Uso:             python trend_report.py   ->  apri report.html (da iPad: Files/iCloud)

Il report elenca i "candidati per l'apertura" secondo regole fisse (vedi le
costanti in alto): sono spunti da verificare, non consigli di investimento.
"""
import os
import re
import json
import html
import time
import datetime as dt
from collections import Counter

import requests
import praw
import yfinance as yf

SUBREDDITS = ["wallstreetbets", "stocks", "investing", "options", "StockMarket", "pennystocks"]
POSTS_PER_SUB = 300   # massimo di post recenti letti per subreddit
WINDOW_HOURS = 17     # finestra: dalla chiusura di Wall Street di ieri a ora
TOP_N = 15
# Criteri per i candidati all'apertura (modificali a piacere)
MIN_MENTIONS = 10             # post minimi per essere considerato
MIN_SURGE = 2.0               # menzioni di oggi / media ultimi 7 giorni
EXT_MIN, EXT_MAX = 1.0, 8.0   # % pre-market: positivo ma non già estremo
MAX_5D = 25.0                 # scarta se già salito troppo in 5 giorni
STOP_LOSS_PCT = 3.0           # valori di esempio, da decidere tu
TAKE_PROFIT_PCT = 6.0
MIN_SOURCES = 2               # fonti che devono segnalare il ticker (forum, StockTwits, Yahoo)
HISTORY_FILE = "history.json"
OUT_FILE = "report.html"

CASHTAG = re.compile(r"\$([A-Z]{1,5})\b")
BARE = re.compile(r"\b([A-Z]{2,5})\b")
# Parole in maiuscolo molto comuni che non sono ticker
STOP = {
    "THE", "AND", "FOR", "YOU", "ARE", "NOT", "ALL", "CEO", "CFO", "IPO", "ETF", "USA", "USD",
    "GDP", "CPI", "FED", "SEC", "IRS", "FOMO", "YOLO", "HODL", "DD", "EPS", "ATH", "IMO", "LOL",
    "WTF", "EDIT", "TLDR", "NYSE", "OTC", "API", "AI", "IV", "PE", "ITM", "OTM", "CALL", "PUT",
    "PUTS", "CALLS", "BUY", "SELL", "HOLD", "LONG", "SHORT", "GAIN", "LOSS", "NEW", "NOW", "WILL",
    "CAN", "HAS", "HAD", "WAS", "ONE", "TWO", "OUT", "WHY", "HOW", "WHO", "WHAT", "THIS", "THAT",
    "WITH", "FROM", "HAVE", "JUST", "LIKE", "OVER", "MORE", "MOST", "BEST", "RIP", "ROTH", "IRA",
}


def reddit_mentions():
    """Conta in quanti post (unici) compare ogni ticker."""
    if not os.getenv("REDDIT_CLIENT_ID") or not os.getenv("REDDIT_CLIENT_SECRET"):
        print("[reddit] chiavi mancanti: salto Reddit")
        return Counter()
    reddit = praw.Reddit(
        client_id=os.environ["REDDIT_CLIENT_ID"],
        client_secret=os.environ["REDDIT_CLIENT_SECRET"],
        user_agent="trend-report/0.1",
    )
    counts = Counter()
    cutoff = time.time() - WINDOW_HOURS * 3600
    for sub in SUBREDDITS:
        try:
            for post in reddit.subreddit(sub).new(limit=POSTS_PER_SUB):
                if post.created_utc < cutoff:
                    break  # dal più recente al più vecchio: oltre qui è tutto fuori finestra
                text = f"{post.title} {post.selftext}"
                found = set(CASHTAG.findall(text))
                found |= {t for t in BARE.findall(post.title) if t not in STOP}
                counts.update(found)
        except Exception as e:
            print(f"[reddit] errore su r/{sub}: {e}")
    return counts


def stocktwits_trending():
    """Ticker in trend su StockTwits (endpoint pubblico, può non rispondere)."""
    try:
        r = requests.get(
            "https://api.stocktwits.com/api/2/trending/symbols.json",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        r.raise_for_status()
        syms = [s["symbol"] for s in r.json().get("symbols", [])]
        # scarta crypto (.X) e cambi valutari; i titoli con classe (BRK.A) per Yahoo usano il trattino
        return [s.replace(".", "-") for s in syms if not s.endswith(".X") and len(s) <= 5]
    except Exception as e:
        print(f"[stocktwits] non disponibile: {e}")
        return []


def apewisdom_mentions():
    """Menzioni dei ticker sui forum (Reddit e simili) via ApeWisdom: gratuito, senza chiavi."""
    try:
        r = requests.get(
            "https://apewisdom.io/api/v1.0/filter/all-stocks/page/1",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        r.raise_for_status()
        return {
            d["ticker"]: {"mentions": int(d["mentions"]), "prev": int(d.get("mentions_24h_ago") or 0)}
            for d in r.json().get("results", [])
        }
    except Exception as e:
        print(f"[apewisdom] non disponibile: {e}")
        return {}


def yahoo_trending():
    """Ticker in trend su Yahoo Finance (endpoint non ufficiale, può smettere di funzionare)."""
    try:
        r = requests.get(
            "https://query1.finance.yahoo.com/v1/finance/trending/US?count=25",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        r.raise_for_status()
        syms = [q["symbol"] for q in r.json()["finance"]["result"][0]["quotes"]]
        return [s for s in syms if "-USD" not in s and "=" not in s and not s.startswith("^")]
    except Exception as e:
        print(f"[yahoo] non disponibile: {e}")
        return []


def market_data(ticker):
    """Prezzo, variazioni e movimento fuori orario; None se il ticker non esiste."""
    try:
        tk = yf.Ticker(ticker)
        h = tk.history(period="1mo")
        if len(h) and h.index[-1].date() >= dt.date.today():
            h = h.iloc[:-1]  # scarta la barra di oggi, ancora incompleta
        if len(h) < 7:
            return None
        close, vol = h["Close"], h["Volume"]
        last_close = float(close.iloc[-1])
        price, ext = last_close, None
        try:
            x = tk.history(period="2d", interval="5m", prepost=True)
            if len(x):
                price = float(x["Close"].iloc[-1])
                ext = (price / last_close - 1) * 100  # dopo la chiusura / pre-market
        except Exception:
            pass
        return {
            "price": price,
            "ext": ext,
            "chg1d": float((close.iloc[-1] / close.iloc[-2] - 1) * 100),
            "chg5d": float((close.iloc[-1] / close.iloc[-6] - 1) * 100),
            "volx": float(vol.iloc[-1] / max(vol.iloc[:-1].mean(), 1)),
        }
    except Exception:
        return None


def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE) as f:
            return json.load(f)
    return {}


def baseline(history, ticker, today):
    """Media delle menzioni negli ultimi 7 giorni salvati (escluso oggi)."""
    days = sorted(d for d in history if d != today)[-7:]
    if not days:
        return None
    return sum(history[d].get(ticker, 0) for d in days) / len(days)


def build_rows():
    today = dt.date.today().isoformat()
    counts = reddit_mentions()
    ape = apewisdom_mentions()
    if not counts:  # niente chiavi Reddit: usa ApeWisdom
        counts = Counter({t: v["mentions"] for t, v in ape.items()})
    st = stocktwits_trending()
    yh = yahoo_trending()
    history = load_history()
    n_active = sum(bool(x) for x in (counts, st, yh))
    need = min(MIN_SOURCES, max(n_active, 1))

    candidates = [t for t, _ in counts.most_common(40)]
    candidates += [t for t in st + yh if t not in candidates]

    rows = []
    for t in candidates:
        m = market_data(t)
        if m is None:  # scarta parole che non sono ticker reali
            continue
        base = ape[t]["prev"] if t in ape else baseline(history, t, today)
        rows.append({
            "ticker": t,
            "mentions": counts.get(t, 0),
            "base": base,
            "st": t in st,
            "yh": t in yh,
            "need": need,
            **m,
        })
    rows.sort(key=lambda r: r["mentions"] + (5 if r["st"] else 0) + (5 if r["yh"] else 0), reverse=True)
    rows = rows[:TOP_N]

    history[today] = {t: c for t, c in counts.most_common(100)}
    history = {d: history[d] for d in sorted(history)[-30:]}
    with open(HISTORY_FILE, "w") as f:
        json.dump(history, f)
    return today, rows


def is_candidate(r):
    if r["ext"] is None:
        return False
    sources = (r["mentions"] >= MIN_MENTIONS) + r["st"] + r["yh"]
    if sources < r["need"]:
        return False  # conferma incrociata tra più fonti
    if r["base"] and r["mentions"] / r["base"] < MIN_SURGE:
        return False
    return EXT_MIN <= r["ext"] <= EXT_MAX and r["chg5d"] < MAX_5D


def candidate_html(cands):
    if not cands:
        return """<section class="card"><h2>Candidati per l’apertura</h2>
<p>Oggi nessun titolo soddisfa i criteri. Non entrare è una scelta valida.</p></section>"""
    items = ""
    for r in cands:
        stop = r["price"] * (1 - STOP_LOSS_PCT / 100)
        tgt = r["price"] * (1 + TAKE_PROFIT_PCT / 100)
        items += (f"<li><b>{html.escape(r['ticker'])}</b> · riferimento ${r['price']:.2f}"
                  f" · stop ${stop:.2f} · obiettivo ${tgt:.2f}</li>")
    return f"""<section class="card"><h2>Candidati per l’apertura</h2>
<ul>{items}</ul>
<p class="flag">Evita di comprare nei primi 15–30 minuti: spread e volatilità sono al massimo.
Valuta l’ingresso solo se il prezzo regge sopra il riferimento, e rischia solo ciò che puoi permetterti di perdere.</p></section>"""


def card(r):
    flags = []
    if r["chg5d"] > 25:
        flags.append("già salito molto negli ultimi 5 giorni: il trend potrebbe essere maturo")
    if r["volx"] > 3:
        flags.append("volumi insolitamente alti nell'ultima seduta")
    if r["ext"] is not None and abs(r["ext"]) > 5:
        flags.append("movimento forte fuori orario: pochi scambi, può invertirsi all'apertura")
    if r["base"] is None:
        surge = "nessuno storico"
    elif r["base"] == 0:
        surge = "nuovo in classifica"
    else:
        surge = f"{r['mentions'] / r['base']:.1f}× rispetto a prima"
    badge = (('<span class="b">StockTwits</span>' if r["st"] else "")
             + ('<span class="b">Yahoo</span>' if r["yh"] else ""))
    flag_html = "".join(f'<p class="flag">⚠ {html.escape(f)}</p>' for f in flags)
    c1 = "up" if r["chg1d"] >= 0 else "dn"
    c5 = "up" if r["chg5d"] >= 0 else "dn"
    if r["ext"] is None:
        ext_html = ""
    else:
        ce = "up" if r["ext"] >= 0 else "dn"
        ext_html = f'<p>Dopo la chiusura / pre-market: <b class="{ce}">{r["ext"]:+.1f}%</b></p>'
    mline = f"<p>{r['mentions']} menzioni sui forum · {surge}</p>" if r["mentions"] else ""
    return f"""
<section class="card">
  <header><h2>{html.escape(r['ticker'])}</h2>{badge}<span class="px">${r['price']:.2f}</span></header>
  {mline}
  <p>Ultima seduta <b class="{c1}">{r['chg1d']:+.1f}%</b> · 5g <b class="{c5}">{r['chg5d']:+.1f}%</b> · volumi {r['volx']:.1f}×</p>
  {ext_html}
  {flag_html}
</section>"""


def render(today, rows):
    cands = [r for r in rows if is_candidate(r)]
    cards = candidate_html(cands) + ("\n".join(card(r) for r in rows) or "<p>Nessun dato raccolto.</p>")
    return f"""<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ticker in trend · {today}</title>
<style>
:root{{--bg:#f6f6f4;--fg:#1c1c1a;--card:#fff;--mut:#6b6b66;--up:#1a7f4b;--dn:#c0392b;--warn:#b26a00;--line:#e3e3df}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141413;--fg:#ececea;--card:#1f1f1d;--mut:#9a9a94;--up:#4cc38a;--dn:#ff7a6b;--warn:#f0a93b;--line:#2e2e2b}}}}
body{{margin:0;padding:20px;background:var(--bg);color:var(--fg);font:16px/1.45 -apple-system,system-ui,sans-serif}}
main{{max-width:720px;margin:auto}}
h1{{font-size:22px;margin:0 0 4px}} .sub{{color:var(--mut);margin:0 0 20px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px;margin:0 0 12px}}
.card header{{display:flex;align-items:center;gap:8px}} .card h2{{margin:0;font-size:20px}}
.px{{margin-left:auto;font-weight:600}} .card p{{margin:6px 0 0}}
.b{{font-size:11px;border:1px solid var(--line);border-radius:6px;padding:1px 6px;color:var(--mut)}}
.up{{color:var(--up)}} .dn{{color:var(--dn)}} .flag{{color:var(--warn);font-size:14px}}
footer{{color:var(--mut);font-size:13px;margin-top:20px}}
</style></head><body><main>
<h1>Ticker in trend</h1>
<p class="sub">{today} · Reddit (via ApeWisdom) · StockTwits · Yahoo Finance</p>
{cards}
<footer>Report informativo generato automaticamente, non è una consulenza finanziaria.
Le menzioni sui forum non indicano che un titolo salirà: spesso il movimento è già avvenuto.</footer>
</main></body></html>"""


if __name__ == "__main__":
    today, rows = build_rows()
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        f.write(render(today, rows))
    print(f"Creato {OUT_FILE} con {len(rows)} ticker.")
