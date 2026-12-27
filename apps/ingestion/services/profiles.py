"""Quota-bounded, cached profile positions. No calls are made by public views."""
from datetime import date, timedelta
import hashlib
import json

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.football.models import Player, PlayerFixture, Position
from apps.ingestion.models import PlayerPositionProfile, ProviderSyncState, RawProviderPayload
from apps.ingestion.providers.base import ProviderRequestLimitReached
from apps.ingestion.providers.positions import normalize_position
from .positions import active_position_overrides,latest_reviews


class ProfileCatalogue:
    def __init__(self, provider, *, now=None, expired=lambda: False, report=print):
        self.provider=provider
        self.now=now or timezone.now()
        self.expired=expired
        self.report=report
        self.state,_=ProviderSyncState.objects.get_or_create(provider=provider.provider_name,sync_key="player-profile-catalogue")
        self.index={}

    def remember(self, raw):
        for row in raw.payload["response"]:
            player=row["player"]
            self.index[str(player["id"])]=(player.get("position") or "",raw.pk,raw.received_at)

    def sync(self):
        meta=dict(self.state.metadata)
        fresh=self.state.last_success_at and self.state.last_success_at>=self.now-timedelta(days=7)
        if meta.get("status")=="complete" and not fresh:
            meta={}
        if not meta:
            meta={"generation":self.now.isoformat(),"next_page":1,"total_pages":1,"status":"running"}
        prefix=meta["generation"]+":"
        for raw in RawProviderPayload.objects.filter(provider=self.provider.provider_name,resource_type="player_profile_page",
            provider_resource_id__startswith=prefix).order_by("pk").iterator(chunk_size=50):
            self.remember(raw)
        self.state.metadata=meta
        self.state.last_attempt_at=self.now
        self.state.last_error=""
        self.state.save(update_fields=["metadata","last_attempt_at","last_error","updated_at"])
        if meta["status"]=="complete":
            return self.apply_profiles()
        try:
            while meta["next_page"]<=meta["total_pages"]:
                if self.expired(): raise TimeoutError("Profile catalogue reached its checkpoint time limit")
                page=meta["next_page"]
                payload=self.provider.get_profile_page(page)
                encoded=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
                with transaction.atomic():
                    raw=RawProviderPayload.objects.create(provider=self.provider.provider_name,resource_type="player_profile_page",
                        provider_resource_id=f"{prefix}{page}",request_path=f"/players/profiles?page={page}",payload=payload,
                        payload_sha256=hashlib.sha256(encoded).hexdigest(),http_status=200)
                    meta.update(status="running",next_page=page+1,total_pages=payload["paging"]["total"])
                    self.state.metadata=meta
                    self.state.save(update_fields=["metadata","updated_at"])
                self.remember(raw)
                if page==1 or page%50==0 or page==meta["total_pages"]:
                    self.report(f"Player profiles: cached page {page}/{meta['total_pages']}",flush=True)
            if not self.index: raise ValueError("Empty player-profile catalogue cannot establish player absence")
            meta.update(status="complete",profiles=len(self.index))
            self.state.metadata=meta
            self.state.last_success_at=timezone.now()
            self.state.save(update_fields=["metadata","last_success_at","updated_at"])
            return self.apply_profiles()
        except Exception as exc:
            meta["status"]="checkpointed" if isinstance(exc,(ProviderRequestLimitReached,TimeoutError)) else "failed"
            self.state.metadata=meta
            self.state.last_error=str(exc)
            self.state.save(update_fields=["metadata","last_error","updated_at"])
            raise

    @transaction.atomic
    def apply_profiles(self):
        if self.state.metadata.get("status")!="complete":
            raise ValueError("Profile catalogue is incomplete; absent players cannot be classified")
        generation=self.state.metadata["generation"]
        players=list(Player.objects.filter(provider=self.provider.provider_name,playerfixture__isnull=False)
            .filter(Q(position_profile__isnull=True)|Q(position_profile__checked_at__lt=generation)).distinct())
        profiles=[]
        reviews=latest_reviews([player.pk for player in players])
        overrides=active_position_overrides()
        for player in players:
            raw_position,payload_id,checked_at=self.index.get(player.provider_id,("",None,self.state.last_success_at))
            position=normalize_position(raw_position)
            reason="" if position!=Position.UNKNOWN else "profile_not_found" if payload_id is None else "profile_position_unavailable"
            profiles.append(PlayerPositionProfile(player=player,position=position,provider_position=raw_position,
                source_payload_id=payload_id,checked_at=checked_at,reason=reason))
            player.primary_position=reviews[player.pk].position if position==Position.UNKNOWN and player.pk in reviews else position
            override=overrides.get(f"{player.provider}:{player.provider_id}")
            if override: player.primary_position=override["position"]
        if profiles:
            PlayerPositionProfile.objects.bulk_create(profiles,batch_size=500,update_conflicts=True,unique_fields=["player"],
                update_fields=["position","provider_position","source_payload","checked_at","reason"])
            Player.objects.bulk_update(players,["primary_position"],batch_size=500)
        return {"applied":len(profiles),"unavailable":sum(profile.position==Position.UNKNOWN for profile in profiles),
            "pages":self.state.metadata["total_pages"],"cached":True}


