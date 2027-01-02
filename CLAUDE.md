# CLAUDE.md — Madden Draft Tool

Notes for future agents working on this repo. Read before making changes.

## What this is

A local web app that lets the user run a Madden NFL draft outside the
game so we can apply richer trade/pick logic, then export results in a
shape Madden can re-import. Python (Flask) backend, vanilla JS +
Tailwind-via-CDN frontend.

The user picks which team to control on the **setup screen** (defaults
to Steelers if available). The chosen team is stored on the session as
`user_team`. **There is no "force pick" mode** anymore — every Draft
button in the UI works for whichever team is currently on the clock
(see `submitPick` in `app.js` and `force_make_pick` in `draft_state.py`).
The user_team distinction is preserved for sim-stopping behavior, the
Trade Hub layout, and the Previous Selections rail.

Run with `python app.py` -> http://localhost:5050.

## Repo layout

```
app.py                       Flask entry, all HTTP routes
backend/
  data_loader.py             Parses xlsx/json from Files/<year>/
  draft_state.py             DraftSession: pick order, on-the-clock, trades
  logic.py                   Decision functions (mostly stubs today)
  exporter.py                Writes the three output xlsx files (+ zip)
templates/index.html         App shell (Tailwind CDN, dark theme)
static/js/app.js             All frontend behavior (single file, ~2500 lines)
static/css/app.css           Component styles layered on Tailwind
static/nfl_logos/            32 NFL team logos (city-nickname.png)
static/college_logos/        ~389 college logos (slugified name.png)
Files/
  TestFiles/                 Sample data (the only "year" today)
    BigBoard.xlsx            Draftable rookies + per-team rankings
    Player.xlsx              ~3960 existing players, 271 cols (huge)
    DraftPicks.xlsx          Pick order, ownership, year offsets
    GMInfo.xlsx              GM traits per team
    PositionNeeds.xlsx       Tier table for need calculation
    DraftPickValue.xlsx      Jimmy-Johnson value chart (Current+Future)
    DraftMaxPerPositionGroup.xlsx Caps on draftees per position group (replaces DraftMaxPerPosition.xlsx)
    CombineProDayData.xlsx   Combine + pro day drill results per rookie
    TeamInfo.xlsx            TeamNumber -> TeamName (authoritative)
    all_colleges.json        College reference data
    DraftToolLogic.docx      Original spec from the user
  <year>/                    Same shape; loader picks this if present
  <year>/Exports/            Generated outputs (gitignored)
```

## Critical things to know before editing

### 1. BigBoard != Player.xlsx
- **BigBoard.xlsx** = the draftable rookie class (~455 rows). Each row
  has every NFL team as a column with that team's private ranking of
  the player. We do not use those per-team columns in code — see
  `compute_team_big_board` below.
- **Player.xlsx** = current rosters of all 32 teams (~3960 rows, 271
  columns). Used to compute team needs and current-roster top OVR per
  position. We deliberately load only the columns listed in
  `PLAYER_COLUMNS_OF_INTEREST` (`data_loader.py`); loading all 271 is
  slow and pointless. Add columns to that tuple as logic needs them.

### 2. Team ID resolution
- `DraftPicks.xlsx` stores team identity as a 32-char binary string.
  The **lowest 8 bits** decode to a `TeamNumber` (0–36) that maps
  directly to `TeamInfo.xlsx` (`TeamNumber` column).
- `TeamInfo.xlsx` is the authoritative lookup: `TeamNumber → TeamName`.
  Rows with `TeamIndex >= 32` are non-team entries (AFC, NFC, Free
  Agents, Hall Of Fame, NFL Greats) and are filtered out in
  `data_loader.load_team_info`.
- `GMInfo.xlsx` uses its own `TeamIndex` (`[0..31]`) for GM traits —
  **don't** use it for pick-order team resolution.
- `DraftSession._build_team_name_map` is now a simple passthrough of
  the `team_info` dict loaded by `data_loader`.
- `exporter._encode_team_id` reuses a fixed 24-bit prefix observed in
  the sample data when writing CurrentTeam back out. If Madden
  re-import rejects the file, the fix is to preserve each row's
  *original* prefix instead of using a constant.
- `_write_updated_picks` in `exporter.py` builds its `TeamName → index`
  lookup by **reversing `team_info`** (`{TeamNumber: TeamName}` →
  `{TeamName: TeamNumber}`). Do **not** use `gm_info["TeamIndex"]`
  here — that is a different numbering scheme and will encode the wrong
  team for traded picks.

### 3. Logic — what's real vs. stubs
Most functions in `backend/logic.py` are documented placeholders. The
docstrings describe the real algorithm (GM trait influence on
trade-up/down propensity, BPA-vs-need mixing, Jimmy-Johnson value math,
future-pick discounting). **When implementing real logic, do not change
the function signatures** — `draft_state.py` and `app.py` already call
them with the documented arguments.

Implemented:
- `compute_team_big_board` — applies rank-scaled noise starting from consensus
  `BigBoardRank`. `swing = max(7.5, rank/2.5) × gm_skill_factor` where
  `gm_skill_factor = 1.0 + (5 - BigBoardSkill) × 0.125` (skill 1 → 1.5×,
  skill 5 → 1.0×). Upward swing is `−swing`; downward swing is
  `+swing × prospect_factor`. `Can'tMiss` and `BlueChip` prospects (from
  `ProspectType` column in BigBoard.xlsx) have their downward swing capped
  (0.00× and 0.10× respectively). Each player has a **1% chance of a
  "darling" spike** that boosts only the upward swing to `swing × 1.25`,
  letting a team value that player significantly higher than consensus without
  making them easier to fall. After noise, a **character penalty** is added
  to `noisy_rank` based on the player's `PersonalityRating` (from Player.xlsx,
  joined at session load) and the GM's `AvoidPoorCharacter` trait. Penalty
  table (`_CHAR_PENALTY` in `logic.py`): rating 60 → always 0; rating 75
  (some concerns) → trait 1–5: 0/5/10/16/32; rating 90 (major concerns) →
  0/8/16/32/9999. 9999 pushes the player to last, making them effectively
  off-board for trait-5 GMs. Called once per team at session start; boards
  stored on `DraftSession._team_boards` as `{team_name: [Player_ID, ...]}` and
  never re-randomized mid-draft. Per-team BigBoard columns are not used —
  team uniqueness comes from noise.
- `compute_team_needs` — for each PositionNeeds row, finds the Rank-th
  highest OVR player at that position on the team's roster (default 0 if
  fewer players than Rank). If that OVR falls in `[Roster OVR Min, Roster
  OVR Max]`, it is a need. `TrueWeight` is pre-computed once at session
  start in `DraftSession._weighted_needs` (DefaultWeight ± 25% random) and
  stays fixed for the draft. Roster updates as players are drafted — see
  section on roster mutation below.
  **QB1 by age (optional):** if PositionNeeds.xlsx has a `QB1AgeWeights` tab
  (rating × age grid, blank = no need), `load_position_needs` flattens it into
  rows with `Age Min` / `Age Max` that replace the QB1 rows in TierNeedLogic.
  Years without the tab behave as before; QB2 is unaffected. Three succession
  rules apply to those rows: a QB drafted in rounds 1-2
  this year clears the QB1 need (via `DraftedRound`, set on the roster entry in
  `_record_selection`); a backup aged ≤ 25 rated ≥ 70 makes the starter
  grade as age 25 (`_QB_HEIR_*`, `_QB_PRIME_AGE`); and a backup aged ≤ 33
  rated ≥ 70 caps the weight at 2.25 (`_QB_SECOND_STARTER_*`), so QB is never
  a round 1 need but stays open in rounds 2-3. If the R1/R2 need windows in
  `_round_bucket` change, revisit that cap.

