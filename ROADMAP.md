# Roadmap: what the saved files cannot give

The point-in-time layer (`pit.sql`) is built and tested (`bash run.sh test-pit`), but ADR-0006's requirements
still fail on the data. `admission_report` shows each test. This file lists what is left and what blocks it.

| Requirement | State | What is needed |
|---|---|---|
| H-1 dead and delisted names, final returns | partial: names in old files but not in today's listing are flagged; no delisting date or final return | A licensed history with delistings |
| H-2 two clocks | SEC facts: yes (acceptance time, restatements as new rows, Apple only). NSE: assumed next IST midnight | A source that carries publication time; more issuers' company-facts files |
| H-3 raw prices plus corporate actions | `pit.corporate_action` and `pit_adjusted_series` exist; the table is empty | A corporate-action feed (splits, bonus, dividends, mergers) |
| H-4 stable identifiers | ISIN keys one instrument; an ISIN changes on a split or merger, so one company can appear twice | Corporate actions to link ISINs; a vendor ID map |
| H-5 index membership and benchmark history | `pit.index_membership` exists; empty | Historical constituents from the index provider or a vendor |
| H-6 depth | 5 saved NSE days | A history load (hundreds of days over several regimes) |
| H-7 licence | `licence_status` records every source as not permitting training | Read each licence; record the answer in `explore.source_licence` |
| Forward collection (scheduled) | not built | A collector per source, run on a schedule, storing the raw file with its retrieval time. Blocked for NSE until its terms are read. |
| Cross-source check | 1 matching bar | More overlapping days from a second source |
| Rule versions (universe, benchmark, cost model, risk policy) | `registry.rule_version` exists; empty; horizons 1, 3, 6, 12 are proposed | The owner registers them |
| Roles | One read-only role (`mm_reader`); insert-only by trigger | A separate writer role per store when the real database exists |

Nothing in this repo should be used to train or validate a model while any row above reads "fail" or while
`licence_status` shows training as unknown.
