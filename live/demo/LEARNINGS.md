# Demo session learnings

Operator rules learned from live/demo incidents. These are standing session
rules. They do not by themselves change running daemons.

## Christmas Eve — close at 13:00, or do not trade

On Christmas Eve, close at 13:00 America/New_York, or do not trade at all.

Do not wait for the ordinary 15:59 / 16:00 NY cash close. Index CFD quotes and
bars can stop around the early halt, so a bar-driven 15:59 flatten never fires
and the book can carry overnight into Christmas Day, when OANDA may reject
closes with `MARKET_HALTED`.

If a book cannot flatten at 13:00, it should not open new risk that session.

### 2026-12-24 / 2026-12-25 incident

- NAS100 normal-width (`-006`) entered Thursday 24 Dec 09:51 ET and should have
  flattened on the same-day 15:59 path. Last stored 1m bar was 13:13 ET. There
  was no `NY RTH close` / EOD line for 24 Dec. The long 3 remained open.
- US30 fib70 (`-002`) and USDJPY Monday OR (`-005`) are weekly books that hold
  through Thursday and flatten Friday 15:59. Their Thursday overnight hold
  matched that weekly rule. Christmas Day then halted the market.
- On Friday 25 Dec the approved flatten was rejected `MARKET_HALTED` on all
  three open practice trades. Protectives were restored after the failed close.
- Same-day books such as NAS100 v2b and clean-break need the 13:00 Christmas Eve
  flatten, or a sit-out. Weekly books still need a flatten that does not depend
  on a 15:59 bar that the holiday halt never delivers.

Recorded 2026-12-25. No daemon, order, sizing, or configuration change in this
learning note.
