from django.core.management.base import BaseCommand
from django.conf import settings
from decouple import config
from tenants.models import Company, Domain


class Command(BaseCommand):
    help = 'Create public tenant and ensure domain mappings for django-tenants'

    def add_arguments(self, parser):
        parser.add_argument(
            '--create-demo',
            action='store_true',
            help='Also create a sample demo tenant (demo.localhost / demo.clarityretail.co.zw)'
        )
        parser.add_argument(
            '--domain',
            type=str,
            default='',
            help='Additional domain to associate with the public tenant (e.g. clarityretail.co.zw)'
        )

    def handle(self, *args, **options):
        # 1. Create or verify the public schema tenant
        public_tenant = Company.objects.filter(schema_name='public').first()
        if not public_tenant:
            self.stdout.write("Creating public tenant...")
            public_tenant = Company(
                schema_name='public',
                name='Clarity Retail Hub (Public Platform)',
                is_active=True
            )
            public_tenant.auto_create_schema = False
            public_tenant.save()
            self.stdout.write(self.style.SUCCESS("[OK] Public tenant created successfully."))
        else:
            self.stdout.write(self.style.NOTICE("[OK] Public tenant already exists."))

        # 2. Collect all candidate public domains to map
        base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', None) or config('TENANT_BASE_DOMAIN', default='clarityretail.co.zw')
        cli_domain = (options.get('domain') or '').strip()

        domain_candidates = [
            'localhost',
            '127.0.0.1',
            'public.localhost',
            'retail-hub.localhost',
            'web',
            'clarityretail.co.zw',
            'www.clarityretail.co.zw',
            'public.clarityretail.co.zw',
        ]

        if base_domain and base_domain not in ['localhost', '127.0.0.1']:
            domain_candidates.extend([base_domain, f"www.{base_domain}", f"public.{base_domain}"])

        if cli_domain:
            domain_candidates.extend([cli_domain, f"www.{cli_domain}", f"public.{cli_domain}"])

        # Deduplicate while preserving order
        seen = set()
        public_domains = []
        for d in domain_candidates:
            d_clean = d.strip().lower()
            if d_clean and d_clean not in seen:
                seen.add(d_clean)
                public_domains.append(d_clean)

        self.stdout.write("Verifying public tenant domain mappings...")
        for idx, domain_name in enumerate(public_domains):
            is_first = (idx == 0 and not Domain.objects.filter(tenant=public_tenant, is_primary=True).exists())
            domain_obj, created = Domain.objects.get_or_create(
                domain=domain_name,
                defaults={
                    'tenant': public_tenant,
                    'is_primary': is_first
                }
            )
            if created:
                self.stdout.write(self.style.SUCCESS(f"  [+] Added public domain: {domain_name}"))
            else:
                if domain_obj.tenant_id != public_tenant.id:
                    domain_obj.tenant = public_tenant
                    domain_obj.save()
                    self.stdout.write(self.style.WARNING(f"  [~] Reassigned domain to public tenant: {domain_name}"))
                else:
                    self.stdout.write(f"  [=] Public domain active: {domain_name}")

        # 3. Optionally create or update demo tenant
        if options.get('create_demo'):
            demo_company = Company.objects.filter(schema_name='demo').first()
            if not demo_company:
                self.stdout.write("Creating demo tenant...")
                demo_company = Company.objects.create(
                    schema_name='demo',
                    name='Clarity Demo Supermarkets',
                    trade_name='Clarity Express',
                    tin_number='20019284',
                    vat_number='100928374',
                    email='demo@clarityretail.co.zw',
                    phone='+263 77 100 2000',
                    address='120 Samora Machel Ave, Harare, Zimbabwe',
                    currency_code='USD',
                    currency_symbol='$',
                    is_active=True
                )
                self.stdout.write(self.style.SUCCESS("[OK] Demo tenant created."))
            else:
                self.stdout.write(self.style.NOTICE("[OK] Demo tenant already exists."))

            primary_demo_domain = f"demo.{base_domain}" if (base_domain and base_domain not in ['localhost', '127.0.0.1']) else 'demo.clarityretail.co.zw'
            demo_domains = [primary_demo_domain, 'demo.clarityretail.co.zw', 'demo.localhost']

            # Set primary domain on demo.clarityretail.co.zw
            Domain.objects.filter(tenant=demo_company).update(is_primary=False)
            for idx, d_name in enumerate(list(dict.fromkeys(demo_domains))):
                d_obj, _ = Domain.objects.get_or_create(
                    domain=d_name,
                    tenant=demo_company,
                    defaults={'is_primary': (idx == 0)}
                )
                if idx == 0:
                    d_obj.is_primary = True
                    d_obj.save()
            self.stdout.write(self.style.SUCCESS(f"[OK] Demo tenant primary domain set to {primary_demo_domain}."))

        # 4. Remove legacy default test accounts and seed/verify master superusers
        from django.contrib.auth.models import User
        from django.db import connection
        from tenants.models import TenantMembership
        from tenants.views import safe_schema_context

        legacy_usernames = ['root', 'admin', 'manager', 'cashier', 'tinashemphisa45@gmail.co.zw']
        legacy_ids = list(
            User.objects.filter(username__in=legacy_usernames).values_list('id', flat=True)
        )
        if legacy_ids:
            for comp in Company.objects.exclude(schema_name='public'):
                try:
                    with safe_schema_context(comp.schema_name):
                        from accounts_hub.models import HubUserProfile
                        HubUserProfile.objects.filter(user_id__in=legacy_ids).delete()
                except Exception:
                    pass
            with safe_schema_context('public'):
                TenantMembership.objects.filter(user_id__in=legacy_ids).delete()
                with connection.cursor() as cur:
                    placeholders = ','.join(['%s'] * len(legacy_ids))
                    for tbl in ('django_admin_log', 'auth_user_groups', 'auth_user_user_permissions'):
                        try:
                            cur.execute(f"DELETE FROM {tbl} WHERE user_id IN ({placeholders})", legacy_ids)
                        except Exception:
                            pass
                    cur.execute(f"DELETE FROM auth_user WHERE id IN ({placeholders})", legacy_ids)
            self.stdout.write(self.style.WARNING(f"[OK] Removed {len(legacy_ids)} legacy test account(s)."))

        seed_superusers = [
            ('info@clarityretail.co.zw', 'recusantm181103C.', 'Clarity', 'Admin'),
            ('tinashemphisa45@gmail.com', 'recusantm181103C.', 'Tinashe', 'Mphisa'),
        ]
        for email, pwd, first_name, last_name in seed_superusers:
            su = User.objects.filter(username__iexact=email).first() or User.objects.filter(email__iexact=email).first()
            if not su:
                User.objects.create_superuser(
                    username=email,
                    email=email,
                    password=pwd,
                    first_name=first_name,
                    last_name=last_name,
                )
                self.stdout.write(self.style.SUCCESS(f"[OK] Superuser created: {email}"))
            else:
                su.username = email
                su.email = email
                su.first_name = first_name
                su.last_name = last_name
                su.is_superuser = True
                su.is_staff = True
                su.is_active = True
                if not su.check_password(pwd):
                    su.set_password(pwd)
                su.save()
                self.stdout.write(self.style.NOTICE(f"[OK] Superuser verified: {email}"))
