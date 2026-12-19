import json
import os
import urllib.request
import urllib.error

NEWSKY_API_KEY = os.environ["NEWSKY_API_KEY"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
DEFAULT_PILOT_ID = os.environ["DEFAULT_PILOT_ID"]

NEWSKY_FLIGHTS_COUNT = 50


def http_json(url, method="GET", headers=None, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Errore HTTP {e.code} su {url}: {err_body}")


def newsky_headers():
    return {
        "Authorization": f"Bearer {NEWSKY_API_KEY}",
        "Content-Type": "application/json",
    }


def supabase_headers(prefer="return=minimal"):
    return {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
        "Prefer": prefer,
    }


def fetch_recent_flights():
    url = "https://newsky.app/api/airline-api/flights/recent"
    res = http_json(url, method="POST", headers=newsky_headers(), body={"count": NEWSKY_FLIGHTS_COUNT})
    return res.get("results", [])


def fetch_flight_details(flight_id):
    url = f"https://newsky.app/api/airline-api/flight/{flight_id}"
    res = http_json(url, method="GET", headers=newsky_headers())
    return res.get("flight", res)


def get_existing_pirep_links():
    url = f"{SUPABASE_URL.rstrip('/')}/rest/v1/pireps?select=newsky_link"
    rows = http_json(url, method="GET", headers=supabase_headers(prefer=""))
    return {r.get("newsky_link") for r in rows if r.get("newsky_link")}


def get_existing_finance_descriptions():
    url = f"{SUPABASE_URL.rstrip('/')}/rest/v1/finances?select=description"
    rows = http_json(url, method="GET", headers=supabase_headers(prefer=""))
    return {r.get("description") for r in rows if r.get("description")}


def get_profiles_map():
    url = f"{SUPABASE_URL.rstrip('/')}/rest/v1/profiles?select=id,full_name,callsign"
    rows = http_json(url, method="GET", headers=supabase_headers(prefer=""))
    by_name = {}
    for r in rows:
        name = (r.get("full_name") or "").strip().lower()
        if name:
            by_name[name] = r["id"]
    return by_name


def insert_row(table, payload):
    url = f"{SUPABASE_URL.rstrip('/')}/rest/v1/{table}"
    http_json(url, method="POST", headers=supabase_headers(), body=payload)


def pick(obj, *keys, default=None):
    for key in keys:
        cur = obj
        for part in key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                cur = None
                break
        if cur is not None:
            return cur
    return default


def main():
    print("Scarico i voli recenti da Newsky...")
    flights = fetch_recent_flights()
    print(f"Trovati {len(flights)} voli.")
    if not flights:
        return

    existing_links = get_existing_pirep_links()
    existing_fin = get_existing_finance_descriptions()
    profiles_by_name = get_profiles_map()
    added_pireps = 0
    added_finances = 0

    for item in flights:
        if item.get("deleted"):
            continue
        fid = pick(item, "_id", "id")
        if not fid:
            continue
        newsky_link = f"https://newsky.app/flight/{fid}"
        if newsky_link in existing_links:
            continue

        detail = fetch_flight_details(fid) or item
        if detail.get("deleted"):
            continue
        if not detail.get("close") and not pick(detail, "result.totals"):
            continue

        airline_icao = str(pick(detail, "airline.icao", default="TIR")).upper()
        raw_flt = str(pick(detail, "flightNumber", default="000")).upper()
        flight_number = raw_flt if raw_flt.startswith(airline_icao) else f"{airline_icao}{raw_flt}"

        dep_icao = str(pick(detail, "dep.icao", default="LIEO")).upper()
        arr_icao = str(pick(detail, "actArr.icao", "arr.icao", default="LIRF")).upper()
        aircraft_type = str(pick(detail, "aircraft.airframe.icao", "aircraft.airframe.type", default="A20N")).upper()

        raw_duration = pick(detail, "durationAct", "result.totals.time", "duration", default=0)
        try:
            flight_time_min = int(round(float(raw_duration)))
        except (TypeError, ValueError):
            flight_time_min = 0

        raw_score = pick(detail, "rating", "result.rating")
        try:
            score = round(float(raw_score), 2) if raw_score is not None else None
        except (TypeError, ValueError):
            score = None

        pilot_fullname = str(pick(detail, "pilot.fullname", default="") or "").strip() or None
        matched_pilot_id = profiles_by_name.get(pilot_fullname.lower()) if pilot_fullname else None
        pilot_id = matched_pilot_id or DEFAULT_PILOT_ID

        insert_row("pireps", {
            "pilot_id": pilot_id,
            "pilot_name": pilot_fullname,
            "flight_number": flight_number,
            "aircraft_type": aircraft_type,
            "dep_icao": dep_icao,
            "arr_icao": arr_icao,
            "flight_time_min": flight_time_min,
            "landing_rate": 0,
            "score": score,
            "newsky_link": newsky_link,
        })
        existing_links.add(newsky_link)
        added_pireps += 1
        print(f"[PIREP] {flight_number} | {pilot_fullname or 'N/D'} | {dep_icao}->{arr_icao} | {flight_time_min}m | score: {score}")

        revenue = pick(detail, "result.totals.revenue", default=0) or 0
        expenses = pick(detail, "result.totals.expenses", default=0) or 0
        penalties = pick(detail, "result.totals.penalties", default=0) or 0

        if float(revenue) > 0:
            desc_in = f"Newsky {fid} - {flight_number} ({dep_icao}->{arr_icao})"
            if desc_in not in existing_fin:
                insert_row("finances", {"type": "income", "amount": float(revenue), "category": "Volo Newsky", "description": desc_in})
                existing_fin.add(desc_in)
                added_finances += 1

        if float(expenses) > 0:
            desc_out = f"Newsky spese {fid} - {flight_number} ({dep_icao}->{arr_icao})"
            if desc_out not in existing_fin:
                insert_row("finances", {"type": "expense", "amount": float(expenses), "category": "Spese Volo", "description": desc_out})
                existing_fin.add(desc_out)
                added_finances += 1

        if float(penalties) > 0:
            desc_pen = f"Newsky penali {fid} - {flight_number} ({dep_icao}->{arr_icao})"
            if desc_pen not in existing_fin:
                insert_row("finances", {"type": "expense", "amount": float(penalties), "category": "Penale Volo", "description": desc_pen})
                existing_fin.add(desc_pen)
                added_finances += 1

    print(f"Fatto! PIREP aggiunti: {added_pireps} | Movimenti bilancio aggiunti: {added_finances}")


if __name__ == "__main__":
    main()
