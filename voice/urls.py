from django.urls import path

from .views import alexa_page, alexa_skill, unlink

app_name = "voice"

urlpatterns = [
    path("alexa/skill", alexa_skill, name="alexa_skill"),
    path("alexa/", alexa_page, name="alexa_page"),
    path("alexa/devices/<int:device_pk>/unlink/", unlink, name="unlink"),
]
