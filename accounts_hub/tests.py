from types import SimpleNamespace
from django.test import TestCase, RequestFactory
from django.contrib.auth.models import User
from django.contrib.sessions.middleware import SessionMiddleware

from branches.models import Branch
from accounts_hub.models import HubUserProfile
from retail_hub.context_processors import branch_context


class PerUserBranchPrivilegesTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.tenant = SimpleNamespace(schema_name='acme_store', name='Acme Retail', id=1)
        self.b1 = Branch.objects.create(branch_code='BR01', name='Main Street', is_main_branch=True)
        self.b2 = Branch.objects.create(branch_code='BR02', name='Eastgate')
        self.b3 = Branch.objects.create(branch_code='BR03', name='Westside')

        self.manager = User.objects.create_user(username='exec_mgr', password='pw', is_superuser=False)
        HubUserProfile.objects.create(
            user=self.manager,
            role='COMPANY_MANAGER',
            all_branches_access=True,
            can_approve=True,
            can_read=True,
        )

    def _make_request(self, user, path='/'):
        req = self.factory.get(path)
        req.user = user
        req.tenant = self.tenant
        SessionMiddleware(lambda r: None).process_request(req)
        req.session.save()
        return req

    def test_single_branch_user_hides_switcher_and_blocks_unauthorized_branch(self):
        user = User.objects.create_user(username='cashier_one', password='pw')
        prof = HubUserProfile.objects.create(user=user, role='STAFF', all_branches_access=False)
        prof.allowed_branches.set([self.b1])

        req = self._make_request(user, f'/?branch={self.b2.id}')
        ctx = branch_context(req)

        self.assertFalse(ctx['can_switch_branches'])
        self.assertEqual([b.id for b in ctx['all_branches']], [self.b1.id])
        self.assertEqual(ctx['active_branch'].id, self.b1.id)
        self.assertEqual(ctx['branch_mode'], 'SINGLE')

    def test_multi_branch_user_can_switch_only_between_allowed_branches(self):
        user = User.objects.create_user(username='area_lead', password='pw')
        prof = HubUserProfile.objects.create(user=user, role='BRANCH_MANAGER', all_branches_access=False)
        prof.allowed_branches.set([self.b1, self.b2])

        # Allowed branch switch works
        req = self._make_request(user, f'/?branch={self.b2.id}')
        ctx = branch_context(req)
        self.assertTrue(ctx['can_switch_branches'])
        self.assertFalse(ctx['has_all_branches_access'])
        self.assertEqual([b.id for b in ctx['all_branches']], [self.b1.id, self.b2.id])
        self.assertEqual(ctx['active_branch'].id, self.b2.id)

        # Unauthorized branch (b3) is ignored
        req_unauth = self._make_request(user, f'/?branch={self.b3.id}')
        ctx_unauth = branch_context(req_unauth)
        self.assertIsNone(ctx_unauth['active_branch'])
        self.assertEqual(ctx_unauth['branch_mode'], 'COMBINED')

    def test_ajax_save_user_updates_branch_privileges_and_permissions(self):
        self.client.force_login(self.manager)
        res = self.client.post('/accounts/ajax/save/', {
            'username': 'branch_sup',
            'first_name': 'Jane',
            'last_name': 'Doe',
            'email': 'jane@acme.co.zw',
            'role': 'SUPERVISOR',
            'job_title': 'Shift Supervisor',
            'allowed_branch_ids': [str(self.b2.id), str(self.b3.id)],
            'can_approve': 'on',
            'can_read': 'on',
        })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['type'], 'success')

        u = User.objects.get(username='branch_sup')
        prof = u.hub_profile
        self.assertFalse(prof.all_branches_access)
        self.assertTrue(prof.can_approve)
        self.assertTrue(prof.can_read)
        self.assertEqual(
            list(prof.get_accessible_branches().values_list('branch_code', flat=True)),
            ['BR02', 'BR03'],
        )

        # Edit existing user (without re-sending username) to restrict to BR02 only and revoke can_approve
        res_edit = self.client.post('/accounts/ajax/save/', {
            'user_id': str(u.id),
            'first_name': 'Jane',
            'last_name': 'Doe',
            'email': 'jane@acme.co.zw',
            'role': 'STAFF',
            'job_title': 'Senior Cashier',
            'allowed_branch_ids': [str(self.b2.id)],
            'can_read': 'on',
        })
        self.assertEqual(res_edit.status_code, 200)
        prof.refresh_from_db()
        self.assertFalse(prof.can_approve)
        self.assertEqual(
            list(prof.get_accessible_branches().values_list('branch_code', flat=True)),
            ['BR02'],
        )