- `sim_pick` — round-aware BPA vs. need decision engine. Each round
  (and each pick sub-range within round 1) has a `(bpa_prob,
  need_window, reach_limit)` bucket that sets the base probability of
  going BPA. The GM's `NeedvsBPA` trait (1–5) shifts that probability
  by ±10 pp per step from the midpoint. The need path filters
  `compute_team_needs` output to weights within `[need_window_min,
  need_window_max]` for the current round; it then scans the top
  `reach_limit` players on the team's board for a match. If no match
  is found within reach, falls back to BPA — except that a team with a
  round 1 QB need first looks deeper for a QB (`_qb_need_reach`: top 3 at
  picks 1-5, top 4 at 6-16, top 5 at 17-32). If another need is within the
  normal reach, that QB can still jump it (`_qb_priority_chance`): 25% / 50% /
  75% for QB `TrueWeight` ≤ 3.0 / ≤ 3.5 / higher, scaled by how many spots
  lower the QB is on the team's original board (1-3 full, 4-6 two thirds, 7-9
  one third, 10+ never). Round 1 only. **QB is due** (`_due_qb`, round 1
  only): once the pick number reaches the best remaining QB's consensus
  `BigBoardRank`, teams with a round 1 QB need take him 25% of the time before
  the BPA/need roll, have a trade-up chance of at least 25% ×
  `_distance_multiplier`, and get at least 1.10× from `_covet_multiplier`
  (`_QB_DUE_*` constants). Rounds 1–2 special case:
  skips QB via BPA if QB is not a current need. Before any BPA/need
  logic runs, the available player list is filtered to remove players
  whose **position group cap** has been reached for that team (see
  section 3b). In round 1, the `Non-Premium Positions 1st Rnd` trait
  applies a single roll per pick: if triggered, all non-premium
  positions (`HB, TE, C, LOLB, ROLB, MLB, FS, SS`) are filtered out
  of the available pool before BPA/need logic runs. Skip probabilities:
  trait 1 → 75%, 2 → 50%, 3 → 25%, 4 → 10%, 5 → 0%. Fallback: if
  filtering would leave an empty pool, reverts to the unfiltered list.
  Returns a dict with `outcome`, `player_id`, and `rationale`
  describing the path taken.

- `_round_bucket(round_1, pick_in_round)` — returns `(bpa_prob, (need_window_min,
  need_window_max), reach_limit)` for a pick. Shared by `sim_pick` and the
  trade-down willingness check so both use the same need window.
- `_slide_prob(current_slot, rank)` — converts a board-slide ratio
  `(current_slot - rank) / current_slot` to a base probability component
  (caller scales by a round-based impact weight). Buckets:
  ≥ 0.40 → −0.05, ≥ 0.33 → 0.02, ≥ 0.25 → 0.15, ≥ 0.125 → 0.50,
  ≥ 0 → 0.70, < 0 → 1.00.
  (Negative ratios mean the player has slid past the pick, so willingness
  to trade down spikes; large positive ratios mean a top-tier talent is
  still available and the team should NOT trade down.)
- `_trade_down_probability(state, pick)` — computes willingness probability
  from two components, each weighted by a round-based impact factor:
  - **BPA slide** (×0.25 in round 1, ×0.50 in rounds 2–3, ×0.75 in rounds 4–7)
  - **Need slide** (×0.75 in round 1, ×0.50 in rounds 2–3, ×0.25 in rounds 4–7)
  Both components use `_slide_prob`. The rationale: round 1 picks are
  need-driven so a need-slide signal dominates; late rounds are BPA-driven.
  Sum + hot-zone bonus (pick 1: −50 pp; picks 2–10 / 30–32 / 34–35:
  +7.5 pp; pick 33: +15 pp; picks 20–29 / 36–42: +5 pp; all others:
  +2.5 pp) − QB need penalty (R1 only: −10 pp when QB is the team's
  top eligible need, making them less willing to move back), then × GM
  `TradeDown` trait multiplier × `_portfolio_multiplier_down`
  (pick-rich teams less willing, pick-poor more — see helper below) ×
  `_cooldown_for_events_since` (decaying cooldown based on drafts since
  last trade) × `_round_modifier_down` (R1 0.80×, R2 1.40×, R3 1.80×,
  R4 1.65×, R5 2.05×, R6 3.05×, R7 9.50×). Clamped to [10%, 95%].
  The cooldown counter lives on `DraftSession._events_since_trade_per_team`
  (dict[team] = int). Reset to 0 by `_execute_cpu_trade`,
  `accept_trade_down_offer`, and `submit_user_trade_up` (when the target was
  on the clock). Incremented by `_record_selection` for the team that drafted.
- `_cooldown_for_events_since(n)` — returns the trade-down cooldown multiplier:
  `n is None` (team has never traded) → 1.0×; `n == 0` (just traded) → 0.25×;
  `n == 1` (1 draft since) → 0.75×; `n ≥ 2` → 1.0× (fully restored). Forces
  ~2 drafts between trade-downs instead of allowing trade-draft-trade patterns.
- `willing_to_trade_down(state, pick)` — rolls against `_trade_down_probability`.
  Called once per pick in `_ensure_pending_offers`; the result is cached in
  `DraftSession._trade_down_willing` so CPU and user trade paths share the
  same answer for the current on-clock pick.
- `_roll_trade_threshold(round_1, is_trade_up)` — rolls a multiplier from a
  round-keyed table. `is_trade_up=True` adds a fresh random offset drawn
  from uniform `[-_TRADE_UP_OFFSET, +_TRADE_UP_OFFSET]` (currently ±0.049)
  so each offering team gets a different M_up even on the same base bucket.
  Trade-down team rolls M_down once per pick (cached on session as
  `_trade_down_m_down`); trade-up teams roll M_up per offer.
