"""
Django Admin — Core models
Register ClientCompany in the admin panel for easy management.
"""
from django import forms
from django.contrib import admin
from apps.core.models import ClientCompany

# Credentials are encrypted at rest and never shown again once saved.
SECRET_FIELDS = ["mssql_password", "firs_api_key", "firs_secret_key", "sage_client_secret",
                 "sage_refresh_token", "sage300_mssql_password", "sage300_api_password"]


class ClientCompanyForm(forms.ModelForm):
    class Meta:
        model = ClientCompany
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in SECRET_FIELDS:
            if name not in self.fields:
                continue
            stored = bool(getattr(self.instance, name, "")) if self.instance.pk else False
            self.fields[name].widget = forms.PasswordInput(render_value=False, attrs={
                "placeholder": "stored, leave blank to keep" if stored else "",
                "autocomplete": "new-password"})
            self.fields[name].required = False

    def clean(self):
        cleaned = super().clean()
        for name in SECRET_FIELDS:
            if name in cleaned and not cleaned[name] and self.instance.pk:
                cleaned[name] = getattr(self.instance, name)  # blank = keep the stored value
        return cleaned


@admin.register(ClientCompany)
class ClientCompanyAdmin(admin.ModelAdmin):
    form = ClientCompanyForm
    list_display  = ["name", "tin", "app_provider", "mssql_server", "mssql_database", "is_active"]
    list_filter   = ["is_active"]
    search_fields = ["name", "tin", "mssql_server"]
    readonly_fields = ["id", "created_at", "updated_at", "sage_access_token_state", "sage_token_expires"]
    fieldsets = (
        ("Company Info", {
            "fields": ("id", "name", "tin", "address", "email", "phone", "is_active")
        }),
        ("Sage 200 MSSQL (Client .bak Database)", {
            "fields": ("mssql_server", "mssql_database", "mssql_driver", "mssql_trusted",
                       "mssql_username", "mssql_password")
        }),
        ("Sage 200 REST API (for IRN write-back)", {
            "classes": ("collapse",),
            "fields": ("sage_client_id", "sage_client_secret", "sage_site_id",
                       "sage_company_id", "sage_api_base_url",
                       "sage_access_token_state", "sage_refresh_token", "sage_token_expires")
        }),
        ("Access Point Provider (e-invoicing)", {
            "description": "Blank provider = the global APP_PROVIDER. DigiTax: firs_api_key is the DigiTax API key. "
                           "Interswitch: credentials come from INTERSWITCH_* in .env; the NRS ids below are per client.",
            "fields": ("app_provider", "firs_api_key", "firs_secret_key", "nrs_business_id", "nrs_service_id")
        }),
        ("Sage 300 MSSQL (Client .bak Database)", {
            "classes": ("collapse",),
            "fields": (
                "sage300_mssql_server", "sage300_mssql_database",
                "sage300_mssql_driver", "sage300_mssql_trusted",
                "sage300_mssql_username", "sage300_mssql_password"
            )
        }),
        ("Sage 300 Web API (for IRN write-back)", {
            "classes": ("collapse",),
            "fields": (
                "sage300_api_server", "sage300_api_company",
                "sage300_api_version", "sage300_api_username",
                "sage300_api_password"
            )
        }),
        ("Timestamps", {
            "classes": ("collapse",),
            "fields": ("created_at", "updated_at")
        }),
    )

    @admin.display(description="Sage access token")
    def sage_access_token_state(self, obj):
        return "stored (encrypted)" if obj.sage_access_token else "none"
