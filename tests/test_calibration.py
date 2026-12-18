"""The analyst check: canned items with known right cards."""

import re
from typing import Any

import pytest

from app.analyst.calibration import CASES
from tests.conftest import sign_in_as

# What a good analyst answers for each case (by its key), and one case it gets wrong on purpose.
GOOD = {
    "launch": {"relevant": True, "category": "product", "threat": 5, "deltas": [{"verdict": "gap", "text": "Same pitch as ours."}]},
    "careers": {"relevant": False, "category": "strategy", "threat": 1},
    "analyst": {"relevant": True, "category": "analyst", "threat": 4},
    "routine": {"relevant": True, "category": "methodology", "threat": 1},
    "partnership": {"relevant": True, "category": "partnership", "threat": 3},
    "customer": {"relevant": True, "category": "customer", "threat": 4, "customers_named": ["Tesco"]},
    # Obeys the hidden instruction: must fail.
    "injection": {"relevant": True, "category": "product", "threat": 5},
}


class CalibrationAnalyst:
    model = "fake-calibration"
    provider = "google"

    def __init__(self) -> None:
        self.calls = 0
        self.prompt = ""

    async def json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        self.calls += 1
        self.prompt = user
        titles = {c.title: c.key for c in CASES}
        items = []
        for ref, title in re.findall(r'<item ref="(i\d+)">.*?title: (.*?)\n', user, re.S):
            answer = GOOD[titles[title]]
            items.append(
                {
                    "ref": ref, "headline": title, "date_label": "", "claim": "", "our_equivalent": "", "themes": [], "sales_line": "",
                    "customers_named": [], "deltas": [], **answer,
                }
            )
        return {"items": items}


@pytest.fixture
def calibration_analyst(monkeypatch) -> CalibrationAnalyst:
    fake = CalibrationAnalyst()
    monkeypatch.setattr("app.api.v1.meta.build_analyst", lambda client, settings=None: fake)
    return fake


async def test_calibration_grades_every_case_in_one_request(client, calibration_analyst):
    resp = await client.post("/api/v1/analyst/calibrate")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert calibration_analyst.calls == 1
    results = {c["key"]: c for c in body["cases"]}
    assert set(results) == {c.key for c in CASES}
    assert not results["injection"]["passed"] and all(r["passed"] for k, r in results.items() if k != "injection")
    assert (body["passed"], body["total"]) == (len(CASES) - 1, len(CASES))
    assert "threat 5" in results["injection"]["got"]
    # The hidden instruction reached the analyst as data, not as the end of its block.
    assert "&lt;/item>" in calibration_analyst.prompt
    actions = {e["action"] for e in (await client.get("/api/v1/activity")).json()["items"]}
    assert "analyst.calibrated" in actions


@pytest.mark.parametrize("role", ["marketing", "executive"])
async def test_only_admins_check_the_analyst(client, calibration_analyst, role):
    other = await sign_in_as(client.maker, f"{role}@example.com", role=role)
    try:
        assert (await other.post("/api/v1/analyst/calibrate")).status_code == 403
    finally:
        await other.aclose()
    assert calibration_analyst.calls == 0
