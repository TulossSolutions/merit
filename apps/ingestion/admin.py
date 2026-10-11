from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path
from .models import FixtureIdentityReview
from .services.identity import decide_identity_review
from .models import ProviderSyncState,RawProviderPayload,StatsBombBacktestPayload
@admin.register(ProviderSyncState)
class ProviderSyncStateAdmin(admin.ModelAdmin): list_display=("provider","sync_key","last_success_at","last_attempt_at"); readonly_fields=("last_error",)
@admin.register(RawProviderPayload)
class RawProviderPayloadAdmin(admin.ModelAdmin): list_display=("provider","resource_type","provider_resource_id","received_at","http_status"); readonly_fields=("provider","resource_type","provider_resource_id","request_path","payload","payload_sha256","received_at","http_status"); search_fields=("provider_resource_id",)
@admin.register(StatsBombBacktestPayload)
class StatsBombBacktestPayloadAdmin(admin.ModelAdmin): list_display=("resource_type","source_path","imported_at"); readonly_fields=("resource_type","source_path","payload","payload_sha256","imported_at")


@admin.register(FixtureIdentityReview)
class FixtureIdentityReviewAdmin(admin.ModelAdmin):
    list_display = ("fixture", "invalid_players", "playing_players", "decision", "decided_by", "decided_at")
    list_filter = ("decision",)
    readonly_fields = tuple(field.name for field in FixtureIdentityReview._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_urls(self):
        return [
            path("<int:review_id>/decide/<str:decision>/", self.admin_site.admin_view(self.decide),
                name="ingestion_fixtureidentityreview_decide"),
        ] + super().get_urls()

    def decide(self, request, review_id, decision):
        if not self.has_change_permission(request):
            raise PermissionDenied
        if decision not in (FixtureIdentityReview.Decision.REJECT, FixtureIdentityReview.Decision.IMPORT):
            raise Http404
        review = get_object_or_404(FixtureIdentityReview.objects.select_related("fixture__home_team", "fixture__away_team"), pk=review_id)
        error = None
        if request.method == "POST":
            try:
                decide_identity_review(review.pk, decision, request.user)
            except ValidationError as exc:
                error = "; ".join(exc.messages)
            else:
                self.message_user(request, "Decision recorded. Existing published rankings are unchanged.")
                return redirect("admin:ingestion_fixtureidentityreview_changelist")
        return TemplateResponse(request, "admin/ingestion/identity_decision.html", {
            **self.admin_site.each_context(request), "title": "Confirm player-statistics decision",
            "review": review, "decision": decision, "error": error,
            "can_decide": review.decision == FixtureIdentityReview.Decision.PENDING and not error,
        }, status=409 if error else 200)
