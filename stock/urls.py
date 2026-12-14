from django.urls import path

from . import views

app_name = "stock"

urlpatterns = [
    path("stock/", views.stock_list, name="stock_list"),
    path("stock/order/", views.add_to_cart, name="add_to_cart"),
    path("stock/recon/", views.recon_page, name="recon"),
    path("stock/log/", views.stock_log, name="log"),
    path("stock/movement/<int:movement_id>/undo/", views.undo, name="undo"),
    path("stock/<int:product_id>/", views.history, name="history"),
    path("stock/<int:product_id>/record/", views.record, name="record"),
]
