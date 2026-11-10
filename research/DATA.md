# Research raw data

The research write-ups and result tables are tracked in `research/`. The raw data behind them is too big for git:
several files are over GitHub's 100 MB limit. So it is attached to the GitHub Release **`research-data-2026-11-10`**
of this repo instead. It holds market data and paper/order-flow recordings only, no keys.

| Asset | Unpacks to | What it is |
|---|---|---|
| `research-data.tar.gz` | `research/data/` (not `results/`, which is tracked) | Downloaded caches: candles, funding, prices, order books, plus the fetch and run logs. The research tools can also re-download them |
| `orderflow-days-1027-1030.tar` | `logs/orderflow-days/2026-10-27` to `2026-10-30` | Order-flow test recordings, one folder per day: Lighter-RH book and trades (`rh.jsonl.gz`), Binance (`bn.jsonl.gz`), the day's journals |
| `orderflow-days-1031-1103.tar` | `logs/orderflow-days/2026-10-31` to `2026-11-03`, plus `models/` | The rest of the test, and the fitted models |
| `orderflow-runs-other.tar` | `logs/orderflow-final`, `orderflow-snap1`, `orderflow-snap2`, `orderflow-rec-20261026` | The earlier recording runs and snapshots |
| `SHA256SUMS.txt` | | Checksums of the four archives |

The test these recordings back is written up in [orderflow-skew-final.md](orderflow-skew-final.md) and
[orderflow-skew-preregistration.md](orderflow-skew-preregistration.md).

## Restore, from the repo root

```
gh release download research-data-2026-11-10 --repo jensonrajawali10/lighter-bot -D tmp-research
cd tmp-research && sha256sum -c SHA256SUMS.txt && cd ..
tar -xzf tmp-research/research-data.tar.gz
tar -xf tmp-research/orderflow-days-1027-1030.tar
tar -xf tmp-research/orderflow-days-1031-1103.tar
tar -xf tmp-research/orderflow-runs-other.tar
```

About 3.2 GB unpacked. The folders stay git-ignored, so they never go into a commit.
