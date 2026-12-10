from django.test import TestCase, Client, RequestFactory
from django.contrib.auth.models import User
from django.urls import reverse
from django.conf import settings
from tenants.models import Company, Domain, TenantMembership
from tenants.views import generate_tenant_sso_token, sso_tenant_login, select_workspace, exit_workspace


class TenantSubdomainRoutingAndSSOTests(TestCase):
    def setUp(self):
        # Create public tenant
        self.public_company = Company.objects.create(
            name='Public Platform',
            schema_name='public',
            is_active=True
        )
        Domain.objects.create(
            domain='localhost',
            tenant=self.public_company,
            is_primary=True
        )

        # Create demo tenant
        self.demo_company = Company.objects.create(
            name='Clarity Demo Supermarkets',
            schema_name='demo',
            is_active=True
        )
        self.demo_domain = Domain.objects.create(
            domain='demo.localhost',
            tenant=self.demo_company,
            is_primary=True
        )

        # Create a test user
        self.user = User.objects.create_user(
            username='store_manager',
            email='manager@demo.com',
            password='testpassword123'
        )

        # Membership in demo company
        TenantMembership.objects.create(
            user=self.user,
            company=self.demo_company,
            role='COMPANY_MANAGER',
            is_active=True
        )

        self.factory = RequestFactory()

    def test_sso_token_generation_and_consumption(self):
        token = generate_tenant_sso_token(self.user, 'demo')
        self.assertTrue(token)

        request = self.factory.get(f'/sso/auth/?token={token}', HTTP_HOST='demo.localhost:8003')
        request.tenant = self.demo_company
        # Django session middleware emulation
        from django.contrib.sessions.backends.db import SessionStore
        request.session = SessionStore()

        response = sso_tenant_login(request)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Launching Workspace', response.content.decode())
        self.assertIn('window.location.replace', response.content.decode())

    def test_select_workspace_redirects_to_subdomain_sso(self):
        request = self.factory.get('/workspaces/select/demo/', HTTP_HOST='localhost:8003')
        request.user = self.user
        request.tenant = self.public_company
        from django.contrib.sessions.backends.db import SessionStore
        request.session = SessionStore()

        response = select_workspace(request, 'demo')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith('http://demo.localhost:8003/sso/auth/?token='))

    def test_exit_workspace_redirects_to_public_workspaces(self):
        request = self.factory.get('/exit-workspace/', HTTP_HOST='demo.localhost:8003')
        request.user = self.user
        request.tenant = self.demo_company
        from django.contrib.sessions.backends.db import SessionStore
        request.session = SessionStore()

        response = exit_workspace(request)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith('/workspaces/'))

    def test_create_public_tenant_command_maps_clarityretail_domain(self):
        from django.core.management import call_command
        from io import StringIO

        out = StringIO()
        call_command('create_public_tenant', stdout=out)
        output_str = out.getvalue()

        # Verify clarityretail.co.zw is mapped to public tenant
        domain_names = list(Domain.objects.filter(tenant=self.public_company).values_list('domain', flat=True))
        self.assertIn('clarityretail.co.zw', domain_names)
        self.assertIn('www.clarityretail.co.zw', domain_names)
        self.assertIn('public.clarityretail.co.zw', domain_names)
        self.assertIn('localhost', domain_names)

    def test_exit_workspace_cloud_domain_redirect(self):
        request = self.factory.get('/exit-workspace/', HTTP_HOST='clarityretail.co.zw')
        request.user = self.user
        request.tenant = self.demo_company
        from django.contrib.sessions.backends.db import SessionStore
        request.session = SessionStore()

        response = exit_workspace(request)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith('https://clarityretail.co.zw/workspaces/'))

    def test_select_workspace_cloud_domain_resolution(self):
        request = self.factory.get('/workspaces/select/demo/', HTTP_HOST='clarityretail.co.zw')
        request.user = self.user
        request.tenant = self.public_company
        from django.contrib.sessions.backends.db import SessionStore
        request.session = SessionStore()

        response = select_workspace(request, 'demo')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith('https://demo.clarityretail.co.zw/sso/auth/?token='))

    def test_register_company_missing_data_returns_json_error(self):
        from tenants.views import register_company
        request = self.factory.post('/register/', data={
            'company_name': '',
            'subdomain': ''
        }, HTTP_HOST='clarityretail.co.zw')
        request.user = self.user

        response = register_company(request)
        self.assertEqual(response.status_code, 400)
        import json
        data = json.loads(response.content.decode())
        self.assertEqual(data['type'], 'error')
        self.assertIn('required', data['message'])

    def test_register_company_success(self):
        from tenants.views import register_company
        request = self.factory.post('/register/', data={
            'company_name': 'Test Supermarket Ltd',
            'subdomain': 'testmarket',
            'email': 'admin@testmarket.co.zw'
        }, HTTP_HOST='clarityretail.co.zw')
        request.user = self.user

        response = register_company(request)
        self.assertEqual(response.status_code, 200)
        import json
        data = json.loads(response.content.decode())
        self.assertEqual(data['type'], 'success')
        self.assertEqual(data['schema_name'], 'testmarket')
        self.assertEqual(data['domain'], 'testmarket.clarityretail.co.zw')

        # Verify company and domain exist
        comp = Company.objects.get(schema_name='testmarket')
        self.assertEqual(comp.name, 'Test Supermarket Ltd')
        dom = Domain.objects.get(domain='testmarket.clarityretail.co.zw', tenant=comp)
        self.assertTrue(dom.is_primary)


class EdgeBranchRegistrationAndApprovalTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.public_company = Company.objects.create(
            name='Public Platform',
            schema_name='public',
            is_active=True
        )
        Domain.objects.create(domain='localhost', tenant=self.public_company, is_primary=True)

        self.existing_company = Company.objects.create(
            name='Acme Auto Spares',
            schema_name='acme_spares',
            is_active=True
        )
        Domain.objects.create(domain='acme-spares.localhost', tenant=self.existing_company, is_primary=True)

        self.superuser = User.objects.create_superuser(
            username='sysadmin',
            email='sysadmin@clarity.co.zw',
            password='superpassword123'
        )
        self.tenant_admin = User.objects.create_user(
            username='acme_owner',
            email='owner@acme.co.zw',
            password='ownerpassword123'
        )
        TenantMembership.objects.create(
            user=self.tenant_admin,
            company=self.existing_company,
            role='COMPANY_MANAGER',
            can_approve=True,
            is_active=True
        )
        self.tenant_staff = User.objects.create_user(
            username='acme_staff',
            email='staff@acme.co.zw',
            password='staffpassword123'
        )
        TenantMembership.objects.create(
            user=self.tenant_staff,
            company=self.existing_company,
            role='STAFF',
            can_approve=False,
            is_active=True
        )

    def test_edge_register_main_branch_creates_tenant_owner_and_main_branch(self):
        import json
        from tenants.views import (
            edge_register_main_branch_api,
            edge_join_request_status_api,
            system_admin_review_join_request,
        )
        from branches.models import Branch
        from subscriptions.models import CompanySubscription

        secret = 'main_branch_secret_token_123456789'
        payload = {
            'company_name': 'Harare Motor Parts',
            'subdomain': 'harare-parts',
            'branch_code': 'HRE-01',
            'branch_name': 'Harare Main',
            'owner_name': 'Jane Doe',
            'owner_email': 'jane@harareparts.co.zw',
            'owner_password': 'secretpassword',
            'currency_code': 'USD',
            'request_secret': secret,
        }
        req = self.factory.post(
            '/api/edge/register-main/',
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        res = edge_register_main_branch_api(req)
        self.assertEqual(res.status_code, 201)
        data = json.loads(res.content.decode())
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['approval_status'], 'PENDING')
        self.assertNotIn('sync_token', data)
        self.assertEqual(data['schema_name'], 'harare_parts')
        self.assertEqual(data['domain'], 'harare-parts.localhost')
        self.assertEqual(data['branch_code'], 'HRE-01')
        self.assertTrue(data['is_main_branch'])

        # Tenant & Main Branch exist but remain inactive until System Superuser approves
        comp = Company.objects.get(schema_name='harare_parts')
        self.assertFalse(comp.is_active)
        self.assertTrue(TenantMembership.objects.filter(company=comp, user__email='jane@harareparts.co.zw', role='COMPANY_MANAGER').exists())
        self.assertTrue(CompanySubscription.objects.filter(company=comp, status='TRIAL').exists())
        branch = Branch.objects.get(branch_code='HRE-01')
        self.assertTrue(branch.is_main_branch)
        self.assertEqual(branch.status, 'INACTIVE')

        # System Superuser approves the new tenant
        req_id = data['request_id']
        approve_req = self.factory.post(
            f'/system-admin/join-requests/{req_id}/review/',
            data={'decision': 'APPROVED'},
        )
        approve_req.user = self.superuser
        res_app = system_admin_review_join_request(approve_req, req_id)
        self.assertEqual(res_app.status_code, 200)

        comp.refresh_from_db()
        branch.refresh_from_db()
        self.assertTrue(comp.is_active)
        self.assertEqual(branch.status, 'ACTIVE')

        # LAN polls join-status and claims sync_token once
        poll = self.factory.post(
            '/api/edge/join-status/',
            data=json.dumps({'request_id': req_id, 'request_secret': secret}),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        pdata = json.loads(edge_join_request_status_api(poll).content.decode())
        self.assertEqual(pdata['approval_status'], 'APPROVED')
        self.assertTrue(pdata['is_main_branch'])
        self.assertEqual(pdata['sync_token'], branch.sync_token)

    def test_edge_register_main_branch_rejects_wrong_password_for_existing_email(self):
        import json
        from tenants.views import edge_register_main_branch_api

        payload = {
            'company_name': 'Hijack Attempt Store',
            'subdomain': 'hijack-store',
            'branch_code': 'HJ-01',
            'branch_name': 'Hijack Main',
            'owner_email': 'owner@acme.co.zw',
            'owner_password': 'wrongpassword',
            'request_secret': 'hijack_attempt_secret_1234567890',
        }
        req = self.factory.post(
            '/api/edge/register-main/',
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        res = edge_register_main_branch_api(req)
        self.assertEqual(res.status_code, 409)

    def test_sibling_join_request_approval_by_tenant_admin_and_one_time_token_claim(self):
        import json
        from tenants.views import edge_join_tenant_request_api, edge_join_request_status_api
        from tenants.models import BranchJoinRequest
        from branches.views import ajax_review_branch_join_request
        from branches.models import Branch

        secret = 'super_secret_lan_token_1234567890'
        join_req = self.factory.post(
            '/api/edge/join-request/',
            data=json.dumps({
                'tenant_domain': 'acme-spares.localhost',
                'branch_code': 'BYO-02',
                'branch_name': 'Bulawayo Sibling',
                'manager_name': 'John Sibling',
                'request_secret': secret,
                'request_notes': 'Ready to link Bulawayo store.',
            }),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        res = edge_join_tenant_request_api(join_req)
        self.assertEqual(res.status_code, 201)
        jdata = json.loads(res.content.decode())
        req_id = jdata['request_id']
        self.assertEqual(jdata['approval_status'], 'PENDING')

        # Polling while pending returns PENDING
        poll1 = self.factory.post(
            '/api/edge/join-status/',
            data=json.dumps({'request_id': req_id, 'request_secret': secret}),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        res_poll1 = edge_join_request_status_api(poll1)
        self.assertEqual(res_poll1.status_code, 200)
        self.assertEqual(json.loads(res_poll1.content.decode())['approval_status'], 'PENDING')

        # Non-admin STAFF cannot approve
        staff_review = self.factory.post(
            f'/branches/join-requests/{req_id}/review/',
            data={'decision': 'APPROVED'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        staff_review.user = self.tenant_staff
        staff_review.tenant = self.existing_company
        res_staff = ajax_review_branch_join_request(staff_review, req_id)
        self.assertEqual(res_staff.status_code, 403)

        # Tenant Admin (COMPANY_MANAGER) approves
        admin_review = self.factory.post(
            f'/branches/join-requests/{req_id}/review/',
            data={'decision': 'APPROVED', 'notes': 'Welcome aboard'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        admin_review.user = self.tenant_admin
        admin_review.tenant = self.existing_company
        res_admin = ajax_review_branch_join_request(admin_review, req_id)
        self.assertEqual(res_admin.status_code, 200)
        self.assertEqual(json.loads(res_admin.content.decode())['type'], 'success')

        created_branch = Branch.objects.get(branch_code='BYO-02')
        self.assertFalse(created_branch.is_main_branch)

        # First poll claims the sync_token
        poll2 = self.factory.post(
            '/api/edge/join-status/',
            data=json.dumps({'request_id': req_id, 'request_secret': secret}),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        res_poll2 = edge_join_request_status_api(poll2)
        p2_data = json.loads(res_poll2.content.decode())
        self.assertEqual(p2_data['approval_status'], 'APPROVED')
        self.assertEqual(p2_data['sync_token'], created_branch.sync_token)
        self.assertFalse(p2_data['already_claimed'])

        # Second poll confirms token was cleared after one-time claim
        poll3 = self.factory.post(
            '/api/edge/join-status/',
            data=json.dumps({'request_id': req_id, 'request_secret': secret}),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        p3_data = json.loads(edge_join_request_status_api(poll3).content.decode())
        self.assertEqual(p3_data['sync_token'], '')
        self.assertTrue(p3_data['already_claimed'])
        self.assertEqual(BranchJoinRequest.objects.get(id=req_id).issued_sync_token, '')

    def test_sibling_join_request_rejection_by_system_admin(self):
        import json
        from tenants.views import edge_join_tenant_request_api, edge_join_request_status_api, system_admin_review_join_request

        secret = 'another_secret_lan_token_987654321'
        join_req = self.factory.post(
            '/api/edge/join-request/',
            data=json.dumps({
                'tenant_domain': 'acme_spares',
                'branch_code': 'MUT-03',
                'branch_name': 'Mutare Outlet',
                'request_secret': secret,
            }),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        req_id = json.loads(edge_join_tenant_request_api(join_req).content.decode())['request_id']

        reject_req = self.factory.post(
            f'/system-admin/join-requests/{req_id}/review/',
            data={'decision': 'REJECTED', 'notes': 'Unverified branch location'},
        )
        reject_req.user = self.superuser
        res_rej = system_admin_review_join_request(reject_req, req_id)
        self.assertEqual(res_rej.status_code, 200)

        poll = self.factory.post(
            '/api/edge/join-status/',
            data=json.dumps({'request_id': req_id, 'request_secret': secret}),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        pdata = json.loads(edge_join_request_status_api(poll).content.decode())
        self.assertEqual(pdata['approval_status'], 'REJECTED')
        self.assertEqual(pdata['review_notes'], 'Unverified branch location')

    def test_tenant_lookup_returns_global_company_details_and_auto_branch_code(self):
        import json
        from tenants.views import edge_tenant_lookup_api, edge_join_tenant_request_api
        from branches.models import Branch

        Company.objects.filter(id=self.existing_company.id).update(
            tin_number='TIN-889900',
            vat_number='VAT-112233',
            currency_code='USD',
            currency_symbol='$',
        )

        Branch.objects.create(branch_code='ACME-BR01', name='Main Store', is_main_branch=True)

        req = self.factory.post(
            '/api/edge/tenant-lookup/',
            data=json.dumps({'tenant_domain': 'acme-spares.localhost'}),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        res = edge_tenant_lookup_api(req)
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.content.decode())
        self.assertEqual(data['company_name'], 'Acme Auto Spares')
        self.assertEqual(data['tin_number'], 'TIN-889900')
        self.assertEqual(data['vat_number'], 'VAT-112233')
        self.assertEqual(data['suggested_branch_code'], 'ACME-BR02')

        # Submitting join-request with blank branch_code auto-assigns ACME-BR02
        join_req = self.factory.post(
            '/api/edge/join-request/',
            data=json.dumps({
                'tenant_domain': 'acme-spares.localhost',
                'branch_code': '',
                'branch_name': 'Gweru Sibling',
                'request_secret': 'secret_token_for_auto_code_123456',
            }),
            content_type='application/json',
            HTTP_HOST='localhost:8003',
        )
        jres = edge_join_tenant_request_api(join_req)
        self.assertEqual(jres.status_code, 201)
        jdata = json.loads(jres.content.decode())
        self.assertEqual(jdata['branch_code'], 'ACME-BR02')




