from django.urls import path

from . import guest_views, views

urlpatterns = [
    path("<int:year>/", views.manage, name="recap_manage"),
    path("<int:year>/make/", views.make, name="recap_make"),
    path("<int:year>/publish/", views.publish, name="recap_publish"),
    path("<int:year>/revoke/", views.revoke, name="recap_revoke"),
    path("<int:year>/dismiss/", views.dismiss, name="recap_banner_dismiss"),
    path("<int:year>/pictures/", views.pictures, name="recap_pictures"),
    path("<int:year>/pictures/<str:moment>.png", views.picture, name="recap_picture"),
    path("try/", guest_views.door, name="guest_recap"),
    path("try/card.png", guest_views.card, name="guest_recap_card"),
    path("try/yours/", guest_views.yours, name="guest_recap_yours"),
    path("try/erase/", guest_views.erase, name="guest_recap_erase"),
    path("<str:key>/", views.shared, name="recap"),
    path("<str:key>/card.png", views.card, name="recap_card"),
    path("<str:key>/stories/<str:moment>.png", views.story, name="recap_story"),
]
