#!/usr/bin/env python3
"""
vibe-tax: Generate Swedish K4 SRU files from Interactive Brokers Activity Statement.

Parses IB CSV trades, converts USD→SEK using Riksbanken daily rates,
and outputs INFO.SRU + BLANKETTER.SRU for Skatteverket import.

Usage:
    python vibe_tax.py -i activity.csv -p "YYYYMMDD-XXXX" -n "Förnamn Efternamn"
    python vibe_tax.py -i activity.csv -p "YYYYMMDD-XXXX" -n "Namn" --rate 10.45
    python vibe_tax.py -i activity.csv -p "YYYYMMDD-XXXX" -n "Namn" --rates-csv riksbank.csv
"""

import csv
import argparse
import sys
import os
import json
from datetime import datetime, timedelta
from collections import defaultdict
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError


# ---------------------------------------------------------------------------
# 1. IB CSV Parsing
# ---------------------------------------------------------------------------

def parse_ib_trades(csv_path):
    """
    Parse IB Activity Statement CSV and extract closed trades from the
    'Trades' section. Falls back to 'Realized & Unrealized Performance Summary'.

    IB CSV structure: each row starts with SectionName, RowType (Header/Data/Total), ...
    """
    trades = []
    in_trades = False
    headers = None

    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 3:
                continue

            section = row[0].strip()
            row_type = row[1].strip()

            if section == "Trades":
                if row_type == "Header":
                    headers = [h.strip() for h in row[2:]]
                    in_trades = True
                elif row_type == "Data" and in_trades and headers:
                    values = [v.strip() for v in row[2:]]
                    rec = dict(zip(headers, values))
                    code = rec.get("Code", "")
                    # Keep closing trades: C, C;P, C;Ep, C;IA etc.
                    if "C" in code.split(";") or code.startswith("C"):
                        trades.append(rec)
            elif in_trades and section != "Trades":
                in_trades = False

    if not trades:
        print("  No trades in 'Trades' section, trying performance summary...")
        trades = _parse_realized_summary(csv_path)

    return trades


def _parse_realized_summary(csv_path):
    """Fallback parser for the aggregated realized P&L section."""
    trades = []
    in_section = False
    headers = None

    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 3:
                continue
            section = row[0].strip()
            row_type = row[1].strip()

            if "Realized" in section and "Performance" in section:
                if row_type == "Header":
                    headers = [h.strip() for h in row[2:]]
                    in_section = True
                elif row_type == "Data" and in_section and headers:
                    values = [v.strip() for v in row[2:]]
                    rec = dict(zip(headers, values))
                    cat = rec.get("Asset Category", "")
                    if cat and cat != "Total":
                        trades.append(rec)
            elif in_section and section and "Realized" not in section:
                in_section = False

    return trades


# ---------------------------------------------------------------------------
# 2. Exchange Rates
# ---------------------------------------------------------------------------

def fetch_riksbanken_rates(year):
    """Fetch daily USD/SEK rates from Riksbanken REST API (no key needed for this endpoint)."""
    url = (
        f"https://api.riksbank.se/swea/v1/Observations/"
        f"SEKUSDPMI/{year}-01-01/{year}-12-31"
    )
    try:
        req = Request(url, headers={"Accept": "application/json", "User-Agent": "vibe-tax/1.0"})
        with urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        rates = {}
        for obs in data:
            d = str(obs.get("date", ""))[:10]
            v = obs.get("value")
            if d and v is not None:
                rates[d] = float(v)
        return rates if rates else None

    except (URLError, HTTPError, json.JSONDecodeError, ValueError) as e:
        print(f"  Riksbanken API error: {e}")
        return None


