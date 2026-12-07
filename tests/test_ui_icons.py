"""The icon pixbuf cache, without GTK.

The loader is injected, so these run in the headless unit tier; they pin the
behaviour the window relies on: one decode per (path, size), failures retried,
and a bound on how many decoded icons are kept.
"""

import unittest

from appector.ui.icons import IconPixbufCache


class RecordingLoader:
    def __init__(self, value="pixbuf"):
        self.calls = []
        self.value = value
        self.fail = False

    def __call__(self, path, pixel_size):
        self.calls.append((path, pixel_size))
        if self.fail:
            raise OSError("unreadable")
        return f"{self.value}:{path}:{pixel_size}"


class IconPixbufCacheTests(unittest.TestCase):
    def test_each_path_and_size_is_decoded_once(self):
        loader = RecordingLoader()
        cache = IconPixbufCache(loader)

        first = cache.get("/usr/share/icons/a.png", 16)
        second = cache.get("/usr/share/icons/a.png", 16)

        self.assertEqual(first, second)
        self.assertEqual(len(loader.calls), 1)
        self.assertEqual(cache.hits, 1)
        self.assertEqual(cache.misses, 1)

    def test_a_different_pixel_size_is_a_different_entry(self):
        loader = RecordingLoader()
        cache = IconPixbufCache(loader)

        small = cache.get("/icons/a.png", 16)
        large = cache.get("/icons/a.png", 32)

        self.assertNotEqual(small, large)
        self.assertEqual(len(loader.calls), 2)
        self.assertEqual(len(cache), 2)

    def test_a_failed_load_is_retried_and_not_cached(self):
        loader = RecordingLoader()
        loader.fail = True
        cache = IconPixbufCache(loader)

        self.assertIsNone(cache.get("/icons/missing.png", 16))
        self.assertEqual(len(cache), 0)

        loader.fail = False
        self.assertEqual(
            cache.get("/icons/missing.png", 16),
            "pixbuf:/icons/missing.png:16",
            "a file that becomes readable was never retried",
        )

    def test_a_loader_that_returns_none_is_not_cached(self):
        cache = IconPixbufCache(lambda path, size: None)

        self.assertIsNone(cache.get("/icons/a.png", 16))
        self.assertEqual(len(cache), 0)

    def test_the_cache_is_bounded_and_evicts_the_least_recently_used(self):
        loader = RecordingLoader()
        cache = IconPixbufCache(loader, max_entries=2)

        cache.get("/icons/a.png", 16)
        cache.get("/icons/b.png", 16)
        cache.get("/icons/a.png", 16)  # a is now the most recent
        cache.get("/icons/c.png", 16)  # evicts b

        self.assertEqual(len(cache), 2)

        calls_before = len(loader.calls)
        cache.get("/icons/a.png", 16)
        self.assertEqual(
            len(loader.calls), calls_before, "the recently used entry was evicted"
        )

        cache.get("/icons/b.png", 16)
        self.assertEqual(
            len(loader.calls), calls_before + 1, "the evicted entry was cached"
        )

    def test_a_degenerate_budget_still_stores_one_entry(self):
        loader = RecordingLoader()
        cache = IconPixbufCache(loader, max_entries=0)

        cache.get("/icons/a.png", 16)
        cache.get("/icons/b.png", 16)

        self.assertEqual(len(cache), 1)


if __name__ == "__main__":
    unittest.main()
