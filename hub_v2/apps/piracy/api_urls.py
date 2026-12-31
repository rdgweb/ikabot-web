from django.urls import path

from .api import NextView, RouteReportView, StepView

app_name = "agent-piracy"

urlpatterns = [
    path("piracy/next/", NextView.as_view(), name="next"),
    path("piracy/step/", StepView.as_view(), name="step"),
    path("piracy/routes/<uuid:route_id>/", RouteReportView.as_view(), name="route-report"),
]
