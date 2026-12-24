from django.urls import path

from .views import PlanView, ReceiptView

app_name = "billing"

urlpatterns = [
    path("", PlanView.as_view(), name="plan"),
    path("recibo/<str:payment>/", ReceiptView.as_view(), name="receipt"),
]
