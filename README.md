# vibe-skatteverket-k4

Generate Swedish K4 SRU files from Interactive Brokers Activity Statements for import into [Skatteverket](https://www.skatteverket.se/) (Swedish Tax Agency).

A zero-dependency Python CLI tool that parses your IB trade history, converts USD amounts to SEK using official Riksbanken daily exchange rates, and outputs ready-to-import SRU files for your K4 tax declaration.

## Features

- **Parses IB Activity Statement CSV** — Extracts all closing trades (stocks, options, ETFs) from the `Trades` section, with fallback to `Realized & Unrealized Performance Summary`
- **Automatic FX conversion** — Fetches daily USD/SEK rates from [Riksbanken's REST API](https://www.riksbank.se/) (no API key required), using the sell-date rate for each trade
- **Accurate cost calculation** — Uses `Proceeds - Realized P/L` to capture all commissions (both buy and sell side)
- **Aggregates by symbol** — Multiple trades of the same security are combined into a single K4 row
- **Multi-page support** — Automatically splits into multiple K4 pages (max 9 rows per page in Section A)
- **Official SRU format** — Output follows the [Skatteverket technical specification](https://www.skatteverket.se/foretag/inkomstdeklaration/forredovisningsbyraer/tekniskinformationomfiloverforing.4.13948c0e18e810bfa0cca8.html) (SKV 269, field codes verified against `K4_SKV2104-28-02-25-01.xls`)
- **Zero dependencies** — Pure Python 3 standard library, no pip installs needed

## Quick Start

```bash
python vibe_tax.py \
  -i activity_statement.csv \
  -p "YYYYMMDD-XXXX" \
  -n "First Last"
```

This will:
1. Parse your IB CSV for closed trades
2. Fetch daily USD/SEK rates from Riksbanken
3. Convert all amounts to SEK
4. Generate `output/INFO.SRU` and `output/BLANKETTER.SRU`
5. Print a summary table

Then upload `BLANKETTER.SRU` to Skatteverket:
**Mina sidor → Inkomstdeklaration → Försäljning av värdepapper (K4) → Importera**

## Usage

```
python vibe_tax.py -i <CSV> -p <PERSONNUMMER> -n <NAME> [OPTIONS]
```

### Required Arguments

| Argument | Description |
|----------|-------------|
| `-i`, `--input` | Path to IB Activity Statement CSV file |
| `-p`, `--personnummer` | Swedish personal identity number (`YYYYMMDD-XXXX`) |
| `-n`, `--namn` | Full name (as registered with Skatteverket) |

### Optional Arguments

| Argument | Description |
|----------|-------------|
| `-y`, `--year` | Tax year (default: `2025`) |
| `-o`, `--output` | Output directory (default: `output`) |
| `-r`, `--rate` | Fixed USD/SEK rate as fallback |
| `--rates-csv` | CSV file with daily exchange rates (`date;rate`) |

### Examples

**Basic usage (auto-fetches exchange rates):**
```bash
python vibe_tax.py -i trades.csv -p "19850101-1234" -n "Anna Andersson"
```

**With fixed fallback rate:**
```bash
python vibe_tax.py -i trades.csv -p "19850101-1234" -n "Anna Andersson" --rate 10.45
```

**With custom rates CSV (e.g., downloaded from Riksbanken):**
```bash
python vibe_tax.py -i trades.csv -p "19850101-1234" -n "Anna Andersson" --rates-csv riksbank_rates.csv
```

**Different tax year and output directory:**
```bash
python vibe_tax.py -i trades.csv -p "19850101-1234" -n "Anna Andersson" -y 2024 -o k4_2024
```

## How to Export Your IB Activity Statement

1. Log in to [Interactive Brokers](https://www.interactivebrokers.com/)
2. Go to **Performance & Reports → Statements**
3. Select **Activity Statement**
4. Set the period to cover the full tax year (Jan 1 – Dec 31)
5. Choose **CSV** format
6. Click **Run** or **Download**

## Exchange Rate Handling

The tool uses a three-tier approach for exchange rates:

1. **Riksbanken API** (default) — Automatically fetches official daily USD/SEK rates for the tax year
2. **Rates CSV** (`--rates-csv`) — Load rates from a local CSV file (format: `YYYY-MM-DD;rate`)
3. **Fixed rate** (`--rate`) — Used as fallback when no daily rate is available for a specific date

For weekends and holidays, the tool looks back up to 5 days to find the nearest available rate.

## Output Files

### `INFO.SRU`
Metadata file identifying the taxpayer and file format:
```
#DATABESKRIVNING_START
#PRODUKT SRU
#SKAPAD 20260430 120000
#PROGRAM vibe-tax 1.0
#FILNAMN BLANKETTER.SRU
#DATABESKRIVNING_SLUT
#MEDIELEV_START
#ORGNR 198501011234
#NAMN Anna Andersson
#MEDIELEV_SLUT
```

### `BLANKETTER.SRU`
K4 form data with trade details. Each page contains up to 9 rows:
```
#BLANKETT K4-2025P4
#IDENTITET 198501011234 20260430 120000
#NAMN Anna Andersson
#UPPGIFT 7014 1
#UPPGIFT 3100 100
#UPPGIFT 3101 AAPL
#UPPGIFT 3102 120000
#UPPGIFT 3103 100000
#UPPGIFT 3104 20000
#UPPGIFT 3105 0
#UPPGIFT 3300 120000
#UPPGIFT 3301 100000
#UPPGIFT 3304 20000
#UPPGIFT 3305 0
#BLANKETTSLUT
#FIL_SLUT
```

### K4 Section A Field Codes

Per the official Skatteverket specification (`K4_SKV2104-28-02-25-01.xls`):

| Field | Code Pattern | Description |
|-------|-------------|-------------|
| Antal | `3100 + i×10` | Number of shares/contracts sold |
| Beteckning | `3101 + i×10` | Security name/ticker |
| Försäljningspris | `3102 + i×10` | Selling price in SEK |
| Omkostnadsbelopp | `3103 + i×10` | Cost basis in SEK |
| Vinst | `3104 + i×10` | Gain (if profit) |
| Förlust | `3105 + i×10` | Loss (if loss) |

Where `i = 0..8` (rows 1-9). Totals use codes `3300`, `3301`, `3304`, `3305`.

## Cost Calculation

For each closing trade, the cost amount is calculated as:

```
cost_usd = abs(proceeds) - realized_pl
```

This is equivalent to `abs(basis) + abs(commission)`, ensuring both buy-side and sell-side commissions are included in the cost basis. This matches the K4 requirement where *omkostnadsbelopp* should include all acquisition costs.

## Limitations

- Only supports **Section A** (Marknadsnoterade aktier, aktieindexobligationer, aktieoptioner m.m.) of the K4 form
- Assumes **USD** as the trading currency (SEK trades pass through at rate 1.0)
- Maximum 300 sales can be imported via Skatteverket's web interface — for more, use the [e-filing service](https://www.skatteverket.se/foretag/etjansterochblanketter/allaetjanster/tjanster/filoverforing.4.3dfca4f410f4fc63c86800020896.html) or submit on paper
- Exchange rates are based on Riksbanken's daily USD/SEK mid-rate — Skatteverket's pre-filled values (from CRS reporting) may differ slightly (~1%) as brokers may use different rate sources

## SRU Format Reference

The SRU file format is defined by Skatteverket's official technical specification:

- **Technical info page**: [Teknisk information om filöverföring](https://www.skatteverket.se/foretag/inkomstdeklaration/forredovisningsbyraer/tekniskinformationomfiloverforing.4.13948c0e18e810bfa0cca8.html)
- **Specification package**: Download "Ändringar från och med 2025P4" (ZIP) from the page above
- **Key files in the package**:
  - `K4_SKV2104-28-02-25-01.xls` — K4 field code definitions
  - `Filexempel.xlsx` — SRU file format examples
  - `Medieleverantorsinfo_2025.xlsx` — INFO.SRU format specification
  - `_SKV269 blankettbilder med fältnamn 2025P4.pdf` — Form images with field names
- **Encoding**: ISO 8859-1 (Latin-1)

## License

MIT
