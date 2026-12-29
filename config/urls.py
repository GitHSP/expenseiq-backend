from django.contrib import admin
from django.urls    import path, include

from authentication.admin_login import AdminLoginForm

# /admin/ needs the two-factor code too, and locks after wrong tries.
admin.site.login_form = AdminLoginForm
admin.site.login_template = 'authentication/admin_login.html'

urlpatterns = [
    path('admin/',       admin.site.urls),
    path('api/auth/',    include('authentication.urls')),
    path('api/',         include('expenses.urls')),
    path('api/fp/',      include('financial_planner.urls')),  # ← add this
    path('api/assistant/', include('assistant.urls')),
    path('api/activity/',  include('activity.urls')),
]