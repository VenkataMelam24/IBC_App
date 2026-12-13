from django.urls import path

from .views import connector_page, consent, disconnect

app_name = "connector"

urlpatterns = [
    path("connector/", connector_page, name="connector_page"),
    path("connector/consent/", consent, name="consent"),
    path("connector/disconnect/<str:client_id>/", disconnect, name="disconnect"),
]
