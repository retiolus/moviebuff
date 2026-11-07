from django.urls import path

from .views import announcements, home, log, reports, roles, server

urlpatterns = [
    path("", home.moderation_home, name="moderation_home"),
    path("log/", log.moderation_log, name="moderation_log"),
    path("reports/", reports.moderation_reports, name="moderation_reports"),
    path("reports/close/", reports.moderation_reports_close, name="moderation_reports_close"),
    path("reports/<int:report_id>/", reports.moderation_report, name="moderation_report"),
    path(
        "reports/<int:report_id>/close/",
        reports.moderation_report_close,
        name="moderation_report_close",
    ),
    path(
        "reports/<int:report_id>/reopen/",
        reports.moderation_report_reopen,
        name="moderation_report_reopen",
    ),
    path(
        "reports/<int:report_id>/category/",
        reports.moderation_report_category,
        name="moderation_report_category",
    ),
    path(
        "reports/<int:report_id>/note/",
        reports.moderation_report_note,
        name="moderation_report_note",
    ),
    path(
        "reports/<int:report_id>/forward/",
        reports.moderation_report_forward,
        name="moderation_report_forward",
    ),
    path("roles/", roles.moderation_roles, name="moderation_roles"),
    path("roles/new/", roles.moderation_role_new, name="moderation_role_new"),
    path("roles/<int:role_id>/", roles.moderation_role, name="moderation_role"),
    path(
        "roles/<int:role_id>/delete/", roles.moderation_role_delete, name="moderation_role_delete"
    ),
    path("roles/<int:role_id>/grant/", roles.moderation_role_grant, name="moderation_role_grant"),
    path(
        "roles/<int:role_id>/holders/<int:user_id>/revoke/",
        roles.moderation_role_revoke,
        name="moderation_role_revoke",
    ),
    path("rules/", server.moderation_rules, name="moderation_rules"),
    path("rules/<int:rule_id>/", server.moderation_rule, name="moderation_rule"),
    path("rules/<int:rule_id>/move/", server.moderation_rule_move, name="moderation_rule_move"),
    path(
        "rules/<int:rule_id>/retire/", server.moderation_rule_retire, name="moderation_rule_retire"
    ),
    path("about/", server.moderation_about, name="moderation_about"),
    path("announcements/", announcements.moderation_announcements, name="moderation_announcements"),
    path(
        "announcements/<int:announcement_id>/",
        announcements.moderation_announcement,
        name="moderation_announcement",
    ),
    path(
        "announcements/<int:announcement_id>/end/",
        announcements.moderation_announcement_end,
        name="moderation_announcement_end",
    ),
]
