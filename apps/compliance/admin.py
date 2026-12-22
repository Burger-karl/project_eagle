"""Read-only admin: audit records and keys are changed only through code, never by hand."""

from django.contrib import admin

from apps.compliance.models import SigningKey, TransmissionRecord


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TransmissionRecord)
class TransmissionRecordAdmin(ReadOnlyAdmin):
    list_display = ["recorded_at", "client", "seq", "source", "invoice_number", "provider",
                    "blocked", "success", "irn", "error_code"]
    list_filter = ["source", "provider", "blocked", "success"]
    search_fields = ["invoice_number", "irn", "source_ref"]


@admin.register(SigningKey)
class SigningKeyAdmin(ReadOnlyAdmin):
    list_display = ["kid", "algorithm", "status", "activated_at", "retired_at", "revoked_at"]
    exclude = ["private_key_pem"]
