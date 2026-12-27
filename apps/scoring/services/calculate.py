from collections import defaultdict
from decimal import Decimal
import logging
import math
from django.db import transaction
from apps.ingestion.services.positions import PROFILE_SOURCES, REVIEWED_PROFILE_SOURCES, award_positions
from apps.football.models import Competition, PlayerFixture, Position
from apps.scoring.models import PlayerSeasonScore
from .achievements import prepare_season_achievements,season_achievement
from .context import clamp, opponent_factor
from .minutes import competition_minutes
from apps.football.award_periods import fixtures_for_award_period

logger=logging.getLogger(__name__)

def average_percentiles(values):
    ordered=sorted(values.items(),key=lambda x:(x[1],x[0])); result={}; i=0; n=len(ordered)
    while i<n:
        j=i
        while j+1<n and ordered[j+1][1]==ordered[i][1]: j+=1
        pct=Decimal("100") if n==1 else (Decimal(i+j)/Decimal("2"))/Decimal(n-1)*Decimal("100")
        for k in range(i,j+1): result[ordered[k][0]]=pct
        i=j+1
    return result

def _f3_context_factor(row, context_overrides):
    if context_overrides and row.opponent_elo_before is not None:
        comp=row.fixture.competition_season.competition
        sw=context_overrides["stage_weights"]
        if comp.competition_type==Competition.Type.DOMESTIC_LEAGUE and comp.participant_type!=Competition.Participants.NATIONAL:
            cw=Decimal("1")
        else:
            st=(row.fixture.stage_name or row.fixture.round_name or "").lower()
            if "prelim" in st or "qualif" in st: cw=Decimal(str(sw.get("group","1.05")))
            elif "3rd" in st or "third" in st: cw=Decimal(str(sw.get("third_place","1.12")))
            elif "final" in st and not any(k in st for k in ("semi","quarter","8th","16")): cw=Decimal(str(sw["final"]))
            elif "semi" in st: cw=Decimal(str(sw["semi"]))
            elif "quarter" in st: cw=Decimal(str(sw["quarter"]))
            elif any(k in st for k in ("round of 16","last 16","8th","round-of-16")): cw=Decimal(str(sw["r16"]))
            elif "playoff" in st or "play-off" in st: cw=Decimal(str(sw["playoff"]))
            else: cw=Decimal(str(sw["group"]))
        return clamp(opponent_factor(row.opponent_elo_before)*(row.league_factor or Decimal("1"))*cw,"0.85",str(context_overrides["max_factor"]))
    return row.context_factor or Decimal("1")

def _blended_z_percentiles(values, direction="positive", z_span=Decimal("4"), z_blend=Decimal("0.5")):
    if not values: return {}
    pcts=average_percentiles(values)
    floats=[float(v) for v in values.values()]
    n=len(floats); mean=sum(floats)/n
    var=sum((x-mean)**2 for x in floats)/n
    std=math.sqrt(var) if var>1e-12 else 0.0
    span=float(z_span); blend=z_blend; inv_blend=Decimal("1")-blend
    out={}
    for pid,val in values.items():
        pct_dir=(Decimal("100")-pcts[pid]) if direction=="negative" else pcts[pid]
        if std>0.0:
            z=(float(val)-mean)/std
            if direction=="negative": z=-z
            z100=Decimal(str(max(0.0,min(100.0,50.0+(50.0/span)*z))))
        else:
            z100=Decimal("50")
        out[pid]=inv_blend*pct_dir+blend*z100
    return out

def _piecewise_availability(minutes, curve, progress):
    t1=max(Decimal("270"),Decimal(str(curve["target_minutes"]))*progress)
    t2=max(t1+Decimal("1"),Decimal(str(curve["max_minutes"]))*progress)
    ts=Decimal(str(curve["target_score"]))
    mins=Decimal(minutes)
    if mins<=t1:
        return mins/t1*ts
    return min(Decimal("100"),ts+(mins-t1)/(t2-t1)*(Decimal("100")-ts))

