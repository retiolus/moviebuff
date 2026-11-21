from django.urls import path

from . import views

urlpatterns = [
    path("<int:year>/", views.manage, name="recap_manage"),
    path("<int:year>/make/", views.make, name="recap_make"),
    path("<int:year>/publish/", views.publish, name="recap_publish"),
    path("<int:year>/revoke/", views.revoke, name="recap_revoke"),
    path("<int:year>/dismiss/", views.dismiss, name="recap_banner_dismiss"),
    path("<str:key>/", views.shared, name="recap"),
    path("<str:key>/card.png", views.card, name="recap_card"),
]
