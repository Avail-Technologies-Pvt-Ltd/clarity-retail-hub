from django.db import models
from django.conf import settings
from branches.models import Branch


class HubUserProfile(models.Model):
    """
    Tenant employee profile implementing the 4 universal Clarity user tiers:
    Staff, Supervisor, Branch Manager, and Company Manager.
    """
    ROLE_CHOICES = [
        ('STAFF', 'Store Staff (POS & Operations)'),
        ('SUPERVISOR', 'Supervisor (Approvals & Oversight)'),
        ('BRANCH_MANAGER', 'Branch Manager (Store Lead)'),
        ('COMPANY_MANAGER', 'Company Manager (Executive / All Branches)'),
    ]

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='hub_profile')
    role = models.CharField(max_length=30, choices=ROLE_CHOICES, default='STAFF')
    assigned_branch = models.ForeignKey(Branch, on_delete=models.SET_NULL, null=True, blank=True, related_name='staff_members')
    allowed_branches = models.ManyToManyField(
        Branch,
        blank=True,
        related_name='authorized_users',
        help_text="Specific branches this user is permitted to access.",
    )
    all_branches_access = models.BooleanField(
        default=False,
        help_text="If enabled, this user has access to all current and future branches in this company.",
    )
    phone = models.CharField(max_length=50, blank=True, default='')
    job_title = models.CharField(max_length=100, blank=True, default='Retail Associate')
    is_active = models.BooleanField(default=True)
    can_approve = models.BooleanField(default=False, help_text="Can approve discounts, returns, and inventory adjustments")
    can_read = models.BooleanField(default=True, help_text="Can view transactions and store reports")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "User Profile"
        verbose_name_plural = "User Profiles"
        ordering = ['role', 'user__username']

    def has_global_branch_access(self) -> bool:
        if self.user.is_superuser or self.all_branches_access:
            return True
        if self.role == 'COMPANY_MANAGER' and not self.assigned_branch_id and not self.allowed_branches.exists():
            return True
        return False

    def get_accessible_branches(self):
        if self.has_global_branch_access():
            return Branch.objects.all().order_by('branch_code')
        ids = set(self.allowed_branches.values_list('id', flat=True))
        if self.assigned_branch_id:
            ids.add(self.assigned_branch_id)
        if not ids:
            return Branch.objects.none()
        return Branch.objects.filter(id__in=ids).order_by('branch_code')

    def __str__(self):
        if self.has_global_branch_access():
            branch_str = "All Branches"
        else:
            codes = list(self.get_accessible_branches().values_list('branch_code', flat=True))
            branch_str = ", ".join(codes) if codes else "No Branch"
        return f"{self.user.get_full_name() or self.user.username} ({self.get_role_display()} - {branch_str})"