def load_rates_csv(csv_path):
    """
    Load exchange rates from CSV. Supports Riksbanken download format.
    Tries semicolon then comma delimiter. Expected: date;rate or date,rate.
    """
    rates = {}
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        content = f.read()

    delimiter = ";" if ";" in content else ","
    for line in content.splitlines():
        parts = line.split(delimiter)
        if len(parts) < 2:
            continue
        try:
            date_str = parts[0].strip().strip('"')
            rate_str = parts[1].strip().strip('"').replace(",", ".").replace(" ", "")
            rate = float(rate_str)
            # Normalize date to YYYY-MM-DD
            if len(date_str) == 10 and "-" in date_str:
                pass
            elif "/" in date_str:
                p = date_str.split("/")
                date_str = f"{p[2]}-{p[1]}-{p[0]}" if len(p[2]) == 4 else date_str
            if rate > 0:
                rates[date_str] = rate
        except (ValueError, IndexError):
            continue

    return rates


def get_rate(rates, trade_date, fallback_rate=None):
    """Get rate for a date, looking back up to 5 days for weekends/holidays."""
    if not rates:
        return fallback_rate
    for delta in range(6):
        d = trade_date - timedelta(days=delta)
        key = d.strftime("%Y-%m-%d")
        if key in rates:
            return rates[key]
    return fallback_rate


# ---------------------------------------------------------------------------
# 3. Trade Processing
# ---------------------------------------------------------------------------

def parse_amount(s):
    """Parse IB numeric string (handles commas as thousands sep)."""
    if not s:
        return 0.0
    return float(s.replace(",", ""))


def parse_trade_date(s):
    """Parse IB date/time string into a date object."""
    s = s.strip().strip('"')
    for fmt in (
        "%Y-%m-%d, %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%Y%m%d;%H%M%S",
        "%Y%m%d%H%M%S",
        "%Y%m%d",
    ):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    # Try extracting just first 10 chars
    if len(s) >= 10:
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d").date()
        except ValueError:
            pass
    raise ValueError(f"Cannot parse date: '{s}'")


def process_trades(trades, rates, fallback_rate):
    """
    Convert trades to SEK and aggregate by symbol.

    For each closing trade:
      - Selling price (USD) = abs(Proceeds)
      - Cost amount (USD) = abs(Proceeds) - Realized P/L
        This equals abs(Basis) + abs(Comm/Fee), capturing all costs.
      - Both converted to SEK using the sell-date exchange rate.

    Returns sorted list of position dicts.
    """
    agg = defaultdict(lambda: {"designation": "", "qty": 0, "sell_sek": 0.0, "cost_sek": 0.0})

    for t in trades:
        symbol = t.get("Symbol", "")
        currency = t.get("Currency", "USD")
        date_str = t.get("Date/Time", t.get("DateTime", ""))

        # FX rate (sell-date rate for both proceeds and cost)
        if currency == "SEK":
            rate = 1.0
        elif date_str:
            try:
                td = parse_trade_date(date_str)
                rate = get_rate(rates, td, fallback_rate)
            except ValueError:
                rate = fallback_rate
        else:
            rate = fallback_rate

        if rate is None:
            print(f"ERROR: No FX rate for {symbol} on {date_str}")
            print("Provide --rate <number> or --rates-csv <file>")
            sys.exit(1)

        proceeds = abs(parse_amount(t.get("Proceeds", "0")))
        realized_pl = parse_amount(t.get("Realized P/L", "0"))
        qty = abs(int(float(t.get("Quantity", "0").replace(",", "") or "0")))

        # Cost = selling price minus profit (includes all commissions)
        cost_usd = proceeds - realized_pl

        desc = t.get("Description", "") or symbol
        agg[symbol]["designation"] = desc.upper()
        agg[symbol]["qty"] += qty
        agg[symbol]["sell_sek"] += proceeds * rate
        agg[symbol]["cost_sek"] += cost_usd * rate

    result = []
    for sym, d in agg.items():
        sell = round(d["sell_sek"])
        cost = round(d["cost_sek"])
        result.append({
            "symbol": sym,
            "designation": d["designation"],
            "quantity": d["qty"],
            "selling_price": sell,
            "cost_amount": cost,
            "gain": max(0, sell - cost),
            "loss": max(0, cost - sell),
        })

    result.sort(key=lambda x: x["designation"])
    return result


