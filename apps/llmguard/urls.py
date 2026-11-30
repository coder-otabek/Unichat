from django.urls import path
from . import views

urlpatterns = [
    path('status/',                     views.llm_status),
    path('test/',                       views.llm_test),
    path('providers/<int:pk>/',         views.llm_provider_update),
]
