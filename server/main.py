import math
from datetime import datetime, timedelta
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from typing import List, Optional
from pydantic import BaseModel, Field
from mock_data import inventory_items, orders, demand_forecasts, backlog_items, spending_summary, monthly_spending, category_spending, recent_transactions, purchase_orders

app = FastAPI(title="Factory Inventory Management System")

# Quarter mapping for date filtering
QUARTER_MAP = {
    'Q1-2025': ['2025-01', '2025-02', '2025-03'],
    'Q2-2025': ['2025-04', '2025-05', '2025-06'],
    'Q3-2025': ['2025-07', '2025-08', '2025-09'],
    'Q4-2025': ['2025-10', '2025-11', '2025-12']
}

def filter_by_month(items: list, month: Optional[str]) -> list:
    """Filter items by month/quarter based on order_date field"""
    if not month or month == 'all':
        return items

    if month.startswith('Q'):
        # Handle quarters
        if month in QUARTER_MAP:
            months = QUARTER_MAP[month]
            return [item for item in items if any(m in item.get('order_date', '') for m in months)]
    else:
        # Direct month match
        return [item for item in items if month in item.get('order_date', '')]

    return items

def apply_filters(items: list, warehouse: Optional[str] = None, category: Optional[str] = None,
                 status: Optional[str] = None) -> list:
    """Apply common filters to a list of items"""
    filtered = items

    if warehouse and warehouse != 'all':
        filtered = [item for item in filtered if item.get('warehouse') == warehouse]

    if category and category != 'all':
        filtered = [item for item in filtered if item.get('category', '').lower() == category.lower()]

    if status and status != 'all':
        filtered = [item for item in filtered if item.get('status', '').lower() == status.lower()]

    return filtered

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Data models
class InventoryItem(BaseModel):
    id: str
    sku: str
    name: str
    category: str
    warehouse: str
    quantity_on_hand: int
    reorder_point: int
    unit_cost: float
    location: str
    last_updated: str

class Order(BaseModel):
    id: str
    order_number: str
    customer: str
    items: List[dict]
    status: str
    order_date: str
    expected_delivery: str
    total_value: float
    actual_delivery: Optional[str] = None
    warehouse: Optional[str] = None
    category: Optional[str] = None

class DemandForecast(BaseModel):
    id: str
    item_sku: str
    item_name: str
    category: str
    unit_cost: float
    current_demand: int
    forecasted_demand: int
    trend: str
    period: str

class BacklogItem(BaseModel):
    id: str
    order_id: str
    item_sku: str
    item_name: str
    quantity_needed: int
    quantity_available: int
    days_delayed: int
    priority: str
    has_purchase_order: Optional[bool] = False

class PurchaseOrder(BaseModel):
    id: str
    backlog_item_id: str
    supplier_name: str
    quantity: int
    unit_cost: float
    expected_delivery_date: str
    status: str
    created_date: str
    notes: Optional[str] = None

class CreatePurchaseOrderRequest(BaseModel):
    backlog_item_id: str
    supplier_name: str
    quantity: int
    unit_cost: float
    expected_delivery_date: str
    notes: Optional[str] = None

# Restocking models
class RestockingLine(BaseModel):
    sku: str
    name: str
    category: str
    trend: str
    quantity: int
    unit_cost: float
    line_total: float
    lead_time_days: int
    partial: bool = False

class RestockingRecommendation(BaseModel):
    budget: float
    items: List[RestockingLine]
    total_cost: float
    remaining_budget: float
    full_restock_cost: float

class RestockingOrderLineRequest(BaseModel):
    sku: str
    quantity: int = Field(gt=0)

class CreateRestockingOrderRequest(BaseModel):
    budget: float = Field(ge=0)
    items: List[RestockingOrderLineRequest] = Field(min_length=1)

class RestockingOrder(BaseModel):
    id: str
    order_number: str
    status: str
    submitted_at: str
    budget: float
    items: List[RestockingLine]
    total_cost: float
    lead_time_days: int
    expected_delivery: str

# Supplier lead times in days, keyed by product category.
# Categories not listed fall back to DEFAULT_LEAD_TIME_DAYS.
LEAD_TIME_DAYS_BY_CATEGORY = {
    'Actuators': 14,
    'Circuit Boards': 10,
    'Controllers': 12,
    'Power Supplies': 7,
    'Sensors': 7,
}
DEFAULT_LEAD_TIME_DAYS = 10

# Lower rank = restocked first. Growing demand is the most urgent to cover.
TREND_PRIORITY = {'increasing': 0, 'stable': 1, 'decreasing': 2}

# Submitted restocking orders live in memory, like the rest of the mock data,
# so they are lost when the server restarts.
restocking_orders: List[dict] = []

def lead_time_for(category: str) -> int:
    return LEAD_TIME_DAYS_BY_CATEGORY.get(category, DEFAULT_LEAD_TIME_DAYS)

