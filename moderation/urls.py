from django.urls import path

from .views import (
    accounts,
    announcements,
    appeals,
    figures,
    hashtags,
    health,
    held,
    home,
    invites,
    log,
    members,
    reports,
    roles,
    server,
    servers,
    settings,
    sign_ups,
)

urlpatterns = [
    path("", home.moderation_home, name="moderation_home"),
    path("figures/", figures.moderation_figures, name="moderation_figures"),
    path("health/", health.moderation_health, name="moderation_health"),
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
    path(
        "reports/<int:report_id>/account/",
        reports.moderation_report_account,
        name="moderation_report_account",
    ),
    path(
        "reports/<int:report_id>/member/",
        reports.moderation_report_member,
        name="moderation_report_member",
    ),
    path("held/", held.moderation_held, name="moderation_held"),
    path("held/decide/", held.moderation_held_decide, name="moderation_held_decide"),
    path("hashtags/", hashtags.moderation_hashtags, name="moderation_hashtags"),
    path("hashtags/show/", hashtags.moderation_hashtag_show, name="moderation_hashtag_show"),
    path("appeals/", appeals.moderation_appeals, name="moderation_appeals"),
    path("appeals/<int:appeal_id>/", appeals.moderation_appeal, name="moderation_appeal"),
    path("sign-ups/", sign_ups.moderation_sign_ups, name="moderation_sign_ups"),
    path(
        "sign-ups/answer/", sign_ups.moderation_sign_ups_answer, name="moderation_sign_ups_answer"
    ),
    path(
        "sign-ups/email-domains/",
        sign_ups.moderation_email_domains,
        name="moderation_email_domains",
    ),
    path(
        "sign-ups/email-domains/remove/",
        sign_ups.moderation_email_domain_remove,
        name="moderation_email_domain_remove",
    ),
    path("invites/", invites.moderation_invites, name="moderation_invites"),
    path(
        "invites/<int:invite_id>/withdraw/",
        invites.moderation_invite_withdraw,
        name="moderation_invite_withdraw",
    ),
    path("settings/", settings.moderation_settings, name="moderation_settings"),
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
    path("servers/", servers.moderation_servers, name="moderation_servers"),
    path("servers/block/", servers.moderation_server_block, name="moderation_server_new_block"),
    path("servers/<str:host>/", servers.moderation_server, name="moderation_server"),
    path(
        "servers/<str:host>/block/",
        servers.moderation_server_block,
        name="moderation_server_block",
    ),
    path(
        "servers/<str:host>/unblock/",
        servers.moderation_server_unblock,
        name="moderation_server_unblock",
    ),
    path(
        "servers/<str:host>/purge/",
        servers.moderation_server_purge,
        name="moderation_server_purge",
    ),
    path(
        "servers/<str:host>/delivery/",
        servers.moderation_server_delivery,
        name="moderation_server_delivery",
    ),
    path(
        "servers/<str:host>/note/",
        servers.moderation_server_note,
        name="moderation_server_note",
    ),
    path("accounts/", accounts.moderation_accounts, name="moderation_accounts"),
    path(
        "accounts/remote/",
        accounts.moderation_remote_account,
        name="moderation_remote_account",
    ),
    path(
        "accounts/remote/block/",
        accounts.moderation_remote_account_block,
        name="moderation_remote_account_block",
    ),
    path(
        "accounts/remote/unblock/",
        accounts.moderation_remote_account_unblock,
        name="moderation_remote_account_unblock",
    ),
    path(
        "accounts/remote/purge/",
        accounts.moderation_remote_account_purge,
        name="moderation_remote_account_purge",
    ),
    path(
        "accounts/remote/post/remove/",
        accounts.moderation_remote_account_post_remove,
        name="moderation_remote_account_post_remove",
    ),
    path(
        "accounts/remote/post/",
        accounts.moderation_remote_account_post,
        name="moderation_remote_account_post",
    ),
    path(
        "accounts/remote/note/",
        accounts.moderation_remote_account_note,
        name="moderation_remote_account_note",
    ),
    path(
        "accounts/local/<str:username>/",
        members.moderation_local_account,
        name="moderation_local_account",
    ),
    path(
        "accounts/local/<str:username>/decide/<slug:kind>/",
        members.moderation_local_decide,
        name="moderation_local_decide",
    ),
    path(
        "accounts/local/<str:username>/remove/",
        members.moderation_local_entry_remove,
        name="moderation_local_entry_remove",
    ),
    path(
        "accounts/local/<str:username>/two-factor/off/",
        members.moderation_local_two_factor_off,
        name="moderation_local_two_factor_off",
    ),
    path(
        "accounts/local/<str:username>/erase/",
        members.moderation_local_erase,
        name="moderation_local_erase",
    ),
    path(
        "accounts/local/<str:username>/note/",
        members.moderation_local_note,
        name="moderation_local_note",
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
