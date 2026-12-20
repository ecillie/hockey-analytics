# Reference CSVs

The season CSVs are not tracked in git. Azure Blob Storage is the record for
them: the `ingestion-data` container holds one copy of each file, in the same
folder layout used here.

| Blob path in `ingestion-data` | Seasons covered |
| --- | --- |
| `skater advanced/skaters_2008_to_2024.csv` | 2008 to 2024 |
| `goalie_advanced/goalies_2008_to_2024.csv` | 2008 to 2024 |
| `line data/lines_2008_to_2024.csv` | 2008 to 2024 |
| `team data/teams_2008_to_2024.csv` | 2008 to 2024 |

## How the folder is used

- Ingestion reads the skater and goalie files from `TRADEVALUE_DATA_DIR`. When
  the variable is unset it defaults to this folder (`backend/data`), so a local
  checkout needs the CSVs placed here, with the folder names above.
- `scripts/upload-blob-data.sh` uploads every `*.csv` under `backend/data` to
  the `ingestion-data` container, keeping the folder names as blob paths.
- A deployed run downloads the container contents to a directory and points
  `TRADEVALUE_DATA_DIR` at it (see `infra/README.md`).
