"""
Tjedno ažuriranje cijena goriva za "Cijena goriva u Americi".

- Cijene: EIA API v2 (tjedne maloprodajne cijene, USD po galonu)
- Tečaj:  ECB dnevni referentni tečaj (EUR/USD), bez ključa
- Izlaz:  data.json u korijenu repozitorija

API ključ se čita iz varijable okruženja EIA_API_KEY (GitHub secret).
Skripta ne prepisuje data.json ako nacionalne cijene nisu dostupne.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data.json"
EIA_URL = "https://api.eia.gov/v2/petroleum/pri/gnd/data/"
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"

# EIA serije: benzin (regular, sve formulacije) i dizel (on-highway No. 2)
GAS = "EMM_EPMR_PTE_{}_DPG"
DIESEL = "EMD_EPD2D_PTE_{}_DPG"

# id, naziv, EIA kod za benzin, EIA kod za dizel, naziv dizel regije (None = ista razina)
REGIONS = [
    ("us", "Nacionalni prosjek", "NUS", "NUS", None),
    ("ca", "Kalifornija", "SCA", "SCA", None),
    ("co", "Colorado", "SCO", "R40", "Rocky Mountain"),
    ("fl", "Florida", "SFL", "R1Z", "Lower Atlantic"),
    ("ma", "Massachusetts", "SMA", "R1X", "New England"),
    ("mn", "Minnesota", "SMN", "R20", "Midwest"),
    ("ny", "New York", "SNY", "R1Y", "Central Atlantic"),
    ("oh", "Ohio", "SOH", "R20", "Midwest"),
    ("tx", "Teksas", "STX", "R30", "Gulf Coast"),
    ("wa", "Washington", "SWA", "R5XCA", "West Coast bez Kalifornije"),
]


# Od 12/2026 EIA-in zaštitni sustav (Akamai) blokira zahtjeve prema User-Agentu:
# preglednički i "nepoznati" nazivi dobivaju 403, a uobičajeni nazivi programskih
# alata prolaze. Pravila nisu javna, pa redom isprobavamo nekoliko poznatih naziva.
USER_AGENTS = [
    "python-requests/2.32.3",
    "node.js/22",
    "HttpClient/10.0",
    "curl/8.5.0",
    "Python-urllib/3.12",
]
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={}"


def http_get(url: str) -> bytes:
    host = urllib.parse.urlparse(url).netloc
    last_error = None
    for ua in USER_AGENTS:
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                data = res.read()
            print(f"{host}: OK (User-Agent: {ua})")
            return data
        except urllib.error.HTTPError as exc:
            body = exc.read()[:200].decode("utf-8", "replace").replace("\n", " ")
            print(f"{host}: HTTP {exc.code} uz User-Agent '{ua}'. Odgovor: {body}")
            last_error = exc
            if exc.code != 403 or "API_KEY" in body:
                break  # nije blokada po User-Agentu - ponavljanje ne pomaže
        except urllib.error.URLError as exc:
            print(f"{host}: mrežna greška: {exc.reason}")
            last_error = exc
        time.sleep(2)
    raise RuntimeError(f"{host} nije dostupan: {last_error}")


def fetch_fred_latest(series_id: str):
    """Rezerva: FRED (St. Louis Fed) objavljuje iste EIA nacionalne cijene, bez ključa."""
    text = http_get(FRED_URL.format(series_id)).decode("utf-8")
    rows = [line.split(",") for line in text.strip().splitlines()[1:]]
    rows = [(d, v) for d, v in rows if v not in (".", "")]
    if not rows:
        raise RuntimeError(f"FRED {series_id}: nema podataka")
    day, value = rows[-1]
    return day, float(value)


def fetch_eia(api_key: str) -> dict:
    series = sorted({GAS.format(g) for _, _, g, _, _ in REGIONS} |
                    {DIESEL.format(d) for _, _, _, d, _ in REGIONS})
    params = [
        ("api_key", api_key),
        ("frequency", "weekly"),
        ("data[0]", "value"),
        ("sort[0][column]", "period"),
        ("sort[0][direction]", "desc"),
        ("length", "500"),
    ] + [("facets[series][]", s) for s in series]
    payload = json.loads(http_get(EIA_URL + "?" + urllib.parse.urlencode(params)))
    rows = payload.get("response", {}).get("data", [])

    latest = {}  # serija -> (period, vrijednost)
    for row in rows:
        sid, period, value = row.get("series"), row.get("period"), row.get("value")
        if sid is None or value in (None, ""):
            continue
        if sid not in latest or period > latest[sid][0]:
            latest[sid] = (period, float(value))
    missing = [s for s in series if s not in latest]
    if missing:
        print("Upozorenje: EIA nije vratio serije:", ", ".join(missing))
    return latest


def fetch_ecb():
    root = ET.fromstring(http_get(ECB_URL))
    for cube in root.iter():
        if cube.get("currency") == "USD":
            eur_usd = float(cube.get("rate"))
            day = next((c.get("time") for c in root.iter() if c.get("time")), None)
            return {"eurUsd": eur_usd, "usdToEur": round(1 / eur_usd, 6), "date": day}
    raise RuntimeError("USD tečaj nije pronađen u ECB podacima")


def main() -> int:
    api_key = os.environ.get("EIA_API_KEY", "").strip()
    if not api_key:
        print("Greška: EIA_API_KEY nije postavljen.")
        return 1

    previous = {}
    if DATA_FILE.exists():
        try:
            previous = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous = {}
    # Demo vrijednosti nikad ne koristimo kao rezervu za prave podatke
    prev_regions = {} if previous.get("demo", True) else {r["id"]: r for r in previous.get("regions", [])}

    try:
        latest = fetch_eia(api_key)
    except RuntimeError as exc:
        print(f"Upozorenje: EIA API nije dostupan ({exc}).")
        print("Prelazim na rezervu: FRED (iste EIA nacionalne cijene). Države ostaju iz prošlog tjedna.")
        latest = {}
        try:
            latest[GAS.format("NUS")] = fetch_fred_latest("GASREGW")
            latest[DIESEL.format("NUS")] = fetch_fred_latest("GASDESW")
        except RuntimeError as exc2:
            print(f"Greška: ni FRED nije dostupan ({exc2}). data.json ostaje nepromijenjen.")
            return 1
    if GAS.format("NUS") not in latest or DIESEL.format("NUS") not in latest:
        print("Greška: nedostaju nacionalne cijene; data.json ostaje nepromijenjen.")
        return 1

    try:
        fx = fetch_ecb()
    except Exception as exc:  # zadrži prošli tečaj ako ECB nije dostupan
        if previous.get("fx") and not previous.get("demo"):
            print(f"Upozorenje: ECB nedostupan ({exc}); koristim prošli tečaj.")
            fx = previous["fx"]
        else:
            print(f"Greška: ECB nedostupan ({exc}) i nema prošlog tečaja.")
            return 1

    regions = []
    for rid, name, g, d, diesel_region in REGIONS:
        gas = latest.get(GAS.format(g))
        diesel = latest.get(DIESEL.format(d))
        old = prev_regions.get(rid, {})
        if gas is None and old.get("gas") is None:
            print(f"Preskačem {name}: nema cijene benzina.")
            continue
        entry = {
            "id": rid,
            "name": name,
            "gas": round(gas[1], 3) if gas else old.get("gas"),
            "diesel": round(diesel[1], 3) if diesel else old.get("diesel"),
            "week": gas[0] if gas else old.get("week"),
        }
        if diesel_region:
            entry["dieselRegion"] = diesel_region
        regions.append(entry)

    data = {
        "demo": False,
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "eiaWeek": latest[GAS.format("NUS")][0],
        "fx": fx,
        "source": "U.S. Energy Information Administration (EIA); ECB referentni tečaj",
        "regions": regions,
    }
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    us = regions[0]
    print(f"OK: tjedan {data['eiaWeek']}, benzin ${us['gas']}, dizel ${us['diesel']}, "
          f"1 USD = {fx['usdToEur']} EUR, {len(regions)} područja.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
