"""Run the actual shared Redis Lua script in an initialized Frappe test site."""
from __future__ import annotations

import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

import frappe
from redis.exceptions import ResponseError

from aos.api.shared.rate_limit import _WINDOW_SCRIPT, cache_incr


class TestMapsRedisCounter(unittest.TestCase):
    def setUp(self):
        if not getattr(frappe.local, "site", None):
            self.skipTest("Requires an initialized Frappe test site and Redis")
        self.cache = frappe.cache()
        self.name = "aos:maps:rl:test:" + uuid.uuid4().hex
        self.key = self.cache.make_key(self.name)
        self.addCleanup(self.cache.eval, "return redis.call('DEL', KEYS[1])", 1, self.key)

    def ttl(self):
        return self.cache.eval("return redis.call('PTTL', KEYS[1])", 1, self.key)

    def test_counter_is_site_scoped_and_expiry_is_not_extended(self):
        self.assertEqual(cache_incr(self.name, 60), 1)
        self.assertGreater(self.ttl(), 0)
        self.cache.eval("return redis.call('PEXPIRE', KEYS[1], 30000)", 1, self.key)
        self.assertEqual(cache_incr(self.name, 60), 2)
        self.assertGreater(self.ttl(), 0)
        self.assertLessEqual(self.ttl(), 30000)
        self.cache.eval("return redis.call('PEXPIREAT', KEYS[1], 1)", 1, self.key)
        self.assertEqual(cache_incr(self.name, 60), 1)
        self.assertGreater(self.ttl(), 0)

    def test_orphaned_counter_repairs_expiry_without_reset(self):
        self.cache.eval("return redis.call('SET', KEYS[1], 90)", 1, self.key)
        self.assertEqual(self.ttl(), -1)
        self.assertEqual(cache_incr(self.name, 60), 91)
        self.assertGreater(self.ttl(), 0)
        self.assertLessEqual(self.ttl(), 60000)

    def test_negative_counter_fails_closed_and_gets_expiry(self):
        self.cache.eval("return redis.call('SET', KEYS[1], -10)", 1, self.key)
        with self.assertRaises(ResponseError):
            cache_incr(self.name, 60)
        self.assertGreater(self.ttl(), 0)

    def test_parallel_workers_receive_unique_counts(self):
        # Resolve the site-scoped key on the request thread. Worker threads
        # use the same Redis client, without relying on Frappe local context.
        def increment(_):
            return self.cache.eval(_WINDOW_SCRIPT, 1, self.key, 60)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(increment, range(40)))
        self.assertEqual(sorted(results), list(range(1, 41)))
        self.assertGreater(self.ttl(), 0)
        self.assertLessEqual(self.ttl(), 60000)
