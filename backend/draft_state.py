"""In-memory draft state for a single Madden Draft Tool session.

The Flask app holds one ``DraftSession`` at a time (keyed by year). The
state is intentionally not persisted to disk between server restarts —
the *outputs* of a finished draft are persisted via the exporter.

The user controls the Steelers; everything else is AI. UI controls map
1:1 onto methods on this class.
"""

from __future__ import annotations

import random
import threading
from dataclasses import dataclass, field
from typing import Any

from . import logic

# OVR boost applied to a rookie's roster entry when drafted, by round.
# Makes it more likely a position need registers as filled after the pick.
_ROOKIE_OVR_BOOST: dict[int, int] = {1: 5, 2: 4, 3: 4, 4: 3, 5: 3, 6: 3, 7: 3}


USER_TEAM_NAME = "Steelers"


@dataclass
class PickRecord:
    """A single pick on the draft board.

    The draft begins with one PickRecord per row of DraftPicks.xlsx
    where YearOffset == 0. Trades mutate ``current_team`` and append
    entries to the session's trade log; selections set
    ``selected_player_id``.

    ``draft_slot`` is the 1-indexed pick number within that pick's own
    draft year (used for Jimmy Johnson value lookup). For current-year
    picks it equals ``overall``; for future picks it is the projected
    slot from DraftPicks.xlsx, independent of the fake overall ID.
    """
    overall: int            # 1-indexed pick number across all rounds (unique ID)
    round_1: int            # 1-indexed round
    pick_in_round_1: int    # 1-indexed pick within the round
    original_team: str
    current_team: str
    year_offset: int
    draft_slot: int = 0     # slot within the pick's own draft year for value lookup
    selected_player_id: str | None = None
    selected_player_name: str | None = None
    pick_rationale: str | None = None  # "BPA", "need (OT)", "user", etc.


@dataclass
class TradeRecord:
    """One trade between two teams."""
    trade_id: int
    overall_pick_traded: int  # the headline pick that triggered the trade
    team_a: str
    team_b: str
    team_a_sends: list[dict[str, Any]] = field(default_factory=list)
    team_b_sends: list[dict[str, Any]] = field(default_factory=list)
    initiated_by: str = "AI"  # "AI" or "USER"


