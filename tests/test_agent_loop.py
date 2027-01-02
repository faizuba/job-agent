"""
Tests for the agent loop in agent.py. No AI, no internet, no API key.

run_agent() normally talks to the real API through anthropic.Anthropic(). Here that
is swapped for FakeClient, which hands back replies we wrote in advance (a "script")
and remembers every request the loop sent. So we can check exactly what the loop
does with each kind of reply, for free and in milliseconds.

The `anthropic` package doesn't even need to be installed: if it's missing, a tiny
stand-in module is put in its place before agent.py is imported.
"""

import json
import os
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import anthropic  # noqa: F401  (only checking that it's there)
except ImportError:
    sys.modules["anthropic"] = types.ModuleType("anthropic")

import agent
from run_log import RunLog


# ---- fake API replies ---------------------------------------------------------
def usage(inp=100, out=10):
    return NS(input_tokens=inp, output_tokens=out,
              cache_creation_input_tokens=0, cache_read_input_tokens=0)


def text(s):
    return NS(type="text", text=s)


def tool(id, name, **input):
    return NS(type="tool_use", id=id, name=name, input=input)


def reply(*content, stop_reason=None):
    """One API response. It asks for tools if it has any tool_use blocks."""
    if stop_reason is None:
        stop_reason = "tool_use" if any(b.type == "tool_use" for b in content) else "end_turn"
    return NS(stop_reason=stop_reason, usage=usage(), content=list(content))


class FakeClient:
    """Stands in for anthropic.Anthropic(): returns scripted replies and records requests.

    Once the script runs out it keeps returning `then` (used by the guardrail test)."""

    def __init__(self, replies, then=None):
        self.replies = list(replies)
        self.then = then
        self.requests = []
        self.messages = self          # so the loop's client.messages.create(...) lands here

    def create(self, **request):
        # The loop keeps appending to the same messages list, so save a copy of it as it was.
        self.requests.append({**request, "messages": list(request["messages"])})
        if self.replies:
            return self.replies.pop(0)
        if self.then is None:
            raise AssertionError("the loop asked for more replies than the test scripted")
        return self.then


class AgentLoopTestCase(unittest.TestCase):
    def run_loop(self, client, tool_fn=lambda name, args, ctx: {"ok": name}, **kwargs):
        """Run run_agent with the fake client and a fake tool runner. Returns its final text."""
        self.client = client
        self.tool_calls = []

        def fake_run_tool(name, args, ctx):
            self.tool_calls.append((name, args))
            return tool_fn(name, args, ctx)

        self.ctx = NS(log=["an action"], log_path=None)
        with mock.patch.object(agent.anthropic, "Anthropic", lambda: client, create=True), \
             mock.patch.object(agent, "run_tool", fake_run_tool):
            return agent.run_agent("Do the daily run.", self.ctx, verbose=False, **kwargs)

    def tool_results(self, request_number):
        """The tool_result blocks the loop sent in that request (1 = the first request)."""
        return self.client.requests[request_number - 1]["messages"][-1]["content"]


class ToolRoundTripTests(AgentLoopTestCase):
    def test_runs_the_tool_and_sends_the_result_back_linked_to_its_request(self):
        final = self.run_loop(FakeClient([
            reply(text("Let me look."), tool("t1", "search_emails", query="interview")),
            reply(text("All done: 1 update.")),
        ]))
        self.assertEqual(final, "All done: 1 update.")
        self.assertEqual(self.tool_calls, [("search_emails", {"query": "interview"})])

        second = self.client.requests[1]["messages"]
        self.assertEqual([m["role"] for m in second], ["user", "assistant", "user"])
        self.assertEqual(second[0]["content"], "Do the daily run.")
        [result] = self.tool_results(2)
        self.assertEqual(result["type"], "tool_result")
        self.assertEqual(result["tool_use_id"], "t1")
        self.assertEqual(json.loads(result["content"]), {"ok": "search_emails"})
        self.assertFalse(result["is_error"])

    def test_every_tool_in_one_reply_gets_its_own_result_in_one_message(self):
        self.run_loop(FakeClient([
            reply(tool("a", "read_email", email_id="e1"), tool("b", "read_email", email_id="e2")),
            reply(text("Done.")),
        ]))
        self.assertEqual(len(self.tool_calls), 2)
        self.assertEqual([r["tool_use_id"] for r in self.tool_results(2)], ["a", "b"])

    def test_a_tool_error_goes_back_to_the_model_instead_of_crashing(self):
        def broken(name, args, ctx):
            raise ValueError("no email with id e9")

        final = self.run_loop(FakeClient([
            reply(tool("t1", "read_email", email_id="e9")),
            reply(text("That email doesn't exist, moving on.")),
        ]), tool_fn=broken)
        self.assertEqual(final, "That email doesn't exist, moving on.")
        [result] = self.tool_results(2)
        self.assertTrue(result["is_error"])
        self.assertIn("no email with id e9", json.loads(result["content"]))

    def test_a_plain_text_reply_ends_the_run_at_once(self):
        final = self.run_loop(FakeClient([reply(text("Nothing new today."))]))
        self.assertEqual(final, "Nothing new today.")
        self.assertEqual(len(self.client.requests), 1)
        self.assertEqual(self.tool_calls, [])


