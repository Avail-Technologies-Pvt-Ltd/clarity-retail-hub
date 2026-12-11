from django.urls import path
from . import views

urlpatterns = [
    path('', views.dashboard_home, name='dashboard_home'),
    path('api/live-pulse/', views.ajax_dashboard_live_pulse, name='ajax_dashboard_live_pulse'),
]