def _apply_bzzoiro_profile_row(player, payload, raw, *, now, reviews, overrides):
    raw_position=payload.get("position") or ""
    detailed=payload.get("specific_position") or None
    position=normalize_position(raw_position,detailed)
    reason="" if position!=Position.UNKNOWN else "profile_position_unavailable"
    birth_raw=payload.get("date_of_birth")
    birth_date=date.fromisoformat(str(birth_raw)[:10]) if birth_raw else None
    height=payload.get("height_cm") if isinstance(payload.get("height_cm"),int) else None
    foot=payload.get("preferred_foot") or None
    name=payload.get("name") or ""
    short_name=payload.get("short_name") or None
    PlayerPositionProfile.objects.update_or_create(
        player=player,
        defaults={
            "position":position,
            "provider_position":raw_position,
            "source_payload":raw,
            "checked_at":now,
            "reason":reason,
        },
    )
    changed=[]
    target_position=reviews[player.pk].position if position==Position.UNKNOWN and player.pk in reviews else position
    override=overrides.get(f"{player.provider}:{player.provider_id}")
    if override:
        target_position=override["position"]
    if player.primary_position!=target_position:
        player.primary_position=target_position; changed.append("primary_position")
    if name and (player.name.startswith("Player ") or player.name==player.provider_id) and player.name!=name:
        player.name=name; changed.append("name")
    if short_name and not player.common_name:
        player.common_name=short_name; changed.append("common_name")
    if detailed and player.detailed_position!=detailed:
        player.detailed_position=detailed; changed.append("detailed_position")
    if birth_date and player.birth_date!=birth_date:
        player.birth_date=birth_date; changed.append("birth_date")
    if height is not None and player.height_cm!=height:
        player.height_cm=height; changed.append("height_cm")
    if foot and player.preferred_foot!=foot:
        player.preferred_foot=foot; changed.append("preferred_foot")
    if changed:
        player.save(update_fields=[*changed,"updated_at"])
    return position


def sync_bzzoiro_profiles(provider, *, player_ids=None, max_age_days=30, force=False, use_squads=False, now=None, report=print):
    """Fetch targeted Bzzoiro player profiles without scanning a global catalogue."""
    now=now or timezone.now()
    qs=Player.objects.filter(provider="bzzoiro",canonical_identity__isnull=True)
    if player_ids is not None:
        qs=qs.filter(pk__in=player_ids)
    else:
        qs=qs.filter(playerfixture__isnull=False).distinct()
    if not force:
        cutoff=now-timedelta(days=max_age_days)
        qs=qs.filter(Q(position_profile__isnull=True)|Q(position_profile__checked_at__lt=cutoff))
    players=list(qs.order_by("pk"))
    reviews=latest_reviews([player.pk for player in players])
    overrides=active_position_overrides()
    updated=0
    unavailable=0
    from_squads=0
    remaining=players

    if use_squads and players:
        by_provider_id={player.provider_id:player for player in players}
        team_ids=list(
            PlayerFixture.objects.filter(player__in=players,team__provider="bzzoiro")
            .values_list("team__provider_id",flat=True)
            .distinct()
            .order_by("team__provider_id")
        )
        matched_ids=set()
        for t_idx,team_provider_id in enumerate(team_ids,start=1):
            payload=provider._request(f"teams/{team_provider_id}/squad/")
            encoded=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
            squad_rows=payload.get("players") if isinstance(payload,dict) else None
            if not isinstance(squad_rows,list):
                continue
            with transaction.atomic():
                raw=RawProviderPayload.objects.create(
                    provider="bzzoiro",
                    resource_type="team_squad",
                    provider_resource_id=str(team_provider_id),
                    request_path=f"/teams/{team_provider_id}/squad/",
                    payload=payload,
                    payload_sha256=hashlib.sha256(encoded).hexdigest(),
                    http_status=200,
                )
                for row in squad_rows:
                    pid=str(row.get("id"))
                    player=by_provider_id.get(pid)
                    if player is None or pid in matched_ids:
                        continue
                    position=_apply_bzzoiro_profile_row(player,row,raw,now=now,reviews=reviews,overrides=overrides)
                    matched_ids.add(pid)
                    updated+=1
                    from_squads+=1
                    if position==Position.UNKNOWN:
                        unavailable+=1
            if t_idx==1 or t_idx%25==0 or t_idx==len(team_ids):
                report(f"Bzzoiro squads: checked {t_idx}/{len(team_ids)} ({from_squads} matched)",flush=True)
        remaining=[player for player in players if player.provider_id not in matched_ids]

    for idx,player in enumerate(remaining,start=1):
        payload=provider.get_player_profile(player.provider_id)
        encoded=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
        with transaction.atomic():
            raw=RawProviderPayload.objects.create(
                provider="bzzoiro",
                resource_type="player_profile",
                provider_resource_id=player.provider_id,
                request_path=f"/players/{player.provider_id}/",
                payload=payload,
                payload_sha256=hashlib.sha256(encoded).hexdigest(),
                http_status=200,
            )
            position=_apply_bzzoiro_profile_row(player,payload,raw,now=now,reviews=reviews,overrides=overrides)
        updated+=1
        if position==Position.UNKNOWN:
            unavailable+=1
        if idx==1 or idx%50==0 or idx==len(remaining):
            report(f"Bzzoiro profiles: synced {idx}/{len(remaining)}",flush=True)
    return {"requested":len(players),"updated":updated,"unavailable":unavailable,"from_squads":from_squads,"from_profiles":len(remaining)}
