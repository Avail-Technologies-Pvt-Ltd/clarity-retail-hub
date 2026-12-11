import secrets
import uuid
from datetime import timedelta
from django.db import models
from django.utils import timezone


class SubscriptionPlan(models.Model):
    """Catalog of available subscription tiers in Clarity Retail Hub."""
    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=100)
    monthly_price = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    annual_price = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    max_branches = models.IntegerField(default=5)
    max_users = models.IntegerField(default=15)
    features_list = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.name} (${self.monthly_price}/mo)"


class CompanySubscription(models.Model):
    """
    Shared schema table tracking tenant subscription status, limits, and expiration.
    """
    STATUS_CHOICES = [
        ('TRIAL', 'Active Trial'),
        ('ACTIVE', 'Active Subscription'),
        ('PAST_DUE', 'Past Due'),
        ('EXPIRED', 'Expired'),
        ('CANCELLED', 'Cancelled'),
    ]

    company = models.OneToOneField('tenants.Company', on_delete=models.CASCADE, related_name='subscription')
    plan = models.ForeignKey(SubscriptionPlan, on_delete=models.SET_NULL, null=True, blank=True, related_name='subscriptions')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ACTIVE')
    max_branches = models.IntegerField(default=10)
    max_users = models.IntegerField(default=25)
    start_date = models.DateField(default=timezone.now)
    expires_at = models.DateField(null=True, blank=True)
    grace_period_days = models.IntegerField(default=30, help_text="Grace days after expiration before entering READ_ONLY lock")
    last_payment_date = models.DateField(null=True, blank=True)
    billing_email = models.EmailField(blank=True, default='')
    billing_phone = models.CharField(max_length=50, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Company Subscription"
        verbose_name_plural = "Company Subscriptions"

    def __str__(self):
        return f"{self.company.name} — {self.status} (Expires: {self.expires_at or 'Never'})"

    @property
    def is_valid(self):
        if self.status not in ['ACTIVE', 'TRIAL']:
            return False
        if self.expires_at and self.expires_at < timezone.localdate():
            return False
        return True

    @property
    def days_remaining(self):
        if not self.expires_at:
            return 999
        delta = self.expires_at - timezone.localdate()
        return max(0, delta.days)

    @property
    def is_in_warning_grace(self):
        """Returns True if expired within the last 7 days (warning stage before hard lock)."""
        if self.is_valid:
            return False
        if not self.expires_at:
            return False
        delta = (timezone.localdate() - self.expires_at).days
        return 0 < delta <= 7

    @property
    def is_hard_locked(self):
        """Returns True if expired more than 7 days ago (hard lock POS stage)."""
        if self.is_valid:
            return False
        if not self.expires_at:
            return False
        delta = (timezone.localdate() - self.expires_at).days
        return delta > 7

    def subscription_snapshot(self, today=None) -> dict:
        """
        3-stage subscription lifecycle snapshot inspired by FreshStock:
          - ACTIVE: today <= expires_at (is_read_only = False)
          - GRACE: expires_at < today <= expires_at + grace_period_days (is_read_only = False)
          - READ_ONLY: company inactive, cancelled, or past grace_ends_at (is_read_only = True)
        """
        today = today or timezone.localdate()
        ends_on = self.expires_at or (today + timedelta(days=30))
        grace_days = max(0, int(self.grace_period_days if self.grace_period_days is not None else 30))
        grace_ends_on = ends_on + timedelta(days=grace_days)

        company_active = getattr(self.company, 'is_active', True)
        if not company_active or self.status == 'CANCELLED':
            snap_status = 'READ_ONLY'
            is_read_only = True
        elif today <= ends_on:
            snap_status = 'ACTIVE'
            is_read_only = False
        elif today <= grace_ends_on:
            snap_status = 'GRACE'
            is_read_only = False
        else:
            snap_status = 'READ_ONLY'
            is_read_only = True

        days_left = max(0, (ends_on - today).days)
        grace_days_left = max(0, (grace_ends_on - today).days) if today <= grace_ends_on else 0

        return {
            'status': snap_status,
            'is_read_only': is_read_only,
            'expires_at': ends_on.isoformat(),
            'grace_ends_at': grace_ends_on.isoformat(),
            'grace_period_days': grace_days,
            'days_remaining': days_left,
            'grace_days_remaining': grace_days_left,
            'plan_name': self.plan.name if self.plan else 'Clarity Retail Pro',
        }

    def next_coverage_window(self, duration_days: int, today=None, include_pending_keys: bool = True):
        """
        Computes exact inclusive (period_start, period_end, reason) for the next subscription key:
          - Active (anchor >= today): starts the day AFTER anchor (anchor + 1 day),
            covering exactly `duration_days` inclusive (period_end = anchor + duration_days).
          - Stacked keys: when `include_pending_keys=True`, anchor also considers the latest
            `period_end` of any unredeemed SubscriptionKey for this company so buying N keys
            chains them seamlessly end-to-end with zero gaps or overlaps.
          - Grace period (anchor < today <= anchor + grace_period_days): backdates to
            anchor + 1 day so unpaid grace days are consumed by the new key.
          - Past grace / READ_ONLY or no prior expiry: starts fresh on `today`,
            covering `duration_days` inclusive (period_end = today + duration_days - 1).
        """
        today = today or timezone.localdate()
        days = max(1, int(duration_days))
        grace_days = max(0, int(self.grace_period_days if self.grace_period_days is not None else 30))

        anchor = self.expires_at
        chained_from_pending = False
        if include_pending_keys and self.company_id:
            latest_pending = (
                SubscriptionKey.objects.filter(
                    company_id=self.company_id,
                    is_redeemed=False,
                    period_end__isnull=False,
                )
                .order_by('-period_end')
                .first()
            )
            if latest_pending and (anchor is None or latest_pending.period_end > anchor):
                anchor = latest_pending.period_end
                chained_from_pending = True

        if anchor is not None:
            grace_end = anchor + timedelta(days=grace_days)
            if anchor >= today:
                p_start = anchor + timedelta(days=1)
                p_end = anchor + timedelta(days=days)
                reason = 'CHAINED_PENDING' if chained_from_pending else 'NEXT_DAY_AFTER_EXPIRY'
                return p_start, p_end, reason
            if today <= grace_end:
                # Operating in grace period: backdate to the day after expiry so unpaid grace days are paid for
                p_start = anchor + timedelta(days=1)
                p_end = anchor + timedelta(days=days)
                return p_start, p_end, 'GRACE_BACKDATE'

        p_start = today
        p_end = today + timedelta(days=days - 1)
        return p_start, p_end, 'FRESH_START'

    def apply_subscription_days(self, duration_days: int, today=None):
        """Extends expires_at using next_coverage_window (chaining active / backdating grace) and marks ACTIVE."""
        today = today or timezone.localdate()
        _p_start, p_end, _reason = self.next_coverage_window(
            duration_days, today=today, include_pending_keys=False
        )
        self.expires_at = p_end
        self.status = 'ACTIVE'
        self.last_payment_date = today
        self.save(update_fields=['expires_at', 'status', 'last_payment_date', 'updated_at'])
        return self.expires_at


_FEATURED_TOKEN_NAMES = (
    'MONALISA',
    'GREENPAPER',
    'GHOSTTOWN',
    'SILVERFOX',
    'BLUEMOON',
    'IRONWOLF',
    'GOLDLEAF',
    'WILDFIRE',
    'REDSTONE',
    'NIGHTHAWK',
    'STARLIGHT',
    'ROYALCROWN',
    'BLACKPEARL',
    'THUNDERBIRD',
    'EMERALDCITY',
    'BRIGHTSTAR',
    'CLARITYGOLD',
    'SOLARFLARE',
)

_TOKEN_PREFIX_WORDS = (
    'MONA', 'GREEN', 'GHOST', 'SILVER', 'BLUE', 'IRON', 'GOLD', 'WILD',
    'RED', 'NIGHT', 'STAR', 'ROYAL', 'BLACK', 'PURE', 'BRIGHT', 'SWIFT',
    'CRIMSON', 'VELVET', 'SOLAR', 'LUNAR', 'THUNDER', 'SHADOW', 'DIAMOND', 'CLARITY', 'PRIME',
)

_TOKEN_SUFFIX_WORDS = (
    'LISA', 'PAPER', 'TOWN', 'FOX', 'MOON', 'WOLF', 'LEAF', 'FIRE',
    'STONE', 'HAWK', 'LIGHT', 'CROWN', 'PEARL', 'BIRD', 'CITY', 'STAR',
    'TIDE', 'SKY', 'FLAME', 'HEART', 'STORM', 'GOLD', 'SPARK', 'PEAK',
)


def _generate_key_code() -> str:
    """Generates memorable uppercase word subscription tokens (e.g. MONALISA, SILVERFOX)."""
    candidates = list(_FEATURED_TOKEN_NAMES)
    secrets.SystemRandom().shuffle(candidates)
    for name in candidates:
        if not SubscriptionKey.objects.filter(key_code=name).exists():
            return name
    for _ in range(40):
        name = f"{secrets.choice(_TOKEN_PREFIX_WORDS)}{secrets.choice(_TOKEN_SUFFIX_WORDS)}"
        if len(name) <= 32 and not SubscriptionKey.objects.filter(key_code=name).exists():
            return name
    suffix = secrets.randbelow(900) + 100
    return f"{secrets.choice(_TOKEN_PREFIX_WORDS)}{secrets.choice(_TOKEN_SUFFIX_WORDS)}{suffix}"[:32]


class SubscriptionKey(models.Model):
    """
    Shared-schema memorable-word subscription token issued by System Admins for a Company tenant.
    Can be applied immediately or handed to the client for redemption on Clarity Retail LAN.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey('tenants.Company', on_delete=models.CASCADE, related_name='subscription_keys')
    key_code = models.CharField(max_length=32, unique=True, default=_generate_key_code)
    nickname = models.CharField(max_length=100, blank=True, default='', help_text="Friendly label or nickname for this token")
    plan_label = models.CharField(max_length=64, default='Monthly')
    duration_days = models.IntegerField(default=30)
    period_start = models.DateField(null=True, blank=True, help_text="Start date of the period served by this token")
    period_end = models.DateField(null=True, blank=True, help_text="End date of the period served by this token")
    notes = models.CharField(max_length=255, blank=True, default='')
    is_redeemed = models.BooleanField(default=False)
    redeemed_at = models.DateTimeField(null=True, blank=True)
    redeemed_by_branch = models.CharField(max_length=64, blank=True, default='')
    created_by = models.ForeignKey('auth.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='issued_subscription_keys')
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def display_nickname(self) -> str:
        return (self.nickname or self.notes or self.plan_label or 'Subscription Renewal').strip()

    @property
    def effective_period_start(self):
        if self.period_start:
            return self.period_start
        anchor = self.redeemed_at or self.created_at
        if anchor:
            return timezone.localtime(anchor).date()
        return timezone.localdate()

    @property
    def effective_period_end(self):
        if self.period_end:
            return self.period_end
        start = self.effective_period_start
        return start + timedelta(days=max(1, int(self.duration_days or 30)))

    @property
    def period_served_display(self) -> str:
        s = self.effective_period_start
        e = self.effective_period_end
        if s and e:
            return f"{s.strftime('%d %b %Y')} → {e.strftime('%d %b %Y')}"
        return f"+{self.duration_days} days ({self.plan_label})"

    class Meta:
        verbose_name = "Subscription Key"
        verbose_name_plural = "Subscription Keys"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.key_code} ({self.company.schema_name} +{self.duration_days}d)"


