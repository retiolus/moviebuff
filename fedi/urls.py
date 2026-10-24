from django.urls import path

from . import views

urlpatterns = [
    path(".well-known/webfinger", views.webfinger, name="webfinger"),
    path(".well-known/nodeinfo", views.nodeinfo_wellknown, name="nodeinfo_wellknown"),
    path(".well-known/moviebuff", views.moviebuff_wellknown, name="moviebuff_wellknown"),
    path("nodeinfo/2.1", views.nodeinfo_2_1, name="nodeinfo_2_1"),
    path("nodeinfo/2.0", views.nodeinfo_2_0, name="nodeinfo_2_0"),
    path("local", views.local_timeline, name="local_timeline"),
    path("subscribed", views.subscribed_timeline, name="subscribed_timeline"),
    path("network", views.network_timeline, name="network_timeline"),
    path("tags/<str:name>", views.tag_timeline, name="tag_timeline"),
    path("remote/<str:actor_host>/<str:username>", views.remote_profile, name="remote_profile"),
    path(
        "remote/<str:actor_host>/<str:username>/follow", views.follow_remote, name="follow_remote"
    ),
    path(
        "remote/<str:actor_host>/<str:username>/unfollow",
        views.unfollow_remote,
        name="unfollow_remote",
    ),
    path(
        "remote/<str:actor_host>/<str:username>/follow-state",
        views.follow_state_remote,
        name="follow_state_remote",
    ),
    path("user/<str:username>/", views.actor, name="user_profile_legacy"),
    path("users/<str:username>", views.actor, name="actor"),
    path("users/<str:username>/follow", views.follow_user, name="follow_user"),
    path("users/<str:username>/unfollow", views.unfollow_user, name="unfollow_user"),
    path(
        "users/<str:username>/follow-state",
        views.follow_state_user,
        name="follow_state_user",
    ),
    path("users/<str:username>/outbox", views.outbox, name="outbox"),
    path("users/<str:username>/shelf/<str:shelf>", views.shelf, name="shelf"),
    path("users/<str:username>/followers", views.followers, name="followers"),
    path(
        "users/<str:username>/followers/requests",
        views.follow_requests,
        name="follow_requests",
    ),
    path(
        "users/<str:username>/followers/answer",
        views.answer_follow_request,
        name="answer_follow_request",
    ),
    path("users/<str:username>/followers/remove", views.remove_follower, name="remove_follower"),
    path("users/<str:username>/following", views.following, name="following"),
    path("inbox", views.shared_inbox, name="shared_inbox"),
    path("actor", views.instance_actor, name="instance_actor"),
    path("actor/outbox", views.instance_actor_outbox, name="instance_actor_outbox"),
    path("users/<str:username>/inbox", views.inbox, name="inbox"),
    path("notes/<uuid:note_uuid>", views.note_object, name="note_object"),
    path("posts/<int:activity_id>", views.remote_note, name="remote_note"),
    path("posts/like", views.like_post, name="like_post"),
    path("posts/reply", views.reply_post, name="reply_post"),
    path("posts/reply/delete", views.delete_reply, name="delete_reply"),
    path("posts/boost", views.boost_post, name="boost_post"),
    path("notes/<uuid:note_uuid>/likes", views.note_likes, name="note_likes"),
    path("notes/<uuid:note_uuid>/shares", views.note_shares, name="note_shares"),
    path("notes/<uuid:note_uuid>/replies", views.note_replies, name="note_replies"),
    path("activities/<uuid:activity_id>", views.activity, name="activity"),
    path("activities/<uuid:activity_id>/note", views.note, name="note"),
    path("stream", views.stream, name="fedi_stream"),
]
