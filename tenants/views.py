from django.shortcuts import render, redirect, get_object_or_404
from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, HttpResponseBadRequest
from django.contrib.auth.models import User
from django.views.decorators.http import require_POST, require_GET
from django.core.signing import TimestampSigner, BadSignature, SignatureExpired
from django.db import connection, transaction
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from contextlib import contextmanager
from datetime import timedelta
from .models import Company, Domain, TenantMembership, CommunityPlatform, BranchJoinRequest, hash_join_secret
from retail_hub.context_processors import get_platform_port_str
import hmac
import json
import re


@contextmanager
def safe_schema_context(schema_name):
    """
    Safely switch Postgres connection schema if running under django-tenants backend.
    In environments without schema support (e.g. SQLite test runners), safely yields.
    """
    if hasattr(connection, 'set_schema') and hasattr(connection, 'tenant'):
        from django_tenants.utils import schema_context
        with schema_context(schema_name):
            yield
    else:
        yield


def generate_tenant_sso_token(user, tenant_schema):
    """
    Generates a secure, cryptographically signed, timestamped token (valid for 120 seconds)
    allowing seamless single-sign-on handover from the public workspace selector into a specific tenant schema.
    """
    signer = TimestampSigner(salt='tenant_sso')
    return signer.sign(f"{user.id}:{tenant_schema}")


def sso_tenant_login(request):
    """
    Consumes a secure handover token on the target tenant subdomain.
    Authenticates the user seamlessly into the tenant schema without prompting for login again.
    """
    token = request.GET.get('token')
    next_url = request.GET.get('next', '/')
    
    if not token:
        return redirect('user_login')

    signer = TimestampSigner(salt='tenant_sso')
    try:
        data = signer.unsign(token, max_age=120)
        user_id_str, expected_schema = data.split(':', 1)
        user_id = int(user_id_str)
    except (BadSignature, SignatureExpired, ValueError):
        # Invalid or expired handover token; redirect to login
        return redirect('user_login')

    # Verify that current tenant schema matches token's expected schema
    current_tenant = getattr(request, 'tenant', None)
    if current_tenant and current_tenant.schema_name != expected_schema:
        return redirect('user_login')

    try:
        user = User.objects.get(id=user_id, is_active=True)
    except User.DoesNotExist:
        return redirect('user_login')

    # Verify user has access to this tenant (superuser or active membership)
    if not user.is_superuser:
        has_access = TenantMembership.objects.filter(
            user=user,
            company__schema_name=expected_schema,
            is_active=True
        ).exists()
        if not has_access:
            return redirect('user_login')

    # Log user in under this tenant host (attaches session cookie)
    user.backend = 'retail_hub.backends.EmailOrUsernameModelBackend'
    login(request, user)

    # Render a 200 OK document transition instead of a raw 302 redirect.
    # Modern Chromium browsers (Chrome/Edge) drop Set-Cookie headers on cross-site 302 redirects
    # between localhost and *.localhost due to Public Suffix List rules.
    # Committing a 200 OK first-party HTML page ensures the session cookie is saved in the browser's
    # cookie store before window.location.replace navigates to the dashboard same-origin.
    clean_next = next_url if next_url and next_url.startswith('/') else '/'
    response = render(request, 'tenants/sso_transition.html', {
        'next_url': clean_next,
        'company': current_tenant,
        'user': user,
    })

    if request.session.session_key:
        response.set_cookie(
            settings.SESSION_COOKIE_NAME,
            request.session.session_key,
            max_age=settings.SESSION_COOKIE_AGE,
            path='/',
            httponly=True,
            samesite='Lax'
        )

    return response


def public_home(request):
    """
    Public schema landing page.
    Displays platform capabilities and community platform server directory.
    Tenants are NOT listed publicly for privacy and security.
    """
    platforms = CommunityPlatform.objects.filter(is_active=True).order_by('display_order', 'id')
    posts = get_curated_blog_posts()
    context = {
        'platform_name': 'Clarity Retail Hub',
        'platforms': platforms,
        'blog_posts': posts[:3],
    }
    return render(request, 'tenants/public_home.html', context)


# ── Curated Public Detail & Blog Views ─────────────────────────────────

def get_curated_blog_posts():
    """
    Curated high-value retail engineering & spares articles.
    """
    return [
        {
            'slug': 'why-general-pos-fails-in-motor-spares',
            'title': 'Why General POS Systems Fail in Automotive Spares: The Cross-Reference Problem',
            'category': 'Retail Engineering',
            'read_time': '6 min read',
            'date': 'Nov 20, 2026',
            'author': 'Avail Technologies Retail Engineering',
            'excerpt': 'Supermarket barcode scanners fail when a mechanical component fits dozens of vehicles under multiple manufacturer codes. Discover how instant multi-brand interchange and warehouse bin mapping solve counter bottlenecks.',
            'content': """
<p class="lead">In physical motor spares retail, general barcode-driven POS systems break down within minutes of a busy morning rush. A customer walks to the counter requesting front brake pads for a Toyota Hilux 2.8 GD-6. If the store only stocks Ferodo or Safeline aftermarket alternatives and the cashier only has a barcode scanner, the system reports zero stock and the sale is lost.</p>

<h3>The Reality of Automotive Part Interchange</h3>
<p>Unlike retail grocery items where a box of cereal has exactly one barcode, automotive components exist in a multi-dimensional matrix:</p>
<ul>
    <li><strong>OEM Original Codes:</strong> The manufacturer part number (e.g., <code>04465-0K360</code>).</li>
    <li><strong>Superseded Codes:</strong> Numbers replaced by revised engineering releases over time.</li>
    <li><strong>Aftermarket Interchanges:</strong> Equivalent direct-fit components manufactured by Bosch, Ferodo, GMB, NGK, KYB, Valeo, and Denso.</li>
    <li><strong>Vehicle Fitment Matchers:</strong> Compatible across multiple vehicle chassis (e.g., Fortuner, Hilux, Land Cruiser Prado across specific engine codes and year models).</li>
</ul>

<h3>The Warehouse Retrieval Bottle-Neck</h3>
<p>Finding the part in the software is only half the battle. If the counter screen does not display the exact physical warehouse coordinates—<strong>Aisle, Rack, Shelf, and Bin Slot</strong>—the counter assistant or runner must wander into dark aisles searching through hundreds of cardboard boxes. Customer waiting times skyrocket from 30 seconds to 6 minutes, driving queues out the door.</p>

<h3>The Clarity Retail Solution</h3>
<p>Clarity Retail was purpose-engineered to address this specific operational reality. Counter staff search by OEM code, partial part number, or vehicle make/model. The engine queries 60,000+ cross-references locally in under 20 milliseconds, displays direct fitment substitutes across all stocked brands, and prints the runner pick slip with exact aisle and bin coordinates. The sale is preserved, counter throughput quadruples, and customers walk out with the correct part every time.</p>
"""
        },
        {
            'slug': 'handling-dual-currency-usd-zig-retail',
            'title': 'Handling Dual Currency (USD & ZiG) at the Checkout Counter Without Cash Shortages',
            'category': 'Cash Flow & Finance',
            'read_time': '5 min read',
            'date': 'Nov 15, 2026',
            'author': 'Avail Financial Systems Team',
            'excerpt': 'Multi-currency retail in Zimbabwe requires more than an arbitrary exchange rate toggle. Learn how native split-drawer auditing, live cross-rates, and multi-tender reconciliation protect your profit margins.',
            'content': """
<p class="lead">Operating a retail store in Zimbabwe or multi-currency African markets presents a unique mathematical hazard: cashiers routinely receive payment split across USD cash, ZiG electronic swipe, Nostro bank transfers, and EcoCash on a single sales ticket.</p>

<h3>The Danger of Generic Currency Toggles</h3>
<p>Traditional accounting systems treat multi-currency as an afterthought—converting foreign totals into a single base currency upon entry. This creates devastating discrepancies:</p>
<ul>
    <li>Cashiers are forced to do mental arithmetic or use external calculators for change, leading to daily drawer shortages.</li>
    <li>Fluctuating official and market cross-rates cause gross margin erosion on imported stock consignments.</li>
    <li>End-of-day drawer balancing becomes a nightmare when USD cash is co-mingled with local currency slips.</li>
</ul>

<h3>Native Multi-Currency Split Drawers</h3>
<p>Clarity Retail approaches multi-currency from the cashier's physical drawer up. The POS engine manages discrete ledger balances for each payment tender:</p>
<ul>
    <li><strong>Separate Currency Vaults:</strong> Physical USD cash, physical ZiG cash, EcoCash mobile, and Nostro swipe POS receipts are balanced independently.</li>
    <li><strong>Split Payment Tenders:</strong> A $120 sale can be settled as $50 USD cash, ZiG 490 via swipe, and the remainder via EcoCash in a single checkout flow.</li>
    <li><strong>Audit-Proof Daily Reconciliation:</strong> At shift closure, the system produces individual denomination breakdown sheets, verifying cash handed over against recorded tenders.</li>
</ul>
<p>By removing manual conversion from the counter, store owners completely eliminate drawer leakage and protect landed FIFO gross margins across every transaction.</p>
"""
        },
        {
            'slug': 'eliminating-inter-branch-transfer-shrinkage',
            'title': 'Eliminating Inter-Branch Stock Shrinkage: The Live Transfer Buffer',
            'category': 'Multi-Store Operations',
            'read_time': '7 min read',
            'date': 'Nov 08, 2026',
            'author': 'Clarity Logistics Architecture',
            'excerpt': 'When inventory moves from Branch A to Branch B, phone calls and manual paper manifests create a dangerous blind spot where items disappear. Discover how the automated in-transit buffer closes the gap.',
            'content': """
<p class="lead">As retail businesses expand from a single flagship store into multiple branches across cities, the biggest source of unexplained inventory loss is neither shoplifting nor supplier shortfalls—it is the inter-branch stock transfer black hole.</p>

<h3>The Traditional Dispatch Blind Spot</h3>
<p>In standard setups, Branch A sends 50 shock absorbers to Branch B via a delivery van. Branch A deducts the 50 units from its local computer. But until Branch B manually types those items into its system hours or days later, those units exist nowhere on the company books.</p>
<p>If 4 boxes fall off the truck, are stolen, or are misplaced in the receiving depot, each branch manager points fingers at the other. Reconciling inventory at month-end becomes impossible.</p>

<h3>The Clarity Live Transfer Buffer</h3>
<p>Clarity Retail eliminates this blind spot through an automated cloud-mediated In-Transit Buffer:</p>
<ul>
    <li><strong>Step 1 (Dispatch):</strong> When Branch A initiates an Inter-Branch Transfer, items leave Branch A's sellable stock and immediately enter the company's <em>In-Transit Buffer</em> in the Cloud Hub.</li>
    <li><strong>Step 2 (Verifiable Transit State):</strong> The Cloud Hub tracks the consignment valuation, driver details, and dispatch note number in real time.</li>
    <li><strong>Step 3 (Audited Receiving Bay Scan):</strong> When the goods arrive at Branch B, the receiving clerk scans each box into the LAN terminal. If only 46 units arrive, the system flags the 4-unit variance instantly, locks the manifest, and alerts management.</li>
</ul>
<p>Neither store can manipulate stock counts without an auditable digital footprint, completely safeguarding multi-branch inventory across transit routes.</p>
"""
        },
        {
            'slug': 'sub-50ms-offline-checkout-fiscal-compliance',
            'title': 'Achieving Sub-50ms Counter Checkout with Offline ZIMRA Fiscal Compliance',
            'category': 'Compliance & Architecture',
            'read_time': '5 min read',
            'date': 'Oct 28, 2026',
            'author': 'Clarity Core Systems Engineering',
            'excerpt': 'Why cloud-only POS systems freeze when local internet drops, and how Clarity Retail combines local database speed with automated cryptographic fiscal signing.',
            'content': """
<p class="lead">Commercial centers across Harare, Bulawayo, and regional towns regularly experience fiber severance, cellular mast congestion, and localized power load shedding. For a high-turnover retail business, cloud-only software is an unacceptable risk.</p>

<h3>The True Cost of Cloud Latency</h3>
<p>Every time a cloud-only POS sends an HTTP request to an overseas web server to fetch a barcode or finalize a ticket, it incurs 300ms to 2,000ms of latency. In peak traffic hours or during network throttling, cashiers stare at spinning wheels while customer lines stretch down the street.</p>
<p>When the internet disconnects entirely, cloud systems freeze completely. Cashiers cannot ring sales, open cash drawers, or issue receipts—resulting in lost revenue and severe regulatory compliance risk.</p>

<h3>Autonomous Local Architecture</h3>
<p>Clarity Retail LAN operates completely independently on local in-store hardware using a high-performance local database engine. Counter operations—product lookup, line item calculations, discount authorization, and receipt printing—execute in <strong>under 50 milliseconds</strong> with zero internet dependency.</p>

<h3>Seamless ZIMRA FDMS Compliance</h3>
<p>Regulatory compliance is built directly into the local execution loop:</p>
<ul>
    <li><strong>Cryptographic Digital Signatures:</strong> Every receipt is cryptographically signed locally in accordance with tax authority standards.</li>
    <li><strong>Verifiable Fiscal QR Codes:</strong> Receipts print complete with verified QR codes readable by customer smartphones and regulatory inspectors.</li>
    <li><strong>Offline Queue & Silent Cloud Push:</strong> When internet connectivity is offline, fiscal events queue locally on disk. The moment connection restores, an encrypted background daemon synchronizes logs with both the tax authority gateway and the Clarity Cloud Hub.</li>
</ul>
<p>Your store never stops selling, your cashiers never wait on web servers, and your fiscal compliance remains 100% spotless.</p>
"""
        }
    ]


