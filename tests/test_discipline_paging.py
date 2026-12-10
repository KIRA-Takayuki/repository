import datetime as dt
import os
import unittest
from unittest.mock import patch

from scripts import discipline_discovery as discovery

DAY = dt.date(2026, 12, 9)
LAST = DAY + dt.timedelta(days=1)


def response(count, ids, cursor=None):
    return {"meta": {"count": count, "next_cursor": cursor},
            "results": [{"id": f"https://openalex.org/W{i}"} for i in ids]}


class PagingTest(unittest.TestCase):
    def run_scan(self, responses, end=DAY, key=""):
        diag = []
        with patch.dict(os.environ, {"OPENALEX_API_KEY": key}), \
             patch.object(discovery.time, "sleep"), \
             patch.object(discovery, "request_json", side_effect=responses) as request:
            rows = [w["id"] for batch in discovery.openalex_pages("3308", "Law", diag, DAY, end) for w in batch]
        return rows, diag, request.call_args_list

    def test_stable_sort_and_exact_basic_count(self):
        ids, diag, calls = self.run_scan([response(101, range(100)), response(101, [100])])
        self.assertEqual(len(ids), 101)
        self.assertTrue(diag[0]["complete"])
        self.assertEqual([c.args[1]["page"] for c in calls], [1, 2])
        self.assertTrue(all(c.args[1]["sort"] == "openalex:asc" for c in calls))

    def test_repeated_id_splits_without_releasing_partial_rows(self):
        ids, diag, calls = self.run_scan([
            response(101, range(100)), response(101, [99]),
            response(1, [300]), response(1, [301]),
        ], LAST)
        self.assertEqual(ids, ["https://openalex.org/W300", "https://openalex.org/W301"])
        self.assertFalse(diag[0]["complete"])
        self.assertEqual([v["expected"] for v in diag[1:]], [1, 1])
        self.assertEqual([v["from"] for v in diag[1:]], [str(DAY), str(LAST)])

    def test_single_day_retries_if_count_changes(self):
        ids, diag, _ = self.run_scan([
            response(101, range(100)), response(102, [100, 101]), response(1, [250]),
        ])
        self.assertEqual(ids, ["https://openalex.org/W250"])
        self.assertIn("count changed", diag[0]["error"])
        self.assertTrue(diag[-1]["complete"])

    def test_never_passes_persistent_single_day_shortfall(self):
        with self.assertRaises(discovery.OpenAlexScanMismatch):
            self.run_scan([response(3, [1, 2])] * 12)

    def test_single_day_splits_into_disjoint_doi_buckets(self):
        ids, diag, calls = self.run_scan([
            response(3, [1, 2]), response(4, [1, 2]), response(3, [1, 2]),
            response(2, [3, 4]), response(1, [2]),
        ])
        self.assertEqual(ids, ["https://openalex.org/W3", "https://openalex.org/W4", "https://openalex.org/W2"])
        self.assertEqual(diag[2]["split"], "has_doi")
        self.assertTrue(calls[3].args[1]["filter"].endswith("has_doi:true"))
        self.assertTrue(calls[4].args[1]["filter"].endswith("has_doi:false"))

    def test_optional_key_uses_cursor_and_finishes_on_empty_page(self):
        ids, diag, calls = self.run_scan([response(2, [1, 2], "after"), response(2, [])], key="mock-key")
        self.assertEqual(len(ids), 2)
        self.assertTrue(diag[0]["complete"])
        self.assertEqual([c.args[1]["cursor"] for c in calls], ["*", "after"])

    def test_split_at_basic_limit(self):
        ids, diag, _ = self.run_scan([response(10001, []), response(0, []), response(0, [])], LAST)
        self.assertEqual(ids, [])
        self.assertEqual(diag[0]["split"], "basic paging limit")
        self.assertTrue(all(v["complete"] for v in diag[1:]))