- `_covet_multiplier(state, gm, pick)` — multiplies M_up upward when the
  offering team's motivating player is ranked significantly above the target
  pick slot on their initial board. GM's `NeedvsBPA` trait sets `need_prob =
  0.20 + (NeedvsBPA - 1) × 0.175` (trait 5 → 90% need, trait 1 → 20% need);
  rolls to use top eligible need player vs BPA. `slide_ratio = (target_slot -
  player_board_rank) / target_slot` where `target_slot = pick["overall"]` and
  `player_board_rank` is the 1-indexed rank in the team's session-start board
  (includes drafted players — reflects pre-draft valuation). Base buckets:
  ≥ 0.40 → 1.05×, ≥ 0.25 → 1.025×, ≥ 0.125 → 1.0125×, else 1.00×.
  R1 premium-position boost when base > 1.0: QB → base³, OT/WR/EDGE →
  base². Applied as `m_up *= _covet_multiplier(...)` right after rolling M_up.
- `_trade_up_probability(state, gm, target_pick)` — willingness probability
  for an offering team to trade up to `target_pick`. Components combined
  multiplicatively: `(bpa_prob + need_prob + qb_need_boost)` (each scored
  by `_slide_prob_up` × the same round-based impact weights used by
  `_trade_down_probability`: Round 1 bpa 0.25 / need 0.75; Rounds 2-3
  balanced; Rounds 4-7 bpa 0.75 / need 0.25; QB need boost: R1 only +10 pp
  when QB is the team's top eligible need) × GM `TradeUp` trait multiplier
  (0.75–1.25×) × `_distance_multiplier` × `_portfolio_multiplier` ×
  `_round_modifier_up` × multi-first boost. Clamped to [0.1%, 50%].
- Multi-first boost (inside `_trade_up_probability`) — a team holding 2+
  current-year R1 picks *after* the target gets
  `_MULTI_FIRST_WILLINGNESS_MULT` (1.25×), and
  `_MULTI_FIRST_SECOND_WEIGHT` (50%) of its second-best first's value is
  added to its best pick for `_distance_multiplier`. Only ever affects R1
  targets, turns off once fewer than two firsts remain, and doesn't stack for
  3+. Applies on every CPU trade-up path (auto-sim, user on the clock, Force
  Trade, Force QB). M_up is unaffected.
- `_round_modifier_up(round_1)` — trade-UP round multiplier: R1 1.20×,
  R2 0.55×, R3 0.40×, R4 0.30×, R5 0.25×, R6 0.25×, R7 0.175×. Boosts
  R1 trade-ups (premium slots) and dampens late rounds where teams rarely
  spend capital to move up.
- `_round_modifier_down(round_1)` — trade-DOWN round multiplier: R1 0.80×,
  R2 1.40×, R3 1.85×, R4 1.65×, R5 2.15×, R6 3.05×, R7 10.0×. Dampens
  round 1 (teams hold R1 picks tightly) and aggressively boosts late
  rounds where trade-downs are very frequent.
- `_slide_prob_up(current_slot, rank)` — base trade-up probability component
  (caller scales by impact weight). Buckets: ≥ 0.33 → 0.40, ≥ 0.25 → 0.20,
  ≥ 0.40 → 0.50, ≥ 0.33 → 0.33, ≥ 0.25 → 0.175, ≥ 0.125 → 0.05,
  ≥ 0 → 0.005, < 0 → 0.0. A player ranked below the target slot contributes
  nothing to willingness.
- `_distance_multiplier(value_ratio)` — dampens trade-up willingness based on
  how close the offering team's highest remaining current-year pick is to the
  target *in value* (Jimmy-Johnson chart auto-normalizes across rounds).
  `value_ratio = team_high_val / target_val` (plus part of a second first's
  value for multi-first teams, see above). Caps at 1.0× (no boost), drops
  toward 0.125× as the team gets further from the target. Buckets tuned in
  the function body.
- `_portfolio_multiplier(share)` — for trade-UP willingness. Scales by the
  team's share of remaining current-year picks across the league. `share =
  team_remaining / total_remaining`. Baseline (1.0×) is set at 4% share —
  above the ~3.1% league average (1/32), so most teams fall in the
  0.625–0.875× range. Pick-rich teams (≥ 5%) hit 1.25×; very pick-rich
  (≥ 6%) hit 1.5×; very pick-poor teams (< 2%) drop to 0.25×.
- `_portfolio_multiplier_down(share)` — inverted version for trade-DOWN
  willingness. Pick-rich teams (≥ 5%) drop to 0.25× (≥ 6% → 0.10×, very
  pick-rich teams almost never trade down); pick-poor teams (< 1.5%)
  reach 1.5× (eager to acquire).
- `generate_trade_offers_for_pick(state, pick, m_down)` — builds CPU offers.
  For each other team that passes `_trade_up_probability` AND whose rolled M_up
  ≥ m_down, enumerates (offered, return) combinations subject to:
    - 1 ≤ |offered| ≤ 3, 0 ≤ |return| ≤ 2, net pick count for trade-down in [0, 2]
    - `m_down ≤ offered_val / (target_val + return_val) ≤ M_up`
    - offered package anchored on team's highest-value current-year pick
      (`P_high`) OR — when their future-pick gate passes — their highest-value
      future pick whose value < 1.1× target's value (`F_high`; small overshoot
      tolerated since the trade-down team can balance with a small return pick)
    - 3-pick offers consisting of the team's **next 3 eligible current-year
      picks** are rejected (too aggressive to surrender all near-term picks)
    - future picks in the offered package must be from a round ≥ the
      target-round floor: round-1 target → no floor (any round); round-2
      target → round 2+ (no future 1sts allowed); round-3+ target →
      `target_round − 1`.
    - each side capped at 1 future pick AND gated by independent future-pick
      rolls. Trade-up side uses a **split gate**: R1/R2 futures gate at
      `_FUTURE_PICK_GATE_UP_PREMIUM` (2.5%) base, boosted by
      `_FUTURE_PICK_GATE_BONUS` only when the top board player is *both* a
      premium position group *and* an eligible need in the target round's
      window (QB +0.475, EDGE +0.175, WR/OT +0.125, CB +0.075); R3+ futures
      gate at `_FUTURE_PICK_GATE_UP_LATE` (15%). On the Force QB path
      (`motivation_overrides` set) the bonus is floored at
      `_FORCE_QB_FUTURE_GATE_BONUS` (0.20 → 22.5% gate), because the gate
      keys off the team's real BPA rather than the QB they're chasing;
      teams whose BPA is already an eligible QB keep the organic 50%. Trade-down return: R1/R2 futures
      always blocked (0%); R3+ gated at `_FUTURE_PICK_GATE_DOWN` (25%), and
      only when the trade-up team is also including a future R3+ pick.

      Note `_FUTURE_PICK_GATE_BONUS` does double duty: its **keys** are the
      premium-position set (`QB/WR/OT/EDGE/CB`) that `_trade_up_probability`
      membership-tests for the R1 non-premium dampener.
  Returns offers sorted by ratio `offered/(target+return)` descending (tie-
  break: fewer total picks). Caller (`_ensure_pending_offers`) is responsible
  for rolling/caching `m_down`.
- `select_trade_down_offer(offers)` — applies the on-clock CPU's personality
  to choose which offer to accept. Rolls one of: **max_ratio** (40%),
  **max_value** (40%, highest `offered_val − return_val`), **nearest_pick**
  (10%, smallest distance from target to the closest current-year offered
  pick), or **furthest_pick** (10%). The offers list is already ratio-sorted
  for UI display; this selector only affects CPU-on-clock acceptance — user
  Trade Hub still shows them ratio-sorted for manual review.
- `_best_offer_for_team` — inner helper that picks each offering team's
  single best combo. Two layered rolls:
    1. **Complexity tier** (`_roll_complexity_tier`): 80% small (max 2 offered,
       max 1 return) / 10% medium (max 3 offered, max 1 return) / 10% large
       (max 3 offered, max 2 return). If no valid combo exists at the rolled
       tier, escalates to the next tier until one is found or tiers exhaust.
    2. **Selection mode** (`_roll_selection_mode`): one of six modes —
       min_cost 20% / min_ratio 20% / max_cost 7.5% / max_ratio 12.5% /
       min_value 30% / random_deal 10%. The chosen mode is applied to the
       full pool of valid combos at the resolved tier (see `_select_combo`).
       All deterministic modes tiebreak on fewer total picks; `random_deal`
       skips the tiebreak. This produces visibly different offer "styles"
       across the league (cheap-and-clean vs. generous vs. random).
  The tier roll biases the league heavily toward 1-for-2 and 2-for-2 deals;
  3-for-3 trades only happen when a team rolls into the 5% top tier or
  escalates there because their portfolio doesn't fit the smaller tiers.
- `attempt_user_trade_up` — calculates offer/target values; acceptance logic
  lives in `DraftSession.submit_user_trade_up` (which uses the cached `m_down`).
- `attempt_user_trade_down(state, m_down)` — delegates to
  `generate_trade_offers_for_pick` for the user's on-clock pick. Trade Hub
  "Incoming Offers" is fully wired (see section 5a for the flow).
- `generate_force_qb_offers(state, pick, max_attempts=15)` — Force QB Trade
  path. Filters teams to those with QB `TrueWeight > need_window_min` for
  the current round, then builds `motivation_overrides = {team: top_qb_id}`
  and calls `generate_trade_offers_for_pick` with that dict. `m_down` is
  rolled once and held fixed; trade-up willingness is re-rolled each attempt.
  Force QB boosts: QB used as motivator for both slide components (+10 pp
  R1 QB need boost always fires), -2 board-rank bump in `_covet_multiplier`,
  flat +0.05 on M_up, future R1/R2 gate floored at 22.5% (see
  `_FORCE_QB_FUTURE_GATE_BONUS`), and the 15-attempt retry loop (the largest
  effective boost to willingness). `m_down` gets +0.025.
  Returns `{"result": "no_eligible_teams"}`, `{"result": "no_deal", "attempts": N}`,
  or `{"result": "offer", "offer": {...}, "player": {...}, "attempts": N}`.
- `generate_force_trade_offer(state, pick, max_attempts=15)` — Force Trade
  path. Forces only the **trade-down** side: the `willing_to_trade_down` roll
  is skipped and everything downstream is the vanilla auto-trade path — no
  `motivation_overrides`, no M_up bonus, no M_down bonus. `m_down` is rolled
  once and held fixed for the run; each attempt re-rolls the entire trade-up
  side. The acquiring team's selection is resolved up front via `sim_pick`
  (read-only, takes the team by name — no trade needs to be applied) and
  returned so the caller can preview it; an attempt whose winner would `skip`
  is discarded and the loop continues. A cheap pre-check returns
  `no_eligible_teams` when no other team holds a sendable pick (e.g. the last
  pick of the draft).
  **One deliberate deviation from the auto path**: offers are generated with
  `relax_non_premium=True`, which changes the R1 non-premium dampener in
  `_trade_up_probability` **at picks 1-5 only** (picks 6-32 are untouched even
  on the force path):
    1. The hard `0.0` block becomes `_FORCE_TRADE_TOP5_NON_PREMIUM_FACTOR`
       (0.025).
    2. The BPA and top-eligible-need checks switch from **AND to OR** — a
       premium motivator on *either* side escapes the dampener entirely, and a
       team with nothing premium to chase is penalized once instead of twice.
  Without this a top-5 pick is effectively unshoppable whenever most teams'
  boards are topped by non-premium positions, which is common that early in
  round 1 — a team chasing a premium *need* was being vetoed purely because
  its BPA happened to be a HB. Measured offer rate (4 sessions × 12 presses):
  overall 5 **20.8% → 77.1%**, overall 3 68.8% → 75.0%, overall 1 58.3% →
  60.4% (pick 1 stays feasibility-bound — a 3000-point target, not
  eligibility, is what limits it there). Overall 8 and 12 are unchanged,
  confirming the ≤5 scoping. Auto-sim trades and Force QB Trade leave the flag
  False and keep the original hard block + AND-semantics; verified
  byte-identical against the pre-change path. Returns
  `{"result": "no_eligible_teams"}`,
  `{"result": "no_deal", "attempts": N, "m_down": float}`, or
  `{"result": "offer", "offer": {...}, "player_id": str, "rationale": str|None,
  "attempts": N, "m_down": float}`.
  **Contrast with `generate_force_qb_offers`**, which forces the trade-*up*
  side via per-team motivation overrides plus QB-specific desperation bonuses.
- `generate_trade_offers_for_pick` now accepts an optional
  `motivation_overrides: dict[str, str] | None = None` parameter. When set,
  only teams in the dict are considered and their mapped player ID is passed
  as `motivation_player_id` to `_trade_up_probability` and `_covet_multiplier`.
  Existing callers pass nothing — zero behavior change.
- `_trade_up_probability` and `_covet_multiplier` each accept an optional
  `motivation_player_id: str | None = None`. When set, bypasses BPA/need
  lookups and uses that player for both slide components. QB is a premium
  position so the non-premium R1 dampener never fires on this path.

### 3a. Roster mutation during the draft
When a player is drafted (`DraftSession._record_selection`), their entry in
`data["players"]` (Player.xlsx roster) is updated in-place: `TeamIndex` is
set to the drafting team's GMInfo `TeamIndex`, `ContractStatus` is set
to `"Signed"`, and `OverallRating` is boosted by a round-keyed amount
(`_ROOKIE_OVR_BOOST`: R1 +5, R2 +4, R3 +3, R4–5 +2, R6–7 +1). The boost
makes it more likely the drafted player's OVR clears the PositionNeeds
threshold so the need registers as filled for the next pick. The team's
needs cache is invalidated immediately after.

The lookup uses a pre-built dict `DraftSession._roster_lookup` keyed by
`(FirstName, LastName, PLYR_DRAFTROUND, PLYR_DRAFTPICK)` for O(1) access. Rookies
in BigBoard already carry `PLYR_DRAFTROUND`/`PLYR_DRAFTPICK` from `keep_cols`
in `load_big_board`, so the key matches Player.xlsx directly. All 455 current
BigBoard players have matching Player.xlsx entries — 0 misses. If a player
isn't in the roster (no Player.xlsx entry), the update is silently skipped.

`_record_selection` also increments `DraftSession._team_pos_group_counts`
(`dict[team → dict[group → int]]`) for the drafting team using the position
group map from `DraftMaxPerPositionGroup.xlsx`. This is read by `sim_pick`
to enforce position group caps (see section 3b).

### 3b. Position group draft caps
`DraftMaxPerPositionGroup.xlsx` has two sheets:
- **Position** — maps every Madden position to a group name
  (e.g. `LT/RT → OT`, `LOLB/ROLB/MLB → LB`, `LE/RE → EDGE`).
- **PositionGroup** — maps each group to a `MaxDrafted` integer.

Loaded by `data_loader.load_max_per_position_group` into
`{"pos_to_group": {...}, "max_per_group": {...}}` and stored as
`data["max_per_position_group"]`. Passed through the snapshot as
`max_per_position_group` + `team_pos_group_counts`. `sim_pick` filters
the available player list before any pick logic runs; players whose
group is at or above the cap are excluded. If all remaining players are
capped out the pick returns `{"outcome": "skip"}` (same as no-players-left).

Note: the LB group (`LOLB + ROLB + MLB`) in `DraftMaxPerPositionGroup.xlsx`
matches `POSITION_GROUPS` (need calculation) — both now use `LB` as the
group name. Combine rankings use the same grouping.

### 4. Year folders
The user picks a year on the setup screen. `data_loader.resolve_year_folder`
looks for `Files/<year>/` and falls back to `Files/TestFiles/` if
missing. `list_available_years()` is what populates the dropdown — it
scans `Files/` for subdirs (excluding `Exports`).

### 5. User-controlled team (set at startup)
- The setup modal shows a 4-column grid of NFL logos. The user clicks
  one and that name is sent as `user_team` in
  `POST /api/session/start`. `DraftSession.__init__(data, user_team=...)`
  validates the name against GMInfo and falls back to Steelers, then to
  the first available team.
- The user-team setting controls:
  - **Sim-stopping**: `sim_until_user` stops the moment the user team is
    on the clock; `sim_until_round` stops at the first user pick of the
    target round.
  - **Trade Hub layout**: when the user is on the clock, the modal shows
    "Incoming Offers" + "Offer Manual Trade"; when an AI team is on the
    clock, the modal opens directly into a trade-up form with the
    on-clock pick pre-selected as the target.
  - **Previous Selections rail**: shows whichever team is currently on
    the clock, not the user team specifically. (Same for Team Needs.)
  - **Team Needs filtering**: `_team_needs` in `app.py` filters the
    returned needs to those whose `TrueWeight` falls in the current
    round's need window OR the next round's window (using
    `logic._round_bucket`). Surfaces only round-appropriate needs to
    the UI. Round 7 only uses its own window.
- `sim_until_end` deliberately **ignores** the user team — it pushes
  through every remaining pick, AI-filling the user team's slots too,
  for end-of-draft convenience.
- **User team big board** uses the unmodified consensus `BigBoardRank`
  order — no noise applied. This override happens in `DraftSession.__init__`
  after `self.user_team` is resolved, replacing the noise-generated board
  with a straight sort by `BigBoardRank`. CPU teams are unchanged.

### 5a. CPU trade-down flow

When a CPU pick is simmed (`_sim_one_locked`):
1. `_ensure_pending_offers()` lazily rolls willingness + M_down, then generates
   offers (keyed by `overall`; not re-generated until the pick changes).
   Both `_trade_down_willing` and `_trade_down_m_down` are cached on the session.
2. Each generated offer is built within the rolled `[m_down, m_up]` window AND
   the pick-count constraints — see `generate_trade_offers_for_pick` above.
   Offers may include `return_picks` (the on-clock team sending picks back to
   balance value when the offering team's package overshoots their M_up).
3. `_best_qualifying_cpu_offer()` delegates to `logic.select_trade_down_offer`,
   which rolls a **personality mode** (40% max_ratio / 40% max_value /
   10% nearest_pick / 10% furthest_pick) and applies it to the pre-filtered
   offer pool. The selected offer is what executes.
4. If a qualifying offer exists, `_execute_cpu_trade()` swaps ownership of the
   target + return picks + offered picks (bidirectional) and appends a
   `TradeRecord` before `sim_pick` chooses the player.
5. The sim response includes a `"trade"` key with the summary; the UI toasts it.

**QB-only second chance (round 1).** If the willingness roll fails, a QB is due
(`_due_qb`) and the on-clock CPU team doesn't need one,
`logic.generate_qb_only_trade_offers` rolls again (`_QB_ONLY_TRADE_DOWN_CHANCE`:
picks 1-5 40%, 6-10 35%, 11-32 30%) and keeps only offers from teams he's due
for. Those offers carry `qb_player_id`, and `_sim_one_locked` then drafts that
QB instead of calling `sim_pick`. `_trade_down_willing` stays False, so user
trade-up offers are still declined. Normal trade-ups are not locked to the QB.

When the user submits a trade-up offer (`submit_user_trade_up`):
- For the current on-clock pick, `_ensure_pending_offers()` is called first;
  the cached `_trade_down_willing` + `_trade_down_m_down` results are reused.
- For non-current picks, `willing_to_trade_down` and `_roll_trade_threshold`
  are rolled independently (one-shot, not cached).
- The user can also request picks back (`target_also_sends_overalls`); the
  acceptance ratio accounts for them: `offer_val / (target_val + return_val)`.
- If willing: accepted when ratio `≥ m_down` AND user's net value
  (`offer_val − return_val`) is `≥` the best competing CPU offer's net value
  (only checked when target is the current on-clock pick).
- Declined with a reason and the threshold value so the UI can show it.

User trade-down (Trade Hub "Incoming Offers") goes through `_ensure_pending_offers`
with the same caching: when user is on the clock, willingness defaults to True
and the cached `_trade_down_m_down` is set to 0.0. Inside
`generate_trade_offers_for_pick`, the user-on-clock case (detected via
`on_clock_team == user_team`) substitutes a **per-team floor** of
`max(_USER_TRADE_DOWN_HARD_FLOOR, m_up - _USER_TRADE_DOWN_FLOOR_OFFSET)`
(currently `max(0.95, m_up - 0.05)`) — the relative offset keeps each AI's
window ≥ 5 pp wide; the hard floor blocks anyone from sending a sub-0.95×
ratio to the user regardless of how low their m_up rolled. The user picks one in the UI;
`accept_trade_down_offer(from_team)` looks up the cached offer by team name
and calls `_apply_trade` with `USER` as initiator. No auto-acceptance — the
user always decides.

**No chained trades on the just-traded pick.** After a user-accepted trade,
`_pick_must_select` is set to that pick's overall. `_sim_one_locked` checks
this flag and skips the auto-trade phase for that one pick (the new owner
must select a player). `submit_user_trade_up` also rejects re-acquiring the
flagged pick. The flag clears in `_advance` once a player is selected. Other
picks that moved in the trade (offered/return) remain freely tradable when
they later come on the clock.

`_trade_down_willing`, `_trade_down_m_down`, and `_pick_must_select` are
all cleared in `_advance()` alongside pending offers.

### 5b. Trade Hub — tabs and incoming offers table
Trade Hub now has five tabs (persisted in `tradeHubState.tab`):

- **Your Trade** (original flow) — when user is on the clock: "Incoming
  Offers" table + propose-a-trade form. When an AI is on the clock:
  trade-up form with on-clock pick pre-selected. When draft is complete:
  empty state with a note to use Two-Team Trade for hypotheticals.
- **Two-Team Trade** — craft a trade between any two teams (CPU-CPU,
  user-CPU, etc.). Pick both teams from dropdowns, check off picks on
  each side, see running Jimmy-Johnson point totals. Optional **Force
  override** checkbox bypasses willingness and value checks. Calls
  `POST /api/trade/manual` → `DraftSession.submit_manual_trade`.
- **Force Trade** — forces the on-clock CPU team to shop their pick. No
  position is targeted; offers are generated by the vanilla auto-trade
  path (see `generate_force_trade_offer`). **Two-phase**: `POST /api/trade/force` previews the deal and mutates *nothing*
  (stored on `DraftSession._pending_force_trade` with the acquiring team's
  selection pinned), then `POST /api/trade/force/accept` applies it and
  drafts the pinned player, or `POST /api/trade/force/decline` drops it.
  Accept revalidates before mutating — same pick on the clock with the
  same owner, every offered/return pick still owned by the expected team
  and undrafted, pinned player still available — and returns
  `{"result": "stale"}` on any mismatch rather than applying a stale deal.
  `_pending_force_trade` is cleared by `_clear_pending_offers` (and
  therefore `_advance`). Disabled when the user's team is on the clock.
  Tagged `AI`-initiated. Each press rerolls `m_down`, so decline-and-retry
  reshuffles the asking price as well as the trade-up side.
- **Force QB Trade** — forces the current on-clock CPU pick to be traded
  to a QB-needy team. Eligible teams must have QB `TrueWeight >
  need_window_min` for the current round. Retries up to 15 times, then
  previews the deal with the winning team's top-board QB pinned. Two-phase
  like Force Trade: `POST /api/trade/force-qb` →
  `DraftSession.force_qb_trade_preview` mutates nothing, and the same
  accept/decline endpoints finish it. Both tabs share the one
  `_pending_force_trade` slot; its `kind` ("trade" / "qb") must match the
  `kind` sent to accept, or the deal is `stale`. Disabled when the user's
  team is on the clock (shows a message instead).

- **Find Round 1 QB Trade Team** — suggests a buyer and **never trades**.
  `POST /api/trade/find-qb-team` → `DraftSession.find_qb_trade_team` draws one
  CPU team, weighted by `logic.rank_qb_trade_teams`: eligible teams have a round
  1 QB need and a later pick this year (not the on-clock or user team), and the
  score multiplies six `_QB_FINDER_*` tier tables — closeness, capital (top two
  picks this year + top pick next year), QB need, the QB's spot on their board,
  rival QB-needy teams picking sooner, and the `TradeUp` trait. Teams whose
  capital is below the pick's value are cut to 0.25×. **Set Up Trade** opens
  Two-Team Trade with both teams and the on-clock pick filled in; the user
  drafts the QB manually afterwards. The UI shows multipliers, not `TrueWeight`.

The "Incoming Offers" table shows one row per CPU offer with: Team, You
Receive, You Send, **Net Value** (offered − sent, gold/red), and **Net
Ratio** (offered value ÷ (target value + return value), gold if ≥ 1.0,
red if < 1.0). Both columns share the same `font-mono text-xs` styling.

`DraftSession.submit_manual_trade(team_a, team_b, team_a_overalls,
team_b_overalls, force_override)` — validates ownership, no-already-used,
no-must-select; when `force_override=False` treats the higher-value sender
as the trade-down team and applies the same willingness roll + m_down ratio
check the auto-trade path uses. Always tags the record as `USER` initiator.

### 5c. Trade History modal
Header button (clock icon + count badge). Calls `GET /api/trades`, which
now returns enriched records: `team_a_logo`, `team_b_logo`, per-pick
`value` (Jimmy-Johnson), and current `selected_player_name` /
`selected_player_id` / `selected_position` (reflects whoever ultimately
drafted with the pick, even if ownership changed post-trade). Each card
shows both sides' picks with values, a player line if drafted, and a
USER / AI-initiated tag. Count badge updates on every `renderAll()`.

### 5d. Rosters modal
Header button (people icon). Calls `GET /api/rosters`, which returns all
32 teams' current `data["players"]` rosters (mutates as rookies are
drafted) grouped by position, sorted OVR desc. Filters out OVR ≤ 0 rows
(Madden placeholder slots). Response shape per team: `{team, logo,
by_position: {POS: [{first_name, last_name, ovr, age, college,
college_logo, player_id, is_rookie, rookie_pick}]}}`.

The modal has a 16-column logo grid at the top (team picker) and a
two-column body: sticky Team Needs card on the left (same data as the
left-rail card, weights not shown), position-grouped roster on the right.
Groups: Offense (QB/HB/FB/WR/TE), Offensive Line (LT/LG/C/RG/RT),
Defensive Line (LE/DT/RE), Linebackers (LOLB/MLB/ROLB), Defensive Backs
(CB/FS/SS), Special Teams (K/P). Any Madden positions not in those groups
appear in an "Other" section so nothing is hidden.

**Drafted rookies display `?` in the OVR box** (the actual OVR is still
used for sort order — `?` is a deliberate UI choice, not a data gap).
Rookies get a gold `R{round}.{pick}` badge and a gold-tinted row border.
Clicking a player row opens their player profile modal (with
`returnTo: openRosters`).

### 5e. GM Info modal
Header button (checklist icon). Calls `GET /api/gm-info`, which now
includes a `logo` field per team (injected server-side from `nfl_logo_map`).
Renders a scrollable table of all 32 teams sorted alphabetically. Six
trait columns, each with a 5-pip indicator (gold = filled):

| Key | Label | 1 means | 5 means |
|-----|-------|---------|---------|
| `NeedvsBPA` | Need v BPA | BPA Philosophy | Reaches for Need |
| `BigBoardSkill` | Scout | Tendency to Reach | Sharp Evaluator |
| `TradeUp` | Trade Up | Low | High |
| `TradeDown` | Trade Down | Low | High |
| `Non-Premium Positions 1st Rnd` | Non-Prem R1 | Tends to Avoid | Values Normally |
| `AvoidPoorCharacter` | Character | No Impact | Off-Board |

Column headers show the 1/5 descriptions in two small subtitle lines.
Defined in `GM_TRAITS` constant in `app.js`.

### 5f. Combine / Pro Day data in player profile
`CombineProDayData.xlsx` is loaded by `data_loader.load_combine_pro_day`
and keyed by `PlayerTableRow` (the 1-indexed row number in Player.xlsx,
stored on each player record as `player_table_row`). Each entry holds raw
integer values for six drills (`FortyYardDash`, `TwentyYardShuttle`,
`ThreeConeDrill`, `VerticalJump`, `BroadJump`, `BenchPress`) for both the
combine and pro day.

`_compute_combine_ranks` runs at session load after combine data is joined
onto BigBoard players. It groups players by position (using
`_RANK_POSITION_GROUP`: LT/RT → OT, LE/RE → EDGE, LOLB/ROLB → OLB,
MLB → ILB, HB → RB) and ranks each drill using standard competition
ranking (ties share a rank, next rank skips — 1-2-2-4). Ranks are stored
as `combine_data["combine_ranks"][drill]` and `combine_data["pro_day_ranks"][drill]`
with `{"rank": N, "total": M}`.

The player profile modal renders **Combine Performance** and **Pro Day
Performance** sections using `.pp-combine-grid` (130px min column, column
flex layout) with a small italic rank line below each value. Time drills
display as seconds (e.g. `4.45 sec`), vertical as inches, broad jump as
feet/inches, bench as reps.

### 6. Single global session
`app.py` keeps **one** `DraftSession` in module-level state. There's no
multi-user support — this is a local single-user tool by design. Don't
add session IDs or auth without asking. Restarting the server wipes
state; the user is expected to export before quitting.

### 7. Logos
- **NFL logos** in `static/nfl_logos/` are named `city-nickname.png`
  (e.g. `pittsburgh-steelers.png`). GMInfo only carries the nickname,
  so `data_loader.build_nfl_logo_map` uses an explicit
  `nickname -> slug` table for the 32 franchises (handles cases like
  `Cardinals`/`Panthers` where the nickname alone is ambiguous
  historically). The map is stored on the loaded data dict as
  `nfl_logo_map` and surfaced by API responses as `current_team_logo`,
  `original_team_logo`, `user_team_logo`.
- **College logos** in `static/college_logos/` are slugified college
  names. `data_loader.slugify` is the single source of truth: lowercase,
  `&` -> `and`, drop apostrophes, anything else non-alphanumeric -> `-`.
  About 380/488 colleges from `all_colleges.json` have files; the rest
  return `None` and the UI shows a dashed placeholder.
- BigBoard rows do not carry the college directly. We join to
  Player.xlsx by `(FirstName, LastName)` in `load_all` to resolve each
  rookie's `College` (a binary ID) -> college name -> logo URL. That
  result is stored on the BigBoard player dict as `college`,
  `college_logo`, and `position`. **Don't** ship API responses that
  expose the raw binary `College` value — always pass it through
  `build_college_id_to_name`.

### 8. The export step always re-runs
`/api/export/download/<kind>` re-runs `export_session` (or
`export_session_zip` for `kind=zip`) on every call so the file reflects
current state. This is intentional — the user can download mid-draft.
Don't cache output paths. `exporter.export_session_zip` bundles all
three xlsx outputs into a single `DraftExport.zip` and is what the UI's
Export button hits today.

### 9. Position aliases (frontend-only, Big Board modal)
Madden stores split positions (`LE`/`RE`, `LG`/`RG`, `LT`/`RT`,
`LOLB`/`ROLB`, `MLB`, `HB`) but the Big Board modal exposes the
conventional grouping (`END`, `OG`, `OT`, `LB`, `RB`). The
mapping lives in `POSITION_ALIASES` (`static/js/app.js`):
- `QB`, `FB`, `WR`, `TE`, `C`, `DT`, `CB`, `SS`, `FS`, `K`, `P` map 1:1.
- `RB → [HB]`, `OG → [LG, RG]`, `OT → [LT, RT]`, `END → [LE, RE]`,
  `LB → [LOLB, ROLB, MLB, ILB]`.
- The display order in `POSITION_ORDER` is the user-specified order:
  `QB, RB, FB, WR, TE, OG, OT, C, END, DT, LB, CB, SS, FS, K, P`.

The filter logic uses these aliases to expand a clicked pill into the
set of raw positions that count. Individual rows still show the raw
Madden code in their subtitle (e.g. `LE · Alabama`).

## Frontend conventions

- Vanilla JS, no build step. Add new behavior in `static/js/app.js`.
- State lives in two places: the main `state` object at the top of
  `app.js` (session, board, publicBoard, etc.) and small per-feature
  state objects (`setupState`, `bigBoardState`, `pickerState`). Renders
  are full-subtree rebuilds from state — don't try to do incremental
  patching, the data is small enough.
- All API calls go through the `api.get` / `api.post` helpers.
- Tailwind classes inline; `static/css/app.css` is for things awkward
  to do inline (animations, scrollbars, hover states).
- The dark theme uses custom Tailwind colors (`ink-*`, `accent-*`,
  `field-*`) configured in `<script>tailwind.config = {...}</script>`
  inside `index.html`.
- **Modal pattern**: everything reuses the single `#modal-root` element.
  Each modal sets a class on it which CSS uses to size/style the dialog.
  Current classes: `big-board-modal-open`, `full-board-modal`,
  `picker-modal`, `player-modal`, `trade-hub-modal`,
  `trade-history-modal`, `rosters-modal`, `gm-info-modal`,
  `sim-report-modal`. Always remove **all** of these in `closeModal`.