def public_pricing(request):
    """
    Public pricing & licensing breakdown page.
    """
    context = {
        'platform_name': 'Clarity Retail',
    }
    return render(request, 'tenants/pricing.html', context)


def public_requirements(request):
    """
    Public hardware, OS, printer, and fiscal compatibility specifications page.
    """
    context = {
        'platform_name': 'Clarity Retail',
    }
    return render(request, 'tenants/requirements.html', context)


def public_how_it_works(request):
    """
    Public architectural and 3-step onboarding walkthrough page.
    """
    context = {
        'platform_name': 'Clarity Retail',
    }
    return render(request, 'tenants/how_it_works.html', context)


def public_blog_list(request):
    """
    Public engineering & retail blog article directory.
    """
    posts = get_curated_blog_posts()
    selected_category = request.GET.get('category')
    if selected_category:
        posts = [p for p in posts if p['category'].lower() == selected_category.lower()]

    context = {
        'platform_name': 'Clarity Retail Blog',
        'posts': posts,
        'selected_category': selected_category,
    }
    return render(request, 'tenants/blog_list.html', context)


def public_blog_detail(request, slug):
    """
    Public engineering & retail article reading page.
    """
    posts = get_curated_blog_posts()
    post = next((p for p in posts if p['slug'] == slug), None)
    if not post:
        return redirect('public_blog_list')

    related_posts = [p for p in posts if p['slug'] != slug][:2]

    context = {
        'platform_name': 'Clarity Retail Blog',
        'post': post,
        'related_posts': related_posts,
    }
    return render(request, 'tenants/blog_detail.html', context)



def user_login(request):
    """
    Central authentication portal on the online platform.
    Once authenticated, routes the user to their business selection screen (workspaces).
    """
    if request.user.is_authenticated:
        # Route to central public workspaces list
        return redirect('workspaces_list')

    error_message = None
    if request.method == 'POST':
        identifier = (request.POST.get('email') or request.POST.get('username') or '').strip()
        password = (request.POST.get('password') or '').strip()

        user = authenticate(request, username=identifier, password=password)
        if user is not None:
            if not user.is_active:
                error_message = "Your account is currently disabled. Please contact your system administrator."
            else:
                login(request, user)
                
                # Handle next redirection if present and safe, otherwise default to workspaces
                next_url = request.POST.get('next') or request.GET.get('next')
                if next_url and next_url.startswith('/'):
                    return redirect(next_url)

                return redirect('workspaces_list')
        else:
            error_message = "Invalid email or password. Please verify your credentials."

    return render(request, 'tenants/login.html', {
        'error_message': error_message,
        'platform_name': 'Clarity Retail Hub'
    })


def user_logout(request):
    """
    Completely logs out the user, flushes the session data,
    clears all authentication and session cookies across both tenant and root domains,
    and redirects cleanly to the central login page.
    """
    try:
        request.session.flush()
    except Exception:
        pass
    logout(request)

    port_suffix = get_platform_port_str(request)
    platform_domain = getattr(settings, 'PLATFORM_DOMAIN', None) or request.get_host().split(':')[0]
    redirect_url = f"{request.scheme}://{platform_domain}{port_suffix}/login/"
    response = redirect(redirect_url)
    
    # Delete cookies on both specific host and wildcards
    response.delete_cookie('sessionid', domain=None)
    response.delete_cookie('sessionid', domain='.localhost')
    response.delete_cookie('sessionid', domain='localhost')
    response.delete_cookie('csrftoken', domain=None)
    response.delete_cookie('csrftoken', domain='.localhost')
    response.delete_cookie('csrftoken', domain='localhost')
    response.delete_cookie('active_tenant_schema', path='/')

    return response


@login_required(login_url='user_login')
def select_workspace(request, schema_name):
    """
    Seamlessly switches to the target tenant workspace on its primary subdomain
    using an SSO handover token.
    """
    user = request.user
    company = Company.objects.filter(schema_name=schema_name, is_active=True).first()
    if not company:
        return redirect('workspaces_list')

    # Verify user has access to this tenant (superuser or active membership)
    if not user.is_superuser:
        has_access = TenantMembership.objects.filter(
            user=user,
            company=company,
            is_active=True
        ).exists()
        if not has_access:
            return redirect('workspaces_list')

    base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', 'clarityretail.co.zw')
    is_cloud = 'clarityretail' in request.get_host() or not any(h in request.get_host() for h in ['localhost', '127.0.0.1'])
    dom = company.domains.filter(is_primary=True).first()
    if not dom or 'sslip.io' in dom.domain or (is_cloud and 'localhost' in dom.domain):
        dom_name = f"{company.schema_name}.{base_domain}" if (base_domain and base_domain not in ['localhost', '127.0.0.1']) else f"{company.schema_name}.localhost"
    else:
        dom_name = dom.domain

    port_suffix = get_platform_port_str(request)
    scheme = 'https' if (request.is_secure() or is_cloud) else request.scheme
    token = generate_tenant_sso_token(user, company.schema_name)
    target_url = f"{scheme}://{dom_name}{port_suffix}/sso/auth/?token={token}"

    response = redirect(target_url)
    response.delete_cookie('active_tenant_schema', path='/')
    return response


