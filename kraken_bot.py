"""
Bot Kraken (Bitcoin/EUR) - croisement de moyennes mobiles.
Python standard uniquement : rien a installer.

3 modes :
  paper     simulation locale, aucune cle, aucun argent        (par defaut)
  validate  vraies requetes a Kraken avec "validate": Kraken verifie l'ordre
            mais ne l'execute JAMAIS. Sert a tester tes cles.
  live      VRAI argent.

Exemples :
  python kraken_bot.py
  python kraken_bot.py --mode validate --eur 10
  python kraken_bot.py --mode live --eur 10

Securites integrees (live) :
  - montant par ordre plafonne a MAX_TRADE_EUR
  - stop-loss de STOP_LOSS sous le prix d'achat
  - arret definitif si la perte cumulee depasse MAX_LOSS_EUR
  - une seule position a la fois, jamais de levier
  - arret immediat si un ordre echoue ou n'est pas confirme
"""
import argparse
import base64
import getpass
import hashlib
import hmac
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

API = "https://api.kraken.com"
PAIR = "XBTEUR"
INTERVAL = 5            # bougies de 5 minutes
FAST, SLOW = 10, 30     # moyennes mobiles
WAIT = 60               # secondes entre deux verifications
STOP_LOSS = 0.03        # vend si le prix tombe de 3 % sous l'achat
MAX_LOSS_EUR = 5.0      # arret definitif si perte cumulee >= 5 EUR
MAX_TRADE_EUR = 50.0    # plafond par ordre
PAPER_FEE = 0.004       # frais simules (0,4 %)


# ---------- Appels API ----------
def _call(req):
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
    if data.get("error"):
        raise RuntimeError(", ".join(data["error"]))
    return data["result"]


def public(method, params=None):
    url = f"{API}/0/public/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return _call(urllib.request.Request(url))


def sign(urlpath, nonce, postdata, secret):
    msg = urlpath.encode() + hashlib.sha256((nonce + postdata).encode()).digest()
    mac = hmac.new(base64.b64decode(secret), msg, hashlib.sha512)
    return base64.b64encode(mac.digest()).decode()


def private(method, data, key, secret):
    urlpath = f"/0/private/{method}"
    nonce = str(int(time.time() * 1000))
    data = dict(data, nonce=nonce)
    postdata = urllib.parse.urlencode(data)
    headers = {"API-Key": key, "API-Sign": sign(urlpath, nonce, postdata, secret)}
    return _call(urllib.request.Request(API + urlpath, postdata.encode(), headers))


# ---------- Donnees de marche ----------
def get_candles():
    """Liste (heure, cloture) des bougies terminees."""
    res = public("OHLC", {"pair": PAIR, "interval": INTERVAL})
    k = next(k for k in res if k != "last")
    return [(int(c[0]), float(c[4])) for c in res[k][:-1]]


def get_price():
    res = public("Ticker", {"pair": PAIR})
    return float(next(iter(res.values()))["c"][0])


def sma(values, n):
    return sum(values[-n:]) / n


def signal(closes):
    """'buy' / 'sell' au moment du croisement des moyennes, sinon None."""
    if len(closes) < SLOW + 1:
        return None
    prev = closes[:-1]
    was_below = sma(prev, FAST) <= sma(prev, SLOW)
    is_above = sma(closes, FAST) > sma(closes, SLOW)
    if was_below and is_above:
        return "buy"
    if (not was_below) and (not is_above):
        return "sell"
    return None


# ---------- Courtiers ----------
class PaperBroker:
    def buy(self, eur, price):
        return eur * (1 - PAPER_FEE) / price, eur

    def sell(self, volume, price):
        return volume * price * (1 - PAPER_FEE)


