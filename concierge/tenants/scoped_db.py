"""One client's view of the database.

Every bot gets a ScopedDB instead of the real database. It behaves the same, but:
  - every row it writes is stamped with that client's tenant_id
  - every query, update and delete it runs is limited to that client's rows

So the rest of the code (digest, alerts, drafts, sender, ...) cannot read or change
another client's data even by mistake: the separation is enforced here, in one place,
not remembered in each query. Only code that manages the clients themselves
(tenants/registry.py, startup, scripts/tenants.py) uses the real database.

Only the collection methods the app uses are offered. Anything else raises
AttributeError on purpose, so a new kind of query has to be added here (with its
tenant filter) before it can be used.
"""

TENANT_FIELD = "tenant_id"


class ScopedCollection:
    def __init__(self, collection, tenant_id) -> None:
        self._c = collection
        self._tenant_id = tenant_id

    def _f(self, query: dict | None) -> dict:
        return {**(query or {}), TENANT_FIELD: self._tenant_id}

    # ---- reads ----
    def find(self, query: dict | None = None, *args, **kwargs):
        return self._c.find(self._f(query), *args, **kwargs)

    async def find_one(self, query: dict | None = None, *args, **kwargs):
        return await self._c.find_one(self._f(query), *args, **kwargs)

    async def count_documents(self, query: dict | None = None, **kwargs):
        return await self._c.count_documents(self._f(query), **kwargs)

    # ---- writes ----
    async def insert_one(self, doc: dict, **kwargs):
        doc[TENANT_FIELD] = self._tenant_id
        return await self._c.insert_one(doc, **kwargs)

    async def insert_many(self, docs: list[dict], **kwargs):
        for doc in docs:
            doc[TENANT_FIELD] = self._tenant_id
        return await self._c.insert_many(docs, **kwargs)

    async def update_one(self, query: dict, update: dict, **kwargs):
        # with upsert=True the new row takes tenant_id from the filter
        return await self._c.update_one(self._f(query), update, **kwargs)

    async def update_many(self, query: dict, update: dict, **kwargs):
        return await self._c.update_many(self._f(query), update, **kwargs)

    async def find_one_and_update(self, query: dict, update: dict, **kwargs):
        return await self._c.find_one_and_update(self._f(query), update, **kwargs)

    async def delete_many(self, query: dict | None = None, **kwargs):
        return await self._c.delete_many(self._f(query), **kwargs)

    # ---- no row data involved ----
    async def index_information(self):
        return await self._c.index_information()


class ScopedDB:
    def __init__(self, db, tenant_id) -> None:
        self.raw = db  # the real database: only for code that manages tenants
        self.tenant_id = tenant_id

    def __getitem__(self, name: str) -> ScopedCollection:
        return ScopedCollection(self.raw[name], self.tenant_id)

    async def command(self, *args, **kwargs):  # /health ping
        return await self.raw.command(*args, **kwargs)

    async def list_collection_names(self):
        return await self.raw.list_collection_names()
