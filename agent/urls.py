from django.urls import path

from . import views

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("outbox/", views.outbox, name="outbox"),
    path("outbox/approve-all/", views.approve_all, name="approve_all"),
    path("messages/<int:pk>/", views.message_action, name="message_action"),
    path("replies/", views.replies_view, name="replies"),
    path("replies/<int:pk>/", views.reply_reclassify, name="reply_reclassify"),
    path("emails/", views.emails_found, name="emails_found"),
    path("leads/", views.leads, name="leads"),
    path("leads/add/", views.lead_add, name="lead_add"),
    path("leads/<int:pk>/", views.lead_detail, name="lead_detail"),
    path("leads/<int:pk>/action/", views.lead_action, name="lead_action"),
    path("call-list/", views.call_list, name="call_list"),
    path("call-list/response-test/", views.response_test_view, name="response_test"),
    path("call-list/response-test/build/", views.response_test_build, name="response_test_build"),
    path("call-list/response-test/<int:pk>/", views.response_test_action, name="response_test_action"),
    path("gigs/", views.gigs_view, name="gigs"),
    path("markets/", views.markets, name="markets"),
    path("settings/", views.settings_view, name="settings"),
    path("settings/test-ai/", views.test_ai, name="test_ai"),
    path("activity/", views.activity, name="activity"),
    path("campaigns/", views.campaigns_view, name="campaigns"),
    path("campaigns/<int:pk>/", views.campaign_edit, name="campaign_edit"),
    path("campaigns/<int:pk>/toggle/", views.campaign_toggle, name="campaign_toggle"),
    path("reports/", views.reports_view, name="reports"),
]