class KrakenBroker:
    def __init__(self, key, secret, validate):
        self.key, self.secret, self.validate = key, secret, validate
        info = next(iter(public("AssetPairs", {"pair": PAIR}).values()))
        self.dec = int(info["lot_decimals"])
        self.min = float(info["ordermin"])

    def _floor(self, vol):
        f = 10 ** self.dec
        return math.floor(vol * f) / f

    def _order(self, side, vol, price):
        """Retourne (volume execute, total en EUR frais inclus)."""
        data = {
            "ordertype": "market",
            "type": side,
            "pair": PAIR,
            "volume": f"{vol:.{self.dec}f}",
            "oflags": "fciq",  # frais payes en EUR, pas en BTC
        }
        if self.validate:
            data["validate"] = "true"
            private("AddOrder", data, self.key, self.secret)
            sign_ = 1 if side == "buy" else -1
            return vol, vol * price * (1 + sign_ * PAPER_FEE)
        res = private("AddOrder", data, self.key, self.secret)
        txid = res["txid"][0]
        for _ in range(10):
            time.sleep(2)
            o = private("QueryOrders", {"txid": txid}, self.key, self.secret)[txid]
            if o["status"] == "closed":
                cost, fee = float(o["cost"]), float(o["fee"])
                total = cost + fee if side == "buy" else cost - fee
                return float(o["vol_exec"]), total
            if o["status"] in ("canceled", "expired"):
                raise RuntimeError(f"Ordre {txid} annule par Kraken")
        raise RuntimeError(f"Ordre {txid} non confirme : verifie dans l'appli Kraken")

    def buy(self, eur, price):
        vol = self._floor(eur * 0.99 / price)  # marge de 1 % pour les frais
        if vol < self.min:
            raise RuntimeError(f"Montant trop petit (minimum {self.min} BTC)")
        return self._order("buy", vol, price)

    def sell(self, volume, price):
        return self._order("sell", self._floor(volume), price)[1]


# ---------- Etat (survit si l'appli est fermee) ----------
def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {"volume": 0.0, "cost": 0.0, "entry": 0.0, "pnl": 0.0, "last_t": 0}


def save_state(path, s):
    with open(path, "w") as f:
        json.dump(s, f)


# ---------- Programme ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["paper", "validate", "live"], default="paper")
    ap.add_argument("--eur", type=float, default=10.0, help="EUR par achat")
    ap.add_argument("--once", action="store_true", help="une seule passe")
    a = ap.parse_args()
    if not 0 < a.eur <= MAX_TRADE_EUR:
        sys.exit(f"--eur doit etre entre 0 et {MAX_TRADE_EUR}")

    if a.mode == "paper":
        broker = PaperBroker()
    else:
        key = os.environ.get("KRAKEN_KEY") or getpass.getpass("Cle API Kraken : ")
        secret = os.environ.get("KRAKEN_SECRET") or getpass.getpass("Secret API : ")
        broker = KrakenBroker(key, secret, validate=(a.mode == "validate"))
        if a.mode == "live":
            print(f"MODE REEL : ordres de {a.eur} EUR, stop-loss {STOP_LOSS:.0%}, "
                  f"arret si perte >= {MAX_LOSS_EUR} EUR.")
            if input("Tape OUI pour continuer : ").strip() != "OUI":
                sys.exit("Annule.")

    path = f"state_{a.mode}.json"
    s = load_state(path)
    print(f"Mode {a.mode} - {PAIR} - ordres de {a.eur} EUR")

    while True:
        try:
            price = get_price()
            candles = get_candles()
        except Exception as e:
            print("Reseau/API :", e)
            if a.once:
                break
            time.sleep(WAIT)
            continue

        try:
            # 1) stop-loss
            if s["volume"] > 0 and price <= s["entry"] * (1 - STOP_LOSS):
                sell(broker, s, price, "stop-loss")
                save_state(path, s)

            # 2) signal (une seule fois par bougie)
            t = candles[-1][0]
            sig = signal([c for _, c in candles])
            if sig and t != s["last_t"]:
                s["last_t"] = t
                if sig == "buy" and s["volume"] == 0:
                    vol, spent = broker.buy(a.eur, price)
                    s.update(volume=vol, cost=spent, entry=spent / vol)
                    print(f"ACHAT {vol:.8f} BTC a ~{price:.2f} EUR (cout {spent:.2f})")
                elif sig == "sell" and s["volume"] > 0:
                    sell(broker, s, price, "signal")
                save_state(path, s)

            # 3) perte maximale
            if s["pnl"] <= -MAX_LOSS_EUR and s["volume"] == 0:
                sys.exit(f"Perte cumulee {s['pnl']:.2f} EUR : bot arrete.")
        except SystemExit:
            raise
        except Exception as e:
            save_state(path, s)
            sys.exit(f"ERREUR, bot arrete par securite : {e}")

        pos = f"{s['volume']:.6f} BTC" if s["volume"] else "aucune position"
        print(f"{time.strftime('%H:%M:%S')} prix={price:.2f} | {pos} | "
              f"gain realise={s['pnl']:+.2f} EUR")
        if a.once:
            break
        time.sleep(WAIT)


def sell(broker, s, price, why):
    proceeds = broker.sell(s["volume"], price)
    gain = proceeds - s["cost"]
    s["pnl"] += gain
    s["volume"], s["cost"], s["entry"] = 0.0, 0.0, 0.0
    print(f"VENTE ({why}) a ~{price:.2f} EUR, resultat {gain:+.2f} EUR")


if __name__ == "__main__":
    main()
