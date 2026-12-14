from django.urls import path

from .views import alexa_page, alexa_skill, cron_recon_reminders, unlink

app_name = "voice"

urlpatterns = [
    path("alexa/skill", alexa_skill, name="alexa_skill"),
    path("cron/recon-reminders", cron_recon_reminders, name="cron_recon_reminders"),
    path("alexa/", alexa_page, name="alexa_page"),
    path("alexa/devices/<int:device_pk>/unlink/", unlink, name="unlink"),
]
