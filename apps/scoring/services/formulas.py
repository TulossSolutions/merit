import hashlib
import json
import re
from decimal import Decimal, InvalidOperation

VALID_AGGREGATIONS={"COUNT_PER90","RATE","NEGATIVE_COUNT_PER90","DERIVED_RATE","DERIVED_MEAN","SIGNED_PER90"}
VALID_DIRECTIONS={"positive","negative"}
VALID_SCORING_METHODS={"percentile","blended_z_percentile"}
KNOWN_METRICS={"goals_per90","assists_per90","shots_on_target_per90","key_passes_per90","successful_dribbles_per90","duel_win_rate","goal_conversion_rate","accurate_passes_per90","pass_accuracy","interceptions_per90","tackles_per90","tackles_won_per90","aerial_duel_win_rate","clearances_per90","recoveries_per90","errors_leading_to_goal_per90","save_percentage","saves_per90","clean_sheet_rate","goals_conceded_per90","penalties_saved_per90","long_pass_accuracy","accurate_long_passes_per90","expected_goals_per90","expected_assists_per90","goals_minus_xg_per90","total_progression_per90","goals_prevented_per90","penalty_save_rate","blocks_per90","challenges_lost_per90","disciplinary_cards_per90","team_goals_conceded_per_match","goal_involvements_per90","chances_created_per90"}
SEMVER=re.compile(r"^\d+\.\d+$")

def _finite_decimal(value,label):
    try:
        dec=Decimal(str(value))
    except (InvalidOperation,TypeError,ValueError):
        raise ValueError(f"Invalid numeric value for {label}") from None
    if not dec.is_finite():
        raise ValueError(f"Non-finite numeric value for {label}")
    return dec