- **Confirm dialogs**: use `confirmAction({ title, message,
  confirmLabel, onConfirm })` for any destructive or "you sure?"
  action. Used by Sim to Round, Sim to End of Draft, Sim to Pick
  (click on a future pick cell), and Draft buttons. **Don't** use the
  browser's native `confirm()`. Confirm dialogs render into their own
  `#confirm-overlay-root` element (z-index 70, above `#modal-root` and
  the player overlay), so confirming/cancelling never destroys an open
  parent modal — cancelling a Draft from the Big Board keeps the board
  open.
- **Escape key** closes the topmost layer only (filter popover →
  confirm overlay → player overlay → main modal); the listener lives in
  `bindModal`. New overlays should slot into that ordering.
- **Busy guard**: sim / pick / export actions run through `withBusy()`,
  which drops re-entrant calls and disables the header command bar
  while a request is in flight. Wrap any new long-running action in it
  so double-clicks can't fire overlapping requests.
- **Universal Draft buttons**: every Draft button in the UI (public
  board, team big board, Big Board modal) routes through `submitPick`,
  which hits `/api/pick/force-make`. Don't add separate "user pick" vs
  "AI override" paths.

## UI layout

- **Header (sticky)**: brand + year, **Big Board** pill (left side),
  then four nav-tab buttons: **Trade Hub** (ringing-phone icon, red
  badge showing incoming-offer count when user is on the clock),
  **Trade History** (clock icon, count badge showing total trades),
  **Rosters** (people icon), **GM Info** (checklist icon). Sim
  controls on the right (Sim Pick, Sim to My Pick, Sim to Round
  dropdown, Full Draft Order, Export).