class DraftSession:
    """One end-to-end draft, owning all mutable state."""

    def __init__(self, data: dict[str, Any], user_team: str | None = None):
        self.data = data
        self.lock = threading.Lock()
        self._pick_order: list[PickRecord] = self._build_initial_order(data)
        self._future_picks: list[PickRecord] = self._build_future_picks(data)
        self._team_boards: dict[str, list[str]] = self._build_team_boards(data)
        self._weighted_needs: list[dict[str, Any]] = self._build_weighted_needs(data)
        self._gm_index_map: dict[str, int] = {
            g["TeamName"]: int(g["TeamIndex"])
            for g in data.get("gm_info", [])
            if g.get("TeamName") and g.get("TeamIndex") is not None
        }
        self._roster_lookup: dict[tuple[str, str, str, str], dict[str, Any]] = {
            (p.get("FirstName"), p.get("LastName"),
             p.get("PLYR_DRAFTROUND"), p.get("PLYR_DRAFTPICK")): p
            for p in data.get("players", [])
            if p.get("FirstName") and p.get("LastName")
        }
        # O(1) lookups so hot paths (pick, trade-resolution, serialization)
        # don't linear-scan the big board or pick lists on every call.
        # Player IDs are stable; PickRecord identity is stable too (only
        # current_team mutates), so these indexes never need invalidation.
        self._player_by_id: dict[str, dict[str, Any]] = {
            p["Player_ID"]: p
            for p in data.get("big_board", {}).get("players", [])
            if p.get("Player_ID")
        }
        self._pick_by_overall: dict[int, PickRecord] = {
            p.overall: p for p in self._pick_order
        }
        for p in self._future_picks:
            self._pick_by_overall[p.overall] = p
        # Per-team needs cache. Invalidated for a single team when that team
        # makes a selection — see `_record_selection`. Within one pick cycle,
        # `compute_team_needs` is called ~30 times by trade-offer enumeration
        # plus once by sim_pick; without this cache each call rescans the
        # ~3960-row roster.
        self._needs_cache: dict[str, list[dict[str, Any]]] = {}
        # Memoized snapshot for `_snapshot_for_logic`. Cleared on any state
        # change that would alter the snapshot (pick made, trade applied,
        # advance to next pick).
        self._snapshot_cache: dict[str, Any] | None = None
        self._current_idx: int = 0
        self.trades: list[TradeRecord] = []
        self._next_trade_id: int = 1
        # CPU trade-up offers for the current on-clock pick. Generated lazily
        # on first access per pick and cleared when the pick resolves.
        # _trade_down_willing caches the willingness roll; _trade_down_m_down
        # caches the rolled acceptance multiplier — both shared between CPU
        # and user trade paths so the answer is consistent for a given pick.
        self._pending_trade_offers: list[dict[str, Any]] | None = None
        self._pending_offers_for_overall: int | None = None
        self._trade_down_willing: bool | None = None
        self._trade_down_m_down: float | None = None
        # When a user accepts a trade-down, the pick's new owner must select a
        # player — no further trades on this pick. Set to that pick's overall
        # in accept_trade_down_offer and cleared in _advance.
        self._pick_must_select: int | None = None
        # Pending Force Trade preview: the chosen offer plus the pinned
        # selection shown to the user. Nothing is applied until they accept.
        # Cleared by `_clear_pending_offers` (and therefore `_advance`), and
        # on decline. See `force_trade_preview` / `accept_force_trade`.
        self._pending_force_trade: dict[str, Any] | None = None
        # Tracks "draft on-clock events since this team's last trade-down."
        # Reset to 0 when the team trades; incremented by 1 each time they
        # draft a player. Absent from dict if the team has never traded.
        # Read by `_trade_down_probability` to apply a decaying cooldown.
        self._events_since_trade_per_team: dict[str, int] = {}
        # Tracks how many players of each position group each team has drafted.
        # Used by sim_pick to enforce DraftMaxPerPositionGroup caps.
        self._team_pos_group_counts: dict[str, dict[str, int]] = {}
        # Default to Steelers if no team is specified (legacy behavior).
        # Validate against GMInfo so we don't accept arbitrary strings.
        valid_teams = {g["TeamName"] for g in data.get("gm_info", []) if g.get("TeamName")}
        chosen = user_team if user_team in valid_teams else USER_TEAM_NAME
        self.user_team: str = chosen if chosen in valid_teams else (next(iter(valid_teams), USER_TEAM_NAME))
        # User team uses the unmodified consensus order — no noise applied.
        _all = data["big_board"]["players"]
        self._team_boards[self.user_team] = [
            p["Player_ID"] for p in sorted(_all, key=lambda p: p.get("BigBoardRank") or 9999)
            if p.get("Player_ID")
        ]

    # -- setup ---------------------------------------------------------------

    def _build_initial_order(self, data: dict[str, Any]) -> list[PickRecord]:
        """Build the ordered list of picks for the upcoming draft.

        Filters to YearOffset == 0 picks (current draft only) and orders
        by Round then PickNumber. Resolves team IDs via the decoded
        TeamIndex byte. The DraftPicks file uses a slightly different
        team-id space than GMInfo (5 teams from GMInfo are missing from
        DraftPicks' lower indices and appear at indices 32-36 instead);
        we patch that with a heuristic alignment so all 32 teams display
        with proper names.
        """
        name_by_idx = self._build_team_name_map(data)
        raw = [p for p in data["draft_picks"] if (p.get("YearOffset") or 0) == 0]
        raw.sort(key=lambda p: (p.get("Round") or 0, p.get("PickNumber") or 0))
        out: list[PickRecord] = []
        for i, row in enumerate(raw, start=1):
            orig_idx = row.get("OriginalTeamIndex")
            curr_idx = row.get("CurrentTeamIndex")
            orig = name_by_idx.get(orig_idx, f"Team {orig_idx}" if orig_idx is not None else "?")
            curr = name_by_idx.get(curr_idx, orig)
            out.append(PickRecord(
                overall=i,
                round_1=row["round_1"],
                pick_in_round_1=row["pick_1"],
                original_team=orig,
                current_team=curr,
                year_offset=row.get("YearOffset") or 0,
                draft_slot=i,
            ))
        return out

    def _build_future_picks(self, data: dict[str, Any]) -> list[PickRecord]:
        """Year-offset-1 picks that can be traded but never come on the clock.

        These are given unique overall IDs starting after all current picks
        so they don't collide with the pick order. ``draft_slot`` preserves
        the actual 1-indexed slot within the future draft for value lookup.
        """
        name_by_idx = self._build_team_name_map(data)
        raw = [p for p in data["draft_picks"] if (p.get("YearOffset") or 0) == 1]
        raw.sort(key=lambda p: (p.get("Round") or 0, p.get("PickNumber") or 0))
        base = len(self._pick_order)
        out: list[PickRecord] = []
        for i, row in enumerate(raw, start=1):
            orig_idx = row.get("OriginalTeamIndex")
            curr_idx = row.get("CurrentTeamIndex")
            orig = name_by_idx.get(orig_idx, f"Team {orig_idx}" if orig_idx is not None else "?")
            curr = name_by_idx.get(curr_idx, orig)
            out.append(PickRecord(
                overall=base + i,
                round_1=row["round_1"],
                pick_in_round_1=row["pick_1"],
                original_team=orig,
                current_team=curr,
                year_offset=1,
                draft_slot=i,
            ))
        return out

    def future_picks(self) -> list[PickRecord]:
        return list(self._future_picks)

    def _build_weighted_needs(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        """Pre-compute TrueWeight for every PositionNeeds row once at session start.

        Returns a copy of position_needs with a TrueWeight key added to each
        row. compute_team_needs uses this value directly so weights stay fixed
        for the whole draft.
        """
        out = []
        for row in data.get("position_needs", []):
            default_weight = float(row.get("DefaultWeight") or 0)
            true_weight = default_weight + random.uniform(
                -default_weight * 0.25, default_weight * 0.25
            )
            out.append({**row, "TrueWeight": round(true_weight, 3)})
        return out

    def _build_team_boards(self, data: dict[str, Any]) -> dict[str, list[str]]:
        """Pre-compute each team's noise-adjusted big board once at session start.

        Stores an ordered list of Player_IDs per team. Drafted players are
        filtered out at serve time; the order itself never changes mid-draft.
        """
        all_players = data["big_board"]["players"]
        boards: dict[str, list[str]] = {}
        for team_name in data["team_info"].values():
            gm = next((g for g in data["gm_info"] if g.get("TeamName") == team_name), {})
            ordered = logic.compute_team_big_board(team_name, all_players, gm)
            boards[team_name] = [p["Player_ID"] for p in ordered if p.get("Player_ID")]
        return boards

    # -- queries -------------------------------------------------------------

    @staticmethod
    def _build_team_name_map(data: dict[str, Any]) -> dict[int, str]:
        """Map decoded pick TeamNumber -> team name using TeamInfo.xlsx.

        DraftPicks binary strings decode to a TeamNumber that maps
        directly to TeamInfo.xlsx. No heuristic needed.
        """
        return dict(data.get("team_info", {}))

    @property
    def total_picks(self) -> int:
        return len(self._pick_order)

    @property
    def is_complete(self) -> bool:
        return self._current_idx >= len(self._pick_order)

    def current_pick(self) -> PickRecord | None:
        if self.is_complete:
            return None
        return self._pick_order[self._current_idx]

    def board(self) -> list[PickRecord]:
        return list(self._pick_order)

    def trade_log(self) -> list[TradeRecord]:
        return list(self.trades)

    def remaining_players(self) -> list[dict[str, Any]]:
        return [p for p in self.data["big_board"]["players"] if not p.get("drafted")]

    # -- actions -------------------------------------------------------------

    def make_user_pick(self, player_id: str) -> dict[str, Any]:
        """User selects a specific player at the current pick.

        Refuses if it isn't the user's pick, the player is already
        drafted, or the draft is complete.
        """
        with self.lock:
            pick = self.current_pick()
            if pick is None:
                return {"ok": False, "error": "draft_complete"}
            if pick.current_team != self.user_team:
                return {"ok": False, "error": "not_user_pick",
                        "current_team": pick.current_team}
            player = self._find_player(player_id)
            if player is None:
                return {"ok": False, "error": "unknown_player"}
            if player.get("drafted"):
                return {"ok": False, "error": "already_drafted"}
            self._record_selection(pick, player, rationale="user")
            self._advance()
            return {"ok": True, "pick": _pick_to_dict(pick)}

    def force_make_pick(self, player_id: str) -> dict[str, Any]:
        """Manually select ``player_id`` for whichever team is on the clock.

        Used when the user wants to override AI for another team (drafting
        on someone else's behalf). Bypasses the user-team restriction in
        ``make_user_pick`` but otherwise behaves identically: same selection
        recording, same roster mutation, same advance. Returns the team the
        pick was attributed to so the UI can label the toast.
        """
        with self.lock:
            pick = self.current_pick()
            if pick is None:
                return {"ok": False, "error": "draft_complete"}
            player = self._find_player(player_id)
            if player is None:
                return {"ok": False, "error": "unknown_player"}
            if player.get("drafted"):
                return {"ok": False, "error": "already_drafted"}
            self._record_selection(pick, player, rationale="user")
            self._advance()
            return {"ok": True, "pick": _pick_to_dict(pick),
                    "drafted_for": pick.current_team}

    def sim_one_pick(self) -> dict[str, Any]:
        """Run logic.sim_pick for the team currently on the clock.

        If that team is the user's, refuses (UI should disable the
        button or prompt the user).
        """
        with self.lock:
            pick = self.current_pick()
            if pick is None:
                return {"ok": False, "error": "draft_complete"}
            if pick.current_team == self.user_team:
                return {"ok": False, "error": "user_on_the_clock"}
            return self._sim_one_locked()

    def sim_until_user(self) -> dict[str, Any]:
        """Sim repeatedly until the user is on the clock or the draft ends."""
        results: list[dict[str, Any]] = []
        with self.lock:
            while True:
                pick = self.current_pick()
                if pick is None:
                    break
                if pick.current_team == self.user_team:
                    break
                step = self._sim_one_locked()
                results.append(step)
                if not step.get("ok"):
                    break
        return {"ok": True, "events": results, "stopped_at": _pick_to_dict(self.current_pick()) if self.current_pick() else None}

    def sim_until_round(self, target_round_1: int) -> dict[str, Any]:
        """Sim repeatedly until reaching the start of ``target_round_1``."""
        results: list[dict[str, Any]] = []
        with self.lock:
            while True:
                pick = self.current_pick()
                if pick is None:
                    break
                if pick.round_1 >= target_round_1 and pick.current_team == self.user_team:
                    break
                if pick.round_1 >= target_round_1:
                    # Reached new round; if user is not on the clock, keep simming
                    # only if user has no pick this round at all. Simpler rule:
                    # stop at the first pick of the target round.
                    break
                step = self._sim_one_locked()
                results.append(step)
                if not step.get("ok"):
                    break
        return {"ok": True, "events": results,
                "stopped_at": _pick_to_dict(self.current_pick()) if self.current_pick() else None}

    def sim_until_end(self) -> dict[str, Any]:
        """Sim every remaining pick until the draft is complete.

        Unlike sim_until_user / sim_until_round, this does NOT stop on
        the user's picks — it AI-fills the entire remainder of the
        draft, including the user team. Used when the user wants to
        burn through the rest of the draft.
        """
        results: list[dict[str, Any]] = []
        with self.lock:
            while True:
                pick = self.current_pick()
                if pick is None:
                    break
                step = self._sim_one_locked()
                results.append(step)
                if not step.get("ok"):
                    break
        return {"ok": True, "events": results,
                "stopped_at": _pick_to_dict(self.current_pick()) if self.current_pick() else None,
                "is_complete": self.is_complete}

    def sim_until_overall(self, target_overall: int) -> dict[str, Any]:
        """Sim until the pick whose ``overall`` number == ``target_overall`` is on the clock."""
        results: list[dict[str, Any]] = []
        with self.lock:
            while True:
                pick = self.current_pick()
                if pick is None or pick.overall >= target_overall:
                    break
                step = self._sim_one_locked()
                results.append(step)
                if not step.get("ok"):
                    break
        return {"ok": True, "events": results,
                "stopped_at": _pick_to_dict(self.current_pick()) if self.current_pick() else None}

    def get_trade_down_offers(self) -> dict[str, Any]:
        """Return cached AI offers to trade up for the user's current pick.

        Goes through ``_ensure_pending_offers`` so the offers are cached on the
        session — that way ``accept_trade_down_offer`` can look up by from_team
        and apply the exact same package the user saw in the UI.
        """
        with self.lock:
            pick = self.current_pick()
            if pick is None or pick.current_team != self.user_team:
                return {"ok": False, "error": "not_user_pick"}
            self._ensure_pending_offers()
            return {"ok": True, "offers": self._pending_trade_offers or []}

    def accept_trade_down_offer(self, from_team: str) -> dict[str, Any]:
        """Apply a cached CPU trade-up offer by the trading-up team name.

        Looks up the offer in ``_pending_trade_offers`` (populated by the
        Trade Hub fetch), swaps ownership of the target + return picks one
        way and the offered picks the other, and tags the trade as USER-
        initiated. Returns the resulting trade summary.
        """
        with self.lock:
            pick = self.current_pick()
            if pick is None or pick.current_team != self.user_team:
                return {"ok": False, "error": "not_user_pick"}
            self._ensure_pending_offers()
            offer = next((o for o in (self._pending_trade_offers or [])
                          if o.get("from_team") == from_team), None)
            if offer is None:
                return {"ok": False, "error": "offer_not_found"}

            offered_records = [self._pick_by_overall[p["overall"]]
                               for p in offer["offered_picks"]
                               if p["overall"] in self._pick_by_overall]
            return_records = [self._pick_by_overall[p["overall"]]
                              for p in offer.get("return_picks", [])
                              if p["overall"] in self._pick_by_overall]

            trading_down = self.user_team
            trading_up = offer["from_team"]
            self._apply_trade(pick, offered_records, trading_down, trading_up, "USER",
                              return_picks=return_records)
            # User team chose to trade — reset their events-since-trade clock.
            self._events_since_trade_per_team[trading_down] = 0
            self._clear_pending_offers()
            self._pick_must_select = pick.overall
            return {
                "ok": True,
                "trade": {
                    "trading_up": trading_up,
                    "trading_down": trading_down,
                    "offered_picks": offer["offered_picks"],
                    "return_picks": offer.get("return_picks", []),
                    "target_pick": offer["target_pick"],
                    "offer_value": offer["offer_value"],
                    "return_value": offer.get("return_value", 0),
                    "target_value": offer["target_value"],
                },
            }

    def force_qb_trade_preview(self) -> dict[str, Any]:
        """Find a deal sending the on-clock pick to a QB-needy CPU team.

        Eligible teams must have a QB need whose TrueWeight exceeds the current
        round's need_window_min. Trade-up willingness is re-rolled each attempt
        (up to 15); m_down is fixed for the full run. The winning team's
        top-board QB is pinned as the player they would draft.

        Like ``force_trade_preview`` this **mutates no draft state**: the deal
        shares the ``_pending_force_trade`` slot and is applied only by
        ``accept_force_trade``.

        Returns:
          {"ok": True, "result": "user_on_clock"}  — user's pick, can't force
          {"ok": True, "result": "no_eligible_teams"}
          {"ok": True, "result": "no_deal", "attempts": N}
          {"ok": True, "result": "offer", "trade": {...}, "player": {...}}
        """
        with self.lock:
            self._pending_force_trade = None
            pick = self.current_pick()
            if pick is None:
                return {"ok": False, "error": "draft_complete"}
            if pick.current_team == self.user_team:
                return {"ok": True, "result": "user_on_clock",
                        "message": "Your team is on the clock — use the Trade Hub to manage your pick."}

            result = logic.generate_force_qb_offers(self._snapshot_for_logic(),
                                                    _pick_to_dict(pick))
            if result["result"] != "offer":
                return {"ok": True, "result": result["result"],
                        "attempts": result.get("attempts", 0)}
            if result["player"] is None:
                return {"ok": False, "error": "qb_not_found"}
            return self._store_force_preview(
                "qb", pick, result["offer"], result["player"],
                "force_qb_trade", result["attempts"])

    def find_qb_trade_team(self) -> dict[str, Any]:
        """Randomly suggest a team to trade up to the current pick for a QB.

        Round 1 only. Weighted by ``logic.rank_qb_trade_teams``. Changes no
        draft state and builds no trade — the user makes the deal by hand in
        Two-Team Trade.

        ``result`` is one of: "not_round_1", "must_select", "no_teams", "team".
        """
        with self.lock:
            pick = self.current_pick()
            if pick is None:
                return {"ok": False, "error": "draft_complete"}
            if pick.round_1 != 1:
                return {"ok": True, "result": "not_round_1"}
            if pick.overall == self._pick_must_select:
                return {"ok": True, "result": "must_select"}
            teams = logic.rank_qb_trade_teams(self._snapshot_for_logic(),
                                              _pick_to_dict(pick))
            if not teams:
                return {"ok": True, "result": "no_teams"}
            chosen = random.choices(teams, weights=[t["odds"] for t in teams])[0]
            return {
                "ok": True,
                "result": "team",
                "overall": pick.overall,
                "on_clock_team": pick.current_team,
                "team": chosen["team"],
                "teams": [{
                    "team": t["team"],
                    "odds": round(t["odds"], 4),
                    "factors": t["factors"],
                    "can_afford": t["can_afford"],
                    "next_pick": t["next_pick"],
                    "assets": t["assets"],
                    "qb": {
                        "player_id": t["qb"].get("Player_ID"),
                        "name": f"{t['qb'].get('FirstName', '')} {t['qb'].get('LastName', '')}".strip(),
                        "college": t["qb"].get("college"),
                    },
                } for t in teams],
            }

    def _store_force_preview(self, kind: str, pick: PickRecord,
                             offer: dict[str, Any], player: dict[str, Any],
                             rationale: str | None, attempts: int) -> dict[str, Any]:
        """Pin a previewed force deal for ``accept_force_trade`` and return the
        preview payload. Caller MUST hold ``self.lock``.

        ``kind`` ("trade" or "qb") records which tab rolled it, so one tab can
        never accept a deal the other tab has since replaced.
        """
        trading_down = pick.current_team
        trading_up = offer["from_team"]
        self._pending_force_trade = {
            "kind": kind,
            "overall": pick.overall,
            "trading_down": trading_down,
            "trading_up": trading_up,
            "offer": offer,
            "player_id": player.get("Player_ID"),
            "rationale": rationale,
        }
        return {
            "ok": True,
            "result": "offer",
            "attempts": attempts,
            "trade": {
                "trading_up": trading_up,
                "trading_down": trading_down,
                "offered_picks": offer["offered_picks"],
                "return_picks": offer.get("return_picks", []),
                "target_pick": offer["target_pick"],
                "offer_value": offer["offer_value"],
                "return_value": offer.get("return_value", 0),
                "target_value": offer["target_value"],
            },
            "player": {
                "player_id": player.get("Player_ID"),
                "name": f"{player.get('FirstName', '')} {player.get('LastName', '')}".strip(),
                "position": player.get("position"),
                "college": player.get("college"),
                "college_logo": player.get("college_logo"),
            },
        }

    def force_trade_preview(self) -> dict[str, Any]:
        """Force the on-clock CPU team to shop their pick and preview the deal.

        Forces only the trade-down side's willingness — offer generation and
        selection are the vanilla auto-trade path. **Mutates no draft state**:
        the trade is stored on ``_pending_force_trade`` and applied only by
        ``accept_force_trade``. Declining, or simply never accepting, leaves
        the pick on the clock with its original owner.

        The player the acquiring team would take is resolved up front (via
        ``logic.sim_pick``, which is read-only) and pinned, so accepting
        drafts exactly the player that was previewed rather than re-rolling.

        Returns:
          {"ok": True, "result": "user_on_clock"}     — user's pick, can't force
          {"ok": True, "result": "no_eligible_teams"}
          {"ok": True, "result": "no_deal", "attempts": N}
          {"ok": True, "result": "offer", "trade": {...}, "player": {...}}
        """
        with self.lock:
            pick = self.current_pick()
            if pick is None:
                return {"ok": False, "error": "draft_complete"}
            if pick.current_team == self.user_team:
                self._pending_force_trade = None
                return {"ok": True, "result": "user_on_clock",
                        "message": "Your team is on the clock — use Incoming Offers to manage your pick."}

            snap = self._snapshot_for_logic()
            pick_dict = _pick_to_dict(pick)
            result = logic.generate_force_trade_offer(snap, pick_dict)

            if result["result"] != "offer":
                self._pending_force_trade = None
                return {"ok": True, "result": result["result"],
                        "attempts": result.get("attempts", 0)}

            player = self._find_player(result.get("player_id"))
            if player is None:
                self._pending_force_trade = None
                return {"ok": True, "result": "no_deal",
                        "attempts": result.get("attempts", 0)}

            return self._store_force_preview(
                "trade", pick, result["offer"], player,
                result.get("rationale"), result["attempts"])

    def accept_force_trade(self, kind: str = "trade") -> dict[str, Any]:
        """Apply the pending force preview and draft the pinned player.

        Serves both Force Trade (``kind="trade"``) and Force QB Trade
        (``kind="qb"``); a kind that doesn't match the pending deal is stale.

        Revalidates everything the preview assumed before mutating: the same
        pick is still on the clock with the same owner, every offered/return
        pick is still owned by the expected team and undrafted, and the pinned
        player is still available. Any mismatch returns ``stale`` and drops the
        pending offer so the user can re-roll.
        """
        with self.lock:
            pending = self._pending_force_trade
            if not pending:
                return {"ok": False, "error": "no_pending_force_trade"}

            def _stale() -> dict[str, Any]:
                self._pending_force_trade = None
                return {"ok": True, "result": "stale"}

            if kind != pending["kind"]:
                return {"ok": True, "result": "stale"}

            pick = self.current_pick()
            if pick is None:
                return _stale()
            if (pick.overall != pending["overall"]
                    or pick.current_team != pending["trading_down"]):
                return _stale()

            offer = pending["offer"]
            trading_down = pending["trading_down"]
            trading_up = pending["trading_up"]

            # Every pick that moves must still be owned by the side the offer
            # assumed and must still be undrafted.
            offered_records: list[PickRecord] = []
            for p in offer["offered_picks"]:
                rec = self._pick_by_overall.get(p["overall"])
                if (rec is None or rec.current_team != trading_up
                        or rec.selected_player_id is not None):
                    return _stale()
                offered_records.append(rec)

            return_records: list[PickRecord] = []
            for p in offer.get("return_picks", []):
                rec = self._pick_by_overall.get(p["overall"])
                if (rec is None or rec.current_team != trading_down
                        or rec.selected_player_id is not None):
                    return _stale()
                return_records.append(rec)

            player = self._find_player(pending["player_id"])
            if player is None or player.get("drafted"):
                return _stale()

            self._apply_trade(pick, offered_records, trading_down, trading_up,
                              "AI", return_picks=return_records)
            # The on-clock team traded — reset their cooldown clock, exactly as
            # the auto-trade path does.
            self._events_since_trade_per_team[trading_down] = 0
            rationale = pending.get("rationale") or "force_trade"
            self._clear_pending_offers()  # also nulls _pending_force_trade

            current = self.current_pick()  # same overall, now owned by trading_up
            self._record_selection(current, player, rationale=rationale)
            self._advance()

            return {
                "ok": True,
                "result": "trade_completed",
                "trade": {
                    "trading_up": trading_up,
                    "trading_down": trading_down,
                    "offered_picks": offer["offered_picks"],
                    "return_picks": offer.get("return_picks", []),
                    "target_pick": offer["target_pick"],
                    "offer_value": offer["offer_value"],
                    "return_value": offer.get("return_value", 0),
                    "target_value": offer["target_value"],
                },
                "player": {
                    "player_id": player.get("Player_ID"),
                    "name": f"{player.get('FirstName', '')} {player.get('LastName', '')}".strip(),
                    "position": player.get("position"),
                    "college": player.get("college"),
                    "college_logo": player.get("college_logo"),
                },
            }

    def decline_force_trade(self) -> dict[str, Any]:
        """Drop the pending Force Trade preview. Touches no draft state."""
        with self.lock:
            self._pending_force_trade = None
            return {"ok": True}

    def submit_user_trade_up(self, target_overall: int,
                             offered_pick_overalls: list[int],
                             target_also_sends_overalls: list[int] | None = None
                             ) -> dict[str, Any]:
        """User attempts to trade up to ``target_overall`` by offering picks
        and optionally requesting extra picks back from the target team.

        Accepted when:
        1. Ratio = offer_val / (target_val + return_val) ≥ m_down (target
           team's rolled acceptance floor).
        2. The user's net value (offer_val − return_val) is at least as high
           as the best competing CPU offer's net value (only relevant when
           target is the current on-clock pick).
        """
        target_also_sends_overalls = target_also_sends_overalls or []
        with self.lock:
            target = next((p for p in self._pick_order if p.overall == target_overall), None)
            if target is None:
                return {"ok": False, "error": "unknown_target_pick"}
            if target.current_team == self.user_team:
                return {"ok": False, "error": "already_own_pick"}
            if target_overall == self._pick_must_select:
                return {
                    "ok": True,
                    "decision": {
                        "accepted": False,
                        "reason": "this pick just changed hands — it must be selected before being traded again",
                    },
                    "offer": {
                        "from_team": self.user_team,
                        "to_team": target.current_team,
                        "target_pick": _pick_to_dict(target),
                    },
                }
            all_picks = self._pick_order + list(self._future_picks)
            offered = [p for p in all_picks if p.overall in set(offered_pick_overalls)
                       and p.current_team == self.user_team and p.selected_player_id is None]
            if len(offered) != len(offered_pick_overalls):
                return {"ok": False, "error": "invalid_offered_picks"}

            # Extra picks the user is requesting back must belong to the
            # target team, not be the target pick itself, and not be drafted.
            return_overalls_set = set(target_also_sends_overalls)
            requested_back = [
                p for p in all_picks
                if p.overall in return_overalls_set
                and p.current_team == target.current_team
                and p.overall != target.overall
                and p.selected_player_id is None
            ]
            if len(requested_back) != len(return_overalls_set):
                return {"ok": False, "error": "invalid_requested_picks"}

            target_dict = _pick_to_dict(target)
            offered_dicts = [_pick_to_dict(p) for p in offered]
            requested_back_dicts = [_pick_to_dict(p) for p in requested_back]

            snap = self._snapshot_for_logic()

            # Check whether the target team is willing to trade down at all.
            # For the current on-clock pick, reuse the cached roll so the
            # answer is consistent with whether CPU offers were generated.
            is_current = (self.current_pick() is not None
                          and self.current_pick().overall == target_overall)
            if is_current:
                self._ensure_pending_offers()
                willing = self._trade_down_willing
                m_down = self._trade_down_m_down
            else:
                willing = logic.willing_to_trade_down(snap, target_dict)
                m_down = logic._roll_trade_threshold(
                    target_dict.get("round", 1), is_trade_up=False,
                    pick_in_round=target_dict.get("pick_in_round", 1),
                )
            if not willing:
                return {
                    "ok": True,
                    "decision": {
                        "accepted": False,
                        "reason": f"the {target.current_team} aren't looking to trade down right now",
                    },
                    "offer": {
                        "from_team": self.user_team,
                        "to_team": target.current_team,
                        "offered_picks": offered_dicts,
                        "return_picks": requested_back_dicts,
                        "target_pick": target_dict,
                    },
                }

            evaluated = logic.attempt_user_trade_up(snap, target_dict, offered_dicts)
            offer_val = evaluated["offer_value"]
            target_val = evaluated["target_value"]
            return_val = sum(logic.pick_value(p, self.data["pick_values"])
                             for p in requested_back_dicts)

            # Acceptance ratio accounts for what the target team SENDS (target +
            # return picks) against what the user OFFERS — the same math the
            # CPU side uses for its own offers.
            denom = target_val + return_val
            ratio = (offer_val / denom) if denom > 0 else 0.0
            meets_threshold = denom > 0 and ratio >= m_down

            # Compare net value against competing CPU offers (only meaningful
            # when target is the current on-clock pick).
            user_net = offer_val - return_val
            best_cpu_net = max(
                (o["offer_value"] - o.get("return_value", 0)
                 for o in (self._pending_trade_offers or []) if is_current),
                default=0.0,
            )
            beats_cpu = user_net >= best_cpu_net

            offer_summary = {
                "from_team": self.user_team,
                "to_team": target.current_team,
                "offered_picks": offered_dicts,
                "return_picks": requested_back_dicts,
                "target_pick": target_dict,
                "offer_value": offer_val,
                "return_value": round(return_val, 1),
                "target_value": target_val,
            }

            if meets_threshold and beats_cpu:
                # Capture the CPU team's name before _apply_trade mutates ownership.
                prev_owner = target.current_team
                self._apply_trade(target, offered, target.current_team, self.user_team, "USER",
                                  return_picks=requested_back)
                # Only reset the CPU team's cooldown clock if their pick was
                # actually on the clock — otherwise they didn't choose "trade
                # vs draft" themselves.
                if is_current:
                    self._events_since_trade_per_team[prev_owner] = 0
                    self._clear_pending_offers()
                return {
                    "ok": True,
                    "decision": {"accepted": True, "reason": "offer accepted"},
                    "offer": offer_summary,
                    "trade": {
                        "trading_up": self.user_team,
                        "trading_down": target.current_team,
                        "offered_picks": offered_dicts,
                        "return_picks": requested_back_dicts,
                        "target_pick": target_dict,
                        "offer_value": offer_val,
                        "return_value": round(return_val, 1),
                        "target_value": target_val,
                    },
                }

            reason = "below_threshold" if not meets_threshold else "competing_offer"
            return {
                "ok": True,
                "decision": {
                    "accepted": False,
                    "reason": reason,
                },
                "offer": offer_summary,
            }

    def submit_manual_trade(self, team_a: str, team_b: str,
                            team_a_overalls: list[int],
                            team_b_overalls: list[int],
                            force_override: bool = False) -> dict[str, Any]:
        """Manually execute a trade between any two teams.

        ``team_a`` sends ``team_a_overalls`` to ``team_b`` and ``team_b``
        sends ``team_b_overalls`` to ``team_a``. Both sides must send at
        least one pick.

        When ``force_override`` is True the trade always executes — no
        willingness or value checks. When False, the team sending the
        higher-value package must pass the same willingness roll and
        value-ratio check used by the regular trade-down path.
        """
        with self.lock:
            valid_teams = {g["TeamName"] for g in self.data.get("gm_info", []) if g.get("TeamName")}
            if team_a not in valid_teams or team_b not in valid_teams:
                return {"ok": False, "error": "invalid_team"}
            if team_a == team_b:
                return {"ok": False, "error": "same_team"}
            if not team_a_overalls or not team_b_overalls:
                return {"ok": False, "error": "both_sides_must_send"}

            all_picks = self._pick_order + list(self._future_picks)
            by_overall = {p.overall: p for p in all_picks}

            a_set = set(team_a_overalls)
            b_set = set(team_b_overalls)
            if a_set & b_set:
                return {"ok": False, "error": "overlapping_picks"}

            a_records = [by_overall.get(o) for o in team_a_overalls]
            b_records = [by_overall.get(o) for o in team_b_overalls]
            if any(p is None for p in a_records) or any(p is None for p in b_records):
                return {"ok": False, "error": "unknown_pick"}

            for p in a_records:
                if p.current_team != team_a:
                    return {"ok": False, "error": "team_a_does_not_own", "overall": p.overall}
                if p.selected_player_id is not None:
                    return {"ok": False, "error": "pick_already_made", "overall": p.overall}
                if p.overall == self._pick_must_select:
                    return {"ok": False, "error": "pick_must_be_selected", "overall": p.overall}
            for p in b_records:
                if p.current_team != team_b:
                    return {"ok": False, "error": "team_b_does_not_own", "overall": p.overall}
                if p.selected_player_id is not None:
                    return {"ok": False, "error": "pick_already_made", "overall": p.overall}
                if p.overall == self._pick_must_select:
                    return {"ok": False, "error": "pick_must_be_selected", "overall": p.overall}

            a_dicts = [_pick_to_dict(p) for p in a_records]
            b_dicts = [_pick_to_dict(p) for p in b_records]
            a_val = sum(logic.pick_value(d, self.data["pick_values"]) for d in a_dicts)
            b_val = sum(logic.pick_value(d, self.data["pick_values"]) for d in b_dicts)

            # Always tag as USER — the user clicked the button to set this up,
            # even if both involved teams are CPUs.
            initiator = "USER"

            if not force_override:
                # Treat the team sending more value as the trade-down team;
                # they must pass the willingness roll and the same m_down
                # ratio check the auto-trade path uses.
                if a_val >= b_val:
                    down_team, down_dicts, down_val = team_a, a_dicts, a_val
                    up_val = b_val
                else:
                    down_team, down_dicts, down_val = team_b, b_dicts, b_val
                    up_val = a_val
                # Headline pick for willingness scoring: highest-value pick the
                # trade-down team sends.
                headline = max(down_dicts,
                               key=lambda d: logic.pick_value(d, self.data["pick_values"]))
                snap = self._snapshot_for_logic()
                # Reuse the cached roll only when the headline pick is the
                # on-clock pick AND the trade-down team owns it. Otherwise
                # roll fresh.
                current = self.current_pick()
                is_current = (current is not None
                              and current.overall == headline["overall"]
                              and current.current_team == down_team
                              and down_team != self.user_team)
                if is_current:
                    self._ensure_pending_offers()
                    willing = self._trade_down_willing
                    m_down = self._trade_down_m_down
                else:
                    willing = (down_team == self.user_team
                               or logic.willing_to_trade_down(snap, headline))
                    m_down = (0.0 if down_team == self.user_team
                              else logic._roll_trade_threshold(
                                  headline.get("round", 1), is_trade_up=False,
                                  pick_in_round=headline.get("pick_in_round", 1)))
                if not willing:
                    return {
                        "ok": True,
                        "decision": {
                            "accepted": False,
                            "reason": f"the {down_team} aren't looking to trade right now",
                        },
                    }
                ratio = (up_val / down_val) if down_val > 0 else 0.0
                if down_val > 0 and ratio < m_down:
                    needed = down_val * m_down
                    return {
                        "ok": True,
                        "decision": {
                            "accepted": False,
                            "reason": (f"offer value ({up_val:.0f}) below threshold "
                                       f"({needed:.0f} needed for {m_down:.2f}× ratio)"),
                            "threshold": m_down,
                        },
                    }

            # Pick the headline pick (highest value team_a sends) so the
            # TradeRecord reads naturally.
            headline_a = max(a_records,
                             key=lambda p: logic.pick_value(_pick_to_dict(p),
                                                            self.data["pick_values"]))
            other_a = [p for p in a_records if p is not headline_a]
            # _apply_trade signature: headline_pick + picks_from_user (team_b -> team_a),
            # team_a, team_b, initiator, return_picks (extra picks team_a sends to team_b).
            self._apply_trade(headline_a, b_records, team_a, team_b, initiator,
                              return_picks=other_a)
            # Reset cooldown for whichever team is on the clock, if either.
            current = self.current_pick()
            if current is not None and current.current_team in (team_a, team_b):
                self._events_since_trade_per_team[current.current_team] = 0
                if current.overall in a_set or current.overall in b_set:
                    self._pick_must_select = current.overall
                self._clear_pending_offers()
            return {
                "ok": True,
                "decision": {"accepted": True,
                             "reason": "forced" if force_override else "offer accepted"},
                "trade": {
                    "team_a": team_a,
                    "team_b": team_b,
                    "team_a_sends": a_dicts,
                    "team_b_sends": b_dicts,
                    "team_a_value": round(a_val, 1),
                    "team_b_value": round(b_val, 1),
                    "forced": force_override,
                },
            }

    # -- internal ------------------------------------------------------------

    def _ensure_pending_offers(self) -> None:
        """Generate CPU trade-up offers for the current pick if not yet done.

        For CPU on-clock picks: rolls willingness + M_down; offers are filtered
        by that floor and may auto-execute.
        For user on-clock picks: skips the willingness roll and sets M_down=0
        so every interested CPU's best offer surfaces for manual review.
        """
        pick = self.current_pick()
        if pick is None:
            self._pending_trade_offers = []
            return
        if (self._pending_trade_offers is not None
                and self._pending_offers_for_overall == pick.overall):
            return
        snap = self._snapshot_for_logic()
        pick_dict = _pick_to_dict(pick)
        is_user_pick = pick.current_team == self.user_team
        if is_user_pick:
            self._trade_down_willing = True
            self._trade_down_m_down = 0.0
        else:
            self._trade_down_willing = logic.willing_to_trade_down(snap, pick_dict)
            self._trade_down_m_down = logic._roll_trade_threshold(
                pick_dict.get("round", 1), is_trade_up=False,
                pick_in_round=pick_dict.get("pick_in_round", 1),
            )
        self._pending_trade_offers = (
            logic.generate_trade_offers_for_pick(snap, pick_dict, self._trade_down_m_down)
            if self._trade_down_willing else []
        )
        # Not willing in general, but may still listen to a team moving up for a
        # QB. _trade_down_willing stays False so user offers are still declined.
        if not self._trade_down_willing:
            self._pending_trade_offers = logic.generate_qb_only_trade_offers(
                snap, pick_dict, self._trade_down_m_down)
        self._pending_offers_for_overall = pick.overall

    def _best_qualifying_cpu_offer(self) -> dict[str, Any] | None:
        """Return the offer the on-clock CPU team accepts, or None.

        Offers from ``generate_trade_offers_for_pick`` are pre-filtered to
        satisfy `m_down ≤ ratio ≤ m_up`. The actual pick among them is
        delegated to `logic.select_trade_down_offer`, which rolls a
        personality mode (max_ratio / max_value / nearest_pick / furthest_pick).
        """
        if not self._pending_trade_offers:
            return None
        return logic.select_trade_down_offer(self._pending_trade_offers)

    def _execute_cpu_trade(self, offer: dict[str, Any]) -> dict[str, Any]:
        """Apply a CPU-to-CPU trade offer, returning a summary dict for the UI."""
        pick = self.current_pick()
        trading_down = pick.current_team
        trading_up = offer["from_team"]
        offered_records = [self._pick_by_overall[p["overall"]]
                           for p in offer["offered_picks"]
                           if p["overall"] in self._pick_by_overall]
        return_records = [self._pick_by_overall[p["overall"]]
                          for p in offer.get("return_picks", [])
                          if p["overall"] in self._pick_by_overall]
        self._apply_trade(pick, offered_records, trading_down, trading_up, "AI",
                          return_picks=return_records)
        # The on-clock team chose to trade — reset their cooldown clock.
        self._events_since_trade_per_team[trading_down] = 0
        return {
            "trading_up": trading_up,
            "trading_down": trading_down,
            "offered_picks": offer["offered_picks"],
            "return_picks": offer.get("return_picks", []),
            "target_pick": offer["target_pick"],
            "offer_value": offer["offer_value"],
            "return_value": offer.get("return_value", 0),
            "target_value": offer["target_value"],
        }

    def _sim_one_locked(self) -> dict[str, Any]:
        """Caller MUST hold ``self.lock``. Simulates the current pick.

        Before making the selection, checks for a qualifying CPU trade-up
        offer for non-user picks and executes the trade (ownership swap)
        first; then sims the pick for whichever team owns it.

        User-owned picks skip the auto-trade pathway entirely — Trade Hub
        offers for the user are accept-only and must never auto-execute
        (sim_until_end runs through user picks but only to AI-fill them).
        """
        pick = self.current_pick()
        if pick is None:
            return {"ok": False, "error": "draft_complete"}

        trade_event: dict[str, Any] | None = None
        locked_qb_id: Any = None  # set when a QB-only trade executes
        # Skip the auto-trade phase if this pick was just acquired via a
        # user-accepted trade — the new owner must select a player. Other
        # picks involved in the trade can still be traded later when they
        # come on the clock.
        if (pick.current_team != self.user_team
                and pick.overall != self._pick_must_select):
            self._ensure_pending_offers()
            best_offer = self._best_qualifying_cpu_offer()
            if best_offer:
                trade_event = self._execute_cpu_trade(best_offer)
                locked_qb_id = best_offer.get("qb_player_id")

        team = pick.current_team  # may have changed after trade
        locked_qb = self._find_player(locked_qb_id) if locked_qb_id is not None else None
        if locked_qb is not None:
            decision = logic._make_select(locked_qb, "need (QB trade-up)")
        else:
            decision = logic.sim_pick(self._snapshot_for_logic(), team)
        if decision.get("outcome") == "select":
            player = self._find_player(decision["player_id"])
            if player is None:
                return {"ok": False, "error": "logic_returned_unknown_player"}
            self._record_selection(pick, player, rationale=decision.get("rationale"))
            self._advance()
            return {"ok": True, "type": "select", "pick": _pick_to_dict(pick),
                    "decision": decision, "trade": trade_event}
        return {"ok": False, "error": "unknown_decision", "decision": decision}

    def _record_selection(self, pick: PickRecord, player: dict[str, Any],
                          rationale: str | None = None) -> None:
        player["drafted"] = True
        player["Drafted"] = True
        pick.selected_player_id = player.get("Player_ID")
        pick.selected_player_name = f"{player.get('FirstName','')} {player.get('LastName','')}".strip()
        pick.pick_rationale = rationale
        key = (player.get("FirstName"), player.get("LastName"),
               player.get("PLYR_DRAFTROUND"), player.get("PLYR_DRAFTPICK"))
        roster_entry = self._roster_lookup.get(key)
        if roster_entry is not None:
            team_index = self._gm_index_map.get(pick.current_team)
            if team_index is not None:
                roster_entry["TeamIndex"] = team_index
                roster_entry["ContractStatus"] = "Signed"
                # Lets compute_team_needs tell a new early-round QB apart from
                # QBs who were already on the roster.
                roster_entry["DraftedRound"] = pick.round_1
                boost = _ROOKIE_OVR_BOOST.get(pick.round_1, 0)
                if boost and roster_entry.get("OverallRating") is not None:
                    roster_entry["OverallRating"] = int(roster_entry["OverallRating"]) + boost
        # Increment events-since-trade for the drafting team (the cooldown
        # decays one step per draft after a trade). No-op if they've never
        # traded down (no entry in the dict).
        if pick.current_team in self._events_since_trade_per_team:
            self._events_since_trade_per_team[pick.current_team] += 1
        # Track position group counts for the drafting team.
        pos = player.get("position")
        if pos:
            pos_to_group = self.data.get("max_per_position_group", {}).get("pos_to_group", {})
            grp = pos_to_group.get(pos)
            if grp:
                team_grp = self._team_pos_group_counts.setdefault(pick.current_team, {})
                team_grp[grp] = team_grp.get(grp, 0) + 1
        # The drafting team's roster just changed — invalidate only their
        # cached needs. Every other team's cache stays warm.
        self._needs_cache.pop(pick.current_team, None)
        self._invalidate_snapshot()

    def _advance(self) -> None:
        self._current_idx += 1
        self._clear_pending_offers()
        self._pick_must_select = None
        self._invalidate_snapshot()

    def _clear_pending_offers(self) -> None:
        """Invalidate cached offers + rolls. Called by `_advance` AND after any
        trade that mutates ownership of the current on-clock pick — the new
        owner needs a fresh willingness/M_down roll, and the previous offer
        list references stale ownership state.
        """
        self._pending_trade_offers = None
        self._pending_offers_for_overall = None
        self._trade_down_willing = None
        self._trade_down_m_down = None
        self._pending_force_trade = None

    def _find_player(self, player_id: str | None) -> dict[str, Any] | None:
        if not player_id:
            return None
        return self._player_by_id.get(player_id)

    def _apply_trade(self, headline_pick: PickRecord, picks_from_user: list[PickRecord],
                     team_a: str, team_b: str, initiator: str,
                     return_picks: list[PickRecord] | None = None) -> TradeRecord:
        """Move ownership of every involved pick and append a TradeRecord.

        ``headline_pick`` and any ``return_picks`` move from team_a to team_b.
        ``picks_from_user`` moves from team_b to team_a.
        """
        return_picks = return_picks or []
        for p in picks_from_user:
            p.current_team = team_a
        headline_pick.current_team = team_b
        for p in return_picks:
            p.current_team = team_b
        # Pick ownership changed — current_pick.current_team and the
        # remaining_picks/future_picks lists in the snapshot are now stale.
        self._invalidate_snapshot()
        rec = TradeRecord(
            trade_id=self._next_trade_id,
            overall_pick_traded=headline_pick.overall,
            team_a=team_a,
            team_b=team_b,
            team_a_sends=[_pick_to_dict(headline_pick)] + [_pick_to_dict(p) for p in return_picks],
            team_b_sends=[_pick_to_dict(p) for p in picks_from_user],
            initiated_by=initiator,
        )
        self._next_trade_id += 1
        self.trades.append(rec)
        return rec

    def _snapshot_for_logic(self) -> dict[str, Any]:
        """Build a read-only-ish view of state for the logic functions.

        Memoized within a pick cycle — `_record_selection` and the trade-
        application paths clear the cache via `_invalidate_snapshot`. The
        ``needs_cache`` reference is shared so logic's `_get_needs` can fill
        it once per team per cycle instead of rescanning the ~3960-row
        roster on every call.
        """
        if self._snapshot_cache is not None:
            return self._snapshot_cache
        snap = {
            "big_board": self.data["big_board"],
            "players": self.data["players"],
            "gm_info": self.data["gm_info"],
            "position_needs": self._weighted_needs,
            "pick_values": self.data["pick_values"],
            "max_per_position_group": self.data.get("max_per_position_group", {}),
            "team_pos_group_counts": {t: dict(c) for t, c in self._team_pos_group_counts.items()},
            "team_boards": self._team_boards,
            "user_team": self.user_team,
            "events_since_trade_per_team": dict(self._events_since_trade_per_team),
            "current_pick": _pick_to_dict(self.current_pick()) if self.current_pick() else None,
            "remaining_picks": [_pick_to_dict(p) for p in self._pick_order if p.selected_player_id is None],
            "future_picks": [_pick_to_dict(p) for p in self._future_picks],
            "needs_cache": self._needs_cache,
        }
        self._snapshot_cache = snap
        return snap

    def _invalidate_snapshot(self) -> None:
        """Drop the memoized snapshot so the next logic call rebuilds it."""
        self._snapshot_cache = None


def _pick_to_dict(pick: PickRecord | None) -> dict[str, Any] | None:
    if pick is None:
        return None
    return {
        "overall": pick.overall,
        "draft_slot": pick.draft_slot,
        "round": pick.round_1,
        "pick_in_round": pick.pick_in_round_1,
        "original_team": pick.original_team,
        "current_team": pick.current_team,
        "year_offset": pick.year_offset,
        "selected_player_id": pick.selected_player_id,
        "selected_player_name": pick.selected_player_name,
    }