class GuardrailTests(AgentLoopTestCase):
    def test_stops_after_max_steps_even_if_the_model_keeps_asking_for_tools(self):
        client = FakeClient([], then=reply(tool("t", "search_emails", query="x")))
        final = self.run_loop(client)
        self.assertEqual(len(client.requests), agent.MAX_STEPS)
        self.assertIn(f"Stopped after {agent.MAX_STEPS} steps", final)


class UnfinishedReplyTests(AgentLoopTestCase):
    """A reply that ends for any reason other than "end_turn" didn't finish the job."""

    def logged_run(self, *replies):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log = RunLog("test-model", "practice", True, "Do the daily run.", runs_dir=tmp.name)
        final = self.run_loop(FakeClient(replies), log=log)
        return final, json.loads(self.ctx.log_path.read_text())

    def test_a_reply_cut_off_at_max_tokens_is_reported_as_stopped_not_done(self):
        # Cut off mid-tool-call: the tool_use block is there, but its input is incomplete.
        final, data = self.logged_run(
            reply(text("Updating Acme to"), tool("t1", "update_application"), stop_reason="max_tokens"))
        self.assertTrue(final.startswith("Stopped in step 1 without finishing"), final)
        self.assertIn("max_tokens", final)
        self.assertIn(f"{agent.MAX_TOKENS:,}", final)
        self.assertIn("Updating Acme to", final, "the cut-off text is kept so you can see where it stopped")
        self.assertEqual(self.tool_calls, [], "a half-written tool call must not run")
        self.assertTrue(data["stopped_early"])
        self.assertEqual(data["final_summary"], final)

    def test_a_cut_off_reply_later_in_the_run_says_which_step(self):
        final, data = self.logged_run(
            reply(tool("t1", "search_emails", query="x")),
            reply(stop_reason="max_tokens"))
        self.assertTrue(final.startswith("Stopped in step 2 without finishing"), final)
        self.assertNotIn("last words", final, "nothing to quote when the reply had no text")
        self.assertEqual(len(data["steps"]), 2)
        self.assertTrue(data["stopped_early"])

    def test_a_refusal_is_reported_as_stopped(self):
        final, data = self.logged_run(reply(stop_reason="refusal"))
        self.assertIn("declined to continue", final)
        self.assertTrue(data["stopped_early"])

    def test_an_unknown_stop_reason_is_named(self):
        final = self.run_loop(FakeClient([reply(text("..."), stop_reason="something_new")]))
        self.assertIn("stop_reason='something_new'", final)

    def test_end_turn_and_stop_sequence_are_a_normal_finish(self):
        for stop_reason in ("end_turn", "stop_sequence"):
            with self.subTest(stop_reason=stop_reason):
                final, data = self.logged_run(reply(text("All done."), stop_reason=stop_reason))
                self.assertEqual(final, "All done.")
                self.assertFalse(data["stopped_early"])


class CachingTests(AgentLoopTestCase):
    def test_caching_on_marks_the_system_prompt_and_the_conversation(self):
        self.run_loop(FakeClient([reply(text("Done."))]))
        request = self.client.requests[0]
        self.assertEqual(request["cache_control"], {"type": "ephemeral"})
        self.assertEqual(request["system"][0]["cache_control"], {"type": "ephemeral"})

    def test_caching_off_sends_a_plain_system_prompt(self):
        self.run_loop(FakeClient([reply(text("Done."))]), cache=False)
        request = self.client.requests[0]
        self.assertNotIn("cache_control", request)
        self.assertIsInstance(request["system"], str)

    def test_every_step_sends_the_same_system_prompt_and_tools(self):
        # Caching only works if the start of every request is identical.
        self.run_loop(FakeClient([reply(tool("t1", "search_emails", query="x")), reply(text("Done."))]))
        first, second = self.client.requests
        self.assertEqual(first["system"], second["system"])
        self.assertEqual(first["tools"], second["tools"])
        self.assertEqual(first["model"], agent.MODEL)


class RunLogTests(AgentLoopTestCase):
    def test_a_finished_run_is_logged_with_every_step(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log = RunLog("test-model", "practice", True, "Do the daily run.", runs_dir=tmp.name)
        self.run_loop(FakeClient([reply(tool("t1", "search_emails", query="x")), reply(text("Done."))]), log=log)

        data = json.loads(self.ctx.log_path.read_text())
        self.assertEqual([s["step"] for s in data["steps"]], [1, 2])
        self.assertEqual(data["steps"][0]["tool_calls"][0]["name"], "search_emails")
        self.assertEqual(data["final_summary"], "Done.")
        self.assertEqual(data["actions"], ["an action"])
        self.assertFalse(data["stopped_early"])


if __name__ == "__main__":
    unittest.main()