- **Left column**: On The Clock (logo + team + pick meta), Last
  Selection, Team Needs, Previous Selections.
- **Center column**: Current Round grid (with click-to-sim on
  unselected future picks).
- **Right column**: Team Big Boards (per-team picker, shows the user's
  team by default; rows have Draft buttons when a pick is on the
  clock).
- **Big Board modal**: header row with on-clock info + sort toggle +
  show-drafted checkbox + search; horizontal position pill bar
  (`POSITION_ORDER`); scrollable list of players. Sort by Consensus
  (default) or My Team. Show drafted defaults off. The Type column
  (right of WT) is the archetype from `Player.xlsx` `PlayerType`,
  formatted by `playerTypeLabel`. The RB / WR / CB / SS / FS views end
  with a Gunner column: `data_loader.gunner_label` turns
  `OriginalPlayActionRating` into ACE (70+), Can Do (60-69) or No.
  Display only; it doesn't affect CPU picks.

## API surface (current)

```
GET  /api/years                          List Files/* folders
GET  /api/teams?year=<y>                 Team list for a year (logos + names) — used by setup screen
POST /api/session/start                  { year, user_team } -> bootstrap session
GET  /api/session                        Current session summary (includes last_pick, user_team_logo)
GET  /api/board                          All picks (with team logos)
GET  /api/big-board/public               Mel Kiper consensus board (all rookies)
GET  /api/big-board/team/<team_name>     One team's private board (with team_rank/original_rank/consensus_rank)
GET  /api/needs/<team_name>              Computed needs list
GET  /api/gm-info                        All GM trait rows (includes logo per team)
GET  /api/rosters                        All 32 teams' current rosters grouped by position (reflects drafted rookies)
GET  /api/trades                         Trade log (enriched: logos, pick values, selected player per pick)
POST /api/pick/make                      { player_id } — user-team-only pick (kept for legacy; UI uses force-make)
POST /api/pick/force-make                { player_id } — universal pick for whoever's on the clock
POST /api/pick/sim                       Sim the current AI pick
POST /api/pick/sim-until-user            Sim until the user team is on clock
POST /api/pick/sim-until-round           { round } — stops at first pick of target round
POST /api/pick/sim-until-overall         { overall } — stops with that pick on the clock
POST /api/pick/sim-until-end             Drives the draft to completion (ignores user-team)
GET  /api/trade/down-offers              AI offers for user's pick (only valid when user on clock)
POST /api/trade/up                       { target_overall, offered_overalls }
POST /api/trade/accept-offer             { from_team } — user accepts a cached AI trade-up offer
POST /api/trade/force-qb                 Preview a trade of the on-clock CPU pick to a QB-needy team — PREVIEW ONLY, mutates nothing
POST /api/trade/find-qb-team             Suggest a round 1 team to trade up for a QB (weighted random; trades nothing)
POST /api/trade/force                    Force the on-clock CPU team to shop their pick — PREVIEW ONLY, mutates nothing
POST /api/trade/force/accept             { kind: "trade" | "qb" } — apply the pending Force Trade / Force QB preview + draft the pinned player (revalidates; may return "stale")
POST /api/trade/force/decline            Drop the pending Force Trade preview (no side effects)
POST /api/trade/manual                   { team_a, team_b, team_a_overalls, team_b_overalls, force_override }
POST /api/export                         Write all 3 xlsx files + zip
GET  /api/export/download/<kind>         kind = outcome | picks | trades | zip
```

