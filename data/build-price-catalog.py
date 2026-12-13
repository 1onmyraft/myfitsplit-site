#!/usr/bin/env python3
"""Build a compact, separately licensed Open Prices historical observation database.

Standard library only. Read the official daily exports, not retailer web pages.
See docs/nutrition/grocery-prices.md for provenance and selection limitations.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import gzip
import hashlib
import json
from pathlib import Path
import urllib.request

BASE = "https://prices.openfoodfacts.org/data/"
OUT = Path(__file__).resolve().parents[1] / "CoachApp/Groceries/PriceCatalog.json"
SHOP_TYPES = {"supermarket", "convenience", "grocery", "food", "greengrocer", "farm", "organic", "wholesale"}


def rows(path):
    with gzip.open(path, "rt", encoding="utf-8") as source:
        for line in source:
            yield json.loads(line)


def positive(value):
    try:
        number = Decimal(str(value))
        return number.is_finite() and number > 0
    except InvalidOperation:
        return False


def eligible_product(product):
    return (product.get("source") == "off" and (product.get("product_name") or "").strip()
            and (product.get("quantity") or "").strip() and product.get("categories_tags")
            and positive(product.get("product_quantity"))
            and product.get("product_quantity_unit") in {"g", "ml", "kg", "l", "L", "oz", "fl oz"})


def eligible_location(location):
    return (location.get("type") == "OSM" and location.get("osm_tag_key") == "shop"
            and location.get("osm_tag_value") in SHOP_TYPES
            and location.get("osm_name") and location.get("osm_display_name")
            and location.get("osm_id") and location.get("osm_type") in {"NODE", "WAY", "RELATION"}
            and location.get("osm_lat") is not None and location.get("osm_lon") is not None)


def eligible_price(price, products, locations, as_of):
    try:
        observed = date.fromisoformat(price.get("date", ""))
    except (ValueError, TypeError):
        return False
    return (price.get("type") == "PRODUCT" and price.get("product_code") in products
            and price.get("location_id") in locations and price.get("proof_id")
            and not price.get("duplicate_of") and price.get("price_per") is None
            and not price.get("price_is_discounted") and positive(price.get("price"))
            and isinstance(price.get("currency"), str) and len(price["currency"]) == 3
            and price["currency"].isalpha() and as_of - timedelta(days=730) <= observed <= as_of)


def build(source_dir, as_of, store_limit=1000, per_store=20):
    products = {p["code"]: p for p in rows(source_dir / "products.jsonl.gz") if eligible_product(p)}
    locations = {p["id"]: p for p in rows(source_dir / "locations.jsonl.gz") if eligible_location(p)}
    latest = {}
    eligible_count = 0
    for price in rows(source_dir / "prices.jsonl.gz"):
        if not eligible_price(price, products, locations, as_of):
            continue
        eligible_count += 1
        key = (price["location_id"], price["product_code"], price["currency"])
        previous = latest.get(key)
        if previous is None or (price["date"], price["id"]) > (previous["date"], previous["id"]):
            latest[key] = price
    by_location = defaultdict(list)
    for price in latest.values():
        by_location[price["location_id"]].append(price)
    # US first for this app's shoppers; breadth is dataset coverage, NEVER popularity.
    selected = sorted(by_location, key=lambda key: (
        locations[key].get("osm_address_country_code") != "US", -len(by_location[key]), key
    ))[:store_limit]
    observations = []
    for location_id in selected:
        candidates = sorted(by_location[location_id], key=lambda p: (p["date"], p["id"]), reverse=True)
        observations.extend(candidates[:per_store])
    used_codes = sorted({p["product_code"] for p in observations})
    product_index = {code: i for i, code in enumerate(used_codes)}
    location_index = {key: i for i, key in enumerate(selected)}
    product_rows = [{"code": code, "name": products[code]["product_name"].strip(),
                     "brand": products[code].get("brands") or "", "package": products[code]["quantity"].strip(),
                     "quantity": str(products[code]["product_quantity"]),
                     "unit": products[code]["product_quantity_unit"],
                     "synced": products[code].get("source_last_synced") or ""} for code in used_codes]
    location_rows = []
    for key in selected:
        location = locations[key]
        location_rows.append({"id": key, "osmID": location["osm_id"], "osmType": location["osm_type"].lower(),
                              "name": location["osm_name"], "address": location["osm_display_name"],
                              "country": location.get("osm_address_country_code") or "",
                              "latitude": float(location["osm_lat"]), "longitude": float(location["osm_lon"])})
    counts = Counter(locations[key].get("osm_address_country_code") or "unknown" for key in selected)
    sources = []
    for name in ("prices", "products", "locations"):
        path = source_dir / f"{name}.jsonl.gz"
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        sources.append({"url": BASE + path.name, "sha256": digest.hexdigest()})
    return {"version": 1, "builtOn": as_of.isoformat(), "license": "ODbL-1.0",
            "licenseURL": "https://opendatacommons.org/licenses/odbl/1-0/",
            "attribution": "Open Prices / Open Food Facts contributors; locations © OpenStreetMap contributors",
            "sources": sources,
            "coverage": {"eligibleObservations": eligible_count, "eligibleLocations": len(by_location),
                         "eligibleUSLocations": sum(locations[key].get("osm_address_country_code") == "US" for key in by_location),
                         "earliestEligibleDate": (as_of - timedelta(days=730)).isoformat(),
                         "includedCountries": dict(sorted(counts.items())),
                         "selection": "Last 730 days only; US locations first, then distinct eligible product/currency coverage; latest 20 per location. Not popularity."},
            "products": product_rows, "locations": location_rows,
            "observations": [{"id": p["id"], "product": product_index[p["product_code"]],
                              "location": location_index[p["location_id"]], "amount": p["price"],
                              "currency": p["currency"].upper(), "date": p["date"], "proofID": p["proof_id"]}
                             for p in observations]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", type=Path, help="Directory containing official prices/products/locations.jsonl.gz")
    parser.add_argument("--as-of", type=date.fromisoformat, required=True, help="UTC construction date (YYYY-MM-DD), not a shelf-price date")
    parser.add_argument("--download", action="store_true", help="Download public official exports into source_dir; no authentication")
    parser.add_argument("--output", type=Path, default=OUT)
    args = parser.parse_args()
    if args.download:
        args.source_dir.mkdir(parents=True, exist_ok=True)
        for name in ("prices", "products", "locations"):
            request = urllib.request.Request(BASE + name + ".jsonl.gz", headers={"User-Agent": "CoachApp-OfflineCatalog/1.0"})
            with urllib.request.urlopen(request, timeout=120) as response:
                (args.source_dir / (name + ".jsonl.gz")).write_bytes(response.read())
    catalog = build(args.source_dir, args.as_of)
    args.output.write_text(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(json.dumps({"locations": len(catalog["locations"]), "products": len(catalog["products"]),
                      "observations": len(catalog["observations"]), "bytes": args.output.stat().st_size,
                      "coverage": catalog["coverage"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
