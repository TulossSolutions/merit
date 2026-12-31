from decimal import Decimal, InvalidOperation

from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponseRedirect, HttpResponsePermanentRedirect
from django.shortcuts import get_object_or_404,render
from django.urls import reverse
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_headers
from apps.core.seo import build_canonical_url
from apps.football.models import Player, Position, Season
from apps.rankings.models import RankingEntry
from apps.rankings.services.awards import player_merit_awards
from apps.rankings.services.queries import entries,latest_snapshot,present_movement,present_category_notices
from apps.scoring.models import PlayerSeasonScore
from apps.scoring.services.minutes import displayed_minutes
from apps.ingestion.models import PlayerIdentityAlias

SLUGS={"attackers":Position.FWD,"midfielders":Position.MID,"defenders":Position.DEF,"goalkeepers":Position.GK}
HEADLINES={Position.FWD:["goals_per90","assists_per90","shots_on_target_per90"],Position.MID:["key_passes_per90","interceptions_per90","pass_accuracy"],Position.DEF:["duel_win_rate","interceptions_per90","tackles_per90"],Position.GK:["save_percentage","saves_per90","clean_sheet_rate"]}
def ranking_index(request): return HttpResponseRedirect(reverse("ranking",args=["attackers"]))

def comparison_highlights(rows):
    for row in rows:
        if row:
            row.compare_best_score=False
            row.compare_best_metric_keys=set()
    if len(rows)!=2 or not all(rows): return
    scores=[Decimal(str(row.score)) for row in rows]
    best_score=max(scores)
    for row,value in zip(rows,scores): row.compare_best_score=value==best_score
    shared=set(rows[0].metric_breakdown) & set(rows[1].metric_breakdown)
    for key in shared:
        try:
            values=[Decimal(str(row.metric_breakdown[key]["percentile"])) for row in rows]
        except (InvalidOperation,KeyError,TypeError,ValueError):
            continue
        if any(row.metric_breakdown[key].get("percentile") is None for row in rows): continue
        best=max(values)
        for row,value in zip(rows,values):
            if value==best: row.compare_best_metric_keys.add(key)

@cache_page(300)
@vary_on_headers("HX-Request")
def ranking(request,position_slug):
    position=SLUGS.get(position_slug)
    if not position: return render(request,"404.html",status=404)
    season_slug=request.GET.get("season"); season=get_object_or_404(Season,slug=season_slug,is_published=True) if season_slug else None
    snapshot=latest_snapshot(season); page=Paginator(entries(snapshot,position)[:100],25).get_page(request.GET.get("page",1)) if snapshot else None
    headline_keys=HEADLINES[position]; headline_labels=[]
    if page:
        page.object_list=present_movement(page.object_list,snapshot)
        for key in headline_keys:
            metric=next((entry.metric_breakdown.get(key) for entry in page if entry.metric_breakdown.get(key)),None); headline_labels.append(metric.get("label",key) if metric else key.replace("_"," ").title())
        for entry in page: entry.headline_metrics=[entry.metric_breakdown.get(key) for key in headline_keys]
    role_label=dict(Position.choices)[position]
    season_label=f"{snapshot.season.name} " if snapshot else ""
    page_title=f"{season_label}{role_label} rankings"
    is_htmx=request.headers.get("HX-Request")=="true"
    context={"snapshot":snapshot,"position":position,"position_slug":position_slug,"page":page,"headline_labels":headline_labels,"seasons":Season.objects.filter(is_published=True).order_by("-starts_on"),"page_title":page_title,"is_htmx":is_htmx}
    params=[]
    if season_slug and season: params.append(("season",season.slug))
    if page and page.number>1: params.append(("page",str(page.number)))
    context["canonical_url"]=build_canonical_url(request,reverse("ranking",args=[position_slug]),params)
    context["page_description"]=(f"Explore Merit's {season_label}{role_label.lower()} football rankings. "
        "Compare player scores, key statistics and weekly movement, with every score explained.")
    template="rankings/partials/ranking_content.html" if is_htmx else "rankings/ranking_page.html"
    return render(request,template,context)
