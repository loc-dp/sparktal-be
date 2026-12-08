from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("_allauth/", include("allauth.headless.urls")),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    path("api/v1/", include("apps.core.urls")),
    path("api/v1/", include("apps.accounts.urls")),
    path("api/v1/", include("apps.recruiters.urls")),
    path("api/v1/", include("apps.companies.urls")),
    path("api/v1/", include("apps.jobs.urls")),
    path("api/v1/", include("apps.candidates.urls")),
    path("api/v1/", include("apps.exports.urls")),
    path("api/v1/", include("apps.chat.urls")),
    path("api/v1/", include("apps.hiring.urls")),
    path("api/v1/", include("apps.ops.urls")),
    path("api/v1/", include("apps.notifications.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