@login_required(login_url='user_login')
def exit_workspace(request):
    """
    Exits the active tenant workspace and returns to the central workspaces list.
    """
    port_suffix = get_platform_port_str(request)
    base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', 'clarityretail.co.zw')
    is_cloud = 'clarityretail' in request.get_host() or not any(h in request.get_host() for h in ['localhost', '127.0.0.1'])
    platform_domain = base_domain if (is_cloud and base_domain not in ['localhost', '127.0.0.1']) else getattr(settings, 'PLATFORM_DOMAIN', 'localhost')
    scheme = 'https' if (request.is_secure() or is_cloud) else request.scheme
    redirect_url = f"{scheme}://{platform_domain}{port_suffix}/workspaces/"
    response = redirect(redirect_url)
    response.delete_cookie('active_tenant_schema', path='/')
    return response



@login_required(login_url='user_login')
def workspaces_list(request):
    """
    Multi-tenant business selection portal.
    Displays all retail companies/businesses the logged-in user has privileges over.
    Users can inspect their role and select which business workspace to launch.
    """
    user = request.user
    workspaces = []
    base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', 'clarityretail.co.zw')
    port_suffix = get_platform_port_str(request)
    is_cloud = 'clarityretail' in request.get_host() or not any(h in request.get_host() for h in ['localhost', '127.0.0.1'])
    scheme = 'https' if (request.is_secure() or is_cloud) else request.scheme

    def resolve_domain(c):
        dom = c.domains.filter(is_primary=True).first()
        if not dom or 'sslip.io' in dom.domain or (is_cloud and 'localhost' in dom.domain):
            return f"{c.schema_name}.{base_domain}" if (base_domain and base_domain not in ['localhost', '127.0.0.1']) else f"{c.schema_name}.localhost"
        return dom.domain

    if user.is_superuser:
        companies = Company.objects.exclude(schema_name='public').filter(is_active=True)
        for c in companies:
            dom_name = resolve_domain(c)
            token = generate_tenant_sso_token(user, c.schema_name)
            launch_url = f"{scheme}://{dom_name}{port_suffix}/sso/auth/?token={token}"
            workspaces.append({
                'company': c,
                'domain': dom_name,
                'launch_url': launch_url,
                'sso_token': token,
                'role_display': 'System Superadmin',
                'role_code': 'COMPANY_MANAGER',
                'can_approve': True,
                'can_read': True,
                'is_executive': True,
            })
    else:
        memberships = TenantMembership.objects.filter(user=user, is_active=True).select_related('company')
        for m in memberships:
            c = m.company
            if not c.is_active:
                continue
            dom_name = resolve_domain(c)
            token = generate_tenant_sso_token(user, c.schema_name)
            launch_url = f"{scheme}://{dom_name}{port_suffix}/sso/auth/?token={token}"
            workspaces.append({
                'company': c,
                'domain': dom_name,
                'launch_url': launch_url,
                'sso_token': token,
                'role_display': m.get_role_display(),
                'role_code': m.role,
                'can_approve': m.can_approve,
                'can_read': m.can_read,
                'is_executive': m.role == 'COMPANY_MANAGER',
            })

    all_tenants_admin = []
    total_tenants_count = 0
    total_users_count = 0
    active_schemas_count = 0

    if user.is_superuser:
        all_companies = Company.objects.exclude(schema_name='public').order_by('-created_on')
        total_tenants_count = all_companies.count()
        active_schemas_count = all_companies.filter(is_active=True).count()
        total_users_count = User.objects.count()

        for c in all_companies:
            dom_name = resolve_domain(c)
            members_count = TenantMembership.objects.filter(company=c).count()
            all_tenants_admin.append({
                'company': c,
                'domain': dom_name,
                'members_count': members_count,
            })

    port_str = get_platform_port_str(request)
    platforms = CommunityPlatform.objects.filter(is_active=True).order_by('display_order', 'id')

    pending_join_requests_count = 0
    if user.is_superuser:
        pending_join_requests_count = BranchJoinRequest.objects.filter(status='PENDING').count()
    else:
        admin_company_ids = list(
            TenantMembership.objects.filter(
                user=user,
                role='COMPANY_MANAGER',
                is_active=True,
            ).values_list('company_id', flat=True)
        )
        if admin_company_ids:
            pending_join_requests_count = BranchJoinRequest.objects.filter(
                company_id__in=admin_company_ids,
                request_type='SIBLING_JOIN',
                status='PENDING',
            ).count()

    context = {
        'platform_name': 'Clarity Retail Hub',
        'workspaces': workspaces,
        'all_tenants_admin': all_tenants_admin,
        'total_tenants_count': total_tenants_count,
        'total_users_count': total_users_count,
        'active_schemas_count': active_schemas_count,
        'pending_join_requests_count': pending_join_requests_count,
        'platforms': platforms,
        'port_str': port_str,
        'port_suffix': port_str,
        'user': user,
    }
    return render(request, 'tenants/workspaces_list.html', context)


@require_POST
def register_company(request):
    """
    Onboard a new retail enterprise onto Clarity Retail Hub.
    Creates an isolated schema, company profile, and primary domain.
    """
    name = (request.POST.get('company_name') or '').strip()
    subdomain = (request.POST.get('subdomain') or '').strip().lower()
    email = (request.POST.get('email') or '').strip()
    phone = (request.POST.get('phone') or '').strip()
    currency = (request.POST.get('currency_code') or 'USD').strip().upper()

    if not name or not subdomain:
        return JsonResponse({
            'type': 'error',
            'title': 'Missing Information',
            'message': 'Company name and workspace subdomain are required.'
        }, status=400)

    clean_schema = re.sub(r'[^a-z0-9_]', '', subdomain.replace('-', '_'))
    if not clean_schema or len(clean_schema) < 3:
        return JsonResponse({
            'type': 'error',
            'title': 'Invalid Subdomain',
            'message': 'Subdomain must contain at least 3 alphanumeric characters.'
        }, status=400)

    if clean_schema[0].isdigit():
        clean_schema = f"tenant_{clean_schema}"

    if clean_schema in ['public', 'admin', 'api', 'www', 'mail', 'app']:
        return JsonResponse({
            'type': 'warning',
            'title': 'Reserved Subdomain',
            'message': f"'{clean_schema}' is a reserved system name. Please choose another."
        }, status=400)

    with safe_schema_context('public'):
        if Company.objects.filter(schema_name=clean_schema).exists():
            return JsonResponse({
                'type': 'warning',
                'title': 'Workspace Unavailable',
                'message': f"A company with subdomain '{subdomain}' already exists."
            }, status=400)

        try:
            company = Company.objects.create(
                schema_name=clean_schema,
                name=name,
                email=email,
                phone=phone,
                currency_code=currency,
                is_active=True
            )

            base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', 'clarityretail.co.zw')
            base_host = request.get_host().split(':')[0]
            if 'localhost' in base_host or '127.0.0.1' in base_host:
                tenant_domain_str = f"{subdomain}.localhost"
            else:
                clean_base = base_domain if (base_domain and base_domain not in ['localhost', '127.0.0.1']) else base_host.replace('www.', '').replace('public.', '')
                tenant_domain_str = f"{subdomain}.{clean_base}"

            Domain.objects.create(
                domain=tenant_domain_str,
                tenant=company,
                is_primary=True
            )

            # Automatically grant creator executive membership
            if request.user.is_authenticated:
                TenantMembership.objects.create(
                    user=request.user,
                    company=company,
                    role='COMPANY_MANAGER',
                    can_approve=True,
                    can_read=True
                )

            return JsonResponse({
                'type': 'success',
                'title': 'Workspace Created',
                'message': f"Successfully created workspace for {name}. Domain: {tenant_domain_str}",
                'schema_name': clean_schema,
                'domain': tenant_domain_str
            })
        except Exception as e:
            return JsonResponse({
                'type': 'error',
                'title': 'Creation Failed',
                'message': f"Failed to provision company tenant schema: {str(e)}"
            }, status=500)


@require_POST
@login_required(login_url='user_login')
def toggle_tenant_status(request, company_id):
    """
    Allows a superuser to activate or suspend (pause) a tenant company.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    company = get_object_or_404(Company, id=company_id)
    if company.schema_name == 'public':
        return JsonResponse({'type': 'error', 'message': 'Cannot modify the public system schema.'}, status=400)

    company.is_active = not company.is_active
    company.save(update_fields=['is_active'])

    return JsonResponse({
        'type': 'success',
        'is_active': company.is_active,
        'message': f"Company '{company.name}' has been {'resumed' if company.is_active else 'paused / suspended'}."
    })


@require_POST
@login_required(login_url='user_login')
def update_tenant(request, company_id):
    """
    Update tenant enterprise details (name, trading name, email, phone, currency, tax numbers).
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    company = get_object_or_404(Company, id=company_id)
    if company.schema_name == 'public':
        return JsonResponse({'type': 'error', 'message': 'Cannot modify the public system schema.'}, status=400)

    name = (request.POST.get('name') or '').strip()
    if not name:
        return JsonResponse({'type': 'error', 'message': 'Enterprise name cannot be empty.'}, status=400)

    company.name = name
    company.trade_name = (request.POST.get('trade_name') or '').strip() or None
    company.email = (request.POST.get('email') or '').strip() or None
    company.phone = (request.POST.get('phone') or '').strip() or None
    company.currency_code = (request.POST.get('currency_code') or 'USD').strip().upper()
    company.currency_symbol = (request.POST.get('currency_symbol') or '$').strip()
    company.tin_number = (request.POST.get('tin_number') or '').strip() or None
    company.vat_number = (request.POST.get('vat_number') or '').strip() or None
    company.prz_number = (request.POST.get('prz_number') or '').strip() or None
    company.address = (request.POST.get('address') or '').strip() or None
    company.save()

    return JsonResponse({
        'type': 'success',
        'message': f"Enterprise '{company.name}' updated successfully."
    })


