# subscription-routing Specification

## Purpose

Routing tasks across AI subscriptions the operator already pays for — never
paid API keys — with per-subscription window state, capability-based fallback
to local models or an explicit block when nothing is eligible, and a spend
ledger recording what each decision cost.

## Requirements

### Requirement: Window state per subscription
The system SHALL track token spend per subscription and window, and compute
remaining capacity from a burn ledger. A 5h window SHALL be rolling and
evaluated on every burn; a weekly window SHALL be rolling over the last 7 days;
a monthly window SHALL expire at the end of the calendar month.

#### Scenario: Rolling 5h window expiry
- **WHEN** tokens were burned inside the last 5 hours and now is past the
  earliest burn's 5h mark
- **THEN** only burns younger than 5h count toward usage, and the reported
  reset time reflects when the oldest counted burn ages out

#### Scenario: Weekly and monthly resets
- **WHEN** a burn ages past 7 days (weekly window) or the current time
  passes the end of the calendar month (monthly window)
- **THEN** that burn no longer counts toward usage and the window regains
  the freed capacity

### Requirement: Capability-based routing with safe fallback
`subr route` SHALL pick the subscription window with enough headroom for the
requested capability (coding, reasoning, long-context, vision, fast),
preferring the window with the most remaining capacity. If no subscription window has headroom, it SHALL fall back
to the configured local endpoint when reachable, and otherwise report that
nothing was spent. It SHALL NEVER suggest purchasing credits, upgrades, or
free-tier signups.

#### Scenario: Route to the best subscription window
- **WHEN** a capability is requested and at least one subscription window has
  headroom
- **THEN** the response names that subscription, its window, and the model
  tier, with `source: subscription`

#### Scenario: Exhausted subscriptions fall back locally
- **WHEN** every subscription window is exhausted and the local endpoint is
  reachable
- **THEN** the response uses `source: local` pointing at the local base URL
  and no paid option is offered

#### Scenario: Nothing spent as last resort
- **WHEN** every subscription window is exhausted and the local endpoint is
  unreachable
- **THEN** the response uses `source: none`, spends nothing, and tells the
  user to wait for a window to free up

### Requirement: Spend ledger
The system SHALL append every `subr burn` event (timestamp, subscription,
window, model, tokens) to a ledger and read window usage exclusively from
that ledger.

#### Scenario: Burn updates window usage
- **WHEN** tokens are burned against a subscription window
- **THEN** the ledger grows by one event and the window's used capacity
  increases accordingly
