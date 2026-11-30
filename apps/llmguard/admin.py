from django.contrib import admin
from .models import FallbackProvider, LLMIncident


@admin.register(FallbackProvider)
class FallbackProviderAdmin(admin.ModelAdmin):
    list_display  = ('name', 'model', 'priority', 'enabled', 'has_key', 'last_ok_at', 'last_error_at')
    list_editable = ('priority', 'enabled')
    readonly_fields = ('last_ok_at', 'last_error_at', 'last_error')
    fields = ('name', 'base_url', 'api_key', 'model', 'priority', 'enabled', 'timeout',
              'signup_url', 'last_ok_at', 'last_error_at', 'last_error')

    @admin.display(boolean=True, description='Kalit')
    def has_key(self, obj):
        return bool(obj.api_key)


@admin.register(LLMIncident)
class LLMIncidentAdmin(admin.ModelAdmin):
    list_display = ('provider', 'model', 'started_at', 'resolved_at',
                    'fail_count', 'fallback_count', 'lost_count', 'served_by')
    readonly_fields = [f.name for f in LLMIncident._meta.fields]

    def has_add_permission(self, request):
        return False
