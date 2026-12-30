<img src="https://raw.githubusercontent.com/edualm/ha-fatura-da-eletricidade/main/custom_components/fatura_da_eletricidade/brand/icon.png" alt="" width="96" align="right">

# Fatura da Eletricidade

**See your Portuguese electricity bill in Home Assistant before it arrives.**

*A sua fatura da eletricidade no Home Assistant, antes de chegar. Os ecrãs estão em
português e em inglês.*

It reads your meter and works out the bill the way your supplier does, with taxes, fees
and discounts included. When you change supplier or prices, even in the middle of a
month, each day is charged at the right price.

## What you get

- **Current bill:** what you owe so far
- **Projected bill:** what it should come to when it closes
- **Last bill:** and how close it was to the real invoice
- **This month:** the cost since the 1st
- **Energy price:** what one more kWh costs you now, for the Energy dashboard
- **Contracted power price:** what each day costs before you use any energy

It works with single, bi-hourly and tri-hourly rates, and with fixed or
[indexed tariffs](docs/indexed-tariffs.md), from any supplier in mainland Portugal.

## Before you start

You need:

- Home Assistant 2026.11 or later
- Sensors with your **meter's running totals** in kWh, the same numbers the meter shows.
  Daily or monthly usage doesn't work.
- Your **last invoice**, which has everything the setup asks for

## Install

### From the Marketplace

The Marketplace is what used to be HACS, and is now part of Home Assistant.

[![Open this repository in the Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=edualm&repository=ha-fatura-da-eletricidade&category=integration)

1. Click the button above. Or go to **Settings → Marketplace**, select **Add from link**,
   paste `https://github.com/edualm/ha-fatura-da-eletricidade` and select **Add**.
2. If it asks you to connect GitHub, follow the steps. It needs this for repositories
   added from a link, and only reads public information.
3. Open **Fatura da Eletricidade** and select **Install**.
4. Restart Home Assistant.

### By hand

Copy the `custom_components/fatura_da_eletricidade` folder into the `custom_components`
folder next to your `configuration.yaml`, and restart Home Assistant.

## Set up

[![Add the integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=fatura_da_eletricidade)

Click the button above, or go to **Settings → Devices & services → Add integration** and
search for **Fatura da Eletricidade**. Then follow the screens with your invoice at hand:

1. Choose your meter's sensors.
2. Enter your contract. The start date is your **first day with the supplier**, not the
   start of the current bill.
3. Enter the prices **before VAT and discounts**, as in the invoice's details.
4. Choose **From my last invoice** and copy its dates and counters.

## When something changes

Use the buttons on the integration's page:

| Button | When to use it |
| --- | --- |
| **Switch supplier** | You have a new contract |
| **Add prices** | Your supplier changed the prices, or you changed the contracted power or tariff |
| **Add invoice** | Optional: an invoice arrived and you want to compare it, or correct its dates |
| **Replace meter** | You got a new meter with the same counters |

## Energy dashboard

For each of your meter's counters, choose **Use an entity with current price** and pick
its energy price sensor. The contracted power and monthly fees aren't included there.

## Common questions

**A sensor says "Unknown".** There aren't enough readings yet, for example before the
first full bill. Starting from your last invoice avoids most of this.

**All the sensors are unavailable.** Something doesn't add up, such as an invoice with
swapped counters. **Settings → Repairs** says what to fix.

**My invoice is a few cents different.** Suppliers round differently. If the difference
is bigger, check the prices, the discounts and the fees in the contract, or
[open an issue](https://github.com/edualm/ha-fatura-da-eletricidade/issues). Don't post
your invoice there: it has personal data.

**What isn't supported?** The social tariff, Azores and Madeira, and changing to a meter
with different counters. For a different meter, delete the integration and add it again.

## More

- [Indexed tariffs](docs/indexed-tariffs.md): how to fill in your supplier's formula
- [How it works](docs/how-it-works.md): the tax rules, the calculations and the code

These are estimates: your supplier's invoice is what counts. This project isn't
affiliated with any supplier. Licensed under [MIT](LICENSE).
