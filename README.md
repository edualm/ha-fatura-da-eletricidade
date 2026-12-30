# Fatura da Eletricidade

A Home Assistant custom integration that works out Portuguese electricity bills,
including changes of price or supplier partway through a month.

**Status:** early development. It can be installed by hand, but isn't published yet.

## Installing

It needs Home Assistant 2026.11 or later. Copy `custom_components/fatura_da_eletricidade`
into the `custom_components` folder next to your `configuration.yaml`, restart Home
Assistant, and go to **Settings → Devices & services → Add integration → Fatura da
Eletricidade**. The screens are in Portuguese and English.

You need sensors with the meter's running totals: one, two (Vazio and Fora de Vazio)
or three (Vazio, Ponta and Cheias). The last invoice helps, as it has everything the
setup asks for.

Later changes have their own buttons on the integration's page:

- **Switch supplier:** the previous contract ends the day before the new one starts.
  It also adds older contracts, to see past bills.
- **Add prices:** new prices, contracted power or tariff with the same supplier.
- **Add invoice:** optional. Corrects a bill's dates, counters or fees, and compares
  the total.
- **Replace meter:** the counters start again on the new meter. It has to have the same
  counters as the old one. For another kind of meter, delete the integration and add it
  again.

## Sensors

| Sensor | Shows |
| --- | --- |
| Current bill | The bill so far, for the supplier's billing period |
| Projected bill | The same bill once it closes, at the average usage of the last 30 days |
| This month | The calendar month so far, with one month of fees |
| Last bill | The latest closed bill, and how far it is from the invoice |
| Energy price | What one more kWh costs now on each counter, with discounts and taxes |

Amounts include VAT. Their attributes have the dates, usage and parts of the bill.

In the Energy dashboard, choose **Use an entity with current price** for each counter
and pick its energy price. The price goes up when the bill passes the usage with 6%
VAT. It doesn't include contracted power, DGEG or CAV.

A sensor is unknown when there isn't enough data, such as before the first full bill.
If contracts, invoices and readings contradict each other, the sensors become
unavailable and **Settings → Repairs** explains why.

## Indexed tariffs

Choose how the energy price is indexed on the contract or on **Add prices**. The market
prices come from Home Assistant's own **OMIE** integration, which has to be added first.

Suppliers write their formulas in different ways, but they all have this shape:

```text
(OMIE + margin) x (1 + losses) + network access + other costs
```

| Supplier's offer sheet | Kind | Margin | Losses | Other costs |
| --- | --- | --- | --- | --- |
| Coopérnico Base 2.0: `(OMIE + k) x (1 + FP)` | Each quarter hour | `k` | empty | `TSE`, and `CR + CS` with their losses |
| Goldenergy Index: `Pomie x (1 + Perdas) + QTarifa + CG` | Average | empty | from the invoice, or empty | `QTarifa + CG` + social tariff |

The network access price (TAR or TEPA) has its own field, as it depends on the period.
These are examples of how to read the sheets: check the values on yours.

- **Average:** the plain average of OMIE's prices over the days billed. Only with a
  single rate.
- **Each quarter hour:** every price is weighted by what was used during it, from the
  recorder's 5-minute statistics. Older days only have hourly statistics, which are
  split evenly. Days without either are taken as even usage, and the bill is marked as
  estimated.
- **Losses:** without a percentage, they follow [E-REDES' profile][losses] for low
  voltage, which this repository has for 2026 and 2027.

OMIE's quarter-hour prices start on 1 October 2025. Costs that change every month, such
as system costs, need new prices to be added when they change.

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

If an invoice's counters are ahead of the meter or behind it, as happens when suppliers
bill estimates, the next bill makes up for the difference.

## Where readings come from

[`readings.py`](custom_components/fatura_da_eletricidade/readings.py) saves the
counters every midnight. Days before the setup, and midnights when the meter was
unavailable, come from Home Assistant's long-term statistics. Values that can't be
right, such as a momentary zero, are ignored.

## Market data

[`market.py`](custom_components/fatura_da_eletricidade/market.py) prices energy, and
[`market_data.py`](custom_components/fatura_da_eletricidade/market_data.py) keeps the
OMIE prices and the usage in each quarter hour. They are saved because the recorder
deletes the 5-minute statistics after some days.

E-REDES publishes the loss profiles for the next year every December. To add them:

```sh
uv run scripts/update_losses.py Perfis_Perdas_E-REDES_2027.xlsx
```

A replaced meter doesn't change the saved readings, which are always what the meter
showed. Usage goes on from the old meter's last counters when bills are worked out.

## Development

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
```

## Licence

[MIT](LICENSE)

[lei]: https://info.portaldasfinancas.gov.pt/pt/informacao_fiscal/legislacao/diplomas_legislativos/Documents/Lei_38_2024.pdf
[portaria]: https://info.portaldasfinancas.gov.pt/pt/informacao_fiscal/legislacao/diplomas_legislativos/Documents/Portaria_247_A_2020.pdf
[erse]: https://www.erse.pt/media/0eydrnj1/ersexplica_iva-fatura_2025.pdf
[losses]: https://www.e-redes.pt/pt-pt/clientes-e-parceiros/comercializadores/perfis-de-consumo
