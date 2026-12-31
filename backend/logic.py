"""Draft and trade decision logic (placeholder implementations).

These functions are the brain of the tool. They are intentionally
shipped as documented stubs so the rest of the app (state, API, UI,
exporters) can be built and wired end-to-end first; the real heuristics
based on GM traits, big board variance, position needs, and trade value
will be filled in iteratively.

Every function has a complete docstring describing the contract: what it
takes in, what it returns, and what real logic it should perform once
implemented.
"""

from __future__ import annotations

import itertools
import random
from typing import Any


# Maps raw Madden positions to the need-group used in PositionNeeds.xlsx.
# Both compute_team_needs (collection) and sim_pick (matching) use this
# so a player at LE/RE satisfies an EDGE need, LOLB/ROLB/MLB satisfy an LB need.
POSITION_GROUPS: dict[str, str] = {
    "LT": "OT", "RT": "OT",
    "LG": "OG", "RG": "OG",
    "LE": "EDGE", "RE": "EDGE",
    "LOLB": "LB", "ROLB": "LB",
    "MLB": "LB",
}

# Non-premium positions for the "Non-Premium Positions 1st Rnd" GM trait.
# In round 1 only, a single roll determines whether the team filters all of
# these out of their available pool for that pick.
_NON_PREMIUM_POSITIONS: frozenset[str] = frozenset({
    "HB", "C",
    "LOLB", "ROLB", "MLB",
    "FS", "SS",
})

# trait 1–5 -> probability of skipping all non-premium positions in R1.
_NON_PREMIUM_R1_SKIP: dict[int, float] = {
    1: 0.66, 2: 0.33, 3: 0.15, 4: 0.05, 5: 0.0,
}

# Character penalty applied to noisy_rank in compute_team_big_board.
# Keyed by PersonalityRating (60=clean, 75=some concerns, 90=major concerns).
# Inner list is indexed by (AvoidPoorCharacter trait - 1), so [0]=trait1 ... [4]=trait5.
# 9999 = effectively off-board.
_CHAR_PENALTY: dict[int, list[int]] = {
    60: [0, 0, 0, 0, 0],
    75: [0, 1, 2, 4, 16],
    90: [0, 2, 4, 8, 9999],
}


# -----------------------------------------------------------------------------
# Big board / player ranking
# -----------------------------------------------------------------------------

def compute_team_big_board(team_name: str, draftable_players: list[dict[str, Any]],
                           gm_info: dict[str, Any]) -> list[dict[str, Any]]:
    """Return ``team_name``'s personal ranking of the still-undrafted players.

    Starts from the per-team BigBoard column, applies rank-scaled noise so
    mid-round players move more than top players, then re-assigns clean 1..N
    positions so there are no ties or out-of-bounds values.

    Noise window: ±max(10, rank/3) spots, scaled by BigBoardSkill
    (1=widest variance → 1.5x, 3=default → 1.25x, 5=tightest → 1.0x).
    At rank 150 with skill 3 this gives roughly ±50 spots.
    """
    # Can'tMiss / BlueChip prospects are protected from falling too far.
    # PROSPECT_FACTOR caps the downward (worse rank) portion of the swing.
    PROSPECT_FACTOR: dict[str, float] = {
        "Can'tMiss":      0.00,
        "BlueChipPrem":   0.125,
        "BlueChipNonPrem": 0.25,
        "TopPrem":      0.50,
        "TopNonPrem":   0.75,
    }

    skill = max(1, min(5, int(gm_info.get("BigBoardSkill") or 3)))
    gm_skill_factor = 1.0 + (5 - skill) * 0.125
    char_trait = max(1, min(5, int(gm_info.get("AvoidPoorCharacter") or 1)))

    noisy: list[tuple[float, int | float, dict[str, Any]]] = []
    for p in draftable_players:
        if p.get("drafted"):
            continue
        rank = p.get("BigBoardRank") or 9999
        swing = max(5.0, rank / 2.5) * gm_skill_factor
        prospect_factor = PROSPECT_FACTOR.get(p.get("ProspectType") or "Standard", 1.0)
        # 1% chance of a "darling" spike — boosts only the upward swing so
        # the team can value this player significantly higher than consensus
        # without making them any easier to fall.
        up_swing = swing * 1.25 if random.random() < 0.01 else swing
        noisy_rank = max(1.0, rank + random.uniform(-up_swing, swing * prospect_factor))
        personality = int(p.get("PersonalityRating") or 60)
        noisy_rank += _CHAR_PENALTY.get(personality, [0, 0, 0, 0, 0])[char_trait - 1]
        noisy.append((noisy_rank, rank, p))

    noisy.sort(key=lambda x: (x[0], x[1]))
    return [p for _, _, p in noisy]


def _get_needs(state: dict[str, Any], team_name: str, team_index: int) -> list[dict[str, Any]]:
    """Cached wrapper around ``compute_team_needs``.

    Within a single pick cycle the rosters don't change, so the same team's
    needs are identical across every ``sim_pick`` / trade-probability call.
    The session injects its ``_needs_cache`` dict into the state under
    ``needs_cache`` and invalidates the drafting team's entry after each pick.
    """
    cache = state.get("needs_cache")
    if cache is not None:
        hit = cache.get(team_name)
        if hit is not None:
            return hit
    needs = compute_team_needs(
        team_name, team_index, state["players"], state["position_needs"],
    )
    if cache is not None:
        cache[team_name] = needs
    return needs


# QB1 succession rules. Only used with age-based QB1 rows (QB1AgeWeights tab).
# An "heir" is a backup QB young and good enough that the starter's age stops
# mattering; the starter is then graded as if he were _QB_PRIME_AGE.
_QB_HEIR_MAX_AGE: int = 25
_QB_HEIR_MIN_OVR: int = 70
_QB_PRIME_AGE: int = 25
_QB_SETTLED_MAX_ROUND: int = 2  # QB drafted this early this year -> no QB1 need
# A backup this good and not too old is a second starter: the QB1 weight is
# capped below the R1 need window (> 2.50) but inside R2's (> 2.00), so QB can't
# be a round 1 need but stays open in rounds 2-3. See `_round_bucket`.
_QB_SECOND_STARTER_MIN_OVR: int = 70
_QB_SECOND_STARTER_MAX_AGE: int = 33
_QB_SECOND_STARTER_WEIGHT_CAP: float = 2.25


def _qb1_age_for_needs(qbs: list[tuple[int, int | None, int | None]]) -> int | None:
    """Return the age to grade a team's QB1 at, or None if QB1 is settled.

    ``qbs`` is the team's (ovr, age, drafted_round) list, best first.
    """
    if any(rnd is not None and rnd <= _QB_SETTLED_MAX_ROUND for _, _, rnd in qbs):
        return None
    if not qbs or qbs[0][1] is None:
        return _QB_PRIME_AGE
    age = qbs[0][1]
    has_heir = any(a is not None and a <= _QB_HEIR_MAX_AGE and ovr >= _QB_HEIR_MIN_OVR
                   for ovr, a, _ in qbs[1:])
    return min(age, _QB_PRIME_AGE) if has_heir else age


def _has_second_starter_qb(qbs: list[tuple[int, int | None, int | None]]) -> bool:
    """True if a backup in ``qbs`` (best first) could start in his own right."""
    return any(ovr >= _QB_SECOND_STARTER_MIN_OVR
               and age is not None and age <= _QB_SECOND_STARTER_MAX_AGE
               for ovr, age, _ in qbs[1:])


