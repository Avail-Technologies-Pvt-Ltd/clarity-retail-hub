from django.shortcuts import render, get_object_or_404
from django.contrib.auth.models import User
from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from branches.models import Branch
from .models import HubUserProfile
from retail_hub.decorators import role_validator, company_manager_required, staff_required


def _ok(title, message, **extra):
    return JsonResponse({'type': 'success', 'title': title, 'message': message, **extra})

def _err(title, message, status=400):
    return JsonResponse({'type': 'error', 'title': title, 'message': message}, status=status)


@role_validator(['COMPANY_MANAGER', 'BRANCH_MANAGER'])
def team_list(request):
    """
    Team & User Management implementing the 4 universal tiers:
    Staff, Supervisor, Branch Manager, and Company Manager,
    with per-user multi-branch access & privilege controls.
    """
    tenant = getattr(request, 'tenant', None)
    branches = list(Branch.objects.all().order_by('branch_code'))
    users = User.objects.all().select_related('hub_profile').order_by('-date_joined')

    # Ensure all users have a HubUserProfile
    for u in users:
        if not hasattr(u, 'hub_profile'):
            HubUserProfile.objects.create(
                user=u,
                role='COMPANY_MANAGER' if u.is_superuser else 'STAFF',
                all_branches_access=u.is_superuser,
                can_approve=u.is_superuser,
                can_read=True,
                job_title='Administrator' if u.is_superuser else 'Retail Associate',
            )

    # Re-query with profiles & allowed_branches
    users = list(
        User.objects.all()
        .select_related('hub_profile', 'hub_profile__assigned_branch')
        .prefetch_related('hub_profile__allowed_branches')
        .order_by('-date_joined')
    )

    for u in users:
        prof = u.hub_profile
        u.has_global_branches = prof.has_global_branch_access()
        if u.has_global_branches:
            u.scoped_branches = branches
            u.allowed_branch_ids_csv = ''
        else:
            scoped = list(prof.get_accessible_branches())
            u.scoped_branches = scoped
            u.allowed_branch_ids_csv = ','.join(str(b.id) for b in scoped)

    context = {
        'page_title': 'Team & User Roles',
        'tenant': tenant,
        'users': users,
        'branches': branches,
        'total_members': len(users),
        'roles': HubUserProfile.ROLE_CHOICES,
    }
    return render(request, 'accounts_hub/team_list.html', context)


@company_manager_required
def ajax_save_user(request):
    """Creates or updates a tenant user, role, privileges, and per-branch access."""
    if request.method != 'POST':
        return _err('Method Not Allowed', 'Only POST requests allowed.', 405)

    user_id = (request.POST.get('user_id') or '').strip()
    username = (request.POST.get('username') or '').strip()
    first_name = (request.POST.get('first_name') or '').strip()
    last_name = (request.POST.get('last_name') or '').strip()
    email = (request.POST.get('email') or '').strip()
    role = (request.POST.get('role') or 'STAFF').strip()
    job_title = (request.POST.get('job_title') or 'Retail Associate').strip()
    phone = (request.POST.get('phone') or '').strip()
    password = (request.POST.get('password') or '').strip()

    all_branches_access = request.POST.get('all_branches_access') in ('1', 'true', 'True', 'on', 'yes')
    can_approve = request.POST.get('can_approve') in ('1', 'true', 'True', 'on', 'yes')
    can_read = request.POST.get('can_read', 'on') in ('1', 'true', 'True', 'on', 'yes')

    raw_branch_ids = [bid.strip() for bid in request.POST.getlist('allowed_branch_ids') if bid.strip()]
    # Backwards-compat fallback if single branch_id was posted
    legacy_branch_id = (request.POST.get('branch_id') or '').strip()
    if not raw_branch_ids and legacy_branch_id:
        if legacy_branch_id == 'ALL':
            all_branches_access = True
        else:
            raw_branch_ids = [legacy_branch_id]

    selected_branches = []
    if not all_branches_access and raw_branch_ids:
        selected_branches = list(Branch.objects.filter(id__in=raw_branch_ids).order_by('branch_code'))

    primary_branch = None if all_branches_access else (selected_branches[0] if selected_branches else None)

    if user_id:
        user = get_object_or_404(User, id=user_id)
        user.first_name = first_name
        user.last_name = last_name
        user.email = email
        if password:
            user.set_password(password)
        user.save()

        profile, _ = HubUserProfile.objects.get_or_create(user=user)
        profile.role = role
        profile.job_title = job_title
        profile.all_branches_access = all_branches_access
        profile.assigned_branch = primary_branch
        profile.can_approve = can_approve
        profile.can_read = can_read
        profile.phone = phone
        profile.save()
        if all_branches_access:
            profile.allowed_branches.clear()
        else:
            profile.allowed_branches.set(selected_branches)

        return _ok('Team Member Updated', f"User '{user.username}' privileges and branch access updated.")
    else:
        if not username:
            return _err('Validation Error', 'Username is required.')
        if User.objects.filter(username=username).exists():
            return _err('Username Exists', f"Username '{username}' is already in use.")

        user = User.objects.create_user(
            username=username,
            email=email,
            password=password or 'ClarityRetail2026!',
            first_name=first_name,
            last_name=last_name,
        )

        profile = HubUserProfile.objects.create(
            user=user,
            role=role,
            job_title=job_title,
            all_branches_access=all_branches_access,
            assigned_branch=primary_branch,
            can_approve=can_approve,
            can_read=can_read,
            phone=phone,
            is_active=True,
        )
        if not all_branches_access and selected_branches:
            profile.allowed_branches.set(selected_branches)

        return _ok('Team Member Added', f"User '{username}' created with role {role}.")


