"""Resolve award positions without changing retained API evidence."""
import re
from django.core.exceptions import ValidationError
from django.db.models import Sum
from apps.football.models import PlayerFixture,Position
from apps.ingestion.models import PlayerIdentityAlias,PlayerPositionProfile,ReviewedPlayerPosition

PROFILE_SOURCES={"api_football_profile","api_football_profile_with_reviewed_fallback","provider_profile","provider_profile_with_reviewed_fallback","consensus_profile_with_reviewed_fallback"}
REVIEWED_PROFILE_SOURCES={"api_football_profile_with_reviewed_fallback","provider_profile_with_reviewed_fallback","consensus_profile_with_reviewed_fallback"}
CONSENSUS_PROFILE_SOURCES={"consensus_profile_with_reviewed_fallback"}

def validate_position_overrides(overrides):
    if not isinstance(overrides,dict): raise ValueError("Position overrides must be an audited mapping")
    fields={"position","reviewer","source_path","source_sha256"}
    for identity,review in overrides.items():
        if not isinstance(identity,str) or not re.fullmatch(r"(?:api_football|bzzoiro):[1-9][0-9]*",identity):
            raise ValueError("Position overrides require a nonzero supported-provider player identity")
        if not isinstance(review,dict) or set(review)!=fields:
            raise ValueError("Position overrides require position, reviewer, source_path and source_sha256")
        if review["position"] not in (Position.GK,Position.DEF,Position.MID,Position.FWD):
            raise ValueError("Position overrides require a known award category")
        if not isinstance(review["reviewer"],str) or not review["reviewer"].strip():
            raise ValueError("Position overrides require an explicit reviewer")
        if not isinstance(review["source_path"],str) or not re.fullmatch(r"docs/[a-zA-Z0-9_-]+\.md",review["source_path"]):
            raise ValueError("Position overrides require a source document in docs/")
        if not isinstance(review["source_sha256"],str) or not re.fullmatch(r"[0-9a-f]{64}",review["source_sha256"]):
            raise ValueError("Position overrides require a source SHA-256")


def active_position_overrides():
    from apps.scoring.models import ScoringFormula
    config=ScoringFormula.objects.filter(is_active=True).values_list("config",flat=True).first() or {}
    overrides=config.get("position_overrides",{})
    validate_position_overrides(overrides)
    return overrides

def latest_reviews(player_ids=None):
    rows=ReviewedPlayerPosition.objects.exclude(player__provider_id="0").select_related("player").order_by("-reviewed_at","-pk")
    if player_ids is not None: rows=rows.filter(player_id__in=player_ids)
    result={}
    for row in rows: result.setdefault(row.player_id,row)
    return result

def _consensus_inputs(player_ids):
    known=(Position.GK,Position.DEF,Position.MID,Position.FWD)
    alias_rows=list(
        PlayerIdentityAlias.objects.filter(canonical_player_id__in=player_ids,alias_player__provider="bzzoiro")
        .select_related("alias_player")
        .order_by("-pk")
        .values_list("canonical_player_id","alias_player_id","alias_player__provider_id")
    )
    alias_player_ids={ap_id for _,ap_id,_ in alias_rows}
    bzz_profs={}
    if alias_player_ids:
        bzz_profs=dict(
            PlayerPositionProfile.objects.filter(player_id__in=alias_player_ids,position__in=known)
            .values_list("player_id","position")
        )
    bzz_alias_pos={}
    for cid,ap_id,ap_provider_id in alias_rows:
        if cid not in bzz_alias_pos and ap_id in bzz_profs:
            bzz_alias_pos[cid]=(bzz_profs[ap_id],ap_provider_id)
    pos_totals={}
    qs=(
        PlayerFixture.objects.filter(
            player_id__in=player_ids,
            fixture__competition_season__competition__is_tracked=True,
            fixture__status="FINISHED",
            fixture__stats_ingested_at__isnull=False,
            position__in=known,
        )
        .values("player_id","position")
        .annotate(pos_min=Sum("minutes"))
    )
    for row in qs:
        pos_totals.setdefault(row["player_id"],{})[row["position"]]=int(row["pos_min"] or 0)
    career_maj={}
    for pid,counts in pos_totals.items():
        tot=sum(counts.values())
        if tot<=0: continue
        maj_pos,maj_min=max(counts.items(),key=lambda kv:(kv[1],kv[0]))
        career_maj[pid]=(maj_pos,maj_min/tot,tot)
    return bzz_alias_pos,career_maj

