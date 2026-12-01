# Gold Watch VN

Watches Vietnamese gold prices and sends a Telegram alert telling you **when** buying
looks reasonable and **where** it is cheapest.

- Runs on GitHub Actions (`.github/workflows/gold-watch.yml`) at 09:30 and 15:30 Vietnam time.
- Sends Telegram (same `TELEGRAM_TOKEN` / `TELEGRAM_CHAT_ID` secrets as the news bot) when:
  - the signal level changes (WAIT ↔ ACCUMULATE ↔ BUY),
  - it is Monday's first run (weekly digest),
  - the workflow is started manually (`Run workflow`, force = true).
- `state.json` keeps the last level; `history.csv` logs every run.

## Data sources

| Data | Source |
|---|---|
| SJC / DOJI / Bao Tin Minh Chau / Phu Quy / Viettin bars and rings | `https://www.vang.today/api/prices` (third-party aggregator) |
| PNJ ring 9999 and SJC bar | `https://edge-api.pnj.io/ecom-frontend/v1/get-gold-price?zone=00` |
| World spot XAU/USD + 90-day history | vang.today (fallback `https://api.gold-api.com/price/XAU`) |
| USD/VND | Vietcombank selling rate XML (fallback `open.er-api.com`) |

World price in VND per luong = XAU/USD × (37.5 / 31.1035) × USD/VND.

## Scoring (0–100)

| Factor | Points | Rule |
|---|---|---|
| Premium of the cheapest 9999 ring over the world price | 40 | ≤5% → 40, ≤8% → 30, ≤12% → 15, else 0 |
| Buy/sell spread of that ring | 20 | ≤2% → 20, ≤3% → 12, ≤4% → 5, else 0 |
| World price drawdown from the Jan-2026 ATH ($5,594.82) | 20 | ≥30% → 20, ≥20% → 12, ≥10% → 6 |
| World trend | 20 | price > MA20 and MA20 rising → 20; price > MA20 → 10; else 0 |

Levels: **≥70 BUY**, **50–69 ACCUMULATE** (buy small, in steps), **<50 WAIT**.

The premium carries the most weight because the domestic premium (often 15%+ in 2026) is the
largest risk for a Vietnamese buyer: when import licences / the gold exchange add supply, the
premium can shrink even if the world price is flat.

Not financial advice. Tune thresholds in `gold_watch.py` (`score()` and `LEVELS`).

## Local run

```bash
python3 gold-watch/gold_watch.py --dry-run   # print only
python3 gold-watch/gold_watch.py --force     # send to Telegram (needs env vars)
```
