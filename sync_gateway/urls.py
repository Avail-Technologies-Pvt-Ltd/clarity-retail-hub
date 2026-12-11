from django.urls import path
from . import views

urlpatterns = [
    path('ping/', views.sync_ping, name='sync_ping'),
    path('push/', views.sync_push, name='sync_push'),
    path('branches/pull/', views.sync_branches_pull, name='sync_branches_pull'),
    path('branch/profile/', views.sync_branch_profile_update, name='sync_branch_profile_update'),
    path('transfers/pending/', views.sync_pending_transfers, name='sync_pending_transfers'),
    path('transfers/outgoing-status/', views.sync_outgoing_transfers_status, name='sync_outgoing_transfers_status'),
    path('catalog/pull/', views.sync_catalog_pull, name='sync_catalog_pull'),
    path('subscription/', views.sync_subscription, name='sync_subscription'),
    path('subscription/redeem/', views.sync_subscription_redeem, name='sync_subscription_redeem'),
    path('backup/', views.sync_database_backup, name='sync_database_backup'),
    path('backups/', views.sync_backups_list, name='sync_backups_list'),
    path('backups/<uuid:backup_id>/download/', views.download_branch_backup, name='download_branch_backup'),
    path('backups/<uuid:backup_id>/delete/', views.sync_delete_branch_backup, name='sync_delete_branch_backup'),
    path('monitor/', views.sync_status_dashboard, name='sync_status_dashboard'),
]