@require_POST
@login_required(login_url='user_login')
def delete_tenant(request, company_id):
    """
    Permanently delete a tenant company, its domain records, memberships, and PostgreSQL schema.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    company = get_object_or_404(Company, id=company_id)
    if company.schema_name == 'public':
        return JsonResponse({'type': 'error', 'message': 'Cannot delete the public system schema.'}, status=400)

    company_name = company.name
    schema_name = company.schema_name

    try:
        # Django-tenants will automatically drop the Postgres schema if auto_drop_schema is True,
        # or we invoke delete which triggers schema deletion.
        company.delete(force_drop=True)
        return JsonResponse({
            'type': 'success',
            'message': f"Enterprise '{company_name}' and schema '{schema_name}' have been permanently deleted."
        })
    except Exception as e:
        return JsonResponse({
            'type': 'error',
            'message': f"Failed to delete tenant schema: {str(e)}"
        }, status=500)


@login_required(login_url='user_login')
def get_tenant_details(request, company_id):
    """
    Retrieve tenant data and all its assigned users/memberships for editing.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    company = get_object_or_404(Company, id=company_id)
    dom = company.domains.filter(is_primary=True).first()
    base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', 'clarityretail.co.zw')
    is_cloud = 'clarityretail' in request.get_host() or not any(h in request.get_host() for h in ['localhost', '127.0.0.1'])
    dom_str = dom.domain if dom else None
    if not dom_str or 'sslip.io' in dom_str or (is_cloud and 'localhost' in dom_str):
        resolved_domain = f"{company.schema_name}.{base_domain}" if (base_domain and base_domain not in ['localhost', '127.0.0.1']) else f"{company.schema_name}.localhost"
    else:
        resolved_domain = dom_str

    memberships = TenantMembership.objects.filter(company=company).select_related('user')
    users_list = []
    for m in memberships:
        users_list.append({
            'membership_id': m.id,
            'user_id': m.user.id,
            'username': m.user.username,
            'email': m.user.email,
            'full_name': m.user.get_full_name() or m.user.username,
            'role': m.role,
            'role_display': m.get_role_display(),
            'is_active': m.is_active and m.user.is_active,
            'can_approve': m.can_approve,
            'can_read': m.can_read,
        })

    return JsonResponse({
        'type': 'success',
        'company': {
            'id': company.id,
            'name': company.name,
            'trade_name': company.trade_name or '',
            'schema_name': company.schema_name,
            'domain': resolved_domain,
            'email': company.email or '',
            'phone': company.phone or '',
            'currency_code': company.currency_code,
            'currency_symbol': company.currency_symbol,
            'tin_number': company.tin_number or '',
            'vat_number': company.vat_number or '',
            'prz_number': company.prz_number or '',
            'address': company.address or '',
            'is_active': company.is_active,
        },
        'users': users_list
    })


@require_POST
@login_required(login_url='user_login')
def add_tenant_user(request, company_id):
    """
    Add a new or existing user to a specific tenant with assigned role.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    company = get_object_or_404(Company, id=company_id)
    email = (request.POST.get('email') or '').strip().lower()
    username = (request.POST.get('username') or '').strip().lower()
    first_name = (request.POST.get('first_name') or '').strip()
    last_name = (request.POST.get('last_name') or '').strip()
    password = (request.POST.get('password') or '').strip()
    role = (request.POST.get('role') or 'STAFF').strip()

    if not email:
        return JsonResponse({'type': 'error', 'message': 'Email address is required.'}, status=400)

    # Find or create user in shared auth
    user = User.objects.filter(email__iexact=email).first()
    if not user:
        if not username:
            username = email.split('@')[0]
        # Ensure username uniqueness
        base_username = username
        counter = 1
        while User.objects.filter(username=username).exists():
            username = f"{base_username}{counter}"
            counter += 1

        if not password:
            password = 'password123'  # default initial password

        user = User.objects.create_user(
            username=username,
            email=email,
            password=password,
            first_name=first_name,
            last_name=last_name,
            is_active=True
        )
    else:
        if first_name and not user.first_name:
            user.first_name = first_name
        if last_name and not user.last_name:
            user.last_name = last_name
        if password:
            user.set_password(password)
        user.save()

    # Create or update membership
    membership, created = TenantMembership.objects.get_or_create(
        user=user,
        company=company,
        defaults={
            'role': role,
            'can_approve': role in ['COMPANY_MANAGER', 'BRANCH_MANAGER', 'SUPERVISOR'],
            'can_read': True,
            'is_active': True
        }
    )
    if not created:
        membership.role = role
        membership.can_approve = role in ['COMPANY_MANAGER', 'BRANCH_MANAGER', 'SUPERVISOR']
        membership.is_active = True
        membership.save()

    return JsonResponse({
        'type': 'success',
        'message': f"User '{user.email}' linked to '{company.name}' with role {membership.get_role_display()}."
    })


@require_POST
@login_required(login_url='user_login')
def toggle_tenant_user_status(request, membership_id):
    """
    Pause/Activate a specific tenant user membership or account.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    membership = get_object_or_404(TenantMembership, id=membership_id)
    membership.is_active = not membership.is_active
    membership.save(update_fields=['is_active'])

    return JsonResponse({
        'type': 'success',
        'is_active': membership.is_active,
        'message': f"User '{membership.user.email}' status set to {'active' if membership.is_active else 'paused / suspended'} for {membership.company.name}."
    })


@require_POST
@login_required(login_url='user_login')
def delete_tenant_user(request, membership_id):
    """
    Remove a user from a tenant (deletes the TenantMembership).
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    membership = get_object_or_404(TenantMembership, id=membership_id)
    user_email = membership.user.email
    company_name = membership.company.name
    membership.delete()

    return JsonResponse({
        'type': 'success',
        'message': f"Removed user '{user_email}' from '{company_name}'."
    })


def password_recovery(request):
    """
    Self-service password recovery portal.
    Allows users to enter their registered email address to initiate account recovery.
    """
    message = None
    status = None
    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip().lower()
        if not email:
            status = 'error'
            message = 'Please provide your registered email address.'
        else:
            user = User.objects.filter(email__iexact=email).first()
            if user:
                status = 'success'
                message = f"Password reset instructions and verification link have been dispatched to {email}. Please inspect your inbox."
            else:
                # Security best practice: don't leak user existence, or inform cleanly
                status = 'info'
                message = f"If an account exists for {email}, recovery instructions have been sent. Check your inbox or contact your administrator."

    return render(request, 'tenants/password_recovery.html', {
        'message': message,
        'status': status,
        'platform_name': 'Clarity Retail Hub'
    })


@login_required(login_url='user_login')
def system_admin_dashboard(request):
    """
    Dedicated System Admin Dashboard for master platform administrators.
    Allows managing tenants, isolated database schemas, platform metrics, and system configuration.
    """
    if not request.user.is_superuser:
        return redirect('workspaces_list')

    all_companies = Company.objects.exclude(schema_name='public').order_by('-created_on')
    total_tenants_count = all_companies.count()
    active_schemas_count = all_companies.filter(is_active=True).count()
    total_users_count = User.objects.count()
    base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', 'clarityretail.co.zw')
    is_cloud = 'clarityretail' in request.get_host() or not any(h in request.get_host() for h in ['localhost', '127.0.0.1'])

    all_tenants_admin = []
    for c in all_companies:
        dom = c.domains.filter(is_primary=True).first()
        dom_str = dom.domain if dom else None
        if not dom_str or 'sslip.io' in dom_str or (is_cloud and 'localhost' in dom_str):
            dom_name = f"{c.schema_name}.{base_domain}" if (base_domain and base_domain not in ['localhost', '127.0.0.1']) else f"{c.schema_name}.localhost"
        else:
            dom_name = dom_str
        members_count = TenantMembership.objects.filter(company=c).count()
        all_tenants_admin.append({
            'company': c,
            'domain': dom_name,
            'members_count': members_count,
        })

    port_str = get_platform_port_str(request)
    platforms = CommunityPlatform.objects.all().order_by('display_order', 'id')
    pending_join_requests = BranchJoinRequest.objects.filter(status='PENDING').select_related('company').order_by('-created_at')
    recent_join_requests = BranchJoinRequest.objects.exclude(status='PENDING').select_related('company', 'reviewed_by').order_by('-reviewed_at')[:15]

    context = {
        'platform_name': 'Clarity Retail Hub',
        'base_domain': base_domain,
        'all_tenants_admin': all_tenants_admin,
        'total_tenants_count': total_tenants_count,
        'total_users_count': total_users_count,
        'active_schemas_count': active_schemas_count,
        'platforms': platforms,
        'pending_join_requests': pending_join_requests,
        'pending_join_requests_count': pending_join_requests.count(),
        'recent_join_requests': recent_join_requests,
        'port_str': port_str,
        'user': request.user,
    }
    return render(request, 'tenants/system_admin_dashboard.html', context)


@require_POST
@login_required(login_url='user_login')
def add_community_platform(request):
    """
    Add a new sibling ecosystem server/service directly from System Admin.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    name = (request.POST.get('name') or '').strip()
    role_title = (request.POST.get('role_title') or '').strip()
    server_url = (request.POST.get('server_url') or '').strip()
    code = (request.POST.get('code') or '').strip().lower()
    icon_class = (request.POST.get('icon_class') or 'fa-solid fa-server').strip()
    accent_color = (request.POST.get('accent_color') or '#14b8a6').strip()
    badge_label = (request.POST.get('badge_label') or '').strip() or None
    description = (request.POST.get('description') or '').strip()
    try:
        display_order = int(request.POST.get('display_order') or 0)
    except (ValueError, TypeError):
        display_order = 0

    if not name or not server_url:
        return JsonResponse({'type': 'error', 'message': 'Platform name and server URL are required.'}, status=400)

    if not code:
        code = re.sub(r'[^a-z0-9_]', '', name.lower().replace(' ', '_'))

    # Ensure code uniqueness
    base_code = code
    counter = 1
    while CommunityPlatform.objects.filter(code=code).exists():
        code = f"{base_code}_{counter}"
        counter += 1

    platform = CommunityPlatform.objects.create(
        name=name,
        role_title=role_title or 'Ecosystem Sibling Platform',
        server_url=server_url,
        code=code,
        icon_class=icon_class,
        accent_color=accent_color,
        badge_label=badge_label,
        description=description or f"Direct server endpoint for {name}",
        display_order=display_order,
        is_active=True
    )

    return JsonResponse({
        'type': 'success',
        'message': f"Server connection for '{platform.name}' created successfully.",
        'platform_id': platform.id
    })


