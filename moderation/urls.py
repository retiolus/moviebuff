from django.urls import path

from .views import home, log, roles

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
]
