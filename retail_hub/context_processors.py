from django.conf import settings
from branches.models import Branch
from accounts_hub.models import HubUserProfile


def get_platform_port_str(request=None):
    """
    Central helper function to determine the external host port.
    1. First honors settings.PLATFORM_PORT if configured (single point of truth).
    2. Otherwise checks the incoming request Host header (e.g. localhost:8003).
    3. Strips standard HTTP/HTTPS ports (80/443).
    Returns string like ':8003' or '' if standard.
    """
    configured_port = getattr(settings, 'PLATFORM_PORT', None)
    if configured_port:
        port_int = int(configured_port)
        return f":{port_int}" if port_int not in [80, 443] else ""

    if request:
        host = request.get_host()
        if ':' in host:
            return f":{host.split(':')[1]}"

    return ""


def platform_port_context(request):
    """
    Global template context processor ensuring port_str and central URLs are always available.
    """
    port_str = get_platform_port_str(request)
    platform_domain = getattr(settings, 'PLATFORM_DOMAIN', 'localhost')
    central_url = f"{request.scheme}://{platform_domain}{port_str}"

    return {
        'platform_port_str': port_str,
        'central_url': central_url,
    }


def branch_context(request):
    """
    Context processor providing multi-level branch mode and permission scoping.
    Skips unnecessary DB queries on JSON/AJAX API endpoints and caches cross-schema
    public counts briefly to keep page loads snappy.
    """
    if request.path.startswith('/api/') or request.path.startswith('/sync/') or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return {}

    tenant = getattr(request, 'tenant', None)
    if not tenant or getattr(tenant, 'schema_name', '') == 'public':
        return {
            'all_branches': [],
            'branches_count': 0,
            'active_branch': None,
            'branch_mode': 'COMBINED',
            'can_switch_branches': False,
            'accessible_tenants_count': 0,
            'can_switch_tenants': False,
            'can_switch_representation': bool(getattr(request, 'user', None) and request.user.is_superuser),
            'user_role': 'SUPERUSER',
            'can_approve': True,
            'can_read': True,
        }

    try:
        branches = list(Branch.objects.all().order_by('branch_code'))
    except Exception:
        branches = []
    branches_count = len(branches)

    # Check user privileges & per-user branch scoping
    user_role = 'COMPANY_MANAGER'
    can_approve = True
    can_read = True
    profile = None
    has_all_branches_access = False

    if request.user.is_authenticated:
        try:
            profile = request.user.hub_profile
        except Exception:
            profile = None

        if profile:
            user_role = profile.role
            can_approve = profile.can_approve or user_role in ['COMPANY_MANAGER', 'BRANCH_MANAGER', 'SUPERVISOR']
            can_read = profile.can_read
            has_all_branches_access = profile.has_global_branch_access()
            try:
                accessible_branches = list(profile.get_accessible_branches())
            except Exception:
                accessible_branches = branches
        else:
            membership = None
            if tenant and getattr(tenant, 'schema_name', None) != 'public':
                try:
                    from tenants.models import TenantMembership
                    membership = TenantMembership.objects.filter(
                        user=request.user,
                        company=tenant,
                        is_active=True
                    ).first()
                except Exception:
                    membership = None

            if membership:
                user_role = membership.role
                can_approve = membership.can_approve or user_role in ['COMPANY_MANAGER', 'BRANCH_MANAGER', 'SUPERVISOR']
                can_read = membership.can_read
                has_all_branches_access = (user_role == 'COMPANY_MANAGER')
                accessible_branches = branches if has_all_branches_access else branches[:1]
            elif request.user.is_superuser:
                user_role = 'COMPANY_MANAGER'
                can_approve = True
                can_read = True
                has_all_branches_access = True
                accessible_branches = branches
            else:
                accessible_branches = []
    else:
        accessible_branches = branches
        has_all_branches_access = True

    accessible_branch_ids = {str(b.id) for b in accessible_branches}
    accessible_branches_count = len(accessible_branches)
    can_switch_branches = accessible_branches_count > 1

    # Determine active branch mode (strictly constrained to accessible_branches)
    # URL param ?branch= overrides session only if permitted
    param_branch = request.GET.get('branch')
    if param_branch is not None:
        if param_branch.upper() in ['ALL', 'COMBINED', '']:
            if can_switch_branches:
                request.session['active_branch_id'] = None
        elif str(param_branch) in accessible_branch_ids:
            request.session['active_branch_id'] = str(param_branch)

    if accessible_branches_count == 1:
        # User only has access to 1 branch: pin them directly to it, no switcher clutter
        active_branch = accessible_branches[0]
        branch_mode = 'SINGLE'
    elif accessible_branches_count == 0:
        active_branch = None
        branch_mode = 'COMBINED'
    else:
        active_branch_id = str(request.session.get('active_branch_id') or '')
        active_branch = next((b for b in accessible_branches if str(b.id) == active_branch_id), None)
        branch_mode = 'SINGLE' if active_branch else 'COMBINED'

    pending_branch_join_requests_count = 0
    accessible_tenants_count = 0
    if request.user.is_authenticated and tenant and getattr(tenant, 'schema_name', None) != 'public':
        from django.core.cache import cache
        cache_key = f"hub_ctx_pub_counts_v1:{tenant.schema_name}:{request.user.id}:{int(request.user.is_superuser)}"
        cached_counts = cache.get(cache_key)
        if cached_counts is not None:
            pending_branch_join_requests_count, accessible_tenants_count = cached_counts
        else:
            try:
                from tenants.models import BranchJoinRequest, Company, TenantMembership
                from tenants.views import safe_schema_context
                with safe_schema_context('public'):
                    pending_branch_join_requests_count = BranchJoinRequest.objects.filter(
                        company=tenant,
                        request_type='SIBLING_JOIN',
                        status='PENDING',
                    ).count()
                    if request.user.is_superuser:
                        accessible_tenants_count = Company.objects.exclude(
                            schema_name='public'
                        ).filter(is_active=True).count()
                    else:
                        accessible_tenants_count = TenantMembership.objects.filter(
                            user=request.user,
                            is_active=True,
                            company__is_active=True,
                        ).exclude(company__schema_name='public').values('company_id').distinct().count()
                cache.set(cache_key, (pending_branch_join_requests_count, accessible_tenants_count), timeout=30)
            except Exception:
                pending_branch_join_requests_count = 0
                accessible_tenants_count = 0

    can_switch_tenants = accessible_tenants_count > 1
    can_switch_representation = bool(
        (request.user.is_authenticated and request.user.is_superuser) or can_switch_tenants
    )

    return {
        'all_branches': accessible_branches,
        'branches_count': accessible_branches_count,
        'has_all_branches_access': has_all_branches_access,
        'active_branch': active_branch,
        'branch_mode': branch_mode,
        'can_switch_branches': can_switch_branches,
        'accessible_tenants_count': accessible_tenants_count,
        'can_switch_tenants': can_switch_tenants,
        'can_switch_representation': can_switch_representation,
        'user_role': user_role,
        'can_approve': can_approve,
        'can_read': can_read,
        'pending_branch_join_requests_count': pending_branch_join_requests_count,
    }