def build_restocking_line(forecast: dict, quantity: int, partial: bool = False) -> dict:
    return {
        'sku': forecast['item_sku'],
        'name': forecast['item_name'],
        'category': forecast['category'],
        'trend': forecast['trend'],
        'quantity': quantity,
        'unit_cost': forecast['unit_cost'],
        'line_total': round(quantity * forecast['unit_cost'], 2),
        'lead_time_days': lead_time_for(forecast['category']),
        'partial': partial,
    }

def recommend_restock(budget: float) -> dict:
    """Pick forecast items to restock within the budget.

    The quantity needed for each item is the demand gap
    (forecasted_demand - current_demand). Items whose demand is flat or
    falling have no gap and are skipped. Remaining items are ranked by trend
    (increasing first), then by largest gap, and bought greedily in that order.
    When the next item no longer fits, it is partially filled with as many
    whole units as the leftover budget allows and the selection stops there,
    so a cheaper, lower-priority item never jumps ahead of a more urgent one.
    """
    candidates = []
    for forecast in demand_forecasts:
        gap = forecast['forecasted_demand'] - forecast['current_demand']
        if gap > 0:
            candidates.append((forecast, gap))

    candidates.sort(key=lambda c: (TREND_PRIORITY.get(c[0]['trend'], len(TREND_PRIORITY)), -c[1]))

    full_restock_cost = round(sum(gap * f['unit_cost'] for f, gap in candidates), 2)

    remaining = budget
    items = []
    for forecast, gap in candidates:
        cost = gap * forecast['unit_cost']
        if cost <= remaining:
            items.append(build_restocking_line(forecast, gap))
            remaining -= cost
            continue

        # Only whole units can be ordered, so round down what the leftover buys.
        affordable = math.floor(remaining / forecast['unit_cost'])
        if affordable > 0:
            items.append(build_restocking_line(forecast, affordable, partial=True))
            remaining -= affordable * forecast['unit_cost']
        break

    total_cost = round(sum(line['line_total'] for line in items), 2)
    return {
        'budget': budget,
        'items': items,
        'total_cost': total_cost,
        'remaining_budget': round(budget - total_cost, 2),
        'full_restock_cost': full_restock_cost,
    }

# API endpoints
@app.get("/")
def root():
    return {"message": "Factory Inventory Management System API", "version": "1.0.0"}

@app.get("/api/inventory", response_model=List[InventoryItem])
def get_inventory(
    warehouse: Optional[str] = None,
    category: Optional[str] = None
):
    """Get all inventory items with optional filtering"""
    return apply_filters(inventory_items, warehouse, category)