@require_POST
@login_required(login_url='user_login')
def update_community_platform(request, platform_id):
    """
    Update an existing sibling ecosystem server/service directly from System Admin.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    platform = get_object_or_404(CommunityPlatform, id=platform_id)

    name = (request.POST.get('name') or '').strip()
    role_title = (request.POST.get('role_title') or '').strip()
    server_url = (request.POST.get('server_url') or '').strip()
    icon_class = (request.POST.get('icon_class') or '').strip()
    accent_color = (request.POST.get('accent_color') or '').strip()
    badge_label = (request.POST.get('badge_label') or '').strip()
    description = (request.POST.get('description') or '').strip()
    is_active = request.POST.get('is_active')

    if not name or not server_url:
        return JsonResponse({'type': 'error', 'message': 'Platform name and server URL cannot be empty.'}, status=400)

    platform.name = name
    if role_title:
        platform.role_title = role_title
    platform.server_url = server_url
    if icon_class:
        platform.icon_class = icon_class
    if accent_color:
        platform.accent_color = accent_color
    platform.badge_label = badge_label if badge_label else None
    if description:
        platform.description = description
    if is_active is not None:
        platform.is_active = is_active in ['true', 'True', '1', True]

    try:
        if 'display_order' in request.POST:
            platform.display_order = int(request.POST.get('display_order'))
    except (ValueError, TypeError):
        pass

    platform.save()

    return JsonResponse({
        'type': 'success',
        'message': f"Platform '{platform.name}' details updated successfully."
    })


@require_POST
@login_required(login_url='user_login')
def delete_community_platform(request, platform_id):
    """
    Delete a sibling ecosystem server connection directly from System Admin.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    platform = get_object_or_404(CommunityPlatform, id=platform_id)
    platform_name = platform.name
    platform.delete()

    return JsonResponse({
        'type': 'success',
        'message': f"Server connection for '{platform_name}' removed successfully."
    })


