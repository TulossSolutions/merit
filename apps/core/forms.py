from django import forms

from .models import RoadmapSuggestion


class RoadmapSuggestionForm(forms.Form):
    text = forms.CharField(
        label="Suggest an improvement", max_length=500,
        widget=forms.Textarea(attrs={"rows": 3, "class": "roadmap-suggestion", "aria-describedby": "suggestion-help"}),
    )


class RoadmapSuggestionAdminForm(forms.ModelForm):
    class Meta:
        model = RoadmapSuggestion
        fields = ["section", "tags", "status"]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("status") == RoadmapSuggestion.Status.APPROVED and not cleaned.get("section"):
            self.add_error("section", "Select a roadmap section before approving this suggestion.")
        return cleaned
