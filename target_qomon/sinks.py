"""Qomon target sink classes."""

from __future__ import annotations

from typing import Any

from hotglue_etl_exceptions import InvalidPayloadError

from target_qomon.client import QomonSink
from target_qomon.unified_mapping import build_contact_payload

# Email consent refvalues configured on Qomon consent forms.
EMAIL_CONSENT_VALUES = {"subscribed": "consent_email", "unsubscribed": "no_consent_email"}


class ContactsSink(QomonSink):
    """Unified Contacts sink for Qomon."""

    name = "Contacts"

    @staticmethod
    def _normalize_subscription_status(status: str | None) -> str:
        if not status:
            return "subscribed"
        normalized = str(status).strip().lower()
        if normalized in {"unsubscribed", "unsubscribe", "opt_out", "opt-out"}:
            return "unsubscribed"
        return "subscribed"

    def _email_consent_formdatas(self, status: str) -> list[dict[str, Any]]:
        """Return one email consent formdata for each configured consent form."""
        self.ensure_consent_forms_loaded()
        value = EMAIL_CONSENT_VALUES[status]
        formdatas: list[dict[str, Any]] = []
        for form in self._cache.consent_forms:
            for refvalue in form.get("refvalues") or []:
                if refvalue.get("value") == value:
                    formdatas.append(
                        {
                            "form_id": form.get("id"),
                            "form_ref_id": refvalue.get("id"),
                            "data": value,
                        }
                    )
                    break
        return formdatas

    @staticmethod
    def _formdatas_without(
        existing: dict[str, Any] | None,
        refs: set[tuple[Any, Any]],
    ) -> list[dict[str, Any]]:
        """Return the existing contact's formdatas, minus the given (form_id, form_ref_id)s."""
        return [
            formdata
            for formdata in (existing or {}).get("formdatas") or []
            if isinstance(formdata, dict)
            and (formdata.get("form_id"), formdata.get("form_ref_id")) not in refs
        ]

    def _apply_subscribe_status(
        self,
        payload: dict[str, Any],
        record: dict[str, Any],
        existing: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | None:
        """Map unified subscribe_status to email-only Qomon consents.

        Returns the formdatas to write after the sync merge, or None to leave them as-is.
        """
        status = self._normalize_subscription_status(record.get("subscribe_status"))
        if record.get("subscribe_status") is None:
            return None

        email_formdatas = self._email_consent_formdatas(status)
        email_refs = {
            (form.get("id"), refvalue.get("id"))
            for form in self._cache.consent_forms
            for refvalue in form.get("refvalues") or []
            if isinstance(refvalue, dict)
            and refvalue.get("value") in EMAIL_CONSENT_VALUES.values()
        }
        if not email_formdatas:
            if status == "unsubscribed":
                raise InvalidPayloadError(
                    "Qomon consent forms have no no_consent_email refvalue.",
                )
            payload["black_list"] = False
            return self._formdatas_without(existing, email_refs)
        if status == "subscribed":
            payload["black_list"] = False
        return self._formdatas_without(existing, email_refs) + email_formdatas

    @staticmethod
    def _build_tags(tags: list[Any]) -> list[dict[str, str]]:
        """Map unified tag strings to Qomon tag objects."""
        return [
            {"name": str(tag).strip()}
            for tag in tags
            if tag is not None and str(tag).strip()
        ]

    def preprocess_record(self, record: dict[str, Any], context: dict) -> dict:
        """Map, lookup, and merge a unified record before writing to Qomon."""
        payload, _custom_field_names = build_contact_payload(record)
        matching_contact = self.find_matching_contact(record)
        only_upsert_empty_fields = bool(self.config.get("only_upsert_empty_fields"))

        if matching_contact and only_upsert_empty_fields:
            payload = self.merge_empty_fields(matching_contact, payload)

        consent_formdatas = self._apply_subscribe_status(payload, record, matching_contact)

        if record.get("tags"):
            payload["tags"] = self._build_tags(record["tags"])

        payload = self.clean_null_values(payload)
        payload = self.prepare_sync_contact(payload, matching_contact)
        # Set after the merge: an empty list would be cleaned away and the stored answers restored.
        if consent_formdatas is not None:
            payload["formdatas"] = consent_formdatas

        matching_id = matching_contact.get("id") if matching_contact else None
        if matching_id is not None:
            payload["_qomon_id"] = matching_id

        return payload

    def upsert_record(self, record: dict, context: dict):
        """Create or update a contact via synchronous Qomon write endpoints."""
        state_dict: dict[str, Any] = {}
        contact_id = record.pop("_qomon_id", None)
        is_update = contact_id is not None
        envelope = self.build_contact_envelope(record)

        if is_update:
            response = self.request_api(
                "PATCH",
                endpoint=f"contacts/{contact_id}",
                request_data=envelope,
            )
            accepted = response.status_code == 200 and response.ok
        else:
            response = self.request_api(
                "POST",
                endpoint="contacts",
                request_data=envelope,
            )
            accepted = response.status_code == 200 and response.ok
            created_contact = self.extract_contact_from_response(response.json())
            if created_contact and created_contact.get("id") is not None:
                contact_id = created_contact["id"]

        state_dict["success"] = accepted
        if is_update:
            state_dict["is_updated"] = True
        return contact_id, accepted, state_dict
