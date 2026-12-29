# Fatura da Eletricidade

A Home Assistant custom integration that works out Portuguese electricity bills,
including changes of price or supplier partway through a month.

**Status:** early development. The calculations work, but it can't be installed in
Home Assistant yet.

## Bill calculator

[`billing.py`](custom_components/fatura_da_eletricidade/billing.py) turns usage and
contract terms into invoice lines, VAT and a total. It doesn't depend on Home Assistant.

A bill is made of one or more segments. A new segment starts whenever the contract
terms change, so a new price never affects earlier usage. A change of supplier is
two separate bills.

It covers mainland Portugal from 1 January 2025:

- **Usage:** 6% VAT on the first 200 kWh per 30 days (300 kWh for large families) up
  to 6.9 kVA, and 23% on the rest. The limit follows the days billed, and is shared
  between tariff periods in proportion to their usage.
- **Contracted power:** 23% VAT. Up to 3.45 kVA, the network access part pays 6%.
- **IEC and DGEG:** 23% VAT.
- **Audiovisual contribution (CAV):** 6% VAT.

Sources: [Lei 38/2024][lei], [Portaria 247-A/2020][portaria] and [ERSE's guide][erse].

Suppliers differ in how many months of CAV and DGEG they charge on partial bills, so
those are inputs. The social tariff, Azores and Madeira aren't supported.

## Contracts, readings and invoices

[`account.py`](custom_components/fatura_da_eletricidade/account.py) works out every
bill from:

- **Contracts:** supplier, start date, expected closing day, fee rules and dated prices,
  with an optional last day for discounts. A new contract ends the previous one.
- **Readings:** the meter's counters at the end of each day. The same tri-hourly
  counters work for every type of tariff.
- **Invoices:** optional real dates, counters, fees and total, which replace the
  estimates for those days.

No result is stored, so correcting any of these also corrects past bills. When there's
no reading for the day a price changes, usage is spread evenly between the nearest
readings and the bill is marked as estimated. Replacing the meter isn't supported yet.

## Development

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
```

[lei]: https://info.portaldasfinancas.gov.pt/pt/informacao_fiscal/legislacao/diplomas_legislativos/Documents/Lei_38_2024.pdf
[portaria]: https://info.portaldasfinancas.gov.pt/pt/informacao_fiscal/legislacao/diplomas_legislativos/Documents/Portaria_247_A_2020.pdf
[erse]: https://www.erse.pt/media/0eydrnj1/ersexplica_iva-fatura_2025.pdf
