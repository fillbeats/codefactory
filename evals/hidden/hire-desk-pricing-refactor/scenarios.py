"""Deterministic scenarios whose responses must not change."""

from dataclasses import replace
from datetime import date, datetime, timedelta

from hireline.app import build_app
from hireline.core.clock import FixedClock
from hireline.seed import seed

START = date(2030, 3, 4)


def noon(day):
    return datetime.fromisoformat(f"{day}T00:00:00+00:00")


def run(customer, days, quantity, delivery, changed):
    clock = FixedClock(noon("2030-03-01"))
    app = build_app(clock=clock)
    repos = app.services.repos
    seed(repos)
    body = {"depot": "akl", "customer": customer, "start": START.isoformat(), "days": days, "delivery": delivery,
            "items": [{"sku": "drill", "quantity": quantity}, {"sku": "tower", "quantity": 1}]}
    out = [app.handle("POST", "/quotes", body)]
    first = app.handle("POST", "/bookings", body)[1]["id"]
    second = app.handle("POST", "/bookings", {**body, "start": "2030-09-02"})[1]["id"]
    if changed:
        repos.skus.save(replace(repos.skus.get("drill"), day_cents=4111, week_cents=17777, deposit_cents=12345))
        repos.depots.save(replace(repos.depots.get("akl"), tax_bp=2000, delivery_cents=9900))
        repos.customers.save(replace(repos.customers.get(customer), tier="partner" if customer != "c-kit" else "standard"))
        out.append(app.handle("POST", "/quotes", body))
    for extra in (1, 5):
        end = START + timedelta(days=days + extra)
        out.append(app.handle("POST", f"/bookings/{first}/extend", {"end": end.isoformat()}))
    clock.set(noon(START.isoformat()))
    out.append(app.handle("POST", f"/bookings/{first}/checkout"))
    clock.set(noon((START + timedelta(days=days + 7)).isoformat()))
    out.append(app.handle("POST", f"/bookings/{first}/return", {"damage": [{"sku": "drill", "amount": "12.34"}]}))
    clock.set(noon("2030-08-30"))
    out.append(app.handle("POST", f"/bookings/{second}/cancel"))
    return [[status, payload] for status, payload in out]


def all_results():
    results = {}
    for customer in ("c-ana", "c-bo", "c-kit"):
        for days in (1, 3, 5, 7, 8, 11, 12, 14, 21, 28, 29, 33):
            for quantity in (1, 3):
                for delivery in (quantity == 3,):
                    for changed in (False, True):
                        key = f"{customer} {days} {quantity} {int(delivery)} {int(changed)}"
                        results[key] = run(customer, days, quantity, delivery, changed)
    return results
