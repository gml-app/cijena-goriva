"""Tjedno ažuriranje cijena goriva u SAD-u i Hrvatskoj.

SAD: EIA API v2, USD po galonu.
Hrvatska: Europska komisija Weekly Oil Bulletin, Eurosuper 95 i automobilski dizel,
          cijene s porezima pretvorene u EUR po litri.
Tečaj: ECB dnevni referentni tečaj.

U GitHub Actionsu postaviti EIA_API_KEY kao repository secret.
Za čitanje službenog xlsx biltena koristi se openpyxl.
"""
import io
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data.json"
EIA_URL = "https://api.eia.gov/v2/petroleum/pri/gnd/data/"
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
EC_BULLETIN_URL = "https://energy.ec.europa.eu/data-and-analysis/weekly-oil-bulletin_en"
HR_DEMO = {
    "eurosuper95": 1.50,
    "diesel": 1.55,
    "week": None,
    "updated": None,
    "demo": True,
    "source": "Ogledni podaci; zamijenit će ih podaci Europske komisije",
}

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

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "application/json, text/html, application/vnd.openxmlformats-officedocument.spreadsheetml.sheet, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def http_get(url: str, retries: int = 3) -> bytes:
    last_error = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()[:300].decode("utf-8", "replace").replace("\n", " ")
            host = urllib.parse.urlparse(url).netloc
            print(f"Pokušaj {attempt}/{retries}: {host} vratio HTTP {exc.code}. Odgovor: {body}")
            last_error = exc
            if exc.code in (400, 401, 403, 404):
                break
        except urllib.error.URLError as exc:
            print(f"Pokušaj {attempt}/{retries}: mrežna greška: {exc.reason}")
            last_error = exc
        if attempt < retries:
            time.sleep(5 * attempt)
    raise RuntimeError(f"Preuzimanje nije uspjelo nakon {retries} pokušaja: {last_error}")


class LinkCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            attrs = dict(attrs)
            self.current = [attrs.get("href", ""), []]

    def handle_data(self, data):
        if self.current is not None:
            self.current[1].append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self.current is not None:
            href, parts = self.current
            self.links.append((href, " ".join(parts)))
            self.current = None