@login_required(login_url='user_login')
def get_community_platform_details(request, platform_id):
    """
    Fetch platform details for modal editing.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    platform = get_object_or_404(CommunityPlatform, id=platform_id)
    return JsonResponse({
        'type': 'success',
        'platform': {
            'id': platform.id,
            'name': platform.name,
            'role_title': platform.role_title,
            'server_url': platform.server_url,
            'code': platform.code,
            'icon_class': platform.icon_class,
            'accent_color': platform.accent_color,
            'badge_label': platform.badge_label or '',
            'description': platform.description,
            'is_active': platform.is_active,
            'display_order': platform.display_order,
            'is_current_platform': platform.is_current_platform
        }
    })


# ── Edge LAN Online Registration & Sibling Branch Approval APIs ──────────

_RESERVED_SCHEMAS = {'public', 'admin', 'api', 'www', 'mail', 'app', 'hub', 'static', 'media'}


def _unique_schema_slug(raw_val: str) -> str:
    base = re.sub(r'[^a-z0-9_]', '_', str(raw_val or '').strip().lower().replace('-', '_')).strip('_')
    base = re.sub(r'_+', '_', base)[:48]
    if not base or len(base) < 3 or base in _RESERVED_SCHEMAS:
        base = f"retail_{base}" if base else "retail_store"
    if base[0].isdigit():
        base = f"tenant_{base}"
    candidate = base
    suffix = 2
    while Company.objects.filter(schema_name=candidate).exists() or candidate in _RESERVED_SCHEMAS:
        candidate = f"{base[:44]}_{suffix}"
        suffix += 1
    return candidate


def _primary_domain_for_company(company: Company, request=None) -> str:
    dom = company.domains.filter(is_primary=True).first() or company.domains.first()
    if dom and dom.domain:
        return dom.domain
    base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', 'localhost')
    if request:
        req_host = request.get_host().split(':')[0].lower()
        if req_host in ('localhost', '127.0.0.1', 'host.docker.internal'):
            return f"{company.schema_name.replace('_', '-')}.localhost"
    if base_domain and base_domain not in ('localhost', '127.0.0.1'):
        return f"{company.schema_name.replace('_', '-')}.{base_domain}"
    return f"{company.schema_name.replace('_', '-')}.localhost"


def _resolve_company_for_join(tenant_identifier: str):
    """
    Resolves an active Company tenant from a domain, subdomain, or schema_name.
    """
    ident = str(tenant_identifier or '').strip().lower()
    if not ident:
        return None
    # Strip protocol and path if user pasted a URL
    ident = re.sub(r'^https?://', '', ident).split('/')[0].split(':')[0].strip()
    if not ident:
        return None

    with safe_schema_context('public'):
        # 1. Exact Domain match
        dom = Domain.objects.select_related('tenant').filter(domain__iexact=ident).first()
        if dom and dom.tenant and dom.tenant.schema_name != 'public' and dom.tenant.is_active:
            return dom.tenant

        # 2. Exact schema_name match (or hyphen-to-underscore)
        slug_candidate = ident.split('.')[0].replace('-', '_')
        comp = Company.objects.exclude(schema_name='public').filter(
            schema_name__iexact=slug_candidate,
            is_active=True,
        ).first()
        if comp:
            return comp

        # 3. Domain prefix match (e.g. "acme" matches "acme.localhost" or "acme.clarityretail.co.zw")
        dom_prefix = Domain.objects.select_related('tenant').filter(
            domain__istartswith=f"{ident.split('.')[0]}."
        ).first()
        if dom_prefix and dom_prefix.tenant and dom_prefix.tenant.schema_name != 'public' and dom_prefix.tenant.is_active:
            return dom_prefix.tenant

    return None


def _next_branch_code_for_company(company: Company) -> str:
    """
    Auto-generates the next unique sequential branch code for a company
    (e.g. ACME-BR02, ACME-BR03), avoiding collisions with both existing
    branches in the tenant schema and pending BranchJoinRequests.
    """
    prefix = re.sub(r'[^A-Z0-9]', '', (company.schema_name or company.name or 'BR').upper())[:4] or 'BR'
    existing_codes = set()
    with safe_schema_context(company.schema_name):
        from branches.models import Branch
        existing_codes.update(
            str(c).upper() for c in Branch.objects.values_list('branch_code', flat=True) if c
        )
    with safe_schema_context('public'):
        existing_codes.update(
            str(c).upper()
            for c in BranchJoinRequest.objects.filter(company=company, status='PENDING').values_list('branch_code', flat=True)
            if c
        )

    seq = max(len(existing_codes) + 1, 2 if existing_codes else 1)
    while True:
        candidate = f"{prefix}-BR{seq:02d}"
        if candidate not in existing_codes:
            return candidate
        seq += 1


@csrf_exempt
@require_POST
def edge_tenant_lookup_api(request):
    """
    Returns global company details and an auto-generated next branch code for an active
    Company tenant so a new LAN installation can adopt a sibling branch from online.
    Endpoint: POST /api/edge/tenant-lookup/
    """
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload.'}, status=400)

    tenant_identifier = str(payload.get('tenant_domain') or payload.get('tenant_identifier') or payload.get('subdomain') or '').strip()
    if not tenant_identifier:
        return JsonResponse({'status': 'error', 'message': 'Target tenant domain or workspace subdomain is required.'}, status=400)

    company = _resolve_company_for_join(tenant_identifier)
    if not company:
        return JsonResponse({
            'status': 'error',
            'message': f"No active tenant workspace found matching '{tenant_identifier}'. Please verify the tenant domain or subdomain."
        }, status=404)

    with safe_schema_context(company.schema_name):
        from branches.models import Branch
        existing_branch_count = Branch.objects.count()

    suggested_code = _next_branch_code_for_company(company)
    primary_domain = _primary_domain_for_company(company, request=request)

    return JsonResponse({
        'status': 'success',
        'company_id': company.id,
        'company_name': company.name,
        'trade_name': company.trade_name or company.name,
        'schema_name': company.schema_name,
        'domain': primary_domain,
        'tin_number': company.tin_number or '',
        'vat_number': company.vat_number or '',
        'prz_number': company.prz_number or '',
        'currency_code': company.currency_code or 'USD',
        'currency_symbol': company.currency_symbol or '$',
        'timezone': company.timezone or 'Africa/Harare',
        'company_email': company.email or '',
        'company_phone': company.phone or '',
        'head_office_address': company.address or '',
        'existing_branch_count': existing_branch_count,
        'suggested_branch_code': suggested_code,
    })


@csrf_exempt
@require_POST
def edge_register_main_branch_api(request):
    """
    Online registration endpoint for a Clarity Retail LAN edge node registering as
    the Main Branch of a brand-new Company tenant (modeled on Fresh Stock's register_pos_api).
    Endpoint: POST /api/edge/register-main/
    """
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload.'}, status=400)

    company_name = str(payload.get('company_name') or '').strip()
    raw_subdomain = str(payload.get('subdomain') or payload.get('schema_name') or '').strip().lower()
    branch_code = re.sub(r'[^A-Z0-9_-]', '', str(payload.get('branch_code') or 'MAIN-01').strip().upper()) or 'MAIN-01'
    branch_name = str(payload.get('branch_name') or 'Main Branch').strip() or 'Main Branch'
    address = str(payload.get('address') or '').strip()
    phone = str(payload.get('phone') or '').strip()[:50]
    company_email = str(payload.get('company_email') or payload.get('email') or '').strip().lower()
    tin_number = str(payload.get('tin_number') or '').strip()[:50]
    vat_number = str(payload.get('vat_number') or '').strip()[:50]
    prz_number = str(payload.get('prz_number') or '').strip()[:50]
    currency_code = str(payload.get('currency_code') or 'USD').strip().upper()[:10] or 'USD'
    currency_symbol = str(payload.get('currency_symbol') or '$').strip()[:5] or '$'
    manager_name = str(payload.get('manager_name') or payload.get('owner_name') or '').strip()
    hardware_fingerprint = str(payload.get('hardware_fingerprint') or '').strip()[:128]

    owner_name = str(payload.get('owner_name') or '').strip()
    owner_email = str(payload.get('owner_email') or company_email).strip().lower()
    owner_password = str(payload.get('owner_password') or '')
    request_secret = str(payload.get('request_secret') or '').strip()

    if not company_name:
        return JsonResponse({'status': 'error', 'message': 'Company name is required.'}, status=400)
    if not owner_email or '@' not in owner_email:
        return JsonResponse({'status': 'error', 'message': 'A valid Hub administrator email is required.'}, status=400)
    if len(owner_password) < 6:
        return JsonResponse({'status': 'error', 'message': 'Hub administrator password must be at least 6 characters.'}, status=400)
    if len(request_secret) < 16:
        return JsonResponse({'status': 'error', 'message': 'Valid request_secret is required.'}, status=400)

    # Validate explicit subdomain if provided
    if raw_subdomain:
        clean_sub = re.sub(r'[^a-z0-9_]', '', raw_subdomain.replace('-', '_'))
        if len(clean_sub) < 3:
            return JsonResponse({'status': 'error', 'message': 'Workspace subdomain must be at least 3 alphanumeric characters.'}, status=400)
        if clean_sub in _RESERVED_SCHEMAS:
            return JsonResponse({'status': 'error', 'message': f"'{clean_sub}' is a reserved workspace name."}, status=400)
        if clean_sub[0].isdigit():
            clean_sub = f"tenant_{clean_sub}"
    else:
        clean_sub = None

    with safe_schema_context('public'):
        if clean_sub and Company.objects.filter(schema_name=clean_sub).exists():
            return JsonResponse({
                'status': 'error',
                'message': f"A tenant workspace with subdomain '{raw_subdomain}' already exists. Choose another subdomain or register as a Sibling Branch to join it."
            }, status=409)

        slug = clean_sub or _unique_schema_slug(company_name)

        # Protect existing portal accounts (Fresh Stock pattern: verify password if email exists)
        is_pbkdf2 = owner_password.startswith('pbkdf2_sha256$')
        existing_user = User.objects.filter(email__iexact=owner_email).first() or User.objects.filter(username__iexact=owner_email).first()
        if existing_user:
            matches = (existing_user.password == owner_password) if is_pbkdf2 else existing_user.check_password(owner_password)
            if not matches:
                return JsonResponse({
                    'status': 'error',
                    'message': 'An account with this email already exists on Retail Hub. Enter that account\'s password or use a different admin email.'
                }, status=409)

        name_parts = (owner_name or manager_name or owner_email.split('@')[0]).split(None, 1)
        first_name = name_parts[0][:150]
        last_name = name_parts[1][:150] if len(name_parts) > 1 else ''

        try:
            with transaction.atomic():
                company = Company.objects.create(
                    schema_name=slug,
                    name=company_name[:200],
                    trade_name=company_name[:200],
                    tin_number=tin_number or None,
                    vat_number=vat_number or None,
                    prz_number=prz_number or None,
                    email=company_email or owner_email,
                    phone=phone or None,
                    address=address or None,
                    currency_code=currency_code,
                    currency_symbol=currency_symbol,
                    is_active=False,  # Pending System Superuser approval online
                )

                base_domain = getattr(settings, 'TENANT_BASE_DOMAIN', 'localhost')
                req_host = request.get_host().split(':')[0].lower()
                host_slug = slug.replace('_', '-')
                if req_host in ('localhost', '127.0.0.1', 'host.docker.internal'):
                    primary_domain = f"{host_slug}.localhost"
                else:
                    clean_base = base_domain if (base_domain and base_domain not in ('localhost', '127.0.0.1')) else req_host.replace('www.', '').replace('public.', '')
                    primary_domain = f"{host_slug}.{clean_base}"

                Domain.objects.create(domain=primary_domain, tenant=company, is_primary=True)
                if not primary_domain.endswith('.localhost'):
                    Domain.objects.get_or_create(domain=f"{host_slug}.localhost", tenant=company, is_primary=False)

                user = existing_user
                if not user:
                    if is_pbkdf2:
                        user = User(
                            username=owner_email,
                            email=owner_email,
                            password=owner_password,
                            first_name=first_name,
                            last_name=last_name,
                            is_active=True,
                        )
                        user.save()
                    else:
                        user = User.objects.create_user(
                            username=owner_email,
                            email=owner_email,
                            password=owner_password,
                            first_name=first_name,
                            last_name=last_name,
                            is_active=True,
                        )

                TenantMembership.objects.get_or_create(
                    user=user,
                    company=company,
                    defaults={
                        'role': 'COMPANY_MANAGER',
                        'can_approve': True,
                        'can_read': True,
                        'is_active': True,
                    }
                )

                from subscriptions.models import CompanySubscription
                CompanySubscription.objects.get_or_create(
                    company=company,
                    defaults={
                        'status': 'TRIAL',
                        'expires_at': timezone.localdate() + timedelta(days=60),
                        'billing_email': owner_email,
                        'billing_phone': phone,
                    }
                )

            # Create Main Branch inside the newly provisioned tenant schema (INACTIVE until System Superuser approves)
            with safe_schema_context(company.schema_name):
                from branches.models import Branch
                branch = Branch.objects.create(
                    branch_code=branch_code[:50],
                    name=branch_name[:150],
                    address=address or None,
                    phone=phone or None,
                    email=company_email or owner_email,
                    manager_name=manager_name or owner_name or None,
                    is_headquarters=True,
                    is_main_branch=True,
                    hardware_fingerprint=hardware_fingerprint or None,
                    pairing_status='PAIRED_LOCKED' if hardware_fingerprint else 'UNPAIRED',
                    paired_at=timezone.now() if hardware_fingerprint else None,
                    status='INACTIVE',
                )

            join_req = BranchJoinRequest.objects.create(
                company=company,
                request_type='MAIN_TENANT',
                branch_code=branch.branch_code,
                branch_name=branch.name,
                manager_name=manager_name or owner_name or '',
                phone=phone or '',
                email=company_email or owner_email,
                address=address or '',
                request_notes=f"New tenant registration by Main Branch ({branch.name}) — Owner: {owner_email}",
                hardware_fingerprint=hardware_fingerprint or '',
                request_secret_hash=hash_join_secret(request_secret),
                approved_branch_id=str(branch.id),
                status='PENDING',
            )
        except Exception as e:
            return JsonResponse({
                'status': 'error',
                'message': f"Failed to provision tenant and main branch: {str(e)}"
            }, status=500)

    port_suffix = get_platform_port_str(request)
    scheme = 'https' if request.is_secure() else request.scheme
    portal_url = f"{scheme}://{primary_domain}{port_suffix}"

    return JsonResponse({
        'status': 'success',
        'approval_status': 'PENDING',
        'request_id': str(join_req.id),
        'message': f"Tenant '{company.name}' & Main Branch '{branch.name}' [{branch.branch_code}] created and submitted for System Superuser approval on Retail Hub.",
        'company_id': company.id,
        'company_name': company.name,
        'schema_name': company.schema_name,
        'domain': primary_domain,
        'portal_url': portal_url,
        'branch_id': str(branch.id),
        'branch_code': branch.branch_code,
        'branch_name': branch.name,
        'is_main_branch': True,
    }, status=201)


@csrf_exempt
@require_POST
def edge_join_tenant_request_api(request):
    """
    Submits a sibling branch join request from a Clarity Retail LAN node to an existing Company tenant.
    The request stays PENDING until approved on Retail Hub by a Tenant Admin (COMPANY_MANAGER) or System Admin.
    Endpoint: POST /api/edge/join-request/
    """
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload.'}, status=400)

    tenant_identifier = str(payload.get('tenant_domain') or payload.get('tenant_identifier') or payload.get('subdomain') or '').strip()
    branch_code = re.sub(r'[^A-Z0-9_-]', '', str(payload.get('branch_code') or '').strip().upper())
    branch_name = str(payload.get('branch_name') or '').strip()
    manager_name = str(payload.get('manager_name') or '').strip()[:150]
    phone = str(payload.get('phone') or '').strip()[:80]
    email = str(payload.get('email') or '').strip().lower()
    address = str(payload.get('address') or '').strip()
    request_notes = str(payload.get('request_notes') or '').strip()
    hardware_fingerprint = str(payload.get('hardware_fingerprint') or '').strip()[:128]
    request_secret = str(payload.get('request_secret') or '').strip()

    if not tenant_identifier:
        return JsonResponse({'status': 'error', 'message': 'Target tenant domain or workspace subdomain is required.'}, status=400)
    if not branch_name:
        return JsonResponse({'status': 'error', 'message': 'Branch name is required.'}, status=400)
    if len(request_secret) < 16:
        return JsonResponse({'status': 'error', 'message': 'Valid request_secret is required.'}, status=400)

    company = _resolve_company_for_join(tenant_identifier)
    if not company:
        return JsonResponse({
            'status': 'error',
            'message': f"No active tenant workspace found matching '{tenant_identifier}'. Please verify the tenant domain or subdomain."
        }, status=404)

    # Auto-assign the next unique sequential branch code if not explicitly supplied
    if not branch_code:
        branch_code = _next_branch_code_for_company(company)

    # Ensure branch_code does not already exist inside that tenant
    with safe_schema_context(company.schema_name):
        from branches.models import Branch
        if Branch.objects.filter(branch_code__iexact=branch_code).exists():
            return JsonResponse({
                'status': 'error',
                'message': f"Branch code '{branch_code}' is already registered under '{company.name}'. Please choose a unique branch code."
            }, status=409)

    with safe_schema_context('public'):
        if BranchJoinRequest.objects.filter(company=company, branch_code__iexact=branch_code, status='PENDING').exists():
            return JsonResponse({
                'status': 'error',
                'message': f"A pending join request for branch code '{branch_code}' already exists for '{company.name}'."
            }, status=409)

        join_req = BranchJoinRequest.objects.create(
            company=company,
            branch_code=branch_code[:50],
            branch_name=branch_name[:150],
            manager_name=manager_name,
            phone=phone,
            email=email,
            address=address,
            request_notes=request_notes,
            hardware_fingerprint=hardware_fingerprint,
            request_secret_hash=hash_join_secret(request_secret),
            status='PENDING',
        )
        primary_domain = _primary_domain_for_company(company, request=request)

    return JsonResponse({
        'status': 'success',
        'approval_status': 'PENDING',
        'message': f"Join request submitted for '{company.name}'. Waiting for approval by a Tenant Admin or System Admin at Retail Hub.",
        'request_id': str(join_req.id),
        'company_name': company.name,
        'schema_name': company.schema_name,
        'domain': primary_domain,
        'branch_code': join_req.branch_code,
        'branch_name': join_req.branch_name,
    }, status=201)


@csrf_exempt
@require_POST
def edge_join_request_status_api(request):
    """
    Allows a requesting LAN node to check whether its pending sibling branch join request
    has been approved or rejected. On APPROVED, returns the issued sync_token once and clears it.
    Endpoint: POST /api/edge/join-status/
    """
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload.'}, status=400)

    request_id = str(payload.get('request_id') or '').strip()
    request_secret = str(payload.get('request_secret') or '').strip()
    if not request_id or not request_secret:
        return JsonResponse({'status': 'error', 'message': 'request_id and request_secret are required.'}, status=400)

    with safe_schema_context('public'):
        join_req = BranchJoinRequest.objects.select_related('company').filter(id=request_id).first()
        if not join_req:
            return JsonResponse({'status': 'error', 'message': 'Join request not found.'}, status=404)

        provided_hash = hash_join_secret(request_secret)
        if not hmac.compare_digest(join_req.request_secret_hash, provided_hash):
            return JsonResponse({'status': 'error', 'message': 'Unauthorized: invalid request secret.'}, status=403)

        primary_domain = _primary_domain_for_company(join_req.company, request=request)

        if join_req.status == 'PENDING':
            return JsonResponse({
                'status': 'success',
                'approval_status': 'PENDING',
                'message': f"Still awaiting approval from '{join_req.company.name}' admins or Retail Hub System Admin.",
                'company_name': join_req.company.name,
                'domain': primary_domain,
                'branch_code': join_req.branch_code,
                'branch_name': join_req.branch_name,
            })

        if join_req.status == 'REJECTED':
            return JsonResponse({
                'status': 'success',
                'approval_status': 'REJECTED',
                'message': join_req.review_notes or 'Your branch join request was declined by the administrator.',
                'review_notes': join_req.review_notes,
                'company_name': join_req.company.name,
                'domain': primary_domain,
            })

        # APPROVED: hand over issued_sync_token once and clear plaintext secret from queue
        token_to_return = join_req.issued_sync_token
        if token_to_return:
            join_req.issued_sync_token = ''
            join_req.token_claimed_at = timezone.now()
            join_req.save(update_fields=['issued_sync_token', 'token_claimed_at', 'updated_at'])

        return JsonResponse({
            'status': 'success',
            'approval_status': 'APPROVED',
            'message': f"Branch '{join_req.branch_name}' [{join_req.branch_code}] approved for '{join_req.company.name}'!",
            'company_name': join_req.company.name,
            'schema_name': join_req.company.schema_name,
            'domain': primary_domain,
            'branch_id': join_req.approved_branch_id,
            'branch_code': join_req.branch_code,
            'branch_name': join_req.branch_name,
            'is_main_branch': (join_req.request_type == 'MAIN_TENANT'),
            'sync_token': token_to_return,
            'already_claimed': not bool(token_to_return),
        })


def process_branch_join_decision(join_req: BranchJoinRequest, decision: str, reviewer: User, review_notes: str = ''):
    """
    Shared decision processor used by both Tenant Admins (COMPANY_MANAGER) and System Admins (is_superuser).
    MAIN_TENANT requests strictly require a System Superuser (reviewer.is_superuser).
    Returns (ok: bool, message: str, extra: dict).
    """
    decision = str(decision or '').strip().upper()
    if decision not in ('APPROVED', 'REJECTED'):
        return False, 'Decision must be APPROVED or REJECTED.', {}

    if join_req.status != 'PENDING':
        return False, f"This request has already been {join_req.status.lower()}.", {}

    if join_req.request_type == 'MAIN_TENANT' and not getattr(reviewer, 'is_superuser', False):
        return False, 'Only a System Superuser can approve or reject new tenant (Main Branch) registrations.', {}

    now = timezone.now()
    if decision == 'REJECTED':
        with safe_schema_context('public'):
            join_req.status = 'REJECTED'
            join_req.reviewed_by = reviewer
            join_req.reviewed_at = now
            join_req.review_notes = review_notes or 'Declined by administrator.'
            join_req.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_notes', 'updated_at'])
        return True, f"Rejected request for '{join_req.branch_name}' [{join_req.branch_code}].", {'status': 'REJECTED'}

    # APPROVED
    if join_req.request_type == 'MAIN_TENANT':
        with safe_schema_context('public'):
            Company.objects.filter(id=join_req.company_id).update(is_active=True)

        with safe_schema_context(join_req.company.schema_name):
            from branches.models import Branch
            branch = None
            if join_req.approved_branch_id:
                branch = Branch.objects.filter(id=join_req.approved_branch_id).first()
            if not branch:
                branch = Branch.objects.filter(branch_code__iexact=join_req.branch_code).first()
            if not branch:
                branch = Branch.objects.create(
                    branch_code=join_req.branch_code,
                    name=join_req.branch_name,
                    manager_name=join_req.manager_name or None,
                    phone=join_req.phone or None,
                    email=join_req.email or None,
                    address=join_req.address or None,
                    is_headquarters=True,
                    is_main_branch=True,
                    status='ACTIVE',
                )
            else:
                branch.status = 'ACTIVE'
                branch.is_main_branch = True
                branch.save(update_fields=['status', 'is_main_branch'])
            created_branch_id = str(branch.id)
            created_sync_token = branch.sync_token

        with safe_schema_context('public'):
            join_req.status = 'APPROVED'
            join_req.reviewed_by = reviewer
            join_req.reviewed_at = now
            join_req.review_notes = review_notes
            join_req.approved_branch_id = created_branch_id
            join_req.issued_sync_token = created_sync_token
            join_req.save(update_fields=[
                'status', 'reviewed_by', 'reviewed_at', 'review_notes',
                'approved_branch_id', 'issued_sync_token', 'updated_at'
            ])

        return True, f"Approved new tenant '{join_req.company.name}' and activated Main Branch '{join_req.branch_name}' [{join_req.branch_code}].", {
            'status': 'APPROVED',
            'branch_id': created_branch_id,
            'branch_code': join_req.branch_code,
        }

    # SIBLING_JOIN APPROVED: create sibling branch inside the target tenant schema
    with safe_schema_context(join_req.company.schema_name):
        from branches.models import Branch
        if Branch.objects.filter(branch_code__iexact=join_req.branch_code).exists():
            return False, f"Branch code '{join_req.branch_code}' already exists in '{join_req.company.name}'.", {}

        branch = Branch.objects.create(
            branch_code=join_req.branch_code,
            name=join_req.branch_name,
            manager_name=join_req.manager_name or None,
            phone=join_req.phone or None,
            email=join_req.email or None,
            address=join_req.address or None,
            is_headquarters=False,
            is_main_branch=False,
            hardware_fingerprint=join_req.hardware_fingerprint or None,
            pairing_status='PAIRED_LOCKED' if join_req.hardware_fingerprint else 'UNPAIRED',
            paired_at=now if join_req.hardware_fingerprint else None,
            status='ACTIVE',
        )
        created_branch_id = str(branch.id)
        created_sync_token = branch.sync_token

    with safe_schema_context('public'):
        join_req.status = 'APPROVED'
        join_req.reviewed_by = reviewer
        join_req.reviewed_at = now
        join_req.review_notes = review_notes
        join_req.approved_branch_id = created_branch_id
        join_req.issued_sync_token = created_sync_token
        join_req.save(update_fields=[
            'status', 'reviewed_by', 'reviewed_at', 'review_notes',
            'approved_branch_id', 'issued_sync_token', 'updated_at'
        ])

    return True, f"Approved '{join_req.branch_name}' [{join_req.branch_code}] as a sibling branch of '{join_req.company.name}'.", {
        'status': 'APPROVED',
        'branch_id': created_branch_id,
        'branch_code': join_req.branch_code,
    }


@require_POST
@login_required(login_url='user_login')
def system_admin_review_join_request(request, request_id):
    """
    Allows a System Admin (is_superuser) to approve or reject any pending sibling branch join request.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    with safe_schema_context('public'):
        join_req = get_object_or_404(BranchJoinRequest.objects.select_related('company'), id=request_id)

    decision = (request.POST.get('decision') or '').strip().upper()
    review_notes = (request.POST.get('notes') or '').strip()

    ok, msg, extra = process_branch_join_decision(join_req, decision, request.user, review_notes)
    if not ok:
        return JsonResponse({'type': 'error', 'title': 'Review Failed', 'message': msg}, status=400)

    return JsonResponse({
        'type': 'success',
        'title': f"Request {decision.capitalize()}",
        'message': msg,
        **extra,
    })


@require_GET
@login_required(login_url='user_login')
def system_admin_tenant_keys(request, company_id):
    """Returns a tenant's subscription snapshot and recently issued memorable-word SubscriptionKeys."""
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    from subscriptions.models import CompanySubscription, SubscriptionKey
    with safe_schema_context('public'):
        company = get_object_or_404(Company, id=company_id)
        sub = CompanySubscription.objects.filter(company=company).first()
        if not sub:
            sub = CompanySubscription.objects.create(
                company=company,
                status='TRIAL',
                expires_at=timezone.localdate() + timedelta(days=30),
                grace_period_days=30,
                billing_email=company.email or '',
                billing_phone=company.phone or '',
            )
        keys = [
            {
                'id': str(k.id),
                'key_code': k.key_code,
                'nickname': k.display_nickname,
                'plan_label': k.plan_label,
                'duration_days': k.duration_days,
                'period_start': k.effective_period_start.isoformat() if k.effective_period_start else None,
                'period_end': k.effective_period_end.isoformat() if k.effective_period_end else None,
                'period_served': k.period_served_display,
                'notes': k.notes,
                'is_redeemed': k.is_redeemed,
                'redeemed_at': k.redeemed_at.strftime('%Y-%m-%d %H:%M') if k.redeemed_at else None,
                'redeemed_by_branch': k.redeemed_by_branch,
                'created_at': k.created_at.strftime('%Y-%m-%d %H:%M'),
            }
            for k in SubscriptionKey.objects.filter(company=company).order_by('-created_at')[:30]
        ]
        snapshot = sub.subscription_snapshot()
        next_start, next_end, next_reason = sub.next_coverage_window(30, include_pending_keys=True)
        snapshot['next_key_start'] = next_start.isoformat()
        snapshot['next_key_end_30'] = next_end.isoformat()
        snapshot['next_key_reason'] = next_reason

    return JsonResponse({
        'type': 'success',
        'company_name': company.name,
        'schema_name': company.schema_name,
        'subscription': snapshot,
        'keys': keys,
    })


@require_POST
@login_required(login_url='user_login')
def system_admin_issue_subscription_key(request, company_id):
    """
    Issues a new memorable-word SubscriptionKey (e.g. MONALISA, SILVERFOX) for a tenant.
    If apply_now=True, extends the tenant subscription immediately; otherwise leaves it pending
    for the client to redeem on LAN or for LAN's automatic subscription sync to claim.
    """
    if not request.user.is_superuser:
        return JsonResponse({'type': 'error', 'message': 'Superuser privileges required.'}, status=403)

    from datetime import date as dt_date
    from subscriptions.models import CompanySubscription, SubscriptionKey

    raw_start = (request.POST.get('period_start') or '').strip()
    raw_end = (request.POST.get('period_end') or '').strip()
    parsed_start = None
    parsed_end = None
    if raw_start:
        try:
            parsed_start = dt_date.fromisoformat(raw_start[:10])
        except ValueError:
            return JsonResponse({'type': 'error', 'message': 'period_start must be a valid YYYY-MM-DD date.'}, status=400)
    if raw_end:
        try:
            parsed_end = dt_date.fromisoformat(raw_end[:10])
        except ValueError:
            return JsonResponse({'type': 'error', 'message': 'period_end must be a valid YYYY-MM-DD date.'}, status=400)

    if parsed_start and parsed_end:
        if parsed_end < parsed_start:
            return JsonResponse({'type': 'error', 'message': 'Date To must be on or after Date From.'}, status=400)
        duration_days = (parsed_end - parsed_start).days + 1
    else:
        try:
            duration_days = int(request.POST.get('duration_days') or 30)
        except (TypeError, ValueError):
            return JsonResponse({'type': 'error', 'message': 'duration_days must be a valid integer.'}, status=400)

    if duration_days < 1 or duration_days > 3650:
        return JsonResponse({'type': 'error', 'message': 'Coverage duration must be between 1 and 3650 days.'}, status=400)

    plan_label = (request.POST.get('plan_label') or ('Annual' if duration_days >= 360 else ('Quarterly' if duration_days >= 85 else 'Monthly'))).strip()[:64]
    nickname = (request.POST.get('nickname') or '').strip()[:100]
    notes = (request.POST.get('notes') or '').strip()[:255]
    apply_now = str(request.POST.get('apply_now', 'false')).lower() in ('true', '1', 'yes', 'on')

    with safe_schema_context('public'):
        company = get_object_or_404(Company, id=company_id)
        if company.schema_name == 'public':
            return JsonResponse({'type': 'error', 'message': 'Cannot issue subscription keys for the public schema.'}, status=400)

        with transaction.atomic():
            sub = CompanySubscription.objects.filter(company=company).first()
            if not sub:
                sub = CompanySubscription.objects.create(
                    company=company,
                    status='TRIAL',
                    expires_at=timezone.localdate() + timedelta(days=30),
                    grace_period_days=30,
                    billing_email=company.email or '',
                    billing_phone=company.phone or '',
                )
            today_d = timezone.localdate()
            auto_start, auto_end, _reason = sub.next_coverage_window(
                duration_days, today=today_d, include_pending_keys=True
            )
            if parsed_start and parsed_end:
                p_start, p_end = parsed_start, parsed_end
            elif parsed_start:
                p_start = parsed_start
                p_end = parsed_start + timedelta(days=duration_days - 1)
            else:
                p_start, p_end = auto_start, auto_end

            if apply_now:
                if not sub.expires_at or p_end > sub.expires_at:
                    sub.expires_at = p_end
                sub.status = 'ACTIVE'
                sub.last_payment_date = today_d
                sub.save(update_fields=['expires_at', 'status', 'last_payment_date', 'updated_at'])
            key = SubscriptionKey.objects.create(
                company=company,
                nickname=nickname,
                plan_label=plan_label,
                duration_days=duration_days,
                period_start=p_start,
                period_end=p_end,
                notes=notes,
                is_redeemed=apply_now,
                redeemed_at=timezone.now() if apply_now else None,
                redeemed_by_branch='HUB-ADMIN' if apply_now else '',
                created_by=request.user,
            )
            snapshot = sub.subscription_snapshot()
        next_start, next_end, next_reason = sub.next_coverage_window(30, include_pending_keys=True)
        snapshot['next_key_start'] = next_start.isoformat()
        snapshot['next_key_end_30'] = next_end.isoformat()
        snapshot['next_key_reason'] = next_reason

    return JsonResponse({
        'type': 'success',
        'title': 'Subscription Token Issued',
        'message': (
            f"Token {key.key_code} ({key.period_served_display}) applied immediately to {company.name}."
            if apply_now
            else f"Token {key.key_code} ({key.period_served_display}) generated for {company.name}. Share this word with the client or let LAN auto-sync it."
        ),
        'key_code': key.key_code,
        'plan_label': key.plan_label,
        'duration_days': key.duration_days,
        'period_start': key.period_start.isoformat() if key.period_start else None,
        'period_end': key.period_end.isoformat() if key.period_end else None,
        'period_served': key.period_served_display,
        'is_redeemed': key.is_redeemed,
        'subscription': snapshot,
    }, status=201)





