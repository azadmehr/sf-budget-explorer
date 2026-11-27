# SF Budget Explorer

An interactive look at San Francisco's city budget, FY2010–FY2028: what the City planned to spend (adopted budget), what it actually spent, and where the money comes from.

**[Open the dashboard »](https://azadmehr-sf-budget-explorer-app-yxtvnq.streamlit.app)**

## What you can do
- **What's surprising**: cards flagging patterns found automatically. Examples: departments growing much faster than the city overall, lines that run over budget year after year, taxes that have stalled.
- **Drill down** by organization (service area → department → category → object), by spending type, by revenue source, or by fund. Click any bar to go a level deeper.
- **See who was paid**: for any spending selection, the vendors, nonprofits and agencies the City actually paid (FY2019 on), plus a searchable list of all payees by year.
- **Payee profiles** (homelessness grantees): click a payee to see its HSH contracts (including which are no-bid), the Homelessness Oversight Commission memos approving them with their performance history quoted, and each contract's service and outcome targets, marked met, missed or not reported in the memo.
- **Compare any two years**, in nominal dollars, inflation-adjusted dollars, or dollars per resident.
- **Download** the line items behind any selection as CSV.

## Data
- Source: [DataSF Budget dataset](https://data.sfgov.org/d/xdgd-c79v) (adopted budgets) and the [Controller's actuals](https://data.sfgov.org/d/bpnb-jwfb), published by the City and County of San Francisco.
- This app runs on a snapshot in `data/` (Parquet), refreshed each budget cycle. Snapshot date: November 26, 2026.
- Payee detail: [Controller's Vendor Payments](https://data.sfgov.org/d/n9pm-xkyq), FY2019 onward, matched to the same departments and accounts. Payments between City departments and payroll aren't vendor payments, so payee totals are lower than spending.
- Oversight flags (⚑): payees with a Controller corrective-action tier or unresolved findings in the [Controller's FY25 Citywide Nonprofit Monitoring report](https://media.api.sf.gov/documents/FY25_Nonprofit_Monitoring_Program_Annual_Report_-_Final.pdf). Names are matched by hand for homelessness grantees; a missing flag doesn't mean an organization wasn't reviewed.
- Payee profiles: [DataSF Supplier Contracts](https://data.sfgov.org/d/cqi5-hm2d) (department HOM) and HSH commission approval memos (linked individually). Targets come from each contract's Appendix A; a result is shown only when the memo itself reports it.
- Department and service-area views show **direct** spending. Transfers between funds are excluded because they're booked inconsistently across years.
- Program-level detail exists only through FY2018. Many account names changed in the FY2019 financial-system migration; they're standardized where they match.
- Inflation adjustment uses Bay Area CPI. Per-resident figures use SF population. FY2027–28 assume 3% inflation and flat population.

This is an independent project, not an official City product. Always check figures against the City's own budget documents before citing them.

## Questions, errors, ideas
- **Found a number that looks wrong, or want a feature?** [Open an issue](../../issues/new/choose).
- **General questions or discussion:** [Discussions](../../discussions).

## Run it yourself
```
pip install -r requirements.txt
streamlit run app.py
```
The **About & queries** page shows the SQL behind every view, so you can check how each number is built.
