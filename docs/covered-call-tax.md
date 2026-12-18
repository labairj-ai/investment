# Covered call estimates

[IRS Publication 550, chapter 4](https://www.irs.gov/publications/p550)
covers written options, qualified calls and straddles. This estimator assumes
standard 100-share listed equity calls held on capital account by a nondealer.
The ranking uses estimated fill, FIFO and probability-weighted incremental
short-term tax cost. It assumes a nonqualified call is offsetting for that
scenario. Nonqualification alone does not establish a tax straddle.

The cash ledger stays unchanged. Assignment adjustments add premium to proceeds
for same-symbol, same-day, same-strike FIFO sales matching the aggregate shares.
Unmatched premiums are excluded pending reconciliation. Multiple mixed-term
sales with different premiums need manual matching. The stock sale appears
at strike and its adjustment appears separately. A holding-period shift can
move stock gain between columns, leaving the combined gain unchanged.

An unresolved buyback loss remains provisional at its original short-term
amount. Review flagged rows before relying on the total. For verified cases
the optional private file cc_tax_evidence.json beside the database maps a
position ID to its exact trade and reviewed evidence. Synthetic example follows.

```json
{"9001":{"trade":["XYZ","2026-05-09","2026-09-18",125,"2026-07-08",-90],
"facts":{"listed_investor":true,"prior_close":130.25,"open":131,
"strikes":[110,115,120,125,130,135],"larger_straddle":false,
"purchase_date":"2024-01-01","later_year_gain":true,"days_retained":29,
"year_end_gain":40}}}
```

Trade fields are symbol, grant date, expiration, strike, close date and signed
total premium. Supply the full standard listed strike ladder for the expiration.
Use offsetting only after confirming substantial risk reduction. Supply
year_end_gain as remaining unrecognized offsetting gain attributable to this
loss, without reuse across positions. Use purchase_date only for uniform stock
term. For mixed terms, supply lots as a list of objects with purchase_date
and shares totaling contracts times 100. This assumes proportional allocation
of any deferred loss. Mark complex_straddle true for manual review of overlapping
positions, wash sales, unequal allocations or prior suspensions. Extended contracts require
term_exception_verified. Reconcile deferred amounts separately in later years.
This is a current-year estimate, without automatic carryover, broker lot
identification or full return-level tax netting.

## Reviewing a loss on the dashboard

Select the linked count in the tax tile or Review calls under Realized Gains
& Tax Estimate. Select Review on a closed loss. Check your records before
choosing a treatment and the type of supporting record. Split amounts are
positive dollars and must total the loss. Confirm and save updates both
the dashboard and the tax agent. Leave uncertain rows pending.

Reviewed → View → Reopen restores the provisional calculation. Changes are
recorded as new rows in cc_loss_reviews. Original trade and sale records
stay intact. An edited trade with a different fingerprint requires review
again. Automatic evidence takes priority if it resolves the flag. Assignment
mismatches still require reconciliation of the actual equity sale.
