from django.contrib import admin
from django.db import transaction

from .forms import RoadmapSuggestionAdminForm
from .models import RoadmapItem, RoadmapSuggestion


@admin.register(RoadmapSuggestion)
class RoadmapSuggestionAdmin(admin.ModelAdmin):
    form = RoadmapSuggestionAdminForm
    list_display = ("text", "status", "section", "created_at")
    list_filter = ("status", "section")
    search_fields = ("text", "tags")
    readonly_fields = ("text", "published_item", "created_at")
    fields = ("text", "section", "tags", "status", "published_item", "created_at")
    actions = None

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        stored = RoadmapSuggestion.objects.select_for_update().get(pk=obj.pk)
        obj.text = stored.text
        obj.published_item_id = stored.published_item_id
        if obj.status == RoadmapSuggestion.Status.APPROVED:
            item = stored.published_item or RoadmapItem()
            item.title, item.section, item.tags = stored.text, obj.section, obj.tags
            item.is_public = True
            item.save()
            obj.published_item = item
        elif stored.published_item_id:
            RoadmapItem.objects.filter(pk=stored.published_item_id).update(is_public=False)
        obj.save()
