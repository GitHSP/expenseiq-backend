from django.urls import path
from .views import AlertsView, ChatStopView, MemoriesView, ChatView, EncryptionKeyView, QuickQuestionsView, SyncMessagesView
from .suggestion_views import SuggestionsView

urlpatterns = [
    path('chat/', ChatView.as_view(), name='assistant-chat'),
    path('chat/stop/', ChatStopView.as_view(), name='assistant-chat-stop'),
    path('alerts/', AlertsView.as_view(), name='assistant-alerts'),
    path('suggestions/', SuggestionsView.as_view(), name='assistant-suggestions'),
    path('memories/', MemoriesView.as_view(), name='assistant-memories'),
    path('quick-questions/', QuickQuestionsView.as_view(), name='assistant-quick-questions'),
    path('encryption-key/', EncryptionKeyView.as_view(), name='assistant-encryption-key'),
    path('sync/messages/', SyncMessagesView.as_view(), name='assistant-sync-messages'),
]
