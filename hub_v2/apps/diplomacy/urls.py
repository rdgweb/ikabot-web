from django.urls import path

from .views import (FriendAddView, FriendsView, IPCrossingAckView, IPHistoryView, IPSharingView, MailboxView, MailDoView, MailPlayersView,
                    MailSendView)

app_name = "diplomacy"

urlpatterns = [
    path("", MailboxView.as_view(), name="inbox"),
    path("mensagens/", MailboxView.as_view(part="list"), name="mail-list"),
    path("mensagem/", MailboxView.as_view(part="pane"), name="mail-pane"),
    path("mensagens/acao/", MailDoView.as_view(), name="mail-do"),
    path("mensagens/enviar/", MailSendView.as_view(), name="mail-send"),
    path("jogadores/", MailPlayersView.as_view(), name="mail-players"),
    path("amigos/", FriendsView.as_view(), name="friends"),
    path("amigos/adicionar/", FriendAddView.as_view(), name="friend-add"),
    path("ip-sharing/", IPSharingView.as_view(), name="ip-sharing"),
    path("ip-sharing/history/", IPHistoryView.as_view(), name="ip-history"),
    path("ip-sharing/history/<uuid:pk>/ack/", IPCrossingAckView.as_view(), name="ip-crossing-ack"),
]
