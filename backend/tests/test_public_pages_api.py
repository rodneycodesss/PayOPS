import pytest
from httpx import AsyncClient

from app.api.v1.public import reset_public_contact_rate_limiter


@pytest.mark.asyncio
async def test_public_system_status_and_contact_endpoints(client: AsyncClient):
    reset_public_contact_rate_limiter()

    status_res = await client.get("/api/v1/public/system-status")
    assert status_res.status_code == 200
    sdata = status_res.json()
    assert sdata["overall_status"] == "operational"
    assert sdata["timezone"] == "Africa/Nairobi"
    assert len(sdata["components"]) >= 4

    contact_res = await client.post(
        "/api/v1/public/contact",
        json={
            "inquiry_type": "CONTACT",
            "business_name": "Savannah Logistics <script>alert(1)</script>",
            "full_name": "Grace Wanjiku",
            "email": "grace@savannah.co.ke",
            "phone": "+254712345678",
            "topic": "Enterprise Onboarding",
            "message": "We need multi-branch M-Pesa reconciliation and VAT exports.",
        },
    )
    assert contact_res.status_code == 201
    cdata = contact_res.json()
    assert cdata["status"] == "received"
    assert cdata["reference_id"].startswith("INQ-")
    assert cdata["contact_email"] == "enquiries@rodstartechdevs.co.ke"

    early_res = await client.post(
        "/api/v1/public/contact",
        json={
            "inquiry_type": "EARLY_ACCESS",
            "business_name": "Highland Traders",
            "email": "ops@highland.co.ke",
            "phone": "+254700112233",
        },
    )
    assert early_res.status_code == 201
    assert early_res.json()["inquiry_type"] == "EARLY_ACCESS"
