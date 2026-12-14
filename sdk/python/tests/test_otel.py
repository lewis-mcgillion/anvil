import subprocess
import sys
import unittest

from anvil.otel import map_span


class OTelTests(unittest.TestCase):
    def test_nested_spans_preserve_correlation_without_replay_claim(self):
        trace_id = "a" * 32
        parent = map_span({"trace_id": trace_id, "span_id": "1" * 16, "name": "agent"})
        child = map_span({"context": {"trace_id": trace_id, "span_id": "2" * 16},
                          "parent": {"span_id": parent["span_id"]}, "name": "model",
                          "attributes": {"gen_ai.operation.name": "chat", "gen_ai.system": "test"}})
        self.assertEqual(child["trace_id"], parent["trace_id"])
        self.assertEqual(child["parent_span_id"], parent["span_id"])
        self.assertEqual(child["operation"], "chat")
        self.assertEqual(child["system"], "test")
        self.assertFalse(child["replay_safe"])
        self.assertEqual(child["replay_eligibility"], "ineligible")

    def test_malformed_span_ids_fail_closed(self):
        with self.assertRaises(ValueError):
            map_span({"trace_id": "not-a-trace", "span_id": "1" * 16})

    def test_malformed_parent_and_attributes_fail_closed(self):
        span = {"trace_id": "a" * 32, "span_id": "b" * 16}
        for invalid in ({"parent_span_id": "bad"}, {"parent": "not a mapping"},
                        {"attributes": ["not", "a", "mapping"]}, {"attributes": []},
                        {"context": "not a mapping"}):
            with self.assertRaises(ValueError):
                map_span(span | invalid)
        with self.assertRaises(ValueError):
            map_span(None)

    def test_exported_json_ids_with_0x_prefix_and_parent_id(self):
        record = map_span({"name": "model", "parent_id": "0x" + "1" * 16,
                           "context": {"trace_id": "0x" + "a" * 32, "span_id": "0x" + "2" * 16}})
        self.assertEqual((record["trace_id"], record["span_id"], record["parent_span_id"]),
                         ("a" * 32, "2" * 16, "1" * 16))

    def test_all_zero_identities_are_invalid(self):
        for invalid in ({"trace_id": "0" * 32, "span_id": "1" * 16},
                        {"trace_id": "a" * 32, "span_id": "0x" + "0" * 16},
                        {"trace_id": "a" * 32, "span_id": "1" * 16, "parent_span_id": "0" * 16}):
            with self.assertRaises(ValueError):
                map_span(invalid)

    def test_readable_span_shape_with_integer_ids(self):
        class Context:
            def __init__(self, trace_id, span_id):
                self.trace_id, self.span_id = trace_id, span_id

        class Span:
            name = "model"
            attributes = {"gen_ai.system": "test"}
            parent = Context(0xA, 0x1)

            def get_span_context(self):
                return Context(0xA, 0x2)

        record = map_span(Span())
        self.assertEqual(record["trace_id"], "0" * 31 + "a")
        self.assertEqual(record["parent_span_id"], "0" * 15 + "1")
        self.assertEqual(record["system"], "test")
        Span.parent = Context(0xA, 0)
        with self.assertRaises(ValueError):
            map_span(Span())
        with self.assertRaises(ValueError):
            map_span(object())

    def test_mapper_does_not_import_opentelemetry(self):
        probe = "import sys, anvil.otel; print(any(m.startswith('opentelemetry') for m in sys.modules))"
        result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "False")
