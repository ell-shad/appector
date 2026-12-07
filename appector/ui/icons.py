"""A small LRU cache for decoded icon pixbufs.

Row rebinding decoded an icon file from disk every time the list was rebuilt,
so scrolling or re-marking re-read the same PNGs. This keeps the decoded
pixbufs keyed by (path, size); the loader is injected so the cache can be
tested without GTK. Theme icon names are not cached here — GTK already caches
its icon theme lookups, and caching those would fight its theme-change
invalidation.
"""

from collections import OrderedDict


class IconPixbufCache:
    """Decoded pixbufs, most recently used last, bounded in size."""

    def __init__(self, load, max_entries=128):
        self._load = load
        self._max_entries = max(1, int(max_entries))
        self._entries = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, path, pixel_size):
        """Return the decoded icon, or None when the file cannot be loaded.

        A failed load is not cached, so a fixed or replaced file is picked up
        on the next bind instead of staying a blank icon for the session.
        """

        key = (str(path), int(pixel_size))

        if key in self._entries:
            self.hits += 1
            self._entries.move_to_end(key)
            return self._entries[key]

        self.misses += 1

        try:
            value = self._load(key[0], key[1])
        except Exception:
            return None

        if value is None:
            return None

        self._entries[key] = value
        self._entries.move_to_end(key)

        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

        return value

    def clear(self):
        self._entries.clear()

    def __len__(self):
        return len(self._entries)
