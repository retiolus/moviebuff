from django.urls import path

from .views import announcements, home, log, roles, server

urlpatterns = [
    path("", home.moderation_home, name="moderation_home"),
    path("log/", log.moderation_log, name="moderation_log"),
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
