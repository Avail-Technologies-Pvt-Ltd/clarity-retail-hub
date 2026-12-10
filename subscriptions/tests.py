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
            expires_at=timezone.now().date() + timedelta(days=30)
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
            expires_at=timezone.now().date() - timedelta(days=3)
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
            expires_at=timezone.now().date() - timedelta(days=10)
        )
        self.assertFalse(sub.is_valid)
        self.assertFalse(sub.is_in_warning_grace)
        self.assertTrue(sub.is_hard_locked)

    def test_freshstock_3_stage_snapshot_and_apply_days(self):
        today = timezone.now().date()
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

        # Applying 30 days from expired state extends from today
        new_exp = sub.apply_subscription_days(30, today=today)
        self.assertEqual(new_exp, today + timedelta(days=30))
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