def normalize_text(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").replace("\xa0", " ")).casefold()
    text = "".join(character for character in text if not unicodedata.combining(character))
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def find_latest_ec_workbook(page_html: str) -> str:
    parser = LinkCollector()
    parser.feed(page_html)
    for href, label in parser.links:
        normalized_label = normalize_text(label)
        unquoted_href = urllib.parse.unquote(href).casefold()
        match_text = normalized_label + " " + unquoted_href
        if "prices with taxes" not in match_text:
            continue
        if "latest prices" not in match_text and ".xlsx" not in unquoted_href:
            continue
        url = urllib.parse.urljoin(EC_BULLETIN_URL, href)
        host = urllib.parse.urlparse(url).hostname
        if host not in {"energy.ec.europa.eu", "ec.europa.eu"}:
            raise RuntimeError("Poveznica biltena ne vodi na službenu domenu Europske komisije")
        return url
    raise RuntimeError("Na stranici Europske komisije nije pronađen najnoviji xlsx s cijenama i porezima")


def parse_number(value):
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r"\s+", "", str(value or "")).replace("\u00a0", "")
    if not text:
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    else:
        text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def parse_bulletin_date(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "")
    match = re.search(r"(20\d{2})[-_.](\d{1,2})[-_.](\d{1,2})", text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
        except ValueError:
            pass
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_ec_workbook(workbook_bytes: bytes, workbook_url: str) -> dict:
    workbook = load_workbook(io.BytesIO(workbook_bytes), read_only=True, data_only=True)
    try:
        sheet = workbook[workbook.sheetnames[0]]
        gas_col = diesel_col = header_row = None
        scan_rows = min(sheet.max_row or 20, 15)
        scan_cols = min(sheet.max_column or 20, 50)
        for row_number in range(1, scan_rows + 1):
            labels = [normalize_text(sheet.cell(row_number, col).value) for col in range(1, scan_cols + 1)]
            candidate_gas = next((i + 1 for i, label in enumerate(labels)
                                  if "95" in label and ("euro super" in label or "eurosuper" in label)), None)
            candidate_diesel = next((i + 1 for i, label in enumerate(labels)
                                     if ("gas oil automobile" in label or "automotive gas oil" in label
                                         or ("diesel" in label and "heating" not in label and "heavy" not in label))), None)
            if candidate_gas and candidate_diesel and candidate_gas != candidate_diesel:
                gas_col, diesel_col, header_row = candidate_gas, candidate_diesel, row_number
                break
        if not gas_col or not diesel_col:
            raise RuntimeError("Nisu pronađeni stupci Eurosuper 95 i automobilski dizel u xlsx biltenu")

        country_row = None
        for row_number in range(header_row + 1, (sheet.max_row or 0) + 1):
            if normalize_text(sheet.cell(row_number, 1).value) in {"croatia", "hrvatska"}:
                country_row = row_number
                break
        if not country_row:
            raise RuntimeError("U xlsx biltenu nije pronađen redak za Hrvatsku")

        def value_eur_per_litre(column):
            raw = parse_number(sheet.cell(country_row, column).value)
            if raw is None or raw <= 0:
                raise RuntimeError("U xlsx biltenu nedostaje hrvatska cijena")
            unit_is_1000_l = False
            for row_number in range(max(1, header_row - 1), min(sheet.max_row or header_row, header_row + 5) + 1):
                unit = normalize_text(sheet.cell(row_number, column).value)
                if "1000 l" in unit or "1000 litre" in unit or "1000 liter" in unit:
                    unit_is_1000_l = True
                    break
            if unit_is_1000_l or raw > 20:
                raw /= 1000.0
            if not 0.5 <= raw <= 5.0:
                raise RuntimeError(f"Sumnjiva cijena u xlsx biltenu: {raw}")
            return raw

        bulletin_week = None
        for row_number in range(1, min(sheet.max_row or 1, 12) + 1):
            for column in range(1, min(sheet.max_column or 1, 12) + 1):
                bulletin_week = parse_bulletin_date(sheet.cell(row_number, column).value)
                if bulletin_week:
                    break
            if bulletin_week:
                break
        if not bulletin_week:
            filename = urllib.parse.unquote(workbook_url)
            bulletin_week = parse_bulletin_date(filename)

        return {
            "eurosuper95": round(value_eur_per_litre(gas_col), 5),
            "diesel": round(value_eur_per_litre(diesel_col), 5),
            "week": bulletin_week,
            "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "demo": False,
            "source": "European Commission Weekly Oil Bulletin (prices with taxes)",
        }
    finally:
        workbook.close()


def fetch_ec_prices() -> dict:
    page = http_get(EC_BULLETIN_URL).decode("utf-8", "replace")
    workbook_url = find_latest_ec_workbook(page)
    workbook_bytes = http_get(workbook_url)
    return parse_ec_workbook(workbook_bytes, workbook_url)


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
    ] + [("facets[series][]", series_id) for series_id in series]
    payload = json.loads(http_get(EIA_URL + "?" + urllib.parse.urlencode(params)))
    rows = payload.get("response", {}).get("data", [])
    latest = {}
    for row in rows:
        series_id = row.get("series")
        period = row.get("period")
        value = row.get("value")
        if series_id is None or value in (None, ""):
            continue
        if series_id not in latest or period > latest[series_id][0]:
            latest[series_id] = (period, float(value))
    missing = [series_id for series_id in series if series_id not in latest]
    if missing:
        print("Upozorenje: EIA nije vratio serije:", ", ".join(missing))
    return latest


def fetch_ecb():
    root = ET.fromstring(http_get(ECB_URL))
    for cube in root.iter():
        if cube.get("currency") == "USD":
            eur_usd = float(cube.get("rate"))
            day = next((node.get("time") for node in root.iter() if node.get("time")), None)
            return {"eurUsd": eur_usd, "usdToEur": round(1 / eur_usd, 6), "date": day}
    raise RuntimeError("USD tečaj nije pronađen u ECB podacima")


