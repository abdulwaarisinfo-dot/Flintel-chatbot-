"""In-memory stand-ins for a pymongo collection, used by the guest-report tests (no database, no network).
Supports exactly what guest_report / funnel / report_job use: unique indexes, equality and $lt/$lte/$gt/$gte/$in/$ne filters,
$set (with dotted paths) and $inc updates, find_one with sort, count_documents."""
import copy
from pymongo.errors import DuplicateKeyError


def _get(doc, key):
    return doc.get(key)


def _match(doc, flt):
    for k, v in flt.items():
        val = _get(doc, k)
        if isinstance(v, dict) and v and all(str(x).startswith("$") for x in v):
            for op, arg in v.items():
                if op == "$lt" and not (val is not None and val < arg): return False
                if op == "$lte" and not (val is not None and val <= arg): return False
                if op == "$gt" and not (val is not None and val > arg): return False
                if op == "$gte" and not (val is not None and val >= arg): return False
                if op == "$in" and val not in arg: return False
                if op == "$ne" and val == arg: return False
        elif val != v:
            return False
    return True


class _Result:
    def __init__(self, n): self.matched_count = n


class FakeCollection:
    def __init__(self, fail_index=False):
        self.docs, self.indexes, self.unique, self.fail_index = [], [], [], fail_index

    def create_index(self, spec, unique=False, expireAfterSeconds=None, **kw):
        if self.fail_index:
            raise RuntimeError("index build failed")
        keys = [spec] if isinstance(spec, str) else [k for k, _ in spec]
        self.indexes.append({"keys": keys, "unique": unique, "ttl": expireAfterSeconds})
        if unique:
            self.unique.append(keys)

    def _dup(self, doc):
        for keys in self.unique:
            for other in self.docs:
                if all(other.get(k) == doc.get(k) for k in keys):
                    return True
        return False

    def insert_one(self, doc):
        doc = copy.deepcopy(doc)
        if self._dup(doc):
            raise DuplicateKeyError("duplicate")
        doc.setdefault("_id", len(self.docs) + 1)
        self.docs.append(doc)

    def find_one(self, flt=None, projection=None, sort=None):
        hits = [d for d in self.docs if _match(d, flt or {})]
        if sort:
            for field, direction in reversed(sort):
                hits.sort(key=lambda d: (d.get(field) is None, d.get(field)), reverse=direction < 0)
        return copy.deepcopy(hits[0]) if hits else None

    def count_documents(self, flt):
        return sum(1 for d in self.docs if _match(d, flt))

    @staticmethod
    def _apply(doc, upd):
        for k, v in (upd.get("$set") or {}).items():
            if "." in k:
                head, tail = k.split(".", 1)
                doc.setdefault(head, {})[tail] = copy.deepcopy(v)
            else:
                doc[k] = copy.deepcopy(v)
        for k, v in (upd.get("$inc") or {}).items():
            doc[k] = doc.get(k, 0) + v

    def find_one_and_update(self, flt, upd, **kw):
        for d in self.docs:
            if _match(d, flt):
                before = copy.deepcopy(d)
                self._apply(d, upd)
                return before
        return None

    def update_one(self, flt, upd, **kw):
        for d in self.docs:
            if _match(d, flt):
                self._apply(d, upd)
                return _Result(1)
        return _Result(0)
