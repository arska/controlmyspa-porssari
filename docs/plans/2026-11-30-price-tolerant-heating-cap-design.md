# Price-tolerant heating cap

## Why

After a pause in cold weather the pool did not recover. Six budget hours were
charged per 14:00-14:00 window but only about three were heated, and the fixed
cap ignored that many more hours cost nearly the same. Recovery is not urgent
when power is expensive.

## Goals

- The budget charges only time actually heated.
- When the pool needs more than the budget, it may also use hours priced close
  to the cheapest ones.
- A price cliff stops the extra heating.

Non-goals: recovering at any price, forecasting prices beyond those published,
changing the deadline or TEMP_MIN logic, heating more than the pool needs.

## Approaches

Costs are relative (c/kWh x hours), simulated on stored prices and weather from
22.5 °C.

| Approach | Cheap week | Expensive week | Tradeoff |
|---|---|---|---|
| A. Fix the count, cap 6 | Sun 05:30, 108 | Sun 06:30, 253 | Cheapest, slow recovery |
| B. Cap 6, plus 10% over the 6th cheapest | Fri 06:30, 117 | Sat 10:45, 300 | Reference price can sit past a cliff |
| C. Cap 4, plus 10% over the 4th cheapest | Sat 06:15, 109 | Sat 11:00, 281 | Stops before cliffs, a day slower than 20% in the cheap week |

Chosen by Aarno: C with 10% ("let's go with 10%"). C at 20% reached 35 °C a day
earlier in the cheap week, at a cost of 118.

## Design

All policy stays in `scheduling.py`.

1. **Count quarter-hours.** `heated_hours_in_window()` returns a number of hours:
   distinct 15-minute slots with a heating reading, divided by 4. A running hour
   is charged as it runs, so it is no longer dropped because its own charge
   removed it from the plan. Remaining budget is
   `ceil(max_hours - used)`, never negative.
2. **Extra hours.** The plan first takes the cheapest needed hours up to the
   remaining budget. If more are needed, it adds further needed hours whose
   price is at most `limit`:
   `limit = price of the max_hours-th cheapest hour in the window * (1 + tolerance)`.
   The window is the whole current 14:00-14:00 window, past hours included, so
   expensive leftover hours never count as cheap.
3. **Incomplete window.** No extra hours unless every hour of the window is
   known, past ones included. A price outage, or a start without stored prices
   before 14:00, therefore falls back to the plain cap.
4. **Reasons.** A plan using extras says so. "Budget exhausted" is reported only
   when needed hours remain unbooked; `app.py` logs its warning on that basis.
5. **Settings.** `HEATING_HOURS` goes from 6 to 4 (default and deployment) and
   becomes the base budget rather than a hard cap. New `PRICE_TOLERANCE`,
   default `0.10`.

The running hour is not pinned. A hour may still stop early when the pool has
gained enough to wait for cheaper hours; pinning it raised the simulated October
cost from 485 to 581.

## Tests and docs

Test first, in `test_scheduling.py`: a running hour survives its own charge;
partial hours are charged by the quarter; extras inside the tolerance are booked;
a cliff is not crossed; past cheap hours keep the reference low; need bounds the
extras; an incomplete window gives none. The `SpaSimulator` cost and
start-count limits must still hold. Update README, CLAUDE.md and
`deploy/deployment.yaml`.

## Known limits

- Counting slots overcharges a block by 15 minutes. `set_temp()` records the
  reading before it writes the setpoint, so the reading at the end of a block
  still shows the heating setpoint and charges the slot that follows.
- Two simulated recoveries do not model the control lag or sensor delay.
- Below TEMP_MIN the planner still waits for the cheapest published hours, so
  `SpaTooCold` can still fire during an expensive recovery.
- The planner sees hours of the next budget window, and cheap ones there reserve
  part of the current window's budget. Left as it is after simulating 344 cold
  recoveries (September to November 2026) with each hour charged to its own
  window: recoveries from 14:00 on were below 34°C for 0.3 to 1.8 hours less at 2
  to 3% more cost, and those from 08:00 cost 15 to 30% more, because the pool
  bought morning hours instead of waiting for the evening. The extra hours
  already bring back any needed hour among the window's HEATING_HOURS cheapest.

## Left to the builder

Helper names, log wording, and which existing tests need the new Policy field.
