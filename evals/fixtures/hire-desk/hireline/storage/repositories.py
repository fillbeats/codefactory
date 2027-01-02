"""Typed access to the store."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Generic, TypeVar

from hireline.core.errors import NotFoundError
from hireline.storage import codecs
from hireline.storage.store import Store

T = TypeVar("T")


class Repository(Generic[T]):
    def __init__(
        self,
        store: Store,
        collection: str,
        label: str,
        encode: Callable[[T], dict[str, Any]],
        decode: Callable[[dict[str, Any]], T],
    ) -> None:
        self.store = store
        self.collection = collection
        self.label = label
        self._encode = encode
        self._decode = decode

    def find(self, key: str) -> T | None:
        document = self.store.get(self.collection, key)
        return None if document is None else self._decode(document)

    def get(self, key: str) -> T:
        record = self.find(key)
        if record is None:
            raise NotFoundError(f"no {self.label} {key!r}")
        return record

    def save(self, record: T) -> T:
        self.store.put(self.collection, record.id, self._encode(record))  # type: ignore[attr-defined]
        return record

    def all(self) -> list[T]:
        return [self._decode(doc) for doc in self.store.all(self.collection)]


class Repositories:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.depots = Repository(store, "depots", "depot", codecs.encode_depot, codecs.decode_depot)
        self.skus = Repository(store, "skus", "sku", codecs.encode_sku, codecs.decode_sku)
        self.customers = Repository(store, "customers", "customer", codecs.encode_customer, codecs.decode_customer)
        self.bookings = Repository(store, "bookings", "booking", codecs.encode_booking, codecs.decode_booking)
        self.invoices = Repository(store, "invoices", "invoice", codecs.encode_invoice, codecs.decode_invoice)
        self.holds = Repository(store, "holds", "hold", codecs.encode_hold, codecs.decode_hold)
