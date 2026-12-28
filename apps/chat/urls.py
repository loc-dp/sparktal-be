from django.urls import path

from apps.chat.api import (
    ChannelListView,
    ChannelMentionableView,
    ChannelMessagesView,
    ChannelReadView,
    ChannelRetrieveView,
    MessageAttachmentView,
    UnreadCountView,
)

urlpatterns = [
    path("chat/channels", ChannelListView.as_view(), name="chat-channels"),
    path("chat/unread-count", UnreadCountView.as_view(), name="chat-unread-count"),
    path("chat/channels/<uuid:pk>", ChannelRetrieveView.as_view(), name="chat-channel"),
    path(
        "chat/channels/<uuid:pk>/messages",
        ChannelMessagesView.as_view(),
        name="chat-messages",
    ),
    path(
        "chat/channels/<uuid:pk>/mentionable",
        ChannelMentionableView.as_view(),
        name="chat-mentionable",
    ),
    path(
        "chat/channels/<uuid:pk>/read",
        ChannelReadView.as_view(),
        name="chat-read",
    ),
    path(
        "chat/messages/<uuid:pk>/attachment",
        MessageAttachmentView.as_view(),
        name="chat-attachment",
    ),
]
