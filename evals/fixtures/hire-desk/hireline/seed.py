"""Example data: two depots, a few things to hire and three customers."""

from __future__ import annotations

from datetime import date

from hireline.domain.catalog import Sku
from hireline.domain.customer import Customer
from hireline.domain.depot import Depot
from hireline.storage.repositories import Repositories

DEPOTS = (
    Depot("akl", "Auckland", 780, 1500, 4500, turnaround_days=1, closed_weekdays=(6,)),
    Depot("den", "Denver", -420, 881, 3900, turnaround_days=1, closed_weekdays=(6,), holidays=(date(2030, 7, 4),)),
)

SKUS = (
    Sku("drill", "Rotary hammer drill", "power-tools", 3300, 13900, 10000, {"akl": 4, "den": 3}),
    Sku("mixer", "Concrete mixer", "concrete", 5500, 21000, 15000, {"akl": 2, "den": 2}),
    Sku("tower", "Scaffold tower", "access", 8999, 32500, 30000, {"akl": 1, "den": 2}),
    Sku("sander", "Floor sander", "flooring", 4750, 19995, 12000, {"akl": 3}),
)

CUSTOMERS = (
    Customer("c-ana", "Ana Ruiz", "ana@example.test"),
    Customer("c-bo", "Bo Lindqvist", "bo@example.test", "trade"),
    Customer("c-kit", "Kit Okafor", "kit@example.test", "partner"),
)


def seed(repos: Repositories) -> None:
    for depot in DEPOTS:
        repos.depots.save(depot)
    for sku in SKUS:
        repos.skus.save(sku)
    for customer in CUSTOMERS:
        repos.customers.save(customer)
