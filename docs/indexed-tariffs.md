# Indexed tariffs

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

[losses]: https://www.e-redes.pt/pt-pt/clientes-e-parceiros/comercializadores/perfis-de-consumo