@company_manager_required
def ajax_toggle_user_status(request, user_id):
    """Toggles active status of a team member."""
    if request.method != 'POST':
        return _err('Method Not Allowed', 'Only POST allowed.', 405)

    user = get_object_or_404(User, id=user_id)
    if user.is_superuser:
        return _err('Action Denied', 'Superuser status cannot be deactivated.')

    user.is_active = not user.is_active
    user.save(update_fields=['is_active'])

    profile = getattr(user, 'hub_profile', None)
    if profile:
        profile.is_active = user.is_active
        profile.save(update_fields=['is_active'])

    state_str = "activated" if user.is_active else "deactivated"
    return _ok('User Status Updated', f"User '{user.username}' has been {state_str}.")


@login_required(login_url='user_login')
def ajax_update_profile(request):
    """Updates logged-in user profile details (name, email, phone, job title)."""
    if request.method != 'POST':
        return _err('Method Not Allowed', 'Only POST allowed.', 405)
    if not request.user.is_authenticated:
        return _err('Unauthorized', 'Please log in to update your profile.', 401)

    user = request.user
    user.first_name = request.POST.get('first_name', '').strip()
    user.last_name = request.POST.get('last_name', '').strip()
    email = request.POST.get('email', '').strip()
    if email:
        user.email = email
    user.save()

    profile, _ = HubUserProfile.objects.get_or_create(user=user)
    phone = request.POST.get('phone', '').strip()
    job_title = request.POST.get('job_title', '').strip()
    if phone:
        profile.phone = phone
    if job_title:
        profile.job_title = job_title
    profile.save()

    return _ok('Profile Updated', 'Your profile details have been successfully saved.', full_name=user.get_full_name() or user.username)


@login_required(login_url='user_login')
def ajax_change_password(request):
    """Changes password for the currently logged-in user."""
    from django.contrib.auth import update_session_auth_hash

    if request.method != 'POST':
        return _err('Method Not Allowed', 'Only POST allowed.', 405)
    if not request.user.is_authenticated:
        return _err('Unauthorized', 'Please log in to change password.', 401)

    new_password = request.POST.get('new_password', '').strip()
    confirm_password = request.POST.get('confirm_password', '').strip()

    if not new_password or len(new_password) < 6:
        return _err('Validation Error', 'Password must be at least 6 characters long.')
    if new_password != confirm_password:
        return _err('Validation Error', 'New password and confirmation do not match.')

    user = request.user
    user.set_password(new_password)
    user.save()
    update_session_auth_hash(request, user)

    return _ok('Password Changed', 'Your password has been updated successfully.')
