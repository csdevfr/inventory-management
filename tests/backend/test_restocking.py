"""
Tests for restocking API endpoints.
"""
import pytest


TREND_RANK = {"increasing": 0, "stable": 1, "decreasing": 2}


class TestRestockingRecommendations:
    """Test suite for GET /api/restocking/recommendations."""

    def test_get_recommendations_structure(self, client):
        """Test the recommendation response structure."""
        response = client.get("/api/restocking/recommendations?budget=1000")
        assert response.status_code == 200

        data = response.json()
        for field in ["budget", "items", "total_cost", "remaining_budget", "full_restock_cost"]:
            assert field in data
        assert isinstance(data["items"], list)

        for item in data["items"]:
            for field in ["sku", "name", "category", "trend", "quantity",
                          "unit_cost", "line_total", "lead_time_days", "partial"]:
                assert field in item
            assert isinstance(item["quantity"], int)
            assert item["quantity"] > 0

    def test_recommendations_stay_within_budget(self, client):
        """Test that the recommended total never exceeds the budget."""
        for budget in [0, 50, 500, 1234.56, 3000, 100000]:
            data = client.get(f"/api/restocking/recommendations?budget={budget}").json()
            assert data["total_cost"] <= budget + 0.01
            assert abs(data["remaining_budget"] - (budget - data["total_cost"])) < 0.01

    def test_recommendations_total_calculation(self, client):
        """Test that line totals and the order total add up."""
        data = client.get("/api/restocking/recommendations?budget=2500").json()

        for item in data["items"]:
            assert abs(item["line_total"] - item["quantity"] * item["unit_cost"]) < 0.01

        calculated = sum(item["line_total"] for item in data["items"])
        assert abs(data["total_cost"] - calculated) < 0.01

    def test_recommendations_zero_budget(self, client):
        """Test that a zero budget recommends nothing."""
        data = client.get("/api/restocking/recommendations?budget=0").json()
        assert data["items"] == []
        assert data["total_cost"] == 0

    def test_recommendations_full_budget_covers_every_gap(self, client):
        """Test that a large budget buys the full demand gap for every growing item."""
        forecasts = client.get("/api/demand").json()
        expected = {
            f["item_sku"]: f["forecasted_demand"] - f["current_demand"]
            for f in forecasts
            if f["forecasted_demand"] > f["current_demand"]
        }

        data = client.get("/api/restocking/recommendations?budget=1000000").json()
        got = {item["sku"]: item["quantity"] for item in data["items"]}

        assert got == expected
        assert not any(item["partial"] for item in data["items"])
        assert abs(data["total_cost"] - data["full_restock_cost"]) < 0.01

    def test_recommendations_skip_items_without_demand_gap(self, client):
        """Test that items with flat or falling demand are never recommended."""
        forecasts = client.get("/api/demand").json()
        no_gap = {f["item_sku"] for f in forecasts if f["forecasted_demand"] <= f["current_demand"]}
        assert no_gap, "test data should include at least one item without a gap"

        data = client.get("/api/restocking/recommendations?budget=1000000").json()
        assert not no_gap & {item["sku"] for item in data["items"]}

    def test_recommendations_priority_order(self, client):
        """Test that items come back ordered by trend, then by largest gap."""
        data = client.get("/api/restocking/recommendations?budget=1000000").json()
        keys = [(TREND_RANK[item["trend"]], -item["quantity"]) for item in data["items"]]
        assert keys == sorted(keys)

    def test_recommendations_partial_fill_is_last(self, client):
        """Test that a partially filled item is the last one and stops the selection."""
        full = client.get("/api/restocking/recommendations?budget=1000000").json()
        first = full["items"][0]

        # Enough for half of the top-priority item's gap only
        budget = first["line_total"] / 2
        data = client.get(f"/api/restocking/recommendations?budget={budget}").json()

        assert len(data["items"]) == 1
        assert data["items"][0]["sku"] == first["sku"]
        assert data["items"][0]["partial"] is True
        assert data["items"][0]["quantity"] < first["quantity"]

    def test_recommendations_lead_time_by_category(self, client):
        """Test that lead time depends on category."""
        data = client.get("/api/restocking/recommendations?budget=1000000").json()
        lead_by_category = {}
        for item in data["items"]:
            assert item["lead_time_days"] > 0
            lead_by_category.setdefault(item["category"], item["lead_time_days"])
            assert lead_by_category[item["category"]] == item["lead_time_days"]

    def test_recommendations_require_budget(self, client):
        """Test that the budget parameter is required."""
        response = client.get("/api/restocking/recommendations")
        assert response.status_code == 422

    def test_recommendations_reject_negative_budget(self, client):
        """Test that a negative budget is rejected."""
        response = client.get("/api/restocking/recommendations?budget=-10")
        assert response.status_code == 422


class TestRestockingOrders:
    """Test suite for restocking order submission and listing."""

    def test_create_restocking_order(self, client):
        """Test submitting a restocking order from a recommendation."""
        rec = client.get("/api/restocking/recommendations?budget=2000").json()
        items = [{"sku": i["sku"], "quantity": i["quantity"]} for i in rec["items"]]

        response = client.post("/api/restocking/orders", json={"budget": 2000, "items": items})
        assert response.status_code == 201

        order = response.json()
        assert order["order_number"].startswith("RST-")
        assert order["status"] == "Submitted"
        assert abs(order["total_cost"] - rec["total_cost"]) < 0.01
        assert order["lead_time_days"] == max(i["lead_time_days"] for i in order["items"])
        assert "T" in order["submitted_at"]
        assert "T" in order["expected_delivery"]
        assert order["expected_delivery"] > order["submitted_at"]

    def test_submitted_order_appears_in_list(self, client):
        """Test that a submitted order is listed, newest first."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 500, "items": [{"sku": "GSK-203", "quantity": 10}]}
        )
        created = response.json()

        orders = client.get("/api/restocking/orders").json()
        assert isinstance(orders, list)
        assert orders[0]["id"] == created["id"]

    def test_order_uses_server_prices(self, client):
        """Test that the server ignores client-side pricing and uses its own."""
        forecasts = {f["item_sku"]: f for f in client.get("/api/demand").json()}
        order = client.post(
            "/api/restocking/orders",
            json={"budget": 1000, "items": [{"sku": "WDG-001", "quantity": 4, "unit_cost": 0.01}]}
        ).json()
        assert order["items"][0]["unit_cost"] == forecasts["WDG-001"]["unit_cost"]

    def test_order_over_budget_rejected(self, client):
        """Test that an order costing more than the budget is rejected."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 10, "items": [{"sku": "MTR-304", "quantity": 1}]}
        )
        assert response.status_code == 400
        assert "exceeds budget" in response.json()["detail"]

    def test_order_unknown_sku_rejected(self, client):
        """Test that an unknown SKU is rejected."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 1000, "items": [{"sku": "NOPE-999", "quantity": 1}]}
        )
        assert response.status_code == 400
        assert "unknown sku" in response.json()["detail"].lower()

    @pytest.mark.parametrize("payload", [
        {"budget": 1000, "items": []},
        {"budget": 1000, "items": [{"sku": "GSK-203", "quantity": 0}]},
        {"budget": -1, "items": [{"sku": "GSK-203", "quantity": 1}]},
    ])
    def test_order_invalid_payload_rejected(self, client, payload):
        """Test that empty orders, zero quantities and negative budgets fail validation."""
        response = client.post("/api/restocking/orders", json=payload)
        assert response.status_code == 422
