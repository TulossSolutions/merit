from django.db import models


class RoadmapSection(models.TextChoices):
    SCORING = "scoring", "Scoring depth"
    COVERAGE = "coverage", "Coverage"
    PRODUCT = "product", "Product"
    INFRASTRUCTURE = "infrastructure", "Infrastructure"


class RoadmapItem(models.Model):
    title = models.CharField(max_length=500)
    section = models.CharField(max_length=20, choices=RoadmapSection.choices)
    tags = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=500, blank=True)
    implemented = models.BooleanField(default=False)
    is_public = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=100)

    class Meta:
        ordering = ["sort_order", "pk"]

    def __str__(self):
        return self.title


class RoadmapVote(models.Model):
    item = models.ForeignKey(RoadmapItem, on_delete=models.CASCADE, related_name="votes")
    browser_hash = models.CharField(max_length=64)
    ip_hash = models.CharField(max_length=64)
    value = models.SmallIntegerField(choices=[(1, "Thumbs up"), (-1, "Thumbs down")])

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["item", "browser_hash"], name="unique_roadmap_browser_vote"),
            models.UniqueConstraint(fields=["item", "ip_hash"], name="unique_roadmap_ip_vote"),
            models.CheckConstraint(condition=models.Q(value__in=[1, -1]), name="valid_roadmap_vote"),
        ]


class RoadmapSuggestion(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Awaiting review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    text = models.CharField(max_length=500)
    section = models.CharField(max_length=20, choices=RoadmapSection.choices, blank=True)
    tags = models.CharField(max_length=120, blank=True, help_text="Optional comma-separated labels, shown publicly after approval.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    published_item = models.OneToOneField(RoadmapItem, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return self.text[:80]