@app.get("/api/inventory/{item_id}", response_model=InventoryItem)
def get_inventory_item(item_id: str):
    """Get a specific inventory item"""
    item = next((item for item in inventory_items if item["id"] == item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    return item

@app.get("/api/orders", response_model=List[Order])
def get_orders(
    warehouse: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
    month: Optional[str] = None
):
    """Get all orders with optional filtering"""
    filtered_orders = apply_filters(orders, warehouse, category, status)
    filtered_orders = filter_by_month(filtered_orders, month)
    return filtered_orders

@app.get("/api/orders/{order_id}", response_model=Order)
def get_order(order_id: str):
    """Get a specific order"""
    order = next((order for order in orders if order["id"] == order_id), None)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order

@app.get("/api/demand", response_model=List[DemandForecast])
def get_demand_forecasts():
    """Get demand forecasts"""
    return demand_forecasts

@app.get("/api/restocking/recommendations", response_model=RestockingRecommendation)
def get_restocking_recommendations(budget: float = Query(..., ge=0)):
    """Recommend forecast items to restock within the given budget"""
    return recommend_restock(budget)

@app.get("/api/restocking/orders", response_model=List[RestockingOrder])
def get_restocking_orders():
    """Get submitted restocking orders, newest first"""
    return list(reversed(restocking_orders))

@app.post("/api/restocking/orders", response_model=RestockingOrder, status_code=201)
def create_restocking_order(request: CreateRestockingOrderRequest):
    """Submit a restocking order"""
    forecasts_by_sku = {f['item_sku']: f for f in demand_forecasts}

    lines = []
    for line in request.items:
        forecast = forecasts_by_sku.get(line.sku)
        if not forecast:
            raise HTTPException(status_code=400, detail=f"Unknown SKU {line.sku}")
        # Prices come from server data, never from the client, so the
        # budget check below can't be bypassed by sending a lower unit cost.
        lines.append(build_restocking_line(forecast, line.quantity))

    total_cost = round(sum(line['line_total'] for line in lines), 2)
    if total_cost > request.budget:
        raise HTTPException(
            status_code=400,
            detail=f"Order total {total_cost:.2f} exceeds budget {request.budget:.2f}"
        )

    # The order arrives when its slowest item does.
    lead_time_days = max(line['lead_time_days'] for line in lines)
    submitted_at = datetime.now().replace(microsecond=0)
    order_number = len(restocking_orders) + 1

    order = {
        'id': f"rst-{order_number}",
        'order_number': f"RST-{order_number:04d}",
        'status': 'Submitted',
        'submitted_at': submitted_at.isoformat(),
        'budget': request.budget,
        'items': lines,
        'total_cost': total_cost,
        'lead_time_days': lead_time_days,
        'expected_delivery': (submitted_at + timedelta(days=lead_time_days)).isoformat(),
    }
    restocking_orders.append(order)
    return order

@app.get("/api/backlog", response_model=List[BacklogItem])
def get_backlog():
    """Get backlog items with purchase order status"""
    # Add has_purchase_order flag to each backlog item
    result = []
    for item in backlog_items:
        item_dict = dict(item)
        # Check if this backlog item has a purchase order
        has_po = any(po["backlog_item_id"] == item["id"] for po in purchase_orders)
        item_dict["has_purchase_order"] = has_po
        result.append(item_dict)
    return result

@app.get("/api/dashboard/summary")
def get_dashboard_summary(
    warehouse: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
    month: Optional[str] = None
):
    """Get summary statistics for dashboard with optional filtering"""
    # Filter inventory
    filtered_inventory = apply_filters(inventory_items, warehouse, category)

    # Filter orders
    filtered_orders = apply_filters(orders, warehouse, category, status)
    filtered_orders = filter_by_month(filtered_orders, month)

    total_inventory_value = sum(item["quantity_on_hand"] * item["unit_cost"] for item in filtered_inventory)
    low_stock_items = len([item for item in filtered_inventory if item["quantity_on_hand"] <= item["reorder_point"]])
    pending_orders = len([order for order in filtered_orders if order["status"] in ["Processing", "Backordered"]])
    total_backlog_items = len(backlog_items)

    return {
        "total_inventory_value": round(total_inventory_value, 2),
        "low_stock_items": low_stock_items,
        "pending_orders": pending_orders,
        "total_backlog_items": total_backlog_items,
        "total_orders_value": sum(order["total_value"] for order in filtered_orders)
    }

@app.get("/api/spending/summary")
def get_spending_summary():
    """Get spending summary statistics"""
    return spending_summary

@app.get("/api/spending/monthly")
def get_monthly_spending():
    """Get monthly spending breakdown"""
    return monthly_spending

@app.get("/api/spending/categories")
def get_category_spending():
    """Get spending by category"""
    return category_spending

@app.get("/api/spending/transactions")
def get_recent_transactions():
    """Get recent transactions"""
    return recent_transactions

@app.get("/api/reports/quarterly")
def get_quarterly_reports():
    """Get quarterly performance reports"""
    # Calculate quarterly statistics from orders
    quarters = {}

    for order in orders:
        order_date = order.get('order_date', '')
        # Determine quarter
        if '2025-01' in order_date or '2025-02' in order_date or '2025-03' in order_date:
            quarter = 'Q1-2025'
        elif '2025-04' in order_date or '2025-05' in order_date or '2025-06' in order_date:
            quarter = 'Q2-2025'
        elif '2025-07' in order_date or '2025-08' in order_date or '2025-09' in order_date:
            quarter = 'Q3-2025'
        elif '2025-10' in order_date or '2025-11' in order_date or '2025-12' in order_date:
            quarter = 'Q4-2025'
        else:
            continue

        if quarter not in quarters:
            quarters[quarter] = {
                'quarter': quarter,
                'total_orders': 0,
                'total_revenue': 0,
                'delivered_orders': 0,
                'avg_order_value': 0
            }

        quarters[quarter]['total_orders'] += 1
        quarters[quarter]['total_revenue'] += order.get('total_value', 0)
        if order.get('status') == 'Delivered':
            quarters[quarter]['delivered_orders'] += 1

    # Calculate averages and fulfillment rate
    result = []
    for q, data in quarters.items():
        if data['total_orders'] > 0:
            data['avg_order_value'] = round(data['total_revenue'] / data['total_orders'], 2)
            data['fulfillment_rate'] = round((data['delivered_orders'] / data['total_orders']) * 100, 1)
        result.append(data)

    # Sort by quarter
    result.sort(key=lambda x: x['quarter'])
    return result

@app.get("/api/reports/monthly-trends")
def get_monthly_trends():
    """Get month-over-month trends"""
    months = {}

    for order in orders:
        order_date = order.get('order_date', '')
        if not order_date:
            continue

        # Extract month (format: YYYY-MM-DD)
        month = order_date[:7]  # Gets YYYY-MM

        if month not in months:
            months[month] = {
                'month': month,
                'order_count': 0,
                'revenue': 0,
                'delivered_count': 0
            }

        months[month]['order_count'] += 1
        months[month]['revenue'] += order.get('total_value', 0)
        if order.get('status') == 'Delivered':
            months[month]['delivered_count'] += 1

    # Convert to list and sort
    result = list(months.values())
    result.sort(key=lambda x: x['month'])
    return result

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
