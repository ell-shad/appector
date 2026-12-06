"""Owned state for staged removal marks."""


class MarkedKeys(set):
    """Set-compatible mark state with small mutation helpers."""

    def mark(self, key):
        if not key or key in self:
            return False
        self.add(key)
        return True

    def unmark(self, key):
        if not key or key not in self:
            return False
        self.remove(key)
        return True

    def mark_many(self, keys):
        added = set()
        for key in keys:
            if self.mark(key):
                added.add(key)
        return added

    def unmark_many(self, keys):
        removed = set()
        for key in keys:
            if self.unmark(key):
                removed.add(key)
        return removed
