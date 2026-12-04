"""Default document taxonomy schemas and deterministic validation rules."""

from typing import Any
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.extraction.models import DocumentType

DEFAULT_DOCUMENT_TYPES: list[dict[str, Any]] = [
    {
        "slug": "invoice",
        "name": "Vendor Invoice",
        "description": "Accounts payable invoice with monetary totals and line reconciliation.",
        "field_schema": [
            {"key": "vendor_name", "label": "Vendor Name", "type": "string", "required": True},
            {
                "key": "invoice_number",
                "label": "Invoice Number",
                "type": "string",
                "required": True,
            },
            {"key": "invoice_date", "label": "Invoice Date", "type": "date", "required": False},
            {"key": "subtotal", "label": "Subtotal", "type": "number", "required": False},
            {"key": "tax_amount", "label": "Tax Amount", "type": "number", "required": False},
            {"key": "total_amount", "label": "Total Amount", "type": "number", "required": True},
        ],
        "validation_rules": [
            {
                "rule_key": "req_vendor_name",
                "rule_label": "Vendor name present",
                "type": "required",
                "field": "vendor_name",
                "severity": "error",
            },
            {
                "rule_key": "req_invoice_number",
                "rule_label": "Invoice number present",
                "type": "required",
                "field": "invoice_number",
                "severity": "error",
            },
            {
                "rule_key": "req_total_amount",
                "rule_label": "Total amount present",
                "type": "required",
                "field": "total_amount",
                "severity": "error",
            },
            {
                "rule_key": "nonneg_total",
                "rule_label": "Total amount >= 0",
                "type": "number_min",
                "field": "total_amount",
                "min": 0.0,
                "severity": "error",
            },
            {
                "rule_key": "iso_invoice_date",
                "rule_label": "Valid invoice date format (YYYY-MM-DD)",
                "type": "date_iso",
                "field": "invoice_date",
                "severity": "warning",
            },
            {
                "rule_key": "invoice_math_balance",
                "rule_label": "Subtotal + Tax equals Total",
                "type": "math_sum_equals",
                "addends": ["subtotal", "tax_amount"],
                "target": "total_amount",
                "tolerance": 0.05,
                "severity": "error",
            },
        ],
    },
    {
        "slug": "contract",
        "name": "Legal Contract / Agreement",
        "description": "Commercial contract, MSA, SOW, or NDA.",
        "field_schema": [
            {"key": "party_a", "label": "Party A", "type": "string", "required": True},
            {"key": "party_b", "label": "Party B", "type": "string", "required": True},
            {"key": "effective_date", "label": "Effective Date", "type": "date", "required": False},
            {
                "key": "expiration_date",
                "label": "Expiration Date",
                "type": "date",
                "required": False,
            },
            {
                "key": "contract_value",
                "label": "Contract Value",
                "type": "number",
                "required": False,
            },
        ],
        "validation_rules": [
            {
                "rule_key": "contract_date_order",
                "rule_label": "Effective date <= Expiration date",
                "type": "date_lte",
                "start_field": "effective_date",
                "end_field": "expiration_date",
                "severity": "error",
            },
        ],
    },
    {
        "slug": "receipt",
        "name": "Expense Receipt",
        "description": "Point-of-sale or travel expense receipt.",
        "field_schema": [
            {"key": "merchant_name", "label": "Merchant", "type": "string", "required": True},
            {"key": "receipt_date", "label": "Date", "type": "date", "required": False},
            {"key": "total_amount", "label": "Total Amount", "type": "number", "required": True},
        ],
        "validation_rules": [
            {
                "rule_key": "nonneg_receipt_total",
                "rule_label": "Receipt total >= 0",
                "type": "number_min",
                "field": "total_amount",
                "min": 0.0,
                "severity": "error",
            },
        ],
    },
    {
        "slug": "general_document",
        "name": "General Document",
        "description": "Fallback enterprise document type.",
        "field_schema": [
            {"key": "summary", "label": "Summary", "type": "string", "required": False},
        ],
        "validation_rules": [],
    },
]


async def ensure_default_document_types(db: AsyncSession, organization_id: UUID) -> None:
    """Idempotently provision starter document_types for an organization."""
    for spec in DEFAULT_DOCUMENT_TYPES:
        stmt = (
            pg_insert(DocumentType)
            .values(
                organization_id=organization_id,
                slug=spec["slug"],
                name=spec["name"],
                description=spec["description"],
                field_schema=spec["field_schema"],
                validation_rules=spec["validation_rules"],
                is_active=True,
            )
            .on_conflict_do_nothing(index_elements=["organization_id", "slug"])
        )
        await db.execute(stmt)
    await db.flush()