## When you make changes

- **Don't** load the full Player.xlsx column set — keep the projected
  column list in `PLAYER_COLUMNS_OF_INTEREST` and grow it intentionally.
- **Don't** invent multi-session/auth/persistence. This is local-only.
- **Don't** change `logic.py` function signatures unless you also update
  the callers in `draft_state.py` and `app.py`.
- **Don't** reintroduce force-pick mode or per-Draft-button gates by
  user-team — there is exactly one Draft path (`submitPick` -> 
  `/api/pick/force-make`).
- **Do** match the existing dark/gold visual language when adding UI.
- **Do** use `confirmAction` for any sim/export action that's destructive
  or large in scope — don't fire automatically on dropdown change.
- **Don't** show `TrueWeight` values in the Team Needs UI — weights are
  used internally for need selection but are intentionally hidden from
  the display (both the left-rail card and the Rosters modal needs panel).
- **Do** smoke-test by starting `python app.py` and hitting at least:
  start session as a non-Steelers team -> sim a few -> open Big Board ->
  draft from it -> sim to end of draft -> export. Any of those breaking
  is a regression.

## Team-board consensus delta (frozen at session start)

In the right-rail team big board, each row shows `team_rank (orig_rank)`
on the left and `#consensus (±delta)` on the right where:

- `delta = consensus_rank - original_rank` (i.e. compared to the team's
  *session-start* rank, NOT its currently displayed `team_rank`).