# ---------------------------------------------------------------------------
# 4. SRU File Generation
# ---------------------------------------------------------------------------

def generate_sru(positions, personnummer, namn, inkomstar, output_dir):
    """
    Generate INFO.SRU and BLANKETTER.SRU.

    K4 Section A field codes (per row, 0-indexed):
        base = 3100 + row_index * 10
        +0 = Antal (quantity)
        +1 = Beteckning (designation)
        +2 = Försäljningspris (selling price SEK)
        +3 = Omkostnadsbelopp (cost amount SEK)
        +4 = Vinst (gain)
        +5 = Förlust (loss)

    Section A totals: 3300, 3301, 3304, 3305
    Max 9 rows per blankett page.
    """
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    pnr = personnummer.replace("-", "").replace(" ", "")
    ts = datetime.now().strftime("%Y%m%d %H%M%S")

    # --- INFO.SRU ---
    # Format per official SKV 269 / Skatteverket technical specification
    info = [
        "#DATABESKRIVNING_START",
        "#PRODUKT SRU",
        f"#SKAPAD {ts.replace(' ', ' ')}",
        "#PROGRAM vibe-tax 1.0",
        "#FILNAMN BLANKETTER.SRU",
        "#DATABESKRIVNING_SLUT",
        "#MEDIELEV_START",
        f"#ORGNR {pnr}",
        f"#NAMN {namn}",
        "#MEDIELEV_SLUT",
    ]
    info_path = out / "INFO.SRU"
    _write_sru(info_path, info)

    # --- BLANKETTER.SRU ---
    lines = []
    blankett_num = 1

    for page_start in range(0, len(positions), 9):
        page = positions[page_start : page_start + 9]
        lines.append(f"#BLANKETT K4-{inkomstar}P4")
        lines.append(f"#IDENTITET {pnr} {ts}")
        lines.append(f"#NAMN {namn}")
        lines.append(f"#UPPGIFT 7014 {blankett_num}")

        t_sell = t_cost = t_gain = t_loss = 0

        for i, pos in enumerate(page):
            base = 3100 + i * 10
            lines.append(f"#UPPGIFT {base} {pos['quantity']}")
            lines.append(f"#UPPGIFT {base + 1} {pos['designation']}")
            lines.append(f"#UPPGIFT {base + 2} {pos['selling_price']}")
            lines.append(f"#UPPGIFT {base + 3} {pos['cost_amount']}")
            lines.append(f"#UPPGIFT {base + 4} {pos['gain']}")
            lines.append(f"#UPPGIFT {base + 5} {pos['loss']}")

            t_sell += pos["selling_price"]
            t_cost += pos["cost_amount"]
            t_gain += pos["gain"]
            t_loss += pos["loss"]

        lines.append(f"#UPPGIFT 3300 {t_sell}")
        lines.append(f"#UPPGIFT 3301 {t_cost}")
        lines.append(f"#UPPGIFT 3304 {t_gain}")
        lines.append(f"#UPPGIFT 3305 {t_loss}")
        lines.append("#BLANKETTSLUT")
        blankett_num += 1

    lines.append("#FIL_SLUT")
    blankett_path = out / "BLANKETTER.SRU"
    _write_sru(blankett_path, lines)

    return info_path, blankett_path


def _write_sru(path, lines):
    """Write SRU file with ISO-8859-1 encoding."""
    with open(path, "w", encoding="iso-8859-1") as f:
        for line in lines:
            f.write(line + "\n")


# ---------------------------------------------------------------------------
# 5. Summary Output
# ---------------------------------------------------------------------------

