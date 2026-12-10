# urls.py — Tenant schema routing for Clarity Retail Hub
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.views.generic.base import RedirectView

from tenants import views as tenant_views

urlpatterns = [
    path('favicon.ico', RedirectView.as_view(url=settings.STATIC_URL + 'images/favicon.ico', permanent=True)),
    path('admin/', admin.site.urls),
    path('pricing/', tenant_views.public_pricing, name='public_pricing'),
    path('requirements/', tenant_views.public_requirements, name='public_requirements'),
    path('how-it-works/', tenant_views.public_how_it_works, name='public_how_it_works'),
    path('blog/', tenant_views.public_blog_list, name='public_blog_list'),
    path('blog/<slug:slug>/', tenant_views.public_blog_detail, name='public_blog_detail'),
    path('sso/auth/', tenant_views.sso_tenant_login, name='sso_tenant_login'),
    path('login/', tenant_views.user_login, name='user_login'),
    path('logout/', tenant_views.user_logout, name='user_logout'),
    path('password-recovery/', tenant_views.password_recovery, name='password_recovery'),
    path('workspaces/', tenant_views.workspaces_list, name='workspaces_list'),
    path('workspaces/select/<str:schema_name>/', tenant_views.select_workspace, name='select_workspace'),
    path('exit-workspace/', tenant_views.exit_workspace, name='exit_workspace'),
    path('system-admin/', tenant_views.system_admin_dashboard, name='system_admin_dashboard'),
    path('workspaces/toggle/<int:company_id>/', tenant_views.toggle_tenant_status, name='toggle_tenant_status'),
    path('workspaces/update/<int:company_id>/', tenant_views.update_tenant, name='update_tenant'),
    path('workspaces/delete/<int:company_id>/', tenant_views.delete_tenant, name='delete_tenant'),
    path('workspaces/details/<int:company_id>/', tenant_views.get_tenant_details, name='get_tenant_details'),
    path('workspaces/users/add/<int:company_id>/', tenant_views.add_tenant_user, name='add_tenant_user'),
    path('workspaces/users/toggle/<int:membership_id>/', tenant_views.toggle_tenant_user_status, name='toggle_tenant_user_status'),
    path('workspaces/users/delete/<int:membership_id>/', tenant_views.delete_tenant_user, name='delete_tenant_user'),
    path('workspaces/platforms/add/', tenant_views.add_community_platform, name='add_community_platform'),
    path('workspaces/platforms/update/<int:platform_id>/', tenant_views.update_community_platform, name='update_community_platform'),
    path('workspaces/platforms/delete/<int:platform_id>/', tenant_views.delete_community_platform, name='delete_community_platform'),
    path('workspaces/platforms/details/<int:platform_id>/', tenant_views.get_community_platform_details, name='get_community_platform_details'),
    path('register/', tenant_views.register_company, name='register_company'),
    path('api/edge/register-main/', tenant_views.edge_register_main_branch_api, name='edge_register_main_branch_api'),
    path('api/edge/tenant-lookup/', tenant_views.edge_tenant_lookup_api, name='edge_tenant_lookup_api'),
    path('api/edge/join-request/', tenant_views.edge_join_tenant_request_api, name='edge_join_tenant_request_api'),
    path('api/edge/join-status/', tenant_views.edge_join_request_status_api, name='edge_join_request_status_api'),
    path('system-admin/join-requests/<uuid:request_id>/review/', tenant_views.system_admin_review_join_request, name='system_admin_review_join_request'),
    path('system-admin/tenants/<int:company_id>/keys/', tenant_views.system_admin_tenant_keys, name='system_admin_tenant_keys'),
    path('system-admin/tenants/<int:company_id>/issue-key/', tenant_views.system_admin_issue_subscription_key, name='system_admin_issue_subscription_key'),
    path('', include('dashboard.urls')),
    path('branches/', include('branches.urls')),
    path('sync/', include('sync_gateway.urls')),
    path('reports/', include('reports.urls')),
    path('marketplace/', include('marketplace.urls')),
    path('subscriptions/', include('subscriptions.urls')),
    path('accounts/', include('accounts_hub.urls')),
    path('notifications/', include('notifications.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