def load_previous_data():
    if not DATA_FILE.exists():
        return {}
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def main() -> int:
    api_key = os.environ.get("EIA_API_KEY", "").strip()
    if not api_key:
        print("Greška: EIA_API_KEY nije postavljen.")
        return 1

    previous = load_previous_data()
    prev_regions = {} if previous.get("demo", True) else {
        region["id"]: region for region in previous.get("regions", [])
    }

    try:
        latest = fetch_eia(api_key)
    except Exception as exc:
        print(f"Greška: EIA podaci nisu dohvaćeni ({exc}). data.json ostaje nepromijenjen.")
        return 1
    if GAS.format("NUS") not in latest or DIESEL.format("NUS") not in latest:
        print("Greška: nedostaju nacionalne EIA cijene; data.json ostaje nepromijenjen.")
        return 1

    try:
        fx = fetch_ecb()
    except Exception as exc:
        if previous.get("fx") and not previous.get("demo"):
            print(f"Upozorenje: ECB nedostupan ({exc}); koristim prošli tečaj.")
            fx = previous["fx"]
        else:
            print(f"Greška: ECB nedostupan ({exc}) i nema prošlog tečaja.")
            return 1

    try:
        hr_prices = fetch_ec_prices()
        print("Europska komisija: Eurosuper 95 €{:.5f}/L, Eurodizel €{:.5f}/L, tjedan {}.".format(
            hr_prices["eurosuper95"], hr_prices["diesel"], hr_prices.get("week") or "nepoznat"
        ))
    except Exception as exc:
        old_hr = previous.get("hr", {})
        if (isinstance(old_hr.get("eurosuper95"), (int, float))
                and isinstance(old_hr.get("diesel"), (int, float))
                and old_hr.get("eurosuper95") > 0 and old_hr.get("diesel") > 0):
            hr_prices = old_hr
            print(f"Upozorenje: EU Oil Bulletin nije dohvaćen ({exc}); zadržavam postojeće hrvatske cijene.")
        else:
            hr_prices = dict(HR_DEMO)
            print(f"Upozorenje: EU Oil Bulletin nije dohvaćen ({exc}); ostaju ogledne hrvatske cijene.")

    regions = []
    for region_id, name, gas_series, diesel_series, diesel_region in REGIONS:
        gas = latest.get(GAS.format(gas_series))
        diesel = latest.get(DIESEL.format(diesel_series))
        old = prev_regions.get(region_id, {})
        if gas is None and old.get("gas") is None:
            print(f"Preskačem {name}: nema cijene benzina.")
            continue
        entry = {
            "id": region_id,
            "name": name,
            "gas": round(gas[1], 3) if gas else old.get("gas"),
            "diesel": round(diesel[1], 3) if diesel else old.get("diesel"),
            "week": gas[0] if gas else old.get("week"),
        }
        if diesel_region:
            entry["dieselRegion"] = diesel_region
        regions.append(entry)

    if not regions or regions[0].get("id") != "us":
        print("Greška: nema nacionalnih EIA cijena; data.json ostaje nepromijenjen.")
        return 1

    data = {
        "demo": False,
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "eiaWeek": latest[GAS.format("NUS")][0],
        "fx": fx,
        "source": "U.S. EIA; European Commission Weekly Oil Bulletin; ECB referentni tečaj",
        "hr": hr_prices,
        "regions": regions,
    }
    temporary_file = DATA_FILE.with_suffix(".json.tmp")
    temporary_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary_file.replace(DATA_FILE)
    us = regions[0]
    print(f"OK: EIA tjedan {data['eiaWeek']}, benzin ${us['gas']}, dizel ${us['diesel']}; "
          f"1 USD = {fx['usdToEur']} EUR; HR demo={hr_prices.get('demo', False)}; "
          f"ažurirano {len(regions)} područja.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
