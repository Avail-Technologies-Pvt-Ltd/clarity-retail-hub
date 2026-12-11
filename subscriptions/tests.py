from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from tenants.models import Company
from subscriptions.models import SubscriptionPlan, CompanySubscription


class SubscriptionGraceAndLifecycleTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(
            schema_name='testco',
            name='Test Retail Enterprise'
        )
        self.plan = SubscriptionPlan.objects.create(
            code='starter',
            name='Starter Chain',
            monthly_price=49.00
        )

    def test_active_subscription_validity(self):
        sub = CompanySubscription.objects.create(
            company=self.company,
            plan=self.plan,
            status='ACTIVE',
            expires_at=timezone.localdate() + timedelta(days=30)
        )
        self.assertTrue(sub.is_valid)
        self.assertFalse(sub.is_in_warning_grace)
        self.assertFalse(sub.is_hard_locked)
        self.assertGreaterEqual(sub.days_remaining, 29)

    def test_warning_grace_period_first_7_days_after_expiry(self):
        """Within 7 days of expiration, system enters warning grace stage."""
        sub = CompanySubscription.objects.create(
            company=self.company,
            plan=self.plan,
            status='ACTIVE',
            expires_at=timezone.localdate() - timedelta(days=3)
        )
        self.assertFalse(sub.is_valid)
        self.assertTrue(sub.is_in_warning_grace)
        self.assertFalse(sub.is_hard_locked)

    def test_hard_locked_after_warning_grace(self):
        """More than 7 days after expiration, system enters hard-lock stage."""
        sub = CompanySubscription.objects.create(
            company=self.company,
            plan=self.plan,
            status='EXPIRED',
            expires_at=timezone.localdate() - timedelta(days=10)
        )
        self.assertFalse(sub.is_valid)
        self.assertFalse(sub.is_in_warning_grace)
        self.assertTrue(sub.is_hard_locked)

    def test_freshstock_3_stage_snapshot_and_apply_days(self):
        today = timezone.localdate()
        sub = CompanySubscription.objects.create(
            company=self.company,
            plan=self.plan,
            status='ACTIVE',
            expires_at=today + timedelta(days=15),
            grace_period_days=30,
        )
        snap_active = sub.subscription_snapshot(today=today)
        self.assertEqual(snap_active['status'], 'ACTIVE')
        self.assertFalse(snap_active['is_read_only'])
        self.assertEqual(snap_active['days_remaining'], 15)

        # In grace period (10 days after expiry, within 30d grace)
        sub.expires_at = today - timedelta(days=10)
        sub.save(update_fields=['expires_at'])
        snap_grace = sub.subscription_snapshot(today=today)
        self.assertEqual(snap_grace['status'], 'GRACE')
        self.assertFalse(snap_grace['is_read_only'])
        self.assertEqual(snap_grace['grace_days_remaining'], 20)

        # Past grace -> READ_ONLY
        sub.expires_at = today - timedelta(days=35)
        sub.save(update_fields=['expires_at'])
        snap_locked = sub.subscription_snapshot(today=today)
        self.assertEqual(snap_locked['status'], 'READ_ONLY')
        self.assertTrue(snap_locked['is_read_only'])

        # Applying 30 days from past-grace READ_ONLY state starts fresh from today (30 inclusive days)
        new_exp = sub.apply_subscription_days(30, today=today)
        self.assertEqual(new_exp, today + timedelta(days=29))
        self.assertEqual(sub.subscription_snapshot(today=today)['status'], 'ACTIVE')

    def test_subscription_key_generation_redeem_and_auto_sync(self):
        import json
        from django.test import RequestFactory
        from branches.models import Branch
        from subscriptions.models import SubscriptionKey
        from sync_gateway.views import sync_subscription, sync_subscription_redeem

        branch = Branch.objects.create(branch_code='SUB-01', name='Sub Branch', status='ACTIVE')
        key1 = SubscriptionKey.objects.create(company=self.company, plan_label='Monthly', duration_days=30)
        self.assertTrue(len(key1.key_code) >= 6)
        self.assertEqual(key1.key_code, key1.key_code.upper())

        rf = RequestFactory()
        # 1. Explicit redemption via POST /sync/subscription/redeem/
        req = rf.post(
            '/sync/subscription/redeem/',
            data=json.dumps({'key_code': key1.key_code.lower()}),
            content_type='application/json',
            HTTP_X_BRANCH_TOKEN=branch.sync_token,
        )
        req.tenant = self.company
        res = sync_subscription_redeem(req)
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.content.decode())
        self.assertEqual(data['key_code'], key1.key_code)
        self.assertEqual(data['applied_days'], 30)
        self.assertEqual(data['subscription']['status'], 'ACTIVE')

        # Re-redeeming same token fails with 400
        res_dup = sync_subscription_redeem(req)
        self.assertEqual(res_dup.status_code, 400)

        # 2. Auto-grab pending token via GET /sync/subscription/
        key2 = SubscriptionKey.objects.create(company=self.company, plan_label='Annual', duration_days=365)
        req_sync = rf.get('/sync/subscription/', HTTP_X_BRANCH_TOKEN=branch.sync_token)
        req_sync.tenant = self.company
        res_sync = sync_subscription(req_sync)
        self.assertEqual(res_sync.status_code, 200)
        sdata = json.loads(res_sync.content.decode())
        self.assertEqual(len(sdata['grabbed_tokens']), 1)
        self.assertEqual(sdata['grabbed_tokens'][0]['key_code'], key2.key_code)
        self.assertGreaterEqual(sdata['subscription']['days_remaining'], 390)

    def test_key_chaining_six_keys_and_grace_period_backdating(self):
        from subscriptions.models import SubscriptionKey

        today = timezone.localdate()

        # 1. Expiring tomorrow -> new 30-day key starts the day AFTER tomorrow
        tomorrow = today + timedelta(days=1)
        sub = CompanySubscription.objects.create(
            company=self.company,
            plan=self.plan,
            status='ACTIVE',
            expires_at=tomorrow,
            grace_period_days=30,
        )
        start1, end1, reason1 = sub.next_coverage_window(30, today=today, include_pending_keys=True)
        self.assertEqual(start1, tomorrow + timedelta(days=1))
        self.assertEqual(end1, tomorrow + timedelta(days=30))
        self.assertEqual((end1 - start1).days + 1, 30)
        self.assertEqual(reason1, 'NEXT_DAY_AFTER_EXPIRY')

        # 2. Buying 6 consecutive 30-day pending keys chains each from previous end + 1 day
        prev_end = tomorrow
        for i in range(6):
            s, e, _r = sub.next_coverage_window(30, today=today, include_pending_keys=True)
            self.assertEqual(s, prev_end + timedelta(days=1))
            self.assertEqual(e, prev_end + timedelta(days=30))
            SubscriptionKey.objects.create(
                company=self.company,
                plan_label=f'Month {i + 1}',
                duration_days=30,
                period_start=s,
                period_end=e,
                is_redeemed=False,
            )
            prev_end = e
        self.assertEqual(prev_end, tomorrow + timedelta(days=180))

        # Clean pending keys to test grace backdating
        SubscriptionKey.objects.filter(company=self.company).delete()

        # 3. Operating in Grace Period (expired 10 days ago, 30-day grace) -> backdates to expiry + 1 day
        expired_10_days_ago = today - timedelta(days=10)
        sub.expires_at = expired_10_days_ago
        sub.save(update_fields=['expires_at'])
        g_start, g_end, g_reason = sub.next_coverage_window(30, today=today, include_pending_keys=True)
        self.assertEqual(g_reason, 'GRACE_BACKDATE')
        self.assertEqual(g_start, expired_10_days_ago + timedelta(days=1))
        self.assertEqual(g_end, expired_10_days_ago + timedelta(days=30))
        self.assertEqual((g_end - today).days, 20)  # 10 unpaid grace days consumed, 20 days left

        # 4. Past Grace Period (expired 45 days ago, READ_ONLY lock) -> starts fresh from today
        sub.expires_at = today - timedelta(days=45)
        sub.save(update_fields=['expires_at'])
        f_start, f_end, f_reason = sub.next_coverage_window(30, today=today, include_pending_keys=True)
        self.assertEqual(f_reason, 'FRESH_START')
        self.assertEqual(f_start, today)
        self.assertEqual(f_end, today + timedelta(days=29))