def _aggregate_components(rows, metric, source_key, award_position=None, context_overrides=None, metrics_by_pf=None):
    if metric["aggregation"]=="DERIVED_RATE" and source_key=="clean_sheet":
        eligible=[r for r in rows if (award_position==Position.GK or (award_position is None and r.position==Position.GK)) and r.minutes>=60]
        if not eligible: return None
        clean=sum(1 for r in eligible if (r.team_id==r.fixture.home_team_id and r.fixture.away_score==0) or (r.team_id==r.fixture.away_team_id and r.fixture.home_score==0))
        return ("RATE", Decimal(clean), Decimal(len(eligible)))
    available=[]
    if metrics_by_pf is not None:
        for row in rows:
            item=metrics_by_pf.get(row.pk,{}).get(source_key)
            if item: available.append((row,item))
    else:
        for row in rows:
            item=next((m for m in row.metrics.all() if m.metric_key==source_key and m.is_available),None)
            if item: available.append((row,item))
    if not available: return None
    agg=metric["aggregation"]
    if agg=="RATE":
        numerator=sum((m.numerator for _,m in available if m.numerator is not None),Decimal("0"))
        denominator=sum((m.denominator for _,m in available if m.denominator is not None),Decimal("0"))
        return ("RATE", numerator, denominator)
    if metric.get("tracked_minutes_denominator"):
        denom_minutes=sum(r.minutes for r,_ in available)
    else:
        denom_minutes=sum(r.minutes for r in rows)
    if not denom_minutes: return None
    use_ctx=bool(metric.get("context_adjust") and agg=="COUNT_PER90")
    total=sum(((m.value or Decimal("0"))*(_f3_context_factor(r,context_overrides) if use_ctx else Decimal("1")) for r,m in available),Decimal("0"))
    return ("COUNT", total, Decimal(denom_minutes))

def _aggregate(rows,metric,award_position=None):
    key=metric["source"]; available=[]; minutes=sum(r.minutes for r in rows)
    if metric["aggregation"]=="DERIVED_RATE" and key=="clean_sheet":
        eligible=[r for r in rows if (award_position==Position.GK or (award_position is None and r.position==Position.GK)) and r.minutes>=60]
        if not eligible:return None
        clean=sum(1 for r in eligible if (r.team_id==r.fixture.home_team_id and r.fixture.away_score==0) or (r.team_id==r.fixture.away_team_id and r.fixture.home_score==0))
        return Decimal(clean)/Decimal(len(eligible))
    for row in rows:
        item=next((m for m in row.metrics.all() if m.metric_key==key and m.is_available),None)
        if item: available.append((row,item))
    if not available or not minutes:return None
    agg=metric["aggregation"]
    if agg=="RATE":
        numerator=sum((m.numerator for _,m in available if m.numerator is not None),Decimal("0")); denominator=sum((m.denominator for _,m in available if m.denominator is not None),Decimal("0"))
        return numerator/denominator if denominator else None
    total=sum(((m.value or Decimal("0"))*(r.context_factor or Decimal("1")) if metric.get("context_adjust") and agg=="COUNT_PER90" else (m.value or Decimal("0")) for r,m in available),Decimal("0"))
    return total/Decimal(minutes)*Decimal("90")

