# /// script
# requires-python = ">=3.14"
# dependencies = ["openpyxl"]
# ///
"""Convert E-REDES' yearly loss profiles into the file the integration uses.

Download "Perfis de Perdas" for the year, published every December, from
https://www.e-redes.pt/pt-pt/clientes-e-parceiros/comercializadores/perfis-de-consumo

Then run: uv run scripts/update_losses.py Perfis_Perdas_E-REDES_2027.xlsx
"""

import sys
from datetime import timedelta
from math import prod
from pathlib import Path

import openpyxl

FOLDER = Path(__file__).parent.parent / (
    "custom_components/fatura_da_eletricidade/losses"
)
# Energy for a low voltage home goes through every one of these networks.
NETWORKS = ["BT", "MT", "AT", "AT/RNT 1"]


def main() -> None:
    """Write one line per day with the losses in millionths."""
    sheet = openpyxl.load_workbook(sys.argv[1], read_only=True, data_only=True)
    rows = list(sheet.worksheets[0].iter_rows(values_only=True))
    if list(rows[2][4:8]) != NETWORKS:
        raise SystemExit(f"Unexpected columns: {rows[2]}")

    days: dict[object, list[int]] = {}
    for row in rows[3:]:
        if row[1] is not None:
            losses = prod(1 + value for value in row[4:8]) - 1
            days.setdefault(row[1].date(), []).append(round(losses * 1_000_000))
    dates = list(days)
    expected = [dates[0] + timedelta(days=n) for n in range(len(dates))]
    if dates != expected or len({day.year for day in dates}) != 1 or len(dates) < 365:
        raise SystemExit("The file doesn't have every day of one year")

    target = FOLDER / f"{dates[0].year}.csv"
    target.write_text(
        "\n".join(",".join(map(str, values)) for values in days.values()) + "\n"
    )
    print(f"Wrote {target}")


if __name__ == "__main__":
    main()