def canonical_bytes(config): return json.dumps(config,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
def validate_formula(config):
    from .achievements import validate_achievement_config
    from apps.ingestion.services.positions import PROFILE_SOURCES,validate_position_overrides
    validate_achievement_config(config.get("achievements"))
    if config.get("position_source","match") not in ({"match"}|PROFILE_SOURCES):
        raise ValueError("Unsupported award position source")
    overrides=config.get("position_overrides",{})
    validate_position_overrides(overrides)
    if overrides and config.get("position_source") not in PROFILE_SOURCES:
        raise ValueError("Position overrides require profile-based award categories")
    if not SEMVER.match(config.get("version","")): raise ValueError("Formula version must use major.minor format")
    if set(config.get("positions",{})) != {"GK","DEF","MID","FWD"}: raise ValueError("Formula requires exactly GK, DEF, MID and FWD")
    if not 0 <= Decimal(str(config.get("coverage_threshold"))) <= 1: raise ValueError("Invalid coverage threshold")
    if "min_domestic_league_coverage" in config:
        mdlc=_finite_decimal(config["min_domestic_league_coverage"],"min_domestic_league_coverage")
        if not 0 <= mdlc <= 1: raise ValueError("min_domestic_league_coverage must lie in [0, 1]")
    if abs(Decimal(str(config["performance_weight"]))+Decimal(str(config["availability_weight"]))-1)>Decimal("1e-9"): raise ValueError("Final weights must sum to 1")
    scoring_method=config.get("scoring_method","percentile")
    if scoring_method not in VALID_SCORING_METHODS:
        raise ValueError(f"Unsupported scoring_method: {scoring_method}")
    if "z_blend" in config:
        zb=_finite_decimal(config["z_blend"],"z_blend")
        if not 0 <= zb <= 1: raise ValueError("z_blend must lie in [0, 1]")
    if "z_span" in config:
        if _finite_decimal(config["z_span"],"z_span") <= 0: raise ValueError("z_span must be positive")
    if "cohort_min_minutes" in config:
        cmm=config["cohort_min_minutes"]
        if isinstance(cmm,bool) or not isinstance(cmm,int) or cmm < 180:
            raise ValueError("cohort_min_minutes must be an integer >= 180")
    if "shrinkage" in config:
        sh=config["shrinkage"]
        required_sh={"count_minutes","rate_prior","clean_sheet_prior","penalty_prior"}
        if not isinstance(sh,dict) or not required_sh.issubset(sh):
            raise ValueError("shrinkage requires count_minutes, rate_prior, clean_sheet_prior and penalty_prior")
        for key in required_sh:
            if _finite_decimal(sh[key],f"shrinkage.{key}") < 0:
                raise ValueError(f"shrinkage.{key} must be nonnegative")
    if "availability_curve" in config:
        ac=config["availability_curve"]
        if not isinstance(ac,dict) or ac.get("type")!="piecewise":
            raise ValueError("availability_curve requires type='piecewise'")
        tm=_finite_decimal(ac.get("target_minutes"),"availability_curve.target_minutes")
        mm=_finite_decimal(ac.get("max_minutes"),"availability_curve.max_minutes")
        ts=_finite_decimal(ac.get("target_score"),"availability_curve.target_score")
        if not (0 < tm < mm) or not (0 < ts <= 100):
            raise ValueError("Invalid availability_curve bounds")
    if "context_overrides" in config:
        co=config["context_overrides"]
        if not isinstance(co,dict) or "max_factor" not in co or not isinstance(co.get("stage_weights"),dict) or not co["stage_weights"]:
            raise ValueError("context_overrides requires max_factor and stage_weights")
        if _finite_decimal(co["max_factor"],"context_overrides.max_factor") < 1:
            raise ValueError("context_overrides.max_factor must be >= 1")
        if "opponent_elo_divisor" in co and _finite_decimal(co["opponent_elo_divisor"],"context_overrides.opponent_elo_divisor") <= 0:
            raise ValueError("context_overrides.opponent_elo_divisor must be positive")
        if "opponent_elo_min" in co:
            elo_min=_finite_decimal(co["opponent_elo_min"],"context_overrides.opponent_elo_min")
            if elo_min <= 0:
                raise ValueError("context_overrides.opponent_elo_min must be positive")
            if "opponent_elo_max" in co and _finite_decimal(co["opponent_elo_max"],"context_overrides.opponent_elo_max") < elo_min:
                raise ValueError("context_overrides.opponent_elo_max must be >= opponent_elo_min")
        elif "opponent_elo_max" in co and _finite_decimal(co["opponent_elo_max"],"context_overrides.opponent_elo_max") <= 0:
            raise ValueError("context_overrides.opponent_elo_max must be positive")
        for st_key,st_val in co["stage_weights"].items():
            if not isinstance(st_key,str) or _finite_decimal(st_val,f"context_overrides.stage_weights.{st_key}") <= 0:
                raise ValueError(f"Invalid context_overrides stage weight: {st_key}")
    for position,data in config["positions"].items():
        total=Decimal("0")
        for metric in data["metrics"]:
            weight=Decimal(str(metric["weight"])); total+=weight
            if metric.get("key") not in KNOWN_METRICS: raise ValueError(f"Unknown metric {metric.get('key')} in {position}")
            if weight<0 or metric["aggregation"] not in VALID_AGGREGATIONS or metric["direction"] not in VALID_DIRECTIONS: raise ValueError(f"Invalid metric in {position}")
            if metric.get("context_adjust") and metric["aggregation"] in {"SIGNED_PER90","NEGATIVE_COUNT_PER90"}:
                raise ValueError(f"context_adjust is forbidden on {metric['aggregation']} metric {metric.get('key')} in {position}")
            if "tracked_minutes_denominator" in metric and not isinstance(metric["tracked_minutes_denominator"],bool):
                raise ValueError(f"tracked_minutes_denominator must be a boolean for {metric.get('key')} in {position}")
            for flag in ("stage_weighted","opponent_adjust_inverse","include_zero_denominator_as_prior"):
                if flag in metric and not isinstance(metric[flag],bool):
                    raise ValueError(f"{flag} must be a boolean for {metric.get('key')} in {position}")
        if abs(total-1)>Decimal("1e-9"): raise ValueError(f"Weights for {position} sum to {total}")
    return hashlib.sha256(canonical_bytes(config)).hexdigest()