def print_summary(positions):
    """Print a human-readable summary table."""
    w = 95
    print("\n" + "=" * w)
    print(
        f"{'DESIGNATION':<35} {'QTY':>6} {'SELL SEK':>12} "
        f"{'COST SEK':>12} {'GAIN':>10} {'LOSS':>10}"
    )
    print("-" * w)

    ts = tc = tg = tl = 0
    for p in positions:
        name = p["designation"][:34]
        print(
            f"{name:<35} {p['quantity']:>6} {p['selling_price']:>12,} "
            f"{p['cost_amount']:>12,} {p['gain']:>10,} {p['loss']:>10,}"
        )
        ts += p["selling_price"]
        tc += p["cost_amount"]
        tg += p["gain"]
        tl += p["loss"]

    print("-" * w)
    print(f"{'TOTAL':<35} {'':>6} {ts:>12,} {tc:>12,} {tg:>10,} {tl:>10,}")
    print(f"\nNet result: {tg - tl:>+,} SEK")
    print(f"Positions: {len(positions)}  |  Blankett pages: {(len(positions) + 8) // 9}")
    print("=" * w)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Generate K4 SRU files from IB Activity Statement"
    )
    parser.add_argument("-i", "--input", required=True, help="IB Activity Statement CSV")
    parser.add_argument("-p", "--personnummer", required=True, help="YYYYMMDD-XXXX")
    parser.add_argument("-n", "--namn", required=True, help="Full name")
    parser.add_argument("-y", "--year", type=int, default=2025, help="Tax year (default 2025)")
    parser.add_argument("-o", "--output", default="output", help="Output directory")
    parser.add_argument("-r", "--rate", type=float, help="Fixed USD/SEK rate (fallback)")
    parser.add_argument("--rates-csv", help="CSV with daily rates (date;rate)")

    args = parser.parse_args()

    if not os.path.exists(args.input):
        print(f"Error: {args.input} not found")
        sys.exit(1)

    print("vibe-tax: IB → K4 SRU Generator")
    print(f"Tax year: {args.year}  |  Input: {args.input}\n")

    # 1. Parse
    print("[1/4] Parsing IB trades...")
    trades = parse_ib_trades(args.input)
    print(f"  Found {len(trades)} closed trade(s)")
    if not trades:
        print("ERROR: No closed trades found. Check your CSV file.")
        sys.exit(1)

    # 2. Exchange rates
    print("[2/4] Loading exchange rates...")
    rates = {}
    if args.rates_csv:
        rates = load_rates_csv(args.rates_csv)
        print(f"  Loaded {len(rates)} rates from {args.rates_csv}")
    else:
        api_rates = fetch_riksbanken_rates(args.year)
        if api_rates:
            rates = api_rates
            print(f"  Fetched {len(rates)} daily rates from Riksbanken")
        else:
            print("  Riksbanken API unavailable")

    if not rates and not args.rate:
        print("\nNo exchange rates available. Use one of:")
        print("  --rate 10.45          Fixed USD/SEK rate")
        print("  --rates-csv rates.csv Daily rates CSV")
        sys.exit(1)

    if args.rate:
        print(f"  Fallback rate: {args.rate} SEK/USD")

    # 3. Process
    print("[3/4] Converting to SEK & aggregating...")
    positions = process_trades(trades, rates, args.rate)
    print(f"  {len(positions)} position(s)")

    # 4. Generate SRU
    print(f"[4/4] Writing SRU files to {args.output}/")
    info_path, blankett_path = generate_sru(
        positions, args.personnummer, args.namn, args.year, args.output
    )
    print(f"  {info_path}")
    print(f"  {blankett_path}")

    print_summary(positions)

    print(f"\nUpload {blankett_path} to Skatteverket:")
    print("  Mina sidor → Inkomstdeklaration → K4 → Importera")
    print("\n⚠  Review numbers above before submitting!")


if __name__ == "__main__":
    main()
