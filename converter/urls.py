from django.urls import path
from . import views

urlpatterns = [
    path('', views.index, name='index'),
    path('job/<str:job_id>/status/', views.job_status, name='job_status'),
    path('job/<str:job_id>/download/', views.job_download, name='job_download'),
    path('job/<str:job_id>/report/', views.job_report, name='job_report'),
    path('job/<str:job_id>/cancel/', views.job_cancel, name='job_cancel'),
]