def player_detail(request,slug):
    player=get_object_or_404(Player,slug=slug)
    alias=PlayerIdentityAlias.objects.filter(alias_player=player).select_related("canonical_player").first()
    if alias:
        target=reverse("player_detail",args=[alias.canonical_player.slug])
        if request.GET: target+="?"+request.GET.urlencode()
        return HttpResponsePermanentRedirect(target)
    public_entries=list(RankingEntry.objects.filter(player=player,snapshot__is_public=True,snapshot__season__is_published=True)
        .select_related("snapshot__season","snapshot__formula","team")
        .order_by("-snapshot__season__starts_on","-snapshot__cutoff_at","-snapshot__formula__is_active","-snapshot__published_at","-snapshot_id"))
    latest_by_season={}
    for item in public_entries:
        latest_by_season.setdefault(item.snapshot.season_id,item)
    season_history=list(latest_by_season.values())
    snapshot=latest_snapshot()
    season_slug=request.GET.get("season")
    if season_slug:
        entry=next((item for item in season_history if item.snapshot.season.slug==season_slug),None)
        if entry is None: raise Http404("No published ranking for this player in that season.")
    else:
        entry=next((item for item in public_entries if snapshot and item.snapshot_id==snapshot.pk),None)
        if entry is None and season_history: entry=season_history[0]
    if entry: snapshot=entry.snapshot
    if entry: present_movement([entry],snapshot)
    if entry: present_category_notices([entry],snapshot)
    selected_season=snapshot.season if snapshot else None
    score=None
    if entry:
        appearances=PlayerSeasonScore.objects.filter(player=player,season=snapshot.season,formula=snapshot.formula,
            as_of=snapshot.cutoff_at,position=entry.position,eligible=True,minutes=entry.minutes,
            final_score=entry.score).values_list("appearances",flat=True).first()
        # Display the frozen publication, never a later or different-season calculation.
        score={"season":snapshot.season,"formula":snapshot.formula,"as_of":snapshot.cutoff_at,"eligible":True,
            "minutes":entry.minutes,"appearances":appearances,"metric_breakdown":entry.metric_breakdown,"context_summary":entry.context_summary}
    season_entries=[item for item in public_entries if entry and item.snapshot.season_id==entry.snapshot.season_id]
    weekly=[item for item in season_entries if item.snapshot.formula_id==entry.snapshot.formula_id
        and item.snapshot.coverage_summary.get("weekly_replay",{}).get("kind")=="weekly"] if entry else []
    if weekly: season_entries=weekly+[entry]
    by_cutoff={}
    for item in season_entries: by_cutoff.setdefault(item.snapshot.cutoff_at,item)
    history=[by_cutoff[key] for key in sorted(by_cutoff)]
    chart_points=[]; chart_dates=[]; chart_ranks=[]
    if history:
        low=min(item.rank for item in history); high=max(item.rank for item in history)
        first=history[0].snapshot.cutoff_at; last=history[-1].snapshot.cutoff_at; duration=(last-first).total_seconds()
        for item in history:
            x=516 if not duration else 72+(item.snapshot.cutoff_at-first).total_seconds()/duration*888
            y=150 if low==high else 40+(item.rank-low)/(high-low)*220
            chart_points.append({"x":round(x,1),"y":round(y,1),"item":item})
        chart_ranks=[{"value":rank,"y":round(150 if low==high else 40+(rank-low)/(high-low)*220,1)} for rank in dict.fromkeys((low,round((low+high)/2),high))]
        chart_dates=[chart_points[index] for index in dict.fromkeys((0,len(chart_points)//2,len(chart_points)-1))]
    required_minutes=selected_season.eligibility_minutes(snapshot.cutoff_at.date()) if score else None
    achievements=entry.context_summary.get("achievements",{}) if entry else {}
    minutes_breakdown=displayed_minutes(entry.context_summary,entry.minutes) if entry else []
    description=(f"Explore {player.name}'s {selected_season.name} football performance on Merit: "
        "positional rank, score breakdown, season history and ranking progression.") if entry else (
        f"Explore {player.name}'s football profile on Merit, including available season rankings, "
        "performance statistics and published ranking history.")
    params=[("season",selected_season.slug)] if (season_slug and selected_season) else []
    canonical_url=build_canonical_url(request,reverse("player_detail",args=[player.slug]),params)
    return render(request,"players/detail.html",{"player":player,"entry":entry,"score":score,"achievements":achievements,
        "merit_awards":player_merit_awards(player),
        "season_history":season_history,"seasons":[item.snapshot.season for item in season_history],"selected_season":selected_season,
        "minutes_breakdown":minutes_breakdown,
        "chart_points":chart_points,"chart_dates":chart_dates,"chart_ranks":chart_ranks,"required_minutes":required_minutes,"canonical_url":canonical_url,"page_title":player.name,"page_description":description})
def compare(request):
    season_slug=request.GET.get("season"); season=get_object_or_404(Season,slug=season_slug,is_published=True) if season_slug else None
    snapshot=latest_snapshot(season); players=Player.objects.none()
    if snapshot: players=Player.objects.exclude(provider_id="0").filter(ranking_entries__snapshot=snapshot).distinct().order_by("name")
    a=players.filter(slug=request.GET.get("a","")).first(); b=players.filter(slug=request.GET.get("b","")).first(); rows=[]
    for player in (a,b): rows.append(RankingEntry.objects.filter(snapshot=snapshot,player=player).select_related("player","team").first() if player and snapshot else None)
    comparison_highlights(rows)
    for row in rows:
        if not row:
            continue
        active_metrics=[]
        inactive_metrics=[]
        for key,metric in (row.metric_breakdown or {}).items():
            eff=metric.get("effective_weight") or 0
            if metric.get("active",True) is not False and eff>0:
                active_metrics.append((key,metric))
            else:
                inactive_metrics.append((key,metric))
        active_metrics.sort(key=lambda item: (-(item[1].get("effective_weight") or 0), item[1].get("label") or item[0]))
        inactive_metrics.sort(key=lambda item: item[1].get("label") or item[0])
        row.compare_active_metrics=active_metrics
        row.compare_inactive_metrics=inactive_metrics
        row.compare_achievements=(row.context_summary or {}).get("achievements") or {}
    template="players/partials/compare_workspace.html" if request.headers.get("HX-Request")=="true" else "players/compare.html"
    season_label=f"{snapshot.season.name} " if snapshot else ""
    description=(f"Compare {a.name} and {b.name}: {season_label}football performance on Merit. "
        "See scores, minutes and position-relative statistics side by side.") if a and b else (
        f"Compare players' {season_label}football performance on Merit. "
        "Select a season and players to explore scores, minutes and position-relative statistics side by side.")
    is_complete_pair=bool(a and b and a.pk!=b.pk)
    if is_complete_pair:
        params=[]
        if season_slug and snapshot: params.append(("season",snapshot.season.slug))
        params.extend([("a",a.slug),("b",b.slug)])
        canonical_url=build_canonical_url(request,reverse("compare"),params)
        page_title=f"{a.name} vs {b.name} — {season_label}Compare on Merit"
        meta_robots=None
    else:
        canonical_url=build_canonical_url(request,reverse("compare"))
        page_title="Compare players"
        meta_robots="noindex, follow" if request.GET else None
    return render(request,template,{"snapshot":snapshot,"a":a,"b":b,"rows":rows,"players":players,
        "seasons":Season.objects.filter(is_published=True).order_by("-starts_on"),
        "different_positions":a and b and a.primary_position!=b.primary_position,"canonical_url":canonical_url,"meta_robots":meta_robots,"page_title":page_title,"page_description":description})
def player_search(request):
    q=request.GET.get("q","").strip(); qs=Player.objects.none()
    if len(q)>=2:
        qs=Player.objects.exclude(provider_id="0").filter(Q(name__icontains=q)|Q(common_name__icontains=q),canonical_identity__isnull=True); position=request.GET.get("position")
        if position in Position.values: qs=qs.filter(primary_position=position)
    return render(request,"players/partials/search_results.html",{"players":qs.order_by("name")[:10]})