def award_positions(player_ids,reviewed=False,overrides=None,consensus=False):
    overrides={} if overrides is None else overrides
    validate_position_overrides(overrides)
    profiles={row.player_id:row for row in PlayerPositionProfile.objects.filter(player_id__in=player_ids)
        .select_related("source_payload","player").only("player_id","player__provider","player__provider_id","position","provider_position","checked_at","reason",
            "source_payload_id","source_payload__provider","source_payload__payload_sha256")}
    missing=set(player_ids)-profiles.keys()
    if missing: raise ValidationError(f"Verified player profile lookup required for {len(missing)} players")
    reviews=latest_reviews(player_ids) if reviewed else {}
    bzz_alias_pos,career_maj=_consensus_inputs(player_ids) if consensus else ({},{})
    result={}
    for pid,profile in profiles.items():
        if profile.position!=Position.UNKNOWN and (not profile.source_payload_id or profile.reason):
            raise ValidationError("Known award positions require verified profile payload evidence")
        source_label="bzzoiro.players.position" if (profile.source_payload and profile.source_payload.provider=="bzzoiro") else "api_football.players/profiles.position"
        evidence={"source":source_label,"position":profile.position,
            "provider_position":profile.provider_position,"checked_at":profile.checked_at.isoformat(),
            "payload_sha256":profile.source_payload.payload_sha256 if profile.source_payload else None,
            "policy":"current_profile_all_imported_seasons"}
        if profile.position==Position.UNKNOWN: evidence["reason"]=profile.reason
        override=overrides.get(f"{profile.player.provider}:{profile.player.provider_id}")
        if reviewed and profile.player.provider_id=="0":
            evidence.update(position=Position.UNKNOWN,reason="invalid_provider_player_id")
        elif override:
            evidence={"source":"manual_position_override",**override,"profile_position":profile.position,
                "provider_position":profile.provider_position,"profile_checked_at":profile.checked_at.isoformat(),
                "profile_payload_sha256":evidence["payload_sha256"],"policy":"owner_override_all_imported_seasons"}
        elif profile.position==Position.UNKNOWN and pid in reviews:
            review=reviews[pid]
            if review.position not in (Position.GK,Position.DEF,Position.MID,Position.FWD):
                raise ValidationError("Reviewed positions must use a known award category")
            evidence={"source":"manual_reviewed_position","position":review.position,"reviewer":review.reviewer,
                "checked_at":review.reviewed_at.isoformat(),"source_path":review.source_path,"source_sha256":review.source_sha256,
                "profile_payload_sha256":evidence["payload_sha256"],"policy":"reviewed_fallback_all_imported_seasons"}
        elif consensus and profile.position!=Position.UNKNOWN:
            cm=career_maj.get(pid)
            cm_meta={"position":cm[0],"share":round(cm[1],4),"minutes":cm[2]} if cm else None
            if pid in bzz_alias_pos:
                bpos,bpid=bzz_alias_pos[pid]
                if bpos!=profile.position and (not cm or cm[2]<900 or cm[0]==bpos):
                    evidence.update(
                        source="bzzoiro_consensus_profile",
                        position=bpos,
                        profile_position=profile.position,
                        bzzoiro_player_id=bpid,
                        bzzoiro_position=bpos,
                        career_majority=cm_meta,
                        policy="consensus_profile_all_imported_seasons",
                    )
            elif cm and cm[2]>=900 and cm[0]!=profile.position:
                maj_pos,share,_=cm
                flip=(share>=0.95) if (profile.position==Position.FWD and maj_pos==Position.MID) else (share>=0.70)
                if flip:
                    evidence.update(
                        source="career_match_consensus",
                        position=maj_pos,
                        profile_position=profile.position,
                        career_majority=cm_meta,
                        policy="consensus_profile_all_imported_seasons",
                    )
        result[pid]=evidence
    return result