- **Positive (green)** = team had him higher than consensus.
- **Negative (red)** = team had him lower than consensus.

This delta is frozen for the entire draft — it does not shift as
players get drafted. The dynamic `team_rank` column changes (it's the
current rank among undrafted players), but the parenthesized delta
stays the same. See `renderConsensusDelta` in `app.js`.

## DraftPicks.xlsx — compensatory picks
`DraftPicks.xlsx` contains more than 32 picks in rounds 3–7 to reflect
real NFL compensatory picks. `_build_initial_order` sorts by
`(Round, PickNumber)` and assigns `overall` sequentially — no hardcoded
pick count anywhere. Compensatory picks have `pick_in_round_1 > 32`; this
only matters for `_round_bucket`'s round-1 sub-buckets (which are
irrelevant for rounds 3–7). Everything else (sim, trade logic, export)
is fully dynamic.

## Open work / known gaps

- `Non-Premium Positions 1st Rnd` trait not yet wired into trade-up
  willingness — a team could trade up motivated by a non-premium player
  (e.g. HB) then roll to skip that position in `sim_pick` and take a
  premium player instead. Fix: suppress/discount `_covet_multiplier`
  boost when the motivating player is non-premium and the trait would
  likely skip them.
- BPA/need probability tuning in `sim_pick` — the round/pick-bucket
  values (`bpa_prob`, `need_window`, `reach_limit`) are initial guesses
  and will be refined based on play-testing.
