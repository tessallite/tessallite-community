---
title: "Understanding Window Functions"
audience: modeller
area: modelling
updated: 2026-12-17
---

## What this covers

A rolling window includes the current calendar period and the preceding periods up to its configured size. Each row uses its own end period. The query router applies the same calendar rules whether it reads base values from the source or an admitted aggregate or pocket.

## Which variants use windows

| Variant | Calculation | Window |
|---|---|---|
| `trailing_n` or `last_n_periods` | Sum of available period values | N calendar periods |
| `moving_avg_n` | Average of non-NULL period values, with equal weight for each | N calendar periods |
| `lag` | Value of the preceding model member | One member back |

## How windows are measured

Choose a date or a level of its published calendar. When a custom hierarchy has no published calendar, a rolling window is refused. Publish a supported calendar or group by the date to use daily windows.

The period key follows the selected calendar. A fiscal year starting in April places March immediately before April. A 53rd retail week belongs to period 12. Retail period 12 and the next year's period 1 are adjacent even in a 53-week year.

## Partial windows at series boundaries

A three-month moving average uses the available months at the start of a series. If the first two months have values of 100 and 120, the first average is 100 and the second is 110. A report filter can hide earlier months while their values still contribute.

### Lag at boundaries

The first member has no predecessor. Its lag is empty. If a preceding member exists but a product has no value for that member, the product's lag is also empty.

## Gaps in data

A missing period occupies its place in the window. It contributes no value and never draws an older period into the calculation. An empty window returns NULL. A recorded zero counts as a value in an average.

## Example — sparse trailing sum

| Month | Revenue | Three-month sum |
|---|---|---|
| Jan | 100 | 100 |
| Feb | 120 | 220 |
| Mar | No data | No row |
| Apr | 90 | 210 |
| May | 110 | 200 |
| Jun | 130 | 330 |
| Jul | 80 | 320 |

April covers February through April. The sum is 120 + 90 = 210 and the moving average is 105. January falls outside the window. May covers March through May, so its sum is 90 + 110 = 200.

## Period-to-date vs. window — the distinction

A year-to-date measure restarts at the first period of the year. A rolling window crosses that boundary and keeps its declared width. For example, a three-month window ending in January includes November and December of the preceding year.

## When not to use window variants

If a missing observation should count as zero, define that business rule in the model. Verify the resulting base values before applying a moving average.

## Related

- [Configure Time Variants](configure-time-variants.md)
- [Define Measures](define-measures.md)
- [Configure Calendar Table](configure-calendar-table.md)

---

← [Configure Time Variants](configure-time-variants.md) | [Home](../index.md) | [Configure Calendar Table →](configure-calendar-table.md)
