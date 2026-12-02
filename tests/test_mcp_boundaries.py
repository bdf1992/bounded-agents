"""Regression evidence for MCP error and persisted-note redaction."""
from __future__ import annotations

import io
import json
import unittest

from bounded_agents.mcp_server import MCPServer
from bounded_agents.tools import Systems


class MCPOutputBoundaries(unittest.TestCase):
    def setUp(self):
        self.systems = Systems.load()
        self.systems.tickets["T-NOTE"] = {
            "id": "T-NOTE", "customer_id": "C-1001", "subject": "Access help",
            "body": "The keypad says invalid.", "priority": "normal", "status": "open", "notes": [],
        }
        self.server = MCPServer(systems=self.systems)

    def add_note(self, note: str):
        # Exercise the actual JSON-RPC transport and its shared tool boundary.
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "ticket_add_note", "arguments": {"ticket_id": "T-NOTE", "note": note}}}
        output = io.StringIO()
        self.server.serve(io.StringIO(json.dumps(request) + "\n"), output)
        return json.loads(output.getvalue())

    def test_direct_mcp_note_redacts_before_storage(self):
        note = "Contact reviewer@example.com or 630-555-0142; gate code is\n48213; card 4242 4242 4242 4242. Unit B-114."
        response = self.add_note(note)

        self.assertFalse(response["result"]["isError"])
        self.assertEqual(self.systems.tickets["T-NOTE"]["notes"], [
            "Contact [EMAIL] or [PHONE]; [GATE_CODE]; card [CARD]. Unit B-114.",
        ])
        persisted_and_returned = json.dumps({"notes": self.systems.tickets["T-NOTE"]["notes"], "response": response})
        for canary in ("reviewer@example.com", "630-555-0142", "48213", "4242 4242 4242 4242"):
            self.assertNotIn(canary, persisted_and_returned)
        self.assertEqual(json.loads(response["result"]["content"][0]["text"]), {"ok": True, "notes": 1})

    def test_already_redacted_note_is_preserved(self):
        note = "Unit B-114: [EMAIL] reports [GATE_CODE] is invalid; follow up tomorrow."
        self.assertFalse(self.add_note(note)["result"]["isError"])
        self.assertEqual(self.systems.tickets["T-NOTE"]["notes"], [note])

    def test_unknown_method_does_not_echo_request_text(self):
        response = self.server.handle({"jsonrpc": "2.0", "id": 4, "method": "reviewer@example.com"})
        self.assertEqual(response, {"jsonrpc": "2.0", "id": 4,
                                    "error": {"code": -32601, "message": "method not found"}})

    def test_malformed_method_is_generic_and_transport_keeps_serving(self):
        requests = [
            {"jsonrpc": "2.0", "id": 5, "method": ["reviewer@example.com"]},
            {"jsonrpc": "2.0", "id": 6, "method": "ping"},
        ]
        output = io.StringIO()
        self.server.serve(io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n"), output)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(responses[0]["error"], {"code": -32600, "message": "invalid request"})
        self.assertNotIn("reviewer@example.com", output.getvalue())
        self.assertEqual(responses[1], {"jsonrpc": "2.0", "id": 6, "result": {}})


if __name__ == "__main__":
    unittest.main()