def compute_team_needs(team_name: str, team_index: int,
                       roster: list[dict[str, Any]],
                       position_needs_table: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a ranked list of position needs for ``team_name``.

    For each row in PositionNeeds, finds the Rank-th highest OVR player
    at that position on the team (defaulting to 0 if the team has fewer
    players than Rank). If that OVR falls within [Roster OVR Min, Roster
    OVR Max] (inclusive), it is a need. TrueWeight is DefaultWeight ±
    random(DefaultWeight * 0.25). Returns rows sorted by TrueWeight desc.

    Rows carrying ``Age Min`` / ``Age Max`` (QB1 only, from the QB1AgeWeights
    tab) must also match the starter's age, as adjusted by
    ``_qb1_age_for_needs`` for young heirs and QBs drafted early this year.
    Their weight is capped at ``_QB_SECOND_STARTER_WEIGHT_CAP`` when the backup
    is good enough to start, which keeps QB from being a round 1 need.
    """
    # Collect each position's OVRs for this team, sorted descending.
    # Split positions (LT/RT, LG/RG, etc.) are combined into their group.
    by_pos: dict[str, list[int]] = {}
    qbs: list[tuple[int, int | None, int | None]] = []  # (ovr, age, drafted_round)
    for player in roster:
        if player.get("TeamIndex") != team_index:
            continue
        pos = player.get("Position")
        ovr = player.get("OverallRating")
        if not pos or ovr is None:
            continue
        group = POSITION_GROUPS.get(pos, pos)
        by_pos.setdefault(group, []).append(int(ovr))
        if group == "QB":
            age = player.get("Age")
            qbs.append((int(ovr), int(age) if age is not None else None,
                        player.get("DraftedRound")))
    for pos in by_pos:
        by_pos[pos].sort(reverse=True)
    # Best first; the younger QB counts as the starter on an OVR tie.
    qbs.sort(key=lambda q: (-q[0], q[1] if q[1] is not None else 99))
    qb1_age = _qb1_age_for_needs(qbs)
    second_starter = _has_second_starter_qb(qbs)

    needs: list[dict[str, Any]] = []
    for row in position_needs_table:
        pos = row.get("Position")
        rank = row.get("Rank")
        if not pos or rank is None:
            continue
        ovrs = by_pos.get(pos, [])
        player_ovr = ovrs[int(rank) - 1] if len(ovrs) >= int(rank) else 0
        ovr_min = row.get("Roster OVR Min") or 0
        ovr_max = row.get("Roster OVR Max") or 0
        if not (ovr_min <= player_ovr <= ovr_max):
            continue
        if row.get("Age Min") is not None and (
                qb1_age is None or not (row["Age Min"] <= qb1_age <= row["Age Max"])):
            continue
        weight = float(row.get("TrueWeight") or row.get("DefaultWeight") or 0)
        if row.get("Age Min") is not None and second_starter:
            weight = min(weight, _QB_SECOND_STARTER_WEIGHT_CAP)
        needs.append({
            "position": pos,
            "label": row.get("Need Label"),
            "weight": weight,
            "roster_ovr": player_ovr,
        })

    needs.sort(key=lambda n: n["weight"], reverse=True)
    return needs


# -----------------------------------------------------------------------------
# Pick simulation
# -----------------------------------------------------------------------------

def _round_bucket(round_1: int, pick_in_round: int) -> tuple[float, tuple[float, float], int]:
    """Return (bpa_probability, (need_window_min, need_window_max), reach_limit) for a pick.

    Round 1 is split into pick-range sub-buckets. Used by both sim_pick and
    the trade-down willingness check so they share the same need window.
    """
    if round_1 == 1:
        if pick_in_round <= 5:
            return 0.10, (2.50, 100), 2
        if pick_in_round <= 10:
            return 0.15, (2.50, 100), 2
        if pick_in_round <= 16:
            return 0.20, (2.50, 100), 3
        return 0.30, (2.50, 100), 3
    return {
        2: (0.35, (2.00, 100), 3),
        3: (0.45, (1.75, 100), 4),
        4: (0.55, (1.25, 1.75), 5),
        5: (0.65, (1.00, 1.50), 6),
        6: (0.75, (0.75, 1.50), 7),
        7: (0.85, (0.50, 1.50), 8),
    }.get(round_1, (0.50, (1.50, 100), 5))


# "QB is due" push (round 1 only). A QB is due once the pick number reaches his
# consensus BigBoardRank; teams with a round 1 QB need then push for him.
_QB_DUE_DRAFT_CHANCE: float = 0.25      # on the clock: take him outright
_QB_DUE_TRADE_UP_FLOOR: float = 0.25    # min trade-up chance, x _distance_multiplier
_QB_DUE_M_UP_MULT: float = 1.10         # min covet multiplier on M_up
# Second chance to trade down after the normal roll says no, for QB deals only:
# (max pick in round, chance), first match wins.
_QB_ONLY_TRADE_DOWN_CHANCE: list[tuple[int, float]] = [
    (2, 0.05), (5, 0.75), (10, 0.50), (32, 0.25),
]


def _due_qb(state: dict[str, Any], gm: dict[str, Any],
            pick: dict[str, Any]) -> dict[str, Any] | None:
    """Return the best undrafted QB if he's due at ``pick`` and ``gm``'s team
    has a round 1 QB need, else None."""
    if pick.get("round") != 1 or gm.get("TeamIndex") is None:
        return None
    overall = pick.get("overall") or pick.get("pick_in_round") or 0
    qb = min((p for p in state["big_board"]["players"]
              if p.get("position") == "QB" and not p.get("drafted")
              and p.get("BigBoardRank")),
             key=lambda p: p["BigBoardRank"], default=None)
    if qb is None or qb["BigBoardRank"] > overall:
        return None
    # A team at its QB draft cap can't take him.
    cfg = state.get("max_per_position_group") or {}
    grp = cfg.get("pos_to_group", {}).get("QB")
    drafted = state.get("team_pos_group_counts", {}).get(gm["TeamName"], {}).get(grp, 0)
    if drafted >= cfg.get("max_per_group", {}).get(grp, 999):
        return None
    _, (win_min, win_max), _ = _round_bucket(1, pick.get("pick_in_round", 1))
    needs = _get_needs(state, gm["TeamName"], int(gm["TeamIndex"]))
    if any(n["position"] == "QB" and win_min < n["weight"] <= win_max for n in needs):
        return qb
    return None


def _qb_need_reach(round_1: int, pick_in_round: int) -> int:
    """Players deep a team with a round 1 QB need may look for a QB.

    Extends the normal reach_limit (2-3 in round 1) for QBs only. Returns 0
    outside round 1, where QBs use the normal reach like everyone else.
    """
    if round_1 != 1:
        return 0
    if pick_in_round <= 5:
        return 3
    if pick_in_round <= 16:
        return 4
    return 5


# Round 1 QB priority: chance a QB-needy team takes a QB within
# `_qb_need_reach` over the other need player it would otherwise pick.
# (max TrueWeight, chance), first match wins.
_QB_PRIORITY_CHANCE: list[tuple[float, float]] = [
    (3.0, 0.25), (3.5, 0.50), (float("inf"), 0.75),
]
# Scales that chance by how many spots lower the QB sits on the team's own
# board: (max gap, multiplier), first match wins. Beyond the last tier -> 0.
_QB_PRIORITY_RANK_GAP: list[tuple[int, float]] = [(3, 1.0), (6, 2 / 3), (9, 1 / 3)]


def _qb_priority_chance(qb_weight: float, rank_gap: int) -> float:
    """Chance (0-1) that a needed QB jumps a need player ranked above him."""
    base = next(c for max_w, c in _QB_PRIORITY_CHANCE if qb_weight <= max_w)
    return base * next((m for max_gap, m in _QB_PRIORITY_RANK_GAP
                        if rank_gap <= max_gap), 0.0)


def sim_pick(state: dict[str, Any], team_name: str) -> dict[str, Any]:
    """Decide what ``team_name`` does with their current pick.

    Uses a round-based BPA vs need probability, modified by the GM's
    NeedvsBPA trait. Each round has a TrueWeight window that determines
    which needs are eligible — too low a weight isn't worth a pick at
    that stage, and in later rounds very high-weight needs are excluded
    (the window has passed). If the need path produces no match within
    the reach limit, falls back to BPA.

    Specialist guard: K and P are never taken via BPA in any round
    unless they are an explicit need. QB guard works the same way for
    rounds 1–2.

    Trade logic is not yet implemented; the TRADE outcome path is a
    placeholder for a future step.
    """
    current_pick = state.get("current_pick") or {}
    round_1 = current_pick.get("round", 1)
    pick_in_round = current_pick.get("pick_in_round", 1)

    player_map = {p.get("Player_ID"): p for p in state["big_board"]["players"]}
    board = state.get("team_boards", {}).get(team_name, [])
    available = [player_map[pid] for pid in board
                 if pid in player_map and not player_map[pid].get("drafted")]

    # Filter out position groups that have hit the per-team draft cap.
    _pg_cfg = state.get("max_per_position_group", {})
    _pos_to_group = _pg_cfg.get("pos_to_group", {})
    _max_per_group = _pg_cfg.get("max_per_group", {})
    if _pos_to_group and _max_per_group:
        _team_counts = state.get("team_pos_group_counts", {}).get(team_name, {})
        available = [
            p for p in available
            if _team_counts.get(_pos_to_group.get(p.get("position", ""), ""), 0)
               < _max_per_group.get(_pos_to_group.get(p.get("position", ""), ""), 999)
        ]

    if not available:
        return {"outcome": "skip", "reason": "no_players_left"}

    base_bpa, (win_min, win_max), reach = _round_bucket(round_1, pick_in_round)

    # NeedvsBPA trait: 1 = extreme BPA, 5 = extreme need. Each step from
    # the midpoint (3) shifts the base probability by 10 percentage points.
    gm = next((g for g in state["gm_info"] if g.get("TeamName") == team_name), {})
    need_vs_bpa = max(1, min(5, int(gm.get("NeedvsBPA") or 3)))
    bpa_prob = max(0.05, min(0.95, base_bpa + (3 - need_vs_bpa) * 0.15))

    # Non-Premium Positions 1st Rnd trait: one roll per pick in round 1.
    # If triggered, filter all non-premium positions from the available pool
    # (applies to both BPA and need paths). Fallback to unfiltered if it
    # would leave no players.
    if round_1 == 1:
        non_prem_trait = max(1, min(5, int(gm.get("Non-Premium Positions 1st Rnd") or 3)))
        skip_prob = _NON_PREMIUM_R1_SKIP[non_prem_trait]
        if skip_prob > 0 and random.random() < skip_prob:
            premium_only = [p for p in available
                            if p.get("position", "") not in _NON_PREMIUM_POSITIONS]
            if premium_only:
                available = premium_only

    # R1 premium-position BPA bonus: if the top available player is a premium
    # position (QB/WR/OT/EDGE/CB), add 0.20 to bpa_prob. Need-heavy GMs still
    # lean need, but everyone is a little more likely to take a premium BPA.
    if round_1 == 1 and available:
        _bpa_pos_grp = POSITION_GROUPS.get(available[0].get("position", ""),
                                            available[0].get("position", ""))
        if _bpa_pos_grp in ("QB", "WR", "OT", "EDGE", "CB"):
            bpa_prob = min(0.95, bpa_prob + 0.20)

    # Need path — compute needs and filter to this round's weight window.
    gm_index = gm.get("TeamIndex")
    needs = _get_needs(state, team_name, int(gm_index)) if gm_index is not None else []
    eligible = {n["position"] for n in needs if win_min < n["weight"] <= win_max}

    def _bpa(rationale: str) -> dict[str, Any]:
        """Pick BPA with QB (rounds 1-2) and specialist (all rounds) guards applied."""
        player = available[0]
        _SPECIALISTS = {"K", "P"}
        if round_1 <= 2 and player.get("position") == "QB" and "QB" not in eligible:
            player = next((p for p in available if p.get("position") != "QB"), player)
            return _make_select(player, "BPA (QB skipped — not a need)")
        if player.get("position") in _SPECIALISTS and player.get("position") not in eligible:
            pos = player.get("position")
            player = next((p for p in available if p.get("position") not in _SPECIALISTS), player)
            return _make_select(player, f"BPA ({pos} skipped — not a need)")
        return _make_select(player, rationale)

    # A needed QB who has reached his consensus rank gets a shot before the
    # normal BPA/need roll. `available` check respects the position group cap.
    due_qb = _due_qb(state, gm, current_pick)
    if (due_qb is not None and due_qb in available
            and random.random() < _QB_DUE_DRAFT_CHANCE):
        return _make_select(due_qb, "need (QB due)")

    if random.random() < bpa_prob:
        return _bpa("BPA")

    if not eligible or gm_index is None:
        return _bpa("BPA (no eligible needs this round)")

    need_pick = next(
        (p for p in available[:reach]
         if POSITION_GROUPS.get(p.get("position"), p.get("position")) in eligible),
        None,
    )

    # Round 1 QB need: look a little deeper for a QB. With no other need in
    # the normal reach he's the pick; otherwise he has a chance to jump the
    # other need player, unless the team ranks that player much higher.
    if "QB" in eligible and (need_pick is None or need_pick.get("position") != "QB"):
        qb = next(
            (p for p in available[:_qb_need_reach(round_1, pick_in_round)]
             if p.get("position") == "QB"),
            None,
        )
        if qb is not None and need_pick is None:
            need_pick = qb
        elif qb is not None:
            qb_weight = max(n["weight"] for n in needs if n["position"] == "QB")
            rank_gap = board.index(qb["Player_ID"]) - board.index(need_pick["Player_ID"])
            if random.random() < _qb_priority_chance(qb_weight, rank_gap):
                return _make_select(qb, "need (QB priority)")

    if need_pick is None:
        return _bpa("BPA (no need match in reach)")

    raw_pos = need_pick.get("position")
    return _make_select(need_pick, f"need ({POSITION_GROUPS.get(raw_pos, raw_pos)})")


def _make_select(player: dict[str, Any], rationale: str) -> dict[str, Any]:
    return {
        "outcome": "select",
        "player_id": player.get("Player_ID"),
        "first_name": player.get("FirstName"),
        "last_name": player.get("LastName"),
        "rationale": rationale,
    }


# -----------------------------------------------------------------------------
# Trades
# -----------------------------------------------------------------------------

# Round-keyed multiplier distributions used by both sides of a trade.
# Each entry: list of (ratio, probability) summing to 1.0. Trade-down team
# rolls from this table for their acceptance floor (M_down); trade-up team
# rolls the same table and adds _TRADE_UP_OFFSET to get their ceiling (M_up).
# The offset guarantees a non-zero acceptance window when both rolls land on
# the same bucket (e.g. M_down=1.05, M_up=1.075 → 2.5% spread).
# Key 0 = R1 picks 1-10 (top-10); key 1 = R1 picks 11-32; keys 2-7 = rounds 2-7.
_TRADE_THRESHOLD_TABLE: dict[int, list[tuple[float, float]]] = {
    0: [(1.00, 0.20), (1.05, 0.60), (1.10, 0.175), (1.15, 0.025)],  # R1 picks 1-10
    1: [(0.95, 0.025), (1.00, 0.60), (1.05, 0.325), (1.10, 0.05)],  # R1 picks 11-32
    2: [(0.95, 0.05), (1.00, 0.60), (1.05, 0.30), (1.10, 0.05)],
    3: [(0.95, 0.05), (1.00, 0.65), (1.05, 0.25), (1.10, 0.05)],
    4: [(0.95, 0.10), (1.00, 0.65), (1.05, 0.225), (1.10, 0.025)],
    5: [(0.95, 0.10), (1.00, 0.70), (1.05, 0.175), (1.10, 0.025)],
    6: [(0.95, 0.15), (1.00, 0.725), (1.05, 0.10), (1.10, 0.025)],
    7: [(0.95, 0.15), (1.00, 0.775), (1.05, 0.10), (1.10, 0.025)],
}

# Random offset applied to the trade-up team's rolled ratio. Drawn fresh
# per offering team per pick from uniform [-_TRADE_UP_OFFSET, +_TRADE_UP_OFFSET].
# Adds per-team variance so two AI teams rolling the same threshold bucket
# can land at meaningfully different M_up values. With the range centered on
# zero, half the time the offset closes the window vs the trade-down team's
# M_down and half the time it opens it — adds realistic deal/no-deal variance.
_TRADE_UP_OFFSET: float = 0.049

# When the user is on the clock, each AI team gets a per-team floor of
# max(_USER_TRADE_DOWN_HARD_FLOOR, m_up - _USER_TRADE_DOWN_FLOOR_OFFSET)
# instead of the cached m_down=0. The relative offset prevents very narrow
# windows; the hard floor blocks anyone from sending lowball offers below
# 0.95× value back to the user.
_USER_TRADE_DOWN_FLOOR_OFFSET: float = 0.075
_USER_TRADE_DOWN_HARD_FLOOR: float = 0.95

# Probability that a side will even consider including a future-year pick
# in their package. Each side rolls independently per offer. Trade-down side
# is slightly more restrictive — teams are less willing to accept NEXT YEAR
# capital back than they are to spend it moving up.
_FUTURE_PICK_GATE_UP_PREMIUM: float = 0.025   # future R1/R2 base gate; boosted by target position
_FUTURE_PICK_GATE_BONUS: dict[str, float] = {  # added to base when BPA/need is this group
    "QB": 0.475, "WR": 0.125, "OT": 0.125, "EDGE": 0.175, "CB": 0.075,
}
# Force QB only: minimum future R1/R2 bonus for every eligible (QB-needy) team.
# The gate above keys off the team's real BPA, not the QB they're chasing.
# Teams whose BPA is already an eligible QB keep the larger organic bonus.
_FORCE_QB_FUTURE_GATE_BONUS: float = 0.20
_FUTURE_PICK_GATE_UP_LATE: float = 0.15      # future R3+ in trade-up offer
_FUTURE_PICK_GATE_DOWN: float = 0.25          # future R3+ in trade-down return; only rolls if trade-up team also passed _FUTURE_PICK_GATE_UP_LATE (R1/R2 always blocked)

# Cap on how many future picks a single side can include.
_MAX_FUTURE_PICKS_PER_SIDE: int = 1

# Force Trade only: replaces the picks 1-5 hard block (0.0) in the R1
# non-premium dampener so top-5 picks can be shopped at all. Applied the same
# way the picks 6-10 factor is — including being multiplied twice when BOTH
# the team's BPA and their top eligible need are non-premium — so the result
# still floors at the [0.1%, 50%] clamp. Auto-sim trades and Force QB Trade
# keep the hard 0.0. See `_trade_up_probability(relax_non_premium=...)`.
_FORCE_TRADE_TOP5_NON_PREMIUM_FACTOR: float = 0.05

# Multi-first trade-up boost. Applies when a team holds 2+ current-year R1
# picks AFTER the target pick, so it only ever affects R1 targets and switches
# off once they use or trade away enough to leave one first. Flat: no extra for 3+.
#   - WILLINGNESS_MULT scales the trade-up probability.
#   - SECOND_WEIGHT is the fraction of the second-best first's value added to
#     the best pick when measuring reach for `_distance_multiplier`.
_MULTI_FIRST_WILLINGNESS_MULT: float = 1.25
_MULTI_FIRST_SECOND_WEIGHT: float = 0.50


def _roll_trade_threshold(round_1: int, is_trade_up: bool, pick_in_round: int = 1) -> float:
    """Roll an acceptance/offer ratio from the round-keyed table.

    Trade-up rolls receive a fresh random offset drawn from uniform
    [-``_TRADE_UP_OFFSET``, +``_TRADE_UP_OFFSET``]. Each offering team gets
    a different effective M_up even when they roll the same base bucket.

    Round 1 is split by pick position: key 0 (picks 1-10) vs key 1 (picks 11-32).
    """
    if round_1 == 1:
        key = 0 if pick_in_round <= 10 else 1
    else:
        key = round_1
    table = _TRADE_THRESHOLD_TABLE.get(key, _TRADE_THRESHOLD_TABLE[2])
    r = random.random()
    cumulative = 0.0
    base = table[-1][0]
    for ratio, prob in table:
        cumulative += prob
        if r <= cumulative:
            base = ratio
            break
    if is_trade_up:
        return base + random.uniform(-_TRADE_UP_OFFSET, _TRADE_UP_OFFSET)
    return base


def _covet_multiplier(state: dict[str, Any], gm: dict[str, Any], pick: dict[str, Any],
                      motivation_player_id: str | None = None) -> float:
    """Scale M_up by how urgently the offering team wants their motivating player.

    The GM's NeedvsBPA trait weights whether the signal comes from BPA or the
    top eligible need player. The motivating player's *initial* board rank
    (session-start order, before any picks) is compared to the target pick's
    overall slot (e.g. 35 for the 35th overall pick).

    NeedvsBPA → need_prob: 5→90%, 4→72.5%, 3→55%, 2→37.5%, 1→20%
    Formula: 0.20 + (NeedvsBPA - 1) × 0.175

    slide_ratio = (target_slot - player_board_rank) / target_slot
    Base multiplier buckets:
      ≥ 0.40  → 1.05×
      ≥ 0.25  → 1.025×
      ≥ 0.125 → 1.0125×
      < 0.125 → 1.00×  (no boost)
    R1 premium-position boost (applied when base > 1.0):
      QB          → base³  (e.g. 1.05³ ≈ 1.158)
      OT/WR/EDGE  → base²  (e.g. 1.05² ≈ 1.103)

    motivation_player_id: when set (Force QB Trade path), bypasses the
    BPA/need lookup and uses this player directly, and treats the player's
    board rank as 2 spots higher (floor 1) to model QB desperation. Existing
    callers pass nothing and hit the default None path unchanged.
    """
    offering_team = gm.get("TeamName")
    target_slot = pick.get("overall", 1)
    round_1 = pick.get("round", 1)
    pick_in_round = pick.get("pick_in_round", 1)

    player_map = {p.get("Player_ID"): p for p in state["big_board"]["players"]}
    team_board = state.get("team_boards", {}).get(offering_team, [])
    # Initial rank: 1-indexed position in session-start board. Includes drafted
    # players so the rank reflects pre-draft valuation, not current availability.
    team_rank = {pid: i + 1 for i, pid in enumerate(team_board)}
    available = [player_map[pid] for pid in team_board
                 if pid in player_map and not player_map[pid].get("drafted")]

    if not available or target_slot <= 0:
        return 1.0

    if motivation_player_id is not None:
        motivating_player: dict[str, Any] | None = player_map.get(motivation_player_id)
    else:
        need_prob = 0.20 + (int(gm.get("NeedvsBPA", 3)) - 1) * 0.175
        motivating_player = None

        if random.random() < need_prob:
            _, (win_min, win_max), _ = _round_bucket(round_1, pick_in_round)
            gm_index = gm.get("TeamIndex")
            needs = (_get_needs(state, offering_team, int(gm_index))
                     if gm_index is not None else [])
            eligible = {n["position"] for n in needs if win_min < n["weight"] <= win_max}
            motivating_player = next(
                (p for p in available
                 if POSITION_GROUPS.get(p.get("position"), p.get("position")) in eligible),
                None,
            )

        if motivating_player is None:
            motivating_player = available[0]

    pid = motivating_player.get("Player_ID")
    player_board_rank = team_rank.get(pid)
    if not player_board_rank:
        return 1.0

    # Force QB path: treat the QB as 2 spots higher on the board (floor 1) so
    # QB-needy teams show more desperation than their noisy private rank implies.
    if motivation_player_id is not None:
        player_board_rank = max(1, player_board_rank - 2)

    slide_ratio = (target_slot - player_board_rank) / target_slot
    if slide_ratio >= 0.4:
        base = 1.05
    elif slide_ratio >= 0.25:
        base = 1.025
    elif slide_ratio >= 0.125:
        base = 1.0125
    else:
        base = 1.00

    # R1 premium-position boost: square base for EDGE/OT/WR, cube for QB.
    if round_1 == 1 and base > 1.0:
        pos_group = POSITION_GROUPS.get(motivating_player.get("position", ""),
                                        motivating_player.get("position", ""))
        if pos_group == "QB":
            base = base ** 3
        elif pos_group in ("OT", "WR", "EDGE"):
            base = base ** 2

    if _due_qb(state, gm, pick) is not None:
        base = max(base, _QB_DUE_M_UP_MULT)

    return base


def _slide_prob(current_slot: int, rank: int | None) -> float:
    """Convert a board-slide ratio into a trade-down probability component.

    Returns a "base" value — the caller (`_trade_down_probability`) applies
    a round-based impact multiplier on top of this (BPA vs. need weights
    differ by round, so the same slide signal matters differently across
    early vs. late rounds).
    """
    effective_rank = rank or current_slot
    ratio = (current_slot - effective_rank) / current_slot
    if ratio >= 0.4:
        return 0.05
    if ratio >= 0.33:
        return 0.10
    if ratio >= 0.25:
        return 0.35
    if ratio >= 0.125:
        return 0.75
    if ratio >= 0.0:
        return 0.90
    return 0.95


def _slide_prob_up(current_slot: int, rank: int | None) -> float:
    """Convert a board-slide ratio into a trade-up probability component.

    Mirror of `_slide_prob`: a player ranked well above the current pick slot
    (large positive ratio) makes a team more willing to trade up. Returns a
    "base" value — the caller (`_trade_up_probability`) applies a round-based
    impact multiplier on top (BPA vs. need weights differ by round).
    """
    effective_rank = rank or current_slot
    ratio = (current_slot - effective_rank) / current_slot
    if ratio >= 0.40:
        return 0.5
    if ratio >= 0.33:
        return 0.33
    if ratio >= 0.25:
        return 0.175
    if ratio >= 0.125:
        return 0.05
    if ratio >= 0.0:
        return 0.005
    return 0.00


def _trade_down_probability(state: dict[str, Any], pick: dict[str, Any]) -> float:
    """Return the probability (0–1) that the on-clock team is willing to trade down.

    Components:
      1. BPA slide via _slide_prob × round-based bpa_impact weight (Round 1:
         0.25, Rounds 2/3: 0.50, Rounds 4-7: 0.75).
      2. Need slide via _slide_prob × round-based need_impact weight (Round 1:
         0.75, Rounds 2/3: 0.50, Rounds 4-7: 0.25). Round 1 is need-driven so
         a need-slide signal dominates; late rounds are BPA-driven.
      3. Hot-zone bonus for attractive slots (pick 33 +15 pp, etc.).
    Sum × GM TradeDown trait multiplier × portfolio multiplier from
    `_portfolio_multiplier_down` × cooldown multiplier (0.10× if this team's
    last on-clock action was a trade, 1.0× otherwise — discourages back-to-
    back trade-downs) × `_round_modifier_down` (R1 0.90×, R2-3 1.10×,
    R4-6 1.15×, R7 1.25×). Clamped to [5%, 95%].
    """
    on_clock_team = pick.get("current_team")
    current_slot = pick.get("draft_slot") or pick.get("overall") or 1
    round_1 = pick.get("round", 1)
    pick_in_round = pick.get("pick_in_round", 1)

    player_map = {p.get("Player_ID"): p for p in state["big_board"]["players"]}
    team_board = state.get("team_boards", {}).get(on_clock_team, [])
    # 1-indexed rank of each player on this team's private board (all players,
    # including drafted, so the rank reflects their pre-draft assessment).
    team_rank = {pid: i + 1 for i, pid in enumerate(team_board)}
    available = [player_map[pid] for pid in team_board
                 if pid in player_map and not player_map[pid].get("drafted")]

    # Round-based impact weights — what matters more in this round, BPA or
    # need? Round 1 picks are need-driven so a need-slide signal dominates;
    # late-round picks are BPA-driven so a BPA-slide signal dominates.
    if round_1 == 1:
        bpa_impact, need_impact = 0.25, 0.75
    elif round_1 in (2, 3):
        bpa_impact, need_impact = 0.40, 0.60
    else:  # rounds 4-7
        bpa_impact, need_impact = 0.50, 0.50

    # Component 1: BPA slide using team's private rank.
    bpa = available[0] if available else None
    bpa_prob = _slide_prob(current_slot, team_rank.get(bpa.get("Player_ID")) if bpa else None) * bpa_impact

    # Component 2: Best eligible need player slide using team's private rank.
    _, (win_min, win_max), _ = _round_bucket(round_1, pick_in_round)
    gm = next((g for g in state["gm_info"] if g.get("TeamName") == on_clock_team), {})
    gm_index = gm.get("TeamIndex")
    needs = (_get_needs(state, on_clock_team, int(gm_index))
             if gm_index is not None else [])
    eligible = {n["position"] for n in needs if win_min < n["weight"] <= win_max}
    best_need = next(
        (p for p in available
         if POSITION_GROUPS.get(p.get("position"), p.get("position")) in eligible),
        None,
    )
    need_prob = _slide_prob(current_slot, team_rank.get(best_need.get("Player_ID")) if best_need else None) * need_impact

    # Hot-zone bonus: certain pick slots are especially attractive trade-down
    # targets, boosting willingness before the GM multiplier is applied.
    if current_slot == 1:
        hot_zone = -0.50
    elif current_slot == 33:
        hot_zone = 0.15
    elif 2 <= current_slot <= 10 or 30 <= current_slot <= 32 or 34 <= current_slot <= 35:
        hot_zone = 0.075
    elif 20 <= current_slot <= 29 or 36 <= current_slot <= 42:
        hot_zone = 0.05
    else:
        hot_zone = 0.025

    # Portfolio multiplier (inverted): pick-rich teams less willing to trade
    # down (already have plenty), pick-poor teams more willing.
    all_picks = state.get("remaining_picks", []) + state.get("future_picks", [])
    current_year_remaining = [p for p in all_picks
                              if p.get("year_offset", 0) == 0
                              and not p.get("selected_player_id")]
    team_remaining_count = sum(1 for p in current_year_remaining
                               if p.get("current_team") == on_clock_team)
    total_remaining = len(current_year_remaining)
    share = (team_remaining_count / total_remaining) if total_remaining > 0 else 0.0
    portfolio_mult = _portfolio_multiplier_down(share)

    # Cooldown: decay willingness based on how many drafts have happened
    # since this team's last trade-down. Counter resets to 0 on every trade
    # and increments per draft. Fully back to baseline after 2 drafts.
    events_since_trade = state.get("events_since_trade_per_team", {}).get(on_clock_team)
    cooldown_mult = _cooldown_for_events_since(events_since_trade)

    qb_need_penalty = 0.0
    if round_1 == 1 and best_need and best_need.get("position") == "QB":
        qb_need_penalty = -0.10

    trait = max(1, min(5, int(gm.get("TradeDown") or 3)))
    gm_multiplier = {1: 0.85, 2: 0.925, 3: 1.0, 4: 1.075, 5: 1.15}[trait]
    round_mod = _round_modifier_down(round_1)
    return max(0.10, min(0.95,
        (bpa_prob + need_prob + hot_zone + qb_need_penalty) * gm_multiplier * portfolio_mult * cooldown_mult * round_mod))


def _distance_multiplier(value_ratio: float) -> float:
    """Dampen trade-up willingness by how close the offering team's highest
    remaining current-year pick is to the target — in VALUE, not slot number.

    value_ratio = team_high_pick_value / target_pick_value. The Jimmy-Johnson
    chart naturally normalizes across rounds (a 15-slot gap in round 1 is a
    much bigger value gap than 15 slots in round 7).
    """
    if value_ratio >= 0.85:
        return 1.00
    if value_ratio >= 0.75:
        return 0.85
    if value_ratio >= 0.65:
        return 0.66
    if value_ratio >= 0.50:
        return 0.5
    if value_ratio >= 0.25:
        return 0.25
    return 0.125


def _portfolio_multiplier(share: float) -> float:
    """Scale trade-up willingness by the team's current-year pick-portfolio share.

    share = team's remaining current-year picks / total remaining current-year
    picks across the league. League average is ~3.1% (1/32). Above average →
    pick-rich, more willing; below average → pick-poor, less willing.
    """
    if share >= 0.060:
        return 1.5
    if share >= 0.050:
        return 1.25
    if share >= 0.045:
        return 1.125
    if share >= 0.040:
        return 1.00
    if share >= 0.035:
        return 0.875
    if share >= 0.025:
        return 0.75
    if share >= 0.020:
        return 0.50
    return 0.25


def _round_modifier_up(round_1: int) -> float:
    """Round-based multiplier for trade-UP willingness. Late rounds get a
    bigger boost since late-round picks change hands more freely.
    """
    if round_1 == 1:
        return 1.20
    if round_1 == 2:
        return 0.55
    if round_1 == 3:
        return 0.40
    if round_1 == 4:
        return 0.30
    if round_1 == 5:
        return 0.25
    if round_1 == 6:
        return 0.25
    return 0.175  # round 7+


def _round_modifier_down(round_1: int) -> float:
    """Round-based multiplier for trade-DOWN willingness. Dampens round 1
    (teams hold their R1 picks tightly) and boosts late rounds significantly.
    """
    if round_1 == 1:
        return 0.80
    if round_1 == 2:
        return 1.40
    if round_1 == 3:
        return 1.85
    if round_1 == 4:
        return 1.65
    if round_1 == 5:
        return 2.15
    if round_1 == 6:
        return 3.05
    return 10.0  # round 7


def _cooldown_for_events_since(n: int | None) -> float:
    """Trade-down willingness cooldown based on drafts since last trade.

    n is None when the team has never traded down — full willingness.
    Otherwise n counts drafts since the most recent trade-down: 0 means
    "just traded, no drafts since," and willingness recovers as the team
    drafts players. Fully restored at n >= 2.
    """
    if n is None:
        return 1.0
    if n == 0:
        return 0.25
    if n == 1:
        return 0.75
    return 1.0  # n >= 2


def _portfolio_multiplier_down(share: float) -> float:
    """Top-to-bottom flip of _portfolio_multiplier for trade-DOWN willingness.

    Pick-rich teams (high share) are LESS willing to trade down — they
    already have plenty of capital. Pick-poor teams (low share) are MORE
    willing — they want to acquire more picks.
    """
    if share >= 0.06:
        return 0.10
    if share >= 0.05:
        return 0.25
    if share >= 0.045:
        return 0.33
    if share >= 0.040:
        return 0.50
    if share >= 0.035:
        return 0.75
    if share >= 0.030:
        return 0.875
    if share >= 0.025:
        return 1.0
    if share >= 0.020:
        return 1.125
    if share >= 0.015:
        return 1.25
    return 1.5


def _trade_up_probability(state: dict[str, Any], gm: dict[str, Any], target_pick: dict[str, Any],
                          motivation_player_id: str | None = None,
                          relax_non_premium: bool = False) -> float:
    """Return the probability (0–1) that a team is willing to trade up to target_pick.

    Five components combined multiplicatively:
      1. (bpa_prob + need_prob): each scored by `_slide_prob_up` × a round-based
         impact weight (Round 1: bpa 0.25 / need 0.75; Rounds 2-3: 0.50 each;
         Rounds 4-7: bpa 0.75 / need 0.25). Round 1 trades chase needs; late-
         round trades chase BPA.
      2. GM TradeUp trait multiplier (0.75–1.25x).
      3. Distance multiplier from _distance_multiplier — dampens willingness
         when the team's highest remaining current-year pick is far (in value)
         from the target. Caps at 1.0 (no boost).
      4. Portfolio multiplier from _portfolio_multiplier — scales by the team's
         share of remaining current-year picks across the league. Pick-rich
         teams (>5%) get up to 1.25x; pick-poor teams (<1.5%) drop to 0.50x.
      5. Round modifier from `_round_modifier_up`: R1-2 1.00×, R3-5 1.10×,
         R6-7 1.15×. Boosts late-round trade-ups.
      6. R1 non-premium position dampener (BPA-based): picks 1-5 → 0.0 hard
         block; picks 6-10 → 0.10×; picks 11-20 → 0.50×; picks 21-32 → 0.75×.
         Premium positions (QB/WR/OT/EDGE/CB) are exempt (1.0×).
      7. Multi-first boost: a team holding 2+ current-year R1 picks after the
         target gets `_MULTI_FIRST_WILLINGNESS_MULT`, and part of its second
         first's value counts toward the distance multiplier (component 3).
    Final result clamped to [0.1%, 50%] — trade-up willingness is the rarer event.
    When a QB is due (`_due_qb`) the result is at least `_QB_DUE_TRADE_UP_FLOOR`
    × the distance multiplier, even where the non-premium dampener would block.

    motivation_player_id: when set (Force QB Trade path), bypasses BPA/need
    lookups and uses this specific player for both slide components. The non-
    premium dampener still runs but QB is a premium position so it never fires.
    Existing callers pass nothing and hit the default None path unchanged.

    relax_non_premium: when True (Force Trade path only) the dampener changes
    in two ways, **at picks 1-5 only**:
      1. The hard 0.0 block becomes ``_FORCE_TRADE_TOP5_NON_PREMIUM_FACTOR``.
      2. The BPA and need checks switch from AND to **OR** — a premium
         motivator on either side escapes the dampener entirely, and teams
         with nothing premium to chase are penalized once, not twice.
    Picks 6-32 keep the original independent AND-semantics even on the force
    path. Auto-sim trades and Force QB Trade leave it False throughout.
    """
    offering_team = gm.get("TeamName")
    target_slot = target_pick.get("draft_slot") or target_pick.get("overall") or 1
    round_1 = target_pick.get("round", 1)
    pick_in_round = target_pick.get("pick_in_round", 1)

    player_map = {p.get("Player_ID"): p for p in state["big_board"]["players"]}
    team_board = state.get("team_boards", {}).get(offering_team, [])
    team_rank = {pid: i + 1 for i, pid in enumerate(team_board)}
    available = [player_map[pid] for pid in team_board
                 if pid in player_map and not player_map[pid].get("drafted")]

    # Round-based impact weights — same logic as _trade_down_probability.
    # Round 1 is need-driven; rounds 4-7 are BPA-driven. Trade-up willingness
    # responds more strongly to whichever signal matches the round's flavor.
    if round_1 == 1:
        bpa_impact, need_impact = 0.34, 0.66
    elif round_1 in (2, 3):
        bpa_impact, need_impact = 0.40, 0.60
    else:  # rounds 4-7
        bpa_impact, need_impact = 0.50, 0.50

    # NeedvsBPA trait shifts the weights: trait 5 adds 0.20 to need_impact
    # (and subtracts from bpa_impact); trait 1 does the reverse. 0.10 per
    # step from the midpoint (trait 3 = no shift).
    trait_shift = (int(gm.get("NeedvsBPA", 3)) - 3) * 0.10
    need_impact += trait_shift
    bpa_impact -= trait_shift

    # Component 1: BPA slide using team's private rank vs target slot.
    # When motivation_player_id is set (Force QB path), use that player directly.
    if motivation_player_id is not None:
        bpa = player_map.get(motivation_player_id)
    else:
        bpa = available[0] if available else None
    bpa_prob = _slide_prob_up(target_slot, team_rank.get(bpa.get("Player_ID")) if bpa else None) * bpa_impact

    # R1 non-premium dampener: two independent multipliers, one for BPA and
    # one for top eligible need. Each uses the same scale (hard block top 5,
    # graduated suppression 6-32) and both are multiplied into the final result.
    # Exception: Force Trade at picks 1-5 switches to OR-semantics — see below.
    def _non_prem_factor() -> float:
        if pick_in_round <= 5:
            # Force Trade relaxes the hard block to a steep multiplier so a
            # top-5 pick can be shopped when the league's boards are topped by
            # non-premium positions. Every other caller keeps the hard 0.0.
            return (_FORCE_TRADE_TOP5_NON_PREMIUM_FACTOR
                    if relax_non_premium else 0.0)
        elif pick_in_round <= 10:
            return 0.10
        elif pick_in_round <= 20:
            return 0.50
        return 0.75

    qb_is_due = _due_qb(state, gm, target_pick) is not None

    non_prem_mult = 1.0
    if round_1 == 1 and bpa:
        bpa_grp = POSITION_GROUPS.get(bpa.get("position", ""), bpa.get("position", ""))
        bpa_premium = bpa_grp in _FUTURE_PICK_GATE_BONUS
        # Resolve the team's top eligible need player. Force QB path uses the
        # motivation player directly (QB → premium → dampener never fires).
        if motivation_player_id is not None:
            top_need = player_map.get(motivation_player_id)
        else:
            _, (win_min, win_max), _ = _round_bucket(round_1, pick_in_round)
            gm_idx = gm.get("TeamIndex")
            _needs = _get_needs(state, offering_team, int(gm_idx)) if gm_idx is not None else []
            _eligible = {n["position"] for n in _needs if win_min < n["weight"] <= win_max}
            top_need = next(
                (p for p in available
                 if POSITION_GROUPS.get(p.get("position"), p.get("position")) in _eligible),
                None,
            )
        need_grp = (POSITION_GROUPS.get(top_need.get("position", ""), top_need.get("position", ""))
                    if top_need else None)
        need_premium = top_need is not None and need_grp in _FUTURE_PICK_GATE_BONUS

        if relax_non_premium and pick_in_round <= 5:
            # Force Trade, picks 1-5 only: OR-semantics. A premium motivator on
            # EITHER side is enough to escape the dampener entirely, so a team
            # chasing a premium NEED isn't vetoed just because their board
            # happens to be topped by a non-premium BPA (common this early).
            # Only teams with nothing premium to chase are penalized, and then
            # once rather than twice.
            if not bpa_premium and not need_premium:
                non_prem_mult *= _non_prem_factor()
        else:
            # Everywhere else: the original two independent multipliers, one
            # for BPA and one for top eligible need, both applied.
            if not bpa_premium:
                factor = _non_prem_factor()
                if factor == 0.0 and not qb_is_due:
                    return 0.0
                non_prem_mult *= factor
            if top_need is not None and not need_premium:
                factor = _non_prem_factor()
                if factor == 0.0 and not qb_is_due:
                    return 0.0
                non_prem_mult *= factor

    # Component 2: Best eligible need player slide using target pick's round window.
    # Force QB path: use the motivation player directly for the need component too.
    if motivation_player_id is not None:
        best_need = player_map.get(motivation_player_id)
    else:
        _, (win_min, win_max), _ = _round_bucket(round_1, pick_in_round)
        gm_index = gm.get("TeamIndex")
        needs = (_get_needs(state, offering_team, int(gm_index))
                 if gm_index is not None else [])
        eligible = {n["position"] for n in needs if win_min < n["weight"] <= win_max}
        best_need = next(
            (p for p in available
             if POSITION_GROUPS.get(p.get("position"), p.get("position")) in eligible),
            None,
        )
    need_prob = _slide_prob_up(target_slot, team_rank.get(best_need.get("Player_ID")) if best_need else None) * need_impact

    # Distance multiplier: value ratio of team's highest remaining current-year
    # pick (after target) vs the target pick itself. No eligible picks → far.
    target_overall = target_pick.get("overall", 0)
    all_picks = state.get("remaining_picks", []) + state.get("future_picks", [])
    team_eligible_current = [
        p for p in all_picks
        if p.get("current_team") == offering_team
        and not p.get("selected_player_id")
        and p.get("year_offset", 0) == 0
        and p.get("overall", 0) > target_overall
    ]
    first_vals = sorted(
        (pick_value(p, state["pick_values"])
         for p in team_eligible_current if p.get("round") == 1),
        reverse=True,
    )
    has_multi_first = len(first_vals) >= 2
    multi_first_mult = _MULTI_FIRST_WILLINGNESS_MULT if has_multi_first else 1.0
    target_val = pick_value(target_pick, state["pick_values"])
    if team_eligible_current and target_val > 0:
        reach_val = max(pick_value(p, state["pick_values"]) for p in team_eligible_current)
        # Two firsts can be packaged, so credit part of the second one's value.
        if has_multi_first:
            reach_val += first_vals[1] * _MULTI_FIRST_SECOND_WEIGHT
        value_ratio = reach_val / target_val
    else:
        value_ratio = 0.0
    distance_mult = _distance_multiplier(value_ratio)

    # Portfolio multiplier: team's share of remaining current-year picks across
    # the league. Pick-rich teams are more willing to spend assets to trade up.
    current_year_remaining = [p for p in all_picks
                              if p.get("year_offset", 0) == 0
                              and not p.get("selected_player_id")]
    team_remaining_count = sum(1 for p in current_year_remaining
                               if p.get("current_team") == offering_team)
    total_remaining = len(current_year_remaining)
    share = (team_remaining_count / total_remaining) if total_remaining > 0 else 0.0
    portfolio_mult = _portfolio_multiplier(share)

    qb_need_boost = 0.0
    if round_1 == 1 and best_need and best_need.get("position") == "QB":
        qb_need_boost = 0.10

    trait = max(1, min(5, int(gm.get("TradeUp") or 3)))
    gm_multiplier = {1: 0.85, 2: 0.925, 3: 1.0, 4: 1.075, 5: 1.15}[trait]
    round_mod = _round_modifier_up(round_1)
    qb_due_floor = _QB_DUE_TRADE_UP_FLOOR * distance_mult if qb_is_due else 0.0
    return max(0.001, qb_due_floor, min(0.50,
        (bpa_prob + need_prob + qb_need_boost) * gm_multiplier * distance_mult * portfolio_mult
        * round_mod * non_prem_mult * multi_first_mult))


def willing_to_trade_down(state: dict[str, Any], pick: dict[str, Any]) -> bool:
    """Roll to decide if the on-clock team considers trading down."""
    return random.random() <= _trade_down_probability(state, pick)


def pick_value(pick: dict[str, Any], pick_value_table: dict[str, Any]) -> float:
    """Return the Jimmy-Johnson-style value of a single pick.

    Accepts both raw DraftPicks.xlsx dicts (keys ``PickNumber``, ``YearOffset``)
    and the internal ``_pick_to_dict`` format (keys ``draft_slot``, ``year_offset``).
    Future-year picks use the ``Future`` sheet.

    Hot path: trade-offer enumeration looks up hundreds of picks per pick
    cycle. Uses the pre-built ``by_pick`` dict from ``load_draft_pick_value``
    when available so each call is O(1); falls back to the linear scan if a
    caller hands in a hand-rolled table without the lookup.
    """
    overall = pick.get("draft_slot") or pick.get("PickNumber") or pick.get("overall")
    if overall is None:
        return 0.0
    raw_offset = pick.get("YearOffset")
    year_offset = raw_offset if raw_offset is not None else (pick.get("year_offset") or 0)
    by_pick = pick_value_table.get("by_pick") if isinstance(pick_value_table, dict) else None
    if by_pick is not None:
        return by_pick.get((int(overall), int(year_offset) or 0), 0.0)
    sheet = pick_value_table["current"] if not year_offset else pick_value_table["future"]
    target = int(overall) - 1  # DraftPickValue.xlsx Pick column is 0-indexed
    for row in sheet:
        if row.get("Pick") == target:
            return float(row.get("Value") or 0)
    return 0.0


# Per-team complexity tiers — (max_offered, max_return). Smaller-package
# trades are tried first; if no valid combo exists at the rolled tier, the
# search escalates to the next tier. Biases the league toward 1-for-2 and
# 2-for-2 deals over 3-for-2 / 3-for-3 monstrosities.
_COMPLEXITY_TIERS: list[tuple[int, int]] = [(2, 1), (3, 1), (3, 2)]
_COMPLEXITY_TIER_CUMULATIVE: list[float] = [0.80, 0.90, 1.00]


def _roll_complexity_tier() -> int:
    """Return the starting tier index (0/1/2) for this team's offer."""
    r = random.random()
    for i, cum in enumerate(_COMPLEXITY_TIER_CUMULATIVE):
        if r < cum:
            return i
    return len(_COMPLEXITY_TIERS) - 1


# Selection mode weights — how the trade-up team picks one combo from all
# valid (offered, return) pairs. Mix of "cheap" / "generous" / "random"
# behaviors so different teams produce visibly different offers.
_SELECTION_MODE_WEIGHTS: list[tuple[str, float]] = [
    ("min_cost",    0.20),   # smallest offered_val − return_val
    ("min_ratio",   0.20),   # smallest offered_val / (target_val + return_val)
    ("max_cost",    0.075),  # largest offered_val − return_val (most generous outlay)
    ("max_ratio",   0.125),  # largest ratio (most generous per-unit)
    ("min_value",   0.30),   # smallest offered_val + return_val (small package)
    ("random_deal", 0.10),   # uniform random among valid combos
]


def _roll_selection_mode() -> str:
    """Return one of min_cost / min_ratio / max_cost / max_ratio / min_value /
    random_deal according to ``_SELECTION_MODE_WEIGHTS``."""
    r = random.random()
    cumulative = 0.0
    for mode, weight in _SELECTION_MODE_WEIGHTS:
        cumulative += weight
        if r < cumulative:
            return mode
    return _SELECTION_MODE_WEIGHTS[-1][0]


def _select_combo(combos: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    """Pick one combo from the valid pool based on ``mode``.

    All deterministic modes tiebreak on fewer total picks; ``random_deal``
    skips the tiebreak entirely.
    """
    def picks(c: dict[str, Any]) -> int:
        return len(c["offered"]) + len(c["ret"])

    if mode == "random_deal":
        return random.choice(combos)
    if mode == "min_cost":
        return min(combos, key=lambda c: (c["offered_val"] - c["return_val"], picks(c)))
    if mode == "min_ratio":
        return min(combos, key=lambda c: (c["ratio"], picks(c)))
    if mode == "max_cost":
        return max(combos, key=lambda c: (c["offered_val"] - c["return_val"], -picks(c)))
    if mode == "max_ratio":
        return max(combos, key=lambda c: (c["ratio"], -picks(c)))
    if mode == "min_value":
        return min(combos, key=lambda c: (c["offered_val"] + c["return_val"], picks(c)))
    return combos[0]  # fallback


# Selection mode weights for the trade-DOWN side — how the on-clock CPU team
# picks which offer to accept. Different "personalities" produce visibly
# different acceptance patterns across the league.
_DOWN_SELECTION_MODE_WEIGHTS: list[tuple[str, float]] = [
    ("max_ratio",      0.40),   # highest offered/(target+return)
    ("max_value",      0.40),   # highest net value (offered − return)
    ("nearest_pick",   0.10),   # offer whose closest current-year pick is nearest the target
    ("furthest_pick",  0.10),   # offer whose closest current-year pick is furthest from target
]


def _roll_down_selection_mode() -> str:
    """Roll one of max_ratio / max_value / nearest_pick / furthest_pick."""
    r = random.random()
    cumulative = 0.0
    for mode, weight in _DOWN_SELECTION_MODE_WEIGHTS:
        cumulative += weight
        if r < cumulative:
            return mode
    return _DOWN_SELECTION_MODE_WEIGHTS[-1][0]


def select_trade_down_offer(offers: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick which offer the trade-down team accepts based on a rolled mode.

    Called by `DraftSession._best_qualifying_cpu_offer` to add personality
    to the on-clock team's acceptance behavior. The offers list itself is
    already pre-filtered to satisfy the ratio window; this just chooses
    among them by a randomly-rolled criterion (40/40/10/10 split).
    """
    if not offers:
        return None

    def ratio(o: dict[str, Any]) -> float:
        denom = o["target_value"] + o["return_value"]
        return (o["offer_value"] / denom) if denom > 0 else 0.0

    def net_value(o: dict[str, Any]) -> float:
        return o["offer_value"] - o["return_value"]

    def offered_distance(o: dict[str, Any]) -> float | None:
        """Distance (overall) from the on-clock pick to the closest current-
        year pick in the offered package. None if no current-year picks."""
        target_overall = o["target_pick"]["overall"]
        current_picks = [p["overall"] for p in o["offered_picks"]
                         if p.get("year_offset", 0) == 0]
        if not current_picks:
            return None
        return min(current_picks) - target_overall

    mode = _roll_down_selection_mode()
    if mode == "max_ratio":
        return max(offers, key=ratio)
    if mode == "max_value":
        return max(offers, key=net_value)
    if mode == "nearest_pick":
        valid = [o for o in offers if offered_distance(o) is not None]
        return min(valid, key=offered_distance) if valid else offers[0]
    if mode == "furthest_pick":
        valid = [o for o in offers if offered_distance(o) is not None]
        return max(valid, key=offered_distance) if valid else offers[0]
    return offers[0]  # fallback


def _best_offer_for_team(value_of: dict[int, float], anchors: list[dict[str, Any]],
                         team_picks: list[dict[str, Any]],
                         down_team_picks: list[dict[str, Any]],
                         m_up: float, m_down: float,
                         target_val: float) -> dict[str, Any] | None:
    """Find the trade-up team's chosen (offered, return) combo.

    Two layered rolls:
      1. Complexity tier (`_roll_complexity_tier`): caps max offered/return
         picks. Escalates to the next tier if no valid combo exists at the
         rolled tier (see `_COMPLEXITY_TIERS`).
      2. Selection mode (`_roll_selection_mode`): one of six modes
         (min_cost / min_ratio / max_cost / max_ratio / min_value /
         random_deal) — chosen once per offer, applied to the full pool
         of valid combos at the resolved tier.

    ``anchors`` is the list of mandatory-anchor picks (one or two): always
    includes the highest-value current-year pick; may also include the
    highest-value future-year pick (when the future-pick gate passed AND
    that pick's value is below `1.1 * target_val`).

    Subject to:
      - 1 ≤ |offered| ≤ 3, 0 ≤ |return| ≤ 2
      - net pick count for trade-down in [0, 2]
      - m_down ≤ offered_val / (target_val + return_val) ≤ m_up
      - each side capped at _MAX_FUTURE_PICKS_PER_SIDE future picks
      - no 1-for-1 same-year swaps

    Returns dict with offered_picks/return_picks/offer_value/return_value or
    None if no valid combination exists at any tier.
    """
    selection_mode = _roll_selection_mode()
    tier_start = _roll_complexity_tier()

    # Pre-compute the team's "next 3" eligible current-year picks (earliest
    # by overall). Any offer consisting of exactly these three is rejected
    # below — sending your next 3 actual upcoming picks for one current pick
    # is unrealistically aggressive.
    team_current_sorted = sorted(
        (p for p in team_picks if p.get("year_offset", 0) == 0),
        key=lambda p: p.get("overall", 0),
    )
    next_three_ids = {id(p) for p in team_current_sorted[:3]} if len(team_current_sorted) >= 3 else set()

    for tier_idx in range(tier_start, len(_COMPLEXITY_TIERS)):
        max_offered, max_return = _COMPLEXITY_TIERS[tier_idx]

        # Enumerate offered packages within tier cap; anchor mandatory.
        offered_candidates: list[list[dict[str, Any]]] = []
        for anchor in anchors:
            others = [p for p in team_picks if p is not anchor]
            for k in range(0, max_offered):
                for combo in itertools.combinations(others, k):
                    pkg = [anchor] + list(combo)
                    if sum(1 for p in pkg if p.get("year_offset", 0) > 0) > _MAX_FUTURE_PICKS_PER_SIDE:
                        continue
                    # Reject offers that consist of the team's next 3 current-
                    # year picks — too aggressive to surrender all near-term
                    # selections for one trade up.
                    if (len(pkg) == 3 and next_three_ids
                            and all(id(p) in next_three_ids for p in pkg)):
                        continue
                    offered_candidates.append(pkg)

        valid_combos: list[dict[str, Any]] = []
        for offered in offered_candidates:
            offered_val = sum(value_of[id(p)] for p in offered)
            n_offered = len(offered)

            for n_return in range(0, max_return + 1):
                net_pick_count = n_offered - 1 - n_return
                if net_pick_count < 0 or net_pick_count > 2:
                    continue
                return_combos: list[tuple[dict[str, Any], ...]] = (
                    [()] if n_return == 0
                    else list(itertools.combinations(down_team_picks, n_return))
                )
                for ret in return_combos:
                    if sum(1 for p in ret if p.get("year_offset", 0) > 0) > _MAX_FUTURE_PICKS_PER_SIDE:
                        continue
                    # Reject combos where the trade-down return includes a
                    # future pick but the trade-up offer doesn't — future
                    # picks must flow from the trade-up side first.
                    if (any(p.get("year_offset", 0) > 0 for p in ret)
                            and not any(p.get("year_offset", 0) > 0 for p in offered)):
                        continue
                    # Reject 1-for-1 same-year swaps: meaningless when pick
                    # values are near-equal (common late in the draft).
                    if (n_offered == 1 and n_return == 0
                            and offered[0].get("year_offset", 0) == 0):
                        continue
                    return_val = sum(value_of[id(p)] for p in ret)
                    denom = target_val + return_val
                    if denom <= 0:
                        continue
                    ratio = offered_val / denom
                    if ratio < m_down or ratio > m_up:
                        continue
                    valid_combos.append({
                        "offered": list(offered),
                        "ret": list(ret),
                        "offered_val": offered_val,
                        "return_val": return_val,
                        "ratio": ratio,
                    })

        if valid_combos:
            chosen = _select_combo(valid_combos, selection_mode)
            return {
                "offered_picks": chosen["offered"],
                "return_picks": chosen["ret"],
                "offer_value": chosen["offered_val"],
                "return_value": chosen["return_val"],
            }

    return None  # no valid combo even at the most permissive tier


def generate_trade_offers_for_pick(state: dict[str, Any], pick: dict[str, Any],
                                   m_down: float,
                                   motivation_overrides: dict[str, str] | None = None,
                                   relax_non_premium: bool = False) -> list[dict[str, Any]]:
    """Return CPU trade-up offers for the given pick, ranked by ratio.

    Caller is responsible for the willingness roll AND for rolling ``m_down``
    once per pick; that result is cached on the session so CPU + user paths
    share it.

    Flow:
    1. Roll the trade-down team's future-pick gate (caps their return-pick
       pool at 0 or 1 future picks).
    2. For each other team that passes their trade-up willingness roll AND
       whose rolled M_up ≥ m_down, build a valid (offered, return) combo
       (50/50 between min-cost and min-ratio selection) subject to:
         - 1 ≤ |offered| ≤ 3 and 0 ≤ |return| ≤ 2
         - net pick count for trade-down team in [0, 2]
         - m_down ≤ offered_val / (target_val + return_val) ≤ M_up
         - offered package anchored on the team's highest-value current-year
           pick OR (if their future-pick gate passed) their highest-value
           future pick worth less than the target
         - each side respects _MAX_FUTURE_PICKS_PER_SIDE + future-pick gate
    3. Return offers sorted by ratio offered/(target+return) descending; tie-
       break on fewer total picks. The trade-down team picks the most
       efficient offer across teams (highest value-per-unit-sent).

    ``relax_non_premium`` is forwarded to `_trade_up_probability`; only the
    Force Trade path sets it (see `generate_force_trade_offer`).
    """
    if not pick:
        return []

    on_clock_team = pick.get("current_team")
    user_team = state.get("user_team")
    is_user_pick = on_clock_team == user_team
    round_1 = pick.get("round", 1)

    target_val = pick_value(pick, state["pick_values"])
    if target_val <= 0:
        return []

    target_overall = pick.get("overall", 0)
    all_picks = state.get("remaining_picks", []) + state.get("future_picks", [])

    # Precompute pick values keyed by id() (stable within this call only).
    value_of = {id(p): pick_value(p, state["pick_values"]) for p in all_picks}

    def _is_eligible(p: dict[str, Any]) -> bool:
        return (p.get("year_offset", 0) > 0
                or p.get("overall", 0) > target_overall)

    # Trade-down team's full return-pick pool (future filtering happens per
    # team inside the loop so each AI independently rolls whether they're
    # allowed to request a future pick back — matches the offered-side gate).
    down_team_picks_all = [p for p in all_picks
                           if p.get("current_team") == on_clock_team and _is_eligible(p)]

    offers: list[dict[str, Any]] = []
    for gm in state["gm_info"]:
        team = gm.get("TeamName")
        if not team or team == on_clock_team or team == user_team:
            continue
        # When motivation_overrides is set (Force QB path), only teams in the
        # dict are eligible; teams outside it had no qualifying QB need.
        if motivation_overrides is not None and team not in motivation_overrides:
            continue
        mo_id = motivation_overrides.get(team) if motivation_overrides else None
        if random.random() > _trade_up_probability(
                state, gm, pick, motivation_player_id=mo_id,
                relax_non_premium=relax_non_premium):
            continue

        m_up = _roll_trade_threshold(round_1, is_trade_up=True, pick_in_round=pick.get("pick_in_round", 1))
        m_up *= _covet_multiplier(state, gm, pick, motivation_player_id=mo_id)
        # Force QB path: flat bonus so QB-needy teams offer closer to what
        # organic QB trades produce (where covet naturally fires at high slide).
        if motivation_overrides is not None:
            m_up += 0.05
        # When the user is on clock, derive a per-team floor from this AI's
        # m_up so the window stays at least _USER_TRADE_DOWN_FLOOR_OFFSET wide,
        # AND clamp the floor up to _USER_TRADE_DOWN_HARD_FLOOR to block
        # truly lowball offers from reaching the user.
        if is_user_pick:
            effective_m_down = max(_USER_TRADE_DOWN_HARD_FLOOR,
                                   m_up - _USER_TRADE_DOWN_FLOOR_OFFSET)
        else:
            effective_m_down = m_down
        if m_up < effective_m_down:
            continue

        team_picks = [p for p in all_picks
                      if p.get("current_team") == team and _is_eligible(p)]
        # Position-aware gate for future R1/R2. Bonus applies only when the
        # top board player is a premium position (QB/WR/OT/EDGE/CB) AND that
        # position is also an eligible need in the target round's window.
        _pm = {p.get("Player_ID"): p for p in state["big_board"]["players"]}
        _board = state.get("team_boards", {}).get(team, [])
        _avail = [_pm[pid] for pid in _board if pid in _pm and not _pm[pid].get("drafted")]
        _bpa_grp = POSITION_GROUPS.get(
            (_avail[0].get("position", "") if _avail else ""), "") or (
            _avail[0].get("position", "") if _avail else "")
        _, (win_min, win_max), _ = _round_bucket(round_1, pick.get("pick_in_round", 1))
        _gm_idx = gm.get("TeamIndex")
        _needs = _get_needs(state, team, int(_gm_idx)) if _gm_idx is not None else []
        _eligible = {n["position"] for n in _needs if win_min < n["weight"] <= win_max}
        _bonus = (_FUTURE_PICK_GATE_BONUS.get(_bpa_grp, 0.0)
                  if _bpa_grp in _eligible else 0.0)
        # Force QB path: floor the bonus since the team is chasing a QB.
        if mo_id is not None:
            _bonus = max(_bonus, _FORCE_QB_FUTURE_GATE_BONUS)
        if random.random() > _FUTURE_PICK_GATE_UP_PREMIUM + _bonus:
            team_picks = [p for p in team_picks
                          if not (p.get("year_offset", 0) > 0 and p.get("round", 99) <= 2)]
        if random.random() > _FUTURE_PICK_GATE_UP_LATE:
            team_picks = [p for p in team_picks
                          if not (p.get("year_offset", 0) > 0 and p.get("round", 99) >= 3)]

        # Future-pick round floor: when the trade-up team is offering a future
        # pick, that pick's round must be no earlier than (target_round - 1),
        # with a special case for round-2 targets (floor is round 2, not 1).
        # Round 1 targets have no floor (1 is already the earliest round).
        min_future_round = 1 if round_1 == 1 else max(2, round_1 - 1)
        team_picks = [p for p in team_picks
                      if p.get("year_offset", 0) == 0
                      or p.get("round", 1) >= min_future_round]

        # Independent gate: does this AI get to ask for a future return pick?
        # Future R1/R2 are never included in a trade-down return package.
        # Future R3+ only allowed if the trade-up team is also including a
        # future R3+ pick in their offer (reciprocal future-pick requirement).
        down_team_picks = down_team_picks_all
        down_team_picks = [p for p in down_team_picks
                           if not (p.get("year_offset", 0) > 0 and p.get("round", 99) <= 2)]
        up_team_has_future_late = any(
            p.get("year_offset", 0) > 0 and p.get("round", 99) >= 3
            for p in team_picks
        )
        if not up_team_has_future_late or random.random() > _FUTURE_PICK_GATE_DOWN:
            down_team_picks = [p for p in down_team_picks if p.get("year_offset", 0) == 0]

        current_year_picks = [p for p in team_picks if p.get("year_offset", 0) == 0]
        if not current_year_picks:
            continue
        p_high = max(current_year_picks, key=lambda p: value_of[id(p)])
        anchors = [p_high]

        # If the team's future-pick gate passed (future picks remain in
        # team_picks), they MAY anchor on their highest-value future pick
        # instead of P_high — allowing up to 1.15× the target's value (a
        # slight overshoot is OK since the trade-down team can send back
        # a small balancing pick). Much larger F_high values would require
        # impossibly large return packages, so they're filtered here.
        future_picks_eligible = [p for p in team_picks
                                 if p.get("year_offset", 0) > 0
                                 and value_of[id(p)] < 1.15 * target_val]
        if future_picks_eligible and round_1 != 1:
            f_high = max(future_picks_eligible, key=lambda p: value_of[id(p)])
            anchors.append(f_high)

        best = _best_offer_for_team(
            value_of, anchors, team_picks, down_team_picks,
            m_up, effective_m_down, target_val,
        )
        if best is None:
            continue

        offers.append({
            "from_team": team,
            "to_team": on_clock_team,
            "target_pick": pick,
            "offered_picks": best["offered_picks"],
            "return_picks": best["return_picks"],
            "offer_value": round(best["offer_value"], 1),
            "return_value": round(best["return_value"], 1),
            "target_value": round(target_val, 1),
            "m_up": round(m_up, 3),
            "m_down": round(effective_m_down, 3),
        })

    def _sort_key(o: dict[str, Any]) -> tuple[float, int]:
        # Ratio = value-received / value-sent, the same ratio used by the
        # m_down/m_up filter. Sorting by ratio (descending) rewards efficient
        # trades — a 1.10x deal beats a 1.05x deal even if the absolute net
        # of the 1.05x package is larger. Tiebreak: fewer total picks.
        denom = o["target_value"] + o["return_value"]
        ratio = (o["offer_value"] / denom) if denom > 0 else 0.0
        return (-ratio, len(o["offered_picks"]) + len(o["return_picks"]))

    offers.sort(key=_sort_key)
    return offers


def generate_qb_only_trade_offers(state: dict[str, Any], pick: dict[str, Any],
                                  m_down: float) -> list[dict[str, Any]]:
    """Second chance to trade down in round 1, open only to QB-needy teams.

    Called after the on-clock CPU team's normal willingness roll says no. When
    a QB is due and the on-clock team doesn't need one, rolls
    ``_QB_ONLY_TRADE_DOWN_CHANCE`` and returns the offers from teams he's due
    for. Each offer carries ``qb_player_id``: the buyer must draft that QB.
    """
    due = {g["TeamName"]: qb for g in state["gm_info"]
           if g.get("TeamName") and (qb := _due_qb(state, g, pick)) is not None}
    if not due or pick.get("current_team") in due:
        return []
    chance = next((c for max_pick, c in _QB_ONLY_TRADE_DOWN_CHANCE
                   if pick.get("pick_in_round", 1) <= max_pick), 0.0)
    if random.random() >= chance:
        return []
    return [{**o, "qb_player_id": due[o["from_team"]]["Player_ID"]}
            for o in generate_trade_offers_for_pick(state, pick, m_down)
            if o["from_team"] in due]


def attempt_user_trade_up(state: dict[str, Any], target_pick: dict[str, Any],
                          offered_picks: list[dict[str, Any]]) -> dict[str, Any]:
    """Evaluate the value of the user's trade-up offer.

    Returns offer_value and target_value so the caller (draft_state) can
    compare against competing CPU offers and the threshold.  Acceptance
    is decided in ``DraftSession.submit_user_trade_up``, not here.
    """
    offer_val = sum(pick_value(p, state["pick_values"]) for p in offered_picks)
    target_val = pick_value(target_pick, state["pick_values"])
    return {
        "offer_value": round(offer_val, 1),
        "target_value": round(target_val, 1),
    }


def attempt_user_trade_down(state: dict[str, Any], m_down: float) -> list[dict[str, Any]]:
    """Return AI-generated trade-up offers targeted at the user's current pick.

    Caller must pass the cached ``m_down`` roll for the current pick.
    """
    current = state.get("current_pick")
    if not current:
        return []
    return generate_trade_offers_for_pick(state, current, m_down)


def generate_force_qb_offers(
    state: dict[str, Any],
    pick: dict[str, Any],
    max_attempts: int = 15,
) -> dict[str, Any]:
    """Find a trade-up offer from a QB-needy CPU team for the given pick.

    Filters eligible teams to those whose QB need TrueWeight exceeds the
    current round's need_window_min. Each eligible team's top undrafted QB
    (by their private team board) is used as the motivation player for both
    the BPA and need slide components — overriding the normal BPA/need lookup.

    m_down is rolled once and held fixed across all retry attempts; trade-up
    willingness is re-rolled each attempt so teams that declined earlier may
    accept later.

    Returns one of:
      {"result": "no_eligible_teams"}
      {"result": "no_deal", "attempts": N}
      {"result": "offer", "offer": {...}, "player": {...}, "attempts": N,
       "eligible_teams": [...]}
    """
    if not pick:
        return {"result": "no_eligible_teams"}

    round_1 = pick.get("round", 1)
    pick_in_round = pick.get("pick_in_round", 1)
    on_clock_team = pick.get("current_team")
    user_team = state.get("user_team")

    _, (need_window_min, _), _ = _round_bucket(round_1, pick_in_round)

    player_map = {p.get("Player_ID"): p for p in state["big_board"]["players"]}

    motivation_overrides: dict[str, str] = {}
    for gm in state["gm_info"]:
        team = gm.get("TeamName")
        if not team or team == on_clock_team or team == user_team:
            continue
        gm_idx = gm.get("TeamIndex")
        if gm_idx is None:
            continue
        needs = _get_needs(state, team, int(gm_idx))
        if not any(n["position"] == "QB" and n["weight"] > need_window_min for n in needs):
            continue
        team_board = state.get("team_boards", {}).get(team, [])
        top_qb = next(
            (player_map[pid] for pid in team_board
             if pid in player_map
             and not player_map[pid].get("drafted")
             and player_map[pid].get("position") == "QB"),
            None,
        )
        if top_qb is None:
            continue
        motivation_overrides[team] = top_qb["Player_ID"]

    if not motivation_overrides:
        return {"result": "no_eligible_teams"}

    m_down = _roll_trade_threshold(round_1, is_trade_up=False, pick_in_round=pick_in_round) + 0.025

    for attempt in range(1, max_attempts + 1):
        offers = generate_trade_offers_for_pick(
            state, pick, m_down, motivation_overrides=motivation_overrides
        )
        if offers:
            chosen = select_trade_down_offer(offers)
            if chosen:
                winning_team = chosen["from_team"]
                qb_player = player_map.get(motivation_overrides[winning_team])
                return {
                    "result": "offer",
                    "offer": chosen,
                    "player": qb_player,
                    "attempts": attempt,
                    "eligible_teams": list(motivation_overrides.keys()),
                }

    return {"result": "no_deal", "attempts": max_attempts}


# "Find Round 1 QB Trade Team" odds. Each factor maps to a multiplier through a
# tier table: (minimum value, multiplier), first match wins.
_QB_FINDER_CLOSENESS: list[tuple[float, float]] = [   # top pick / on-clock pick value
    (0.85, 1.25), (0.70, 1.125), (0.50, 1.0), (0.30, 0.875), (0.0, 0.75)]
_QB_FINDER_CAPITAL: list[tuple[float, float]] = [     # 3 best assets / on-clock pick value
    (2.0, 1.25), (1.6, 1.125), (1.3, 1.0), (1.0, 0.875), (0.0, 0.75)]
_QB_FINDER_NEED: list[tuple[float, float]] = [        # QB need TrueWeight
    (4.0, 1.25), (3.5, 1.125), (3.0, 1.0), (2.75, 0.875), (0.0, 0.75)]
_QB_FINDER_QB_SPOT: list[tuple[float, float]] = [     # pick number - QB's board rank
    (3, 1.25), (0, 1.125), (-5, 1.0), (-10, 0.875), (float("-inf"), 0.75)]
_QB_FINDER_RISK: list[tuple[float, float]] = [        # QB-needy teams picking sooner
    (4, 1.5), (3, 1.375), (2, 1.25), (1, 1.125), (0, 1.0)]
_QB_FINDER_GM_TRAIT: dict[int, float] = {1: 0.75, 2: 0.875, 3: 1.0, 4: 1.125, 5: 1.25}
_QB_FINDER_CANT_AFFORD_MULT: float = 0.25             # those 3 assets don't cover the pick


def rank_qb_trade_teams(state: dict[str, Any], pick: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the CPU teams that might trade up to ``pick`` for a QB, with odds.

    Round 1 only. Read-only: suggests a buyer for a manual trade and never
    builds or applies one. Eligible teams have a round 1 QB need, a pick later
    this year to offer, and room for a QB. Each team's score is the product of
    the six ``_QB_FINDER_*`` factors; ``odds`` is its share of the total.
    Sorted by odds, best first.
    """
    target_val = pick_value(pick, state["pick_values"]) if pick else 0.0
    if not pick or pick.get("round") != 1 or target_val <= 0:
        return []

    def tier(value: float, table: list[tuple[float, float]]) -> float:
        return next(mult for floor, mult in table if value >= floor)

    def val(p: dict[str, Any]) -> float:
        return pick_value(p, state["pick_values"])

    overall = pick["overall"]
    _, (win_min, win_max), _ = _round_bucket(1, pick.get("pick_in_round", 1))
    cfg = state.get("max_per_position_group") or {}
    qb_group = cfg.get("pos_to_group", {}).get("QB")
    qb_cap = cfg.get("max_per_group", {}).get(qb_group, 999)
    players = {p.get("Player_ID"): p for p in state["big_board"]["players"]}

    # Every QB-needy team except the one on the clock, the user's included:
    # the user can't be suggested but can still take the QB first.
    needy: dict[str, dict[str, Any]] = {}
    for gm in state["gm_info"]:
        team = gm.get("TeamName")
        if not team or team == pick.get("current_team") or gm.get("TeamIndex") is None:
            continue
        weight = max((n["weight"] for n in _get_needs(state, team, int(gm["TeamIndex"]))
                      if n["position"] == "QB" and win_min < n["weight"] <= win_max),
                     default=None)
        picks = [p for p in state.get("remaining_picks", [])
                 if p.get("current_team") == team and p["overall"] > overall]
        drafted = state.get("team_pos_group_counts", {}).get(team, {}).get(qb_group, 0)
        if weight is None or not picks or drafted >= qb_cap:
            continue
        needy[team] = {"gm": gm, "weight": weight,
                       "picks": sorted(picks, key=val, reverse=True),
                       "next": min(p["overall"] for p in picks)}

    out: list[dict[str, Any]] = []
    for team, info in needy.items():
        if team == state.get("user_team"):
            continue
        board = state.get("team_boards", {}).get(team, [])
        qb_rank, qb = next(
            ((i + 1, players[pid]) for i, pid in enumerate(board)
             if pid in players and players[pid].get("position") == "QB"
             and not players[pid].get("drafted")), (None, None))
        if qb is None:
            continue
        future = max((p for p in state.get("future_picks", [])
                      if p.get("current_team") == team), key=val, default=None)
        assets = info["picks"][:2] + ([future] if future else [])
        capital = sum(val(p) for p in assets) / target_val
        rivals = sum(1 for other, o in needy.items()
                     if other != team and o["next"] < info["next"])
        trait = max(1, min(5, int(info["gm"].get("TradeUp") or 3)))
        factors = {
            "closeness": tier(val(info["picks"][0]) / target_val, _QB_FINDER_CLOSENESS),
            "capital": tier(capital, _QB_FINDER_CAPITAL),
            "need": tier(info["weight"], _QB_FINDER_NEED),
            "qb": tier(overall - qb_rank, _QB_FINDER_QB_SPOT),
            "risk": tier(rivals, _QB_FINDER_RISK),
            "gm": _QB_FINDER_GM_TRAIT[trait],
        }
        score = 1.0
        for mult in factors.values():
            score *= mult
        can_afford = capital >= 1.0
        if not can_afford:
            score *= _QB_FINDER_CANT_AFFORD_MULT
        out.append({"team": team, "score": score, "factors": factors,
                    "can_afford": can_afford, "qb": qb, "assets": assets,
                    "next_pick": info["next"]})

    total = sum(t["score"] for t in out)
    for t in out:
        t["odds"] = t["score"] / total
    out.sort(key=lambda t: -t["odds"])
    return out


def generate_force_trade_offer(
    state: dict[str, Any],
    pick: dict[str, Any],
    max_attempts: int = 15,
) -> dict[str, Any]:
    """Force the on-clock team to shop their pick, then return the deal taken.

    Unlike ``generate_force_qb_offers`` this forces only the trade-DOWN side.
    The ``willing_to_trade_down`` roll is skipped; everything downstream is the
    vanilla auto-trade path used by ``_ensure_pending_offers`` —  no motivation
    overrides, no M_up bonus, no M_down bonus. Each attempt re-rolls the entire
    trade-up side (per-team willingness, M_up, future-pick gates, complexity
    tier, selection mode). ``m_down`` is rolled once and held fixed for the run,
    so a high asking price can yield no deal across all attempts; the caller
    re-presses to reroll it.

    One deliberate deviation from the auto-trade path: offers are generated
    with ``relax_non_premium=True``, softening the R1 picks 1-5 hard block to
    ``_FORCE_TRADE_TOP5_NON_PREMIUM_FACTOR``. Without it a top-5 pick is
    effectively unshoppable whenever most teams' boards are topped by
    non-premium positions, which is common that early in round 1. Auto-sim
    trades and Force QB Trade are unaffected.

    The acquiring team's selection is resolved here via ``sim_pick`` so the
    caller can preview it before applying anything. ``sim_pick`` is read-only
    and takes the team by name, so the trade does not need to be applied first.
    An attempt whose winner would skip (every remaining position group capped
    out) is discarded and the loop continues.

    Returns one of:
      {"result": "no_eligible_teams"}   — nobody else holds a tradeable pick
      {"result": "no_deal", "attempts": N, "m_down": float}
      {"result": "offer", "offer": {...}, "player_id": str,
       "rationale": str | None, "attempts": N, "m_down": float}
    """
    if not pick:
        return {"result": "no_eligible_teams"}

    round_1 = pick.get("round", 1)
    pick_in_round = pick.get("pick_in_round", 1)
    on_clock_team = pick.get("current_team")
    user_team = state.get("user_team")
    target_overall = pick.get("overall", 0)

    # Cheap pre-check: if no other team holds a pick that could be sent, no
    # attempt can ever produce an offer (e.g. the final pick of the draft).
    # Mirrors the eligibility rules inside generate_trade_offers_for_pick:
    # the user team never trades up here, and an offered pick must be a future
    # pick or fall after the target.
    all_picks = state.get("remaining_picks", []) + state.get("future_picks", [])
    if not any(p.get("current_team") not in (on_clock_team, user_team)
               and (p.get("year_offset", 0) > 0
                    or p.get("overall", 0) > target_overall)
               for p in all_picks):
        return {"result": "no_eligible_teams"}

    m_down = _roll_trade_threshold(round_1, is_trade_up=False,
                                   pick_in_round=pick_in_round)

    for attempt in range(1, max_attempts + 1):
        offers = generate_trade_offers_for_pick(state, pick, m_down,
                                                relax_non_premium=True)
        if not offers:
            continue
        chosen = select_trade_down_offer(offers)
        if not chosen:
            continue
        decision = sim_pick(state, chosen["from_team"])
        if decision.get("outcome") != "select":
            continue
        return {
            "result": "offer",
            "offer": chosen,
            "player_id": decision.get("player_id"),
            "rationale": decision.get("rationale"),
            "attempts": attempt,
            "m_down": round(m_down, 3),
        }

    return {"result": "no_deal", "attempts": max_attempts,
            "m_down": round(m_down, 3)}


# -----------------------------------------------------------------------------
# RNG helpers
# -----------------------------------------------------------------------------

def seeded_rng(seed: int | None) -> random.Random:
    """Return a ``random.Random`` instance, optionally seeded."""
    return random.Random(seed)