def _compute_blended_position_scores(position, player_rows, formula, season, as_of, profile_based, profiles, prepared_achievements):
    configs=formula.config
    progress=season.progress(as_of.date())
    metrics_cfg=configs["positions"][position]["metrics"]
    pop180=[pid for pid,items in player_rows.items() if sum(x.minutes for x in items)>=180]
    cohort_min=max(180,round(int(configs.get("cohort_min_minutes",450))*progress))
    cohort=[pid for pid,items in player_rows.items() if sum(x.minutes for x in items)>=cohort_min]
    threshold=Decimal(str(configs["coverage_threshold"]))
    context_overrides=configs.get("context_overrides")
    shrinkage=configs.get("shrinkage") or {"count_minutes":450,"rate_prior":20,"clean_sheet_prior":10,"penalty_prior":4}
    z_blend=Decimal(str(configs.get("z_blend","0.5")))
    z_span=Decimal(str(configs.get("z_span","4.0")))
    avail_curve=configs.get("availability_curve")
    elig_minutes=season.eligibility_minutes(as_of.date())

    # Pre-index available metrics once per PlayerFixture to avoid O(M * K) scans
    metrics_by_pf={
        r.pk:{m.metric_key:m for m in r.metrics.all() if m.is_available}
        for items in player_rows.values()
        for r in items
    }

    # Resolve preferred_source -> source fallback per metric using pop180 coverage
    source_used={}; coverage={}; active={}
    components={pid:{} for pid in player_rows}
    raw_display={pid:{} for pid in player_rows}
    for metric in metrics_cfg:
        key=metric["key"]; primary=metric["source"]; preferred=metric.get("preferred_source")
        chosen=primary
        if preferred:
            pref_comp={pid:_aggregate_components(player_rows[pid],metric,preferred,position if profile_based else None,context_overrides,metrics_by_pf=metrics_by_pf) for pid in pop180}
            pref_nonnull=sum(1 for pid in pop180 if pref_comp[pid] is not None and (pref_comp[pid][0]!="RATE" or pref_comp[pid][2]>0))
            pref_cov=(Decimal(pref_nonnull)/Decimal(len(pop180))) if pop180 else Decimal("0")
            if pref_cov>=threshold:
                chosen=preferred
        source_used[key]=chosen
        for pid,items in player_rows.items():
            comp=_aggregate_components(items,metric,chosen,position if profile_based else None,context_overrides,metrics_by_pf=metrics_by_pf)
            components[pid][key]=comp
            if comp is None:
                raw_display[pid][key]=None
            elif comp[0]=="RATE":
                raw_display[pid][key]=(comp[1]/comp[2]) if comp[2]>0 else None
            else:
                raw_display[pid][key]=(comp[1]/comp[2]*Decimal("90")) if comp[2]>0 else None
        cov=(Decimal(sum(raw_display[pid][key] is not None for pid in pop180))/Decimal(len(pop180))) if pop180 else Decimal("0")
        is_act=cov>=threshold
        if not is_act and metric.get("include_zero_denominator_as_prior"):
            any_tracked=sum(1 for pid in pop180 if components[pid][key] is not None)
            if pop180 and (Decimal(any_tracked)/Decimal(len(pop180)))>=threshold:
                is_act=True
        if is_act and metric["aggregation"] in ("COUNT_PER90","NEGATIVE_COUNT_PER90") and not metric.get("tracked_minutes_denominator"):
            for pid,items in player_rows.items():
                if components[pid][key] is None:
                    minutes=sum(x.minutes for x in items)
                    if minutes>0:
                        components[pid][key]=("COUNT", Decimal("0"), Decimal(minutes))
                        raw_display[pid][key]=Decimal("0")
        active[key]=is_act
        coverage[key]={"coverage":float(cov),"active":is_act,"source_used":chosen}

    total_weight=sum((Decimal(str(m["weight"])) for m in metrics_cfg if active[m["key"]]),Decimal("0"))
    cohort_scores={}
    for metric in metrics_cfg:
        key=metric["key"]
        if not active[key]:
            cohort_scores[key]={}
            continue
        agg=metric["aggregation"]
        if agg=="DERIVED_RATE" and source_used[key]=="clean_sheet":
            sn=sum((components[pid][key][1] for pid in cohort if components[pid][key] is not None and components[pid][key][2]>0),Decimal("0"))
            sd=sum((components[pid][key][2] for pid in cohort if components[pid][key] is not None and components[pid][key][2]>0),Decimal("0"))
            prior=(sn/sd) if sd>0 else Decimal("0")
            k=Decimal(str(metric.get("rate_prior",shrinkage["clean_sheet_prior"])))
            vals={pid:(components[pid][key][1]+k*prior)/(components[pid][key][2]+k) for pid in cohort if components[pid][key] is not None and components[pid][key][2]>0}
        elif agg=="RATE":
            sn=sum((components[pid][key][1] for pid in cohort if components[pid][key] is not None and components[pid][key][2]>0),Decimal("0"))
            sd=sum((components[pid][key][2] for pid in cohort if components[pid][key] is not None and components[pid][key][2]>0),Decimal("0"))
            prior=(sn/sd) if sd>0 else Decimal("0.20")
            k=Decimal(str(metric.get("rate_prior",shrinkage["rate_prior"])))
            include_zero=bool(metric.get("include_zero_denominator_as_prior"))
            vals={}
            for pid in cohort:
                comp=components[pid][key]
                if comp is not None and comp[2]>0:
                    vals[pid]=(comp[1]+k*prior)/(comp[2]+k)
                elif include_zero:
                    vals[pid]=prior
        else:
            st=sum((components[pid][key][1] for pid in cohort if components[pid][key] is not None and components[pid][key][2]>0),Decimal("0"))
            sm=sum((components[pid][key][2] for pid in cohort if components[pid][key] is not None and components[pid][key][2]>0),Decimal("0"))
            prior_rate=(st/sm*Decimal("90")) if sm>0 else Decimal("0")
            m0=Decimal(str(shrinkage["count_minutes"]))*progress
            vals={pid:(components[pid][key][1]+prior_rate*(m0/Decimal("90")))/(components[pid][key][2]+m0)*Decimal("90") for pid in cohort if components[pid][key] is not None and components[pid][key][2]>0}
        cohort_scores[key]=_blended_z_percentiles(vals,direction=metric["direction"],z_span=z_span,z_blend=z_blend)

    output=[]
    for pid,items in player_rows.items():
        minutes=sum(x.minutes for x in items)
        eligible=minutes>=elig_minutes and total_weight>0
        breakdown={}; perf_sum=Decimal("0"); used_weight=Decimal("0")
        for metric in metrics_cfg:
            key=metric["key"]; base=Decimal(str(metric["weight"]))
            effective=base/total_weight if active[key] and total_weight else Decimal("0")
            score_val=cohort_scores[key].get(pid)
            if score_val is not None:
                perf_sum+=score_val*effective
                used_weight+=effective
            breakdown[key]={
                "label":metric["label"],
                "raw_value":float(raw_display[pid][key]) if raw_display[pid][key] is not None else None,
                "percentile":float(score_val) if score_val is not None else None,
                "base_weight":float(base),
                "effective_weight":float(effective),
                "active":active[key],
                "direction":metric["direction"],
                "source_used":source_used[key],
            }
        performance=(perf_sum/used_weight) if used_weight>0 else Decimal("0")
        if avail_curve:
            availability=_piecewise_availability(minutes,avail_curve,progress)
        else:
            availability=min(Decimal("100"),Decimal(minutes)/Decimal(season.availability_target_minutes(as_of.date()))*Decimal("100"))
        final=performance*Decimal(str(configs["performance_weight"]))+availability*Decimal(str(configs["availability_weight"])) if eligible else None
        achievement,achievement_breakdown=season_achievement(items[0].player,season,as_of,configs.get("achievements"),prepared_achievements)
        if final is not None and achievement is not None:
            weight=Decimal(str(configs["achievements"]["weight"]))
            final=final*(1-weight)+achievement*weight
        contexts=[x for x in items if x.context_factor is not None]
        summary={
            "average_opponent_elo":float(sum((x.opponent_elo_before for x in contexts),Decimal("0"))/len(contexts)) if contexts else None,
            "average_context_factor":float(sum((_f3_context_factor(x,context_overrides) for x in contexts),Decimal("0"))/len(contexts)) if contexts else None,
            "domestic_minutes":sum(x.minutes for x in items if x.fixture.competition_season.competition.competition_type==Competition.Type.DOMESTIC_LEAGUE),
            "ucl_minutes":sum(x.minutes for x in items if x.fixture.competition_season.competition.competition_type==Competition.Type.UCL),
        }
        summary["competition_minutes"]=competition_minutes(items)
        if configs.get("achievements"):
            summary["achievements"]={**achievement_breakdown,"score":str(achievement) if achievement is not None else None}
        if profile_based:
            summary["award_position"]=profiles[pid]
        score,_=PlayerSeasonScore.objects.update_or_create(
            season=season,player_id=pid,formula=formula,as_of=as_of,
            defaults={
                "position":position,"eligible":eligible,"minutes":minutes,"appearances":len(items),
                "performance_score":performance if total_weight else None,"availability_score":availability,
                "achievement_score":achievement,"achievement_breakdown":achievement_breakdown,"final_score":final,
                "metric_breakdown":breakdown,"coverage_breakdown":coverage,"context_summary":summary,
            },
        )
        output.append(score)
    return output