- CPU trade probability tuning — `_slide_prob` / `_slide_prob_up` bucket
  thresholds, hot-zone bonuses, `_TRADE_THRESHOLD_TABLE` probabilities,
  `_TRADE_UP_OFFSET` (±0.049, applied as a uniform random offset per offer),
  `_FUTURE_PICK_GATE_UP_PREMIUM` (0.025) / `_FUTURE_PICK_GATE_UP_LATE` (0.15) /
  `_FUTURE_PICK_GATE_DOWN` (0.25) / `_FUTURE_PICK_GATE_BONUS` position bonuses /
  `_FORCE_QB_FUTURE_GATE_BONUS` (0.20) / `_MULTI_FIRST_WILLINGNESS_MULT` (1.25) /
  `_MULTI_FIRST_SECOND_WEIGHT` (0.50), and the complexity
  tier weights (0.80/0.10/0.10) are initial guesses; refine via play-testing.
- Top-5 Force Trade rate — the picks 1-5 OR-semantics relaxation (see
  `generate_force_trade_offer`) fixed overalls 3 and 5. **Overall 1 is still
  limited** (~60% offer rate per press). Measured cause: **reach, not the
  ratio window.** At overall 1, 25 of 30 teams cannot assemble a package worth
  even 1.0× the 3000-point target; the median team's best legal package is
  0.66×. Zero teams overshoot `m_up` at any slot, so the ceiling is never the
  blocker. (Overall 3: 19/30 short, median 0.90×. Overall 5: 10/30, median
  1.16× — which is why 5 now works.)
  - A force-path **`m_down` discount would not help**: the reach distribution
    at overall 1 is a cliff, not a gradient — 5 teams at ≥1.05×, *zero*
    between 1.00 and 1.05, then a drop to 0.75× and below. Shaving 5-10 pp off
    the asking price adds at most one team. Do not bother.
  - **Raising `_FUTURE_PICK_GATE_UP_PREMIUM` would not help either.** Note the
    gate is `_FUTURE_PICK_GATE_UP_PREMIUM + _FUTURE_PICK_GATE_BONUS` — 50% for
    a QB-chasing team, 15% WR/OT/EDGE, 10% CB, flat 2.5% only when the BPA is
    not a premium *and* eligible need — so future 1sts are not locked out to
    begin with. Reach measured *with* a free future 1st is still 0.66× median
    at overall 1.
  - The only structural lever that moves reach is the **offered-pick count**
    (`_COMPLEXITY_TIERS` caps at 3). Measured medians — overall 1: 3 picks
    0.66× → 5 picks 0.85×; overall 3: 0.90× → 1.11×; overall 5: 1.15× → 1.40×.
    Raising the future cap from 1 to 2 does almost nothing on its own because
    the total-picks cap is what binds.
  - **Overall 1 is probably working as intended.** Even at 5 offered picks and
    2 futures the median team reaches only 0.85× of a 3000-point target; only
    ~5 teams can ever pay. That is a property of the Jimmy Johnson chart, and
    it mirrors reality — trading up to #1 is rare and limited to teams with
    real capital. Prefer leaving it alone over inflating package sizes.
- Position group cap tuning — `MaxDrafted` values in `DraftMaxPerPositionGroup.xlsx`
  are initial guesses; refine based on play-testing.
- `exporter._encode_team_id` now reads the 24-bit prefix from each row's
  existing `CurrentTeam` value so the output matches the game's expected
  format regardless of Madden version. Future picks (YearOffset=1) are
  also updated in `_write_updated_picks` so traded next-year picks reflect
  their new owner on re-import.
- Trade-value heuristics in `logic.pick_value` work; pick value lookup
  uses 0-indexed `Pick` column in `DraftPickValue.xlsx` (subtract 1 from
  `draft_slot` before lookup — see `_pick_point_value` in `app.py` for
  the same pattern).
- Performance: `_find_player` is O(n) per pick (see prior performance
  audit in conversation history). The full DOM rewrites on each
  render are also the biggest UI cost.