@transaction.atomic
def recompute_scores(season,formula,as_of):
    logger.info("score_calculation_start season=%s formula=%s cutoff=%s",season.slug,formula.version,as_of)
    prepared_achievements=prepare_season_achievements(season,as_of,formula.config.get("achievements"))
    rows=PlayerFixture.objects.filter(fixture__in=fixtures_for_award_period(season),fixture__competition_season__competition__is_tracked=True,fixture__status="FINISHED",fixture__starts_at__lte=as_of,fixture__stats_ingested_at__isnull=False).select_related("fixture","fixture__competition_season__competition","player").prefetch_related("metrics").order_by("fixture__starts_at","fixture_id","player_id")
    rows=list(rows)
    profile_based=formula.config.get("position_source") in PROFILE_SOURCES
    profiles={}
    if profile_based:
        profiles=award_positions({row.player_id for row in rows},
            reviewed=formula.config["position_source"] in REVIEWED_PROFILE_SOURCES,
            overrides=formula.config.get("position_overrides"))
    grouped=defaultdict(list)
    for row in rows:
        position=profiles[row.player_id]["position"] if profile_based else row.position
        grouped[(position,row.player_id)].append(row)
    configs=formula.config; output=[]
    if profile_based:
        for (position,pid),items in grouped.items():
            if position!=Position.UNKNOWN: continue
            score,_=PlayerSeasonScore.objects.update_or_create(season=season,player_id=pid,formula=formula,as_of=as_of,defaults={
                "position":Position.UNKNOWN,"eligible":False,"minutes":sum(row.minutes for row in items),"appearances":len(items),
                "performance_score":None,"availability_score":None,"final_score":None,"achievement_score":None,"achievement_breakdown":{},
                "metric_breakdown":{},"coverage_breakdown":{},"context_summary":{"award_position":profiles[pid]}})
            output.append(score)
    use_blended=configs.get("scoring_method","percentile")=="blended_z_percentile"
    for position in (Position.GK,Position.DEF,Position.MID,Position.FWD):
        player_rows={pid:items for (pos,pid),items in grouped.items() if pos==position}
        if use_blended:
            output.extend(_compute_blended_position_scores(position,player_rows,formula,season,as_of,profile_based,profiles,prepared_achievements))
            continue
        aggregate={pid:{} for pid in player_rows}
        for pid,items in player_rows.items():
            for metric in configs["positions"][position]["metrics"]: aggregate[pid][metric["key"]]=_aggregate(items,metric,position if profile_based else None)
        population=[pid for pid,items in player_rows.items() if sum(x.minutes for x in items)>=180]
        active={}; coverage={}
        for metric in configs["positions"][position]["metrics"]:
            cov=(Decimal(sum(aggregate[p][metric["key"]] is not None for p in population))/Decimal(len(population))) if population else Decimal("0")
            active[metric["key"]]=cov>=Decimal(str(configs["coverage_threshold"])); coverage[metric["key"]]={"coverage":float(cov),"active":active[metric["key"]]}
        total_weight=sum((Decimal(str(m["weight"])) for m in configs["positions"][position]["metrics"] if active[m["key"]]),Decimal("0"))
        percentiles={}
        for metric in configs["positions"][position]["metrics"]:
            vals={pid:data[metric["key"]] for pid,data in aggregate.items() if data[metric["key"]] is not None}
            percentiles[metric["key"]]=average_percentiles(vals) if active[metric["key"]] else {}
        for pid,items in player_rows.items():
            minutes=sum(x.minutes for x in items); eligible=minutes>=season.eligibility_minutes(as_of.date()) and total_weight>0; breakdown={}; performance=Decimal("0")
            for metric in configs["positions"][position]["metrics"]:
                key=metric["key"]; base=Decimal(str(metric["weight"])); effective=base/total_weight if active[key] and total_weight else Decimal("0"); pct=percentiles[key].get(pid)
                score=(Decimal("100")-pct if metric["direction"]=="negative" and pct is not None else pct)
                if score is not None: performance+=score*effective
                breakdown[key]={"label":metric["label"],"raw_value":float(aggregate[pid][key]) if aggregate[pid][key] is not None else None,"percentile":float(score) if score is not None else None,"base_weight":float(base),"effective_weight":float(effective),"active":active[key],"direction":metric["direction"]}
            availability=min(Decimal("100"),Decimal(minutes)/Decimal(season.availability_target_minutes(as_of.date()))*Decimal("100")); final=performance*Decimal(str(configs["performance_weight"]))+availability*Decimal(str(configs["availability_weight"])) if eligible else None
            achievement,achievement_breakdown=season_achievement(items[0].player,season,as_of,configs.get("achievements"),prepared_achievements)
            if final is not None and achievement is not None:
                weight=Decimal(str(configs["achievements"]["weight"]))
                final=final*(1-weight)+achievement*weight
            contexts=[x for x in items if x.context_factor is not None]
            summary={"average_opponent_elo":float(sum((x.opponent_elo_before for x in contexts),Decimal("0"))/len(contexts)) if contexts else None,"average_context_factor":float(sum((x.context_factor for x in contexts),Decimal("0"))/len(contexts)) if contexts else None,"domestic_minutes":sum(x.minutes for x in items if x.fixture.competition_season.competition.competition_type==Competition.Type.DOMESTIC_LEAGUE),"ucl_minutes":sum(x.minutes for x in items if x.fixture.competition_season.competition.competition_type==Competition.Type.UCL)}
            summary["competition_minutes"]=competition_minutes(items)
            if configs.get("achievements"):
                summary["achievements"]={**achievement_breakdown,"score":str(achievement) if achievement is not None else None}
            if profile_based:
                summary["award_position"]=profiles[pid]
            score,_=PlayerSeasonScore.objects.update_or_create(season=season,player_id=pid,formula=formula,as_of=as_of,defaults={"position":position,"eligible":eligible,"minutes":minutes,"appearances":len(items),"performance_score":performance if total_weight else None,"availability_score":availability,"achievement_score":achievement,"achievement_breakdown":achievement_breakdown,"final_score":final,"metric_breakdown":breakdown,"coverage_breakdown":coverage,"context_summary":summary}); output.append(score)
    logger.info("score_calculation_complete season=%s formula=%s players=%s",season.slug,formula.version,len(output)); return output
