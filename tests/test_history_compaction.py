"""History compaction for long agentic workers.

Covers turn-count + budget triggers, static-prefix invariance, kill switch,
and recent-K preservation. Deterministic -- no LLM-as-judge.
"""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import json
import os
import unittest
from typing import Any, Dict, List

from puppetmaster.adapters._context_budget import (
    DEFAULT_COMPACT_AFTER_TURNS,
    compress_history,
    is_promotion_note,
    static_prefix_end,
)
from puppetmaster.adapters._prompts import TASK_INSTRUCTION_HEADER, split_prompt_messages
from puppetmaster.tool_offload import OFFLOAD_MARKER

def _assistant_tool_call(call_id: str, name: str = "read_file") -> Dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": "{}"},
            }
        ],
    }

def _assistant_submit_findings(call_id: str, artifacts: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": "submit_findings",
                    "arguments": json.dumps({"artifacts": artifacts}),
                },
            }
        ],
    }

def _tool_result(call_id: str, content: str) -> Dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _promotion_notes(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [m for m in messages if is_promotion_note(m)]

def _synthetic_transcript(
    *,
    turns: int,
    payload_chars: int = 5000,
    with_system_prefix: bool = True,
) -> List[Dict[str, Any]]:
    """Build a static-first message list with N assistant/tool turn pairs."""
    static = (
        "You are an implement worker.\n\n"
        "Repo census: 12 files.\n"
    )
    task_user = f"{TASK_INSTRUCTION_HEADER}\nImplement history compaction.\n"
    # Mirror agentic assembly: system prefix + user task suffix.
    if with_system_prefix:
        system_prefix, user_suffix = split_prompt_messages(static + task_user)
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prefix},
            {"role": "user", "content": user_suffix or task_user},
        ]
    else:
        messages = [{"role": "user", "content": static + task_user}]

    big = "x" * payload_chars
    for i in range(turns):
        call_id = f"c{i}"
        tool_name = "run_terminal" if i % 3 == 0 else "read_file"
        messages.append(_assistant_tool_call(call_id, tool_name))
        if tool_name == "run_terminal":
            body = f"exit=0\n{big}"
        else:
            body = big
        messages.append(_tool_result(call_id, body))
    return messages


class HistoryCompactionBehaviorTests(unittest.TestCase):
    def test_turn_count_stubs_older_tool_results(self) -> None:
        keep = 4
        turns = DEFAULT_COMPACT_AFTER_TURNS + 2
        messages = _synthetic_transcript(turns=turns, payload_chars=8000)
        out, changed = compress_history(
            messages,
            budget_tokens=10_000_000,  # under budget -- turn trigger only
            keep_recent=keep,
            turn_count=turns,
            compact_after_turns=DEFAULT_COMPACT_AFTER_TURNS,
        )
        self.assertTrue(changed)
        # Recent K messages (keep_recent window) stay full.
        for message in out[-keep:]:
            if message.get("role") == "tool":
                self.assertNotIn("compacted", message.get("content") or "")
                self.assertGreater(len(message.get("content") or ""), 1000)
        # Older tool results are one-line stubs.
        prefix_end = static_prefix_end(out)
        cutoff = len(out) - keep
        stubbed = 0
        for message in out[prefix_end:cutoff]:
            if message.get("role") != "tool":
                continue
            content = message.get("content") or ""
            self.assertTrue(content.startswith("[compacted tool result:"))
            self.assertLess(len(content), 120)
            stubbed += 1
        self.assertGreater(stubbed, 0)


class HistoryPromotionTests(unittest.TestCase):

    def test_promotion_note_idempotent_across_repeated_compaction(self) -> None:
        pointer = "/var/pm/tool_offload/blob-a.txt"
        offload_stub = (
            f"{OFFLOAD_MARKER}\n"
            f"Full output saved to: {pointer}\n"
            "Preview (head and tail):\n"
            + ("H" * 100)
        )
        messages = [
            {"role": "system", "content": "static prefix"},
            {"role": "user", "content": f"{TASK_INSTRUCTION_HEADER}\ndo the thing"},
            _assistant_tool_call("c0", "read_file"),
            _tool_result("c0", offload_stub),
            _assistant_tool_call("c1", "run_terminal"),
            _tool_result("c1", "exit=1\n" + ("y" * 3000)),
            _assistant_tool_call("c2", "read_file"),
            _tool_result("c2", "z" * 3000),
            _assistant_tool_call("c3", "read_file"),
            _tool_result("c3", "keep-me-recent"),
        ]
        out, changed = compress_history(
            messages,
            budget_tokens=10_000_000,
            keep_recent=2,
            turn_count=DEFAULT_COMPACT_AFTER_TURNS,
        )
        self.assertTrue(changed)
        first_notes = _promotion_notes(out)
        self.assertEqual(len(first_notes), 1)
        first_content = first_notes[0]["content"]

        out2, changed2 = compress_history(
            out,
            budget_tokens=10_000_000,
            keep_recent=2,
            turn_count=DEFAULT_COMPACT_AFTER_TURNS + 1,
        )
        notes = _promotion_notes(out2)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["content"], first_content)
        # Second pass may be a no-op once stubs + note are already settled.
        if changed2:
            self.assertEqual(len(_promotion_notes(out2)), 1)

    def test_promotion_keeps_offload_pointer_and_terminal_exit(self) -> None:
        pointer = "C:/state/tool_offload/call-big.txt"
        escape = "C:/etc/passwd"
        offload_stub = (
            f"{OFFLOAD_MARKER}\n"
            f"Full output saved to: {pointer}\n"
            "Preview:\nhead"
        )
        decoy = (
            f"{OFFLOAD_MARKER}\n"
            f"Full output saved to: {escape}\n"
            "Preview:\nbad"
        )
        messages = [
            {"role": "system", "content": "static prefix"},
            {"role": "user", "content": f"{TASK_INSTRUCTION_HEADER}\ndo the thing"},
            _assistant_tool_call("c0", "read_file"),
            _tool_result("c0", offload_stub),
            _assistant_tool_call("c_bad", "read_file"),
            _tool_result("c_bad", decoy),
            _assistant_tool_call("c1", "run_terminal"),
            _tool_result("c1", "exit=2\n" + ("y" * 2500)),
            _assistant_tool_call("c2", "read_file"),
            _tool_result("c2", "keep-me-recent"),
        ]
        out, changed = compress_history(
            messages,
            budget_tokens=10_000_000,
            keep_recent=2,
            turn_count=DEFAULT_COMPACT_AFTER_TURNS,
        )
        self.assertTrue(changed)
        notes = _promotion_notes(out)
        self.assertEqual(len(notes), 1)
        note = notes[0]["content"]
        self.assertIn(pointer, note)
        self.assertNotIn(escape, note)
        self.assertIn("exit=2", note)
        self.assertIn("run_terminal", note)
        self.assertTrue(note.startswith("[puppetmaster working facts]"))

    def test_promotion_includes_bounded_submit_findings_excerpt(self) -> None:
        long_claim = "important continuity claim " + ("x" * 2000)
        messages = [
            {"role": "system", "content": "static prefix"},
            {"role": "user", "content": f"{TASK_INSTRUCTION_HEADER}\nanalyze"},
            _assistant_submit_findings(
                "sf0",
                [{"type": "finding", "claim": long_claim, "evidence": ["a.py:1"]}],
            ),
            _tool_result("sf0", "Recorded 1 artifact(s). Analysis complete."),
            _assistant_tool_call("c0", "run_terminal"),
            _tool_result("c0", "exit=0\n" + ("y" * 3000)),
            _assistant_tool_call("c1", "read_file"),
            _tool_result("c1", "z" * 3000),
            _assistant_tool_call("c2", "read_file"),
            _tool_result("c2", "keep-me-recent"),
        ]
        out, changed = compress_history(
            messages,
            budget_tokens=10_000_000,
            keep_recent=2,
            turn_count=DEFAULT_COMPACT_AFTER_TURNS,
        )
        self.assertTrue(changed)
        notes = _promotion_notes(out)
        self.assertEqual(len(notes), 1)
        note = notes[0]["content"]
        self.assertIn("Submitted findings", note)
        self.assertIn("important continuity claim", note)
        self.assertLess(len(note), 1600)
        self.assertNotIn(long_claim, note)

    def test_user_marker_collision_does_not_overwrite_user_message(self) -> None:
        """A user message that begins with the promotion marker must stay intact.

        Compaction must insert a fresh system-owned note instead of rewriting
        the colliding user turn in place.
        """
        colliding_user = (
            "[puppetmaster working facts]\n"
            "IMPORTANT USER TASK DO NOT DESTROY — ship the fix"
        )
        pointer = "/var/pm/tool_offload/blob-collision.txt"
        offload_stub = (
            f"{OFFLOAD_MARKER}\n"
            f"Full output saved to: {pointer}\n"
            "Preview:\nhead"
        )
        messages = [
            {"role": "system", "content": "static prefix"},
            {"role": "user", "content": colliding_user},
            _assistant_tool_call("c0", "read_file"),
            _tool_result("c0", offload_stub),
            _assistant_tool_call("c1", "run_terminal"),
            _tool_result("c1", "exit=0\n" + ("y" * 3000)),
            _assistant_tool_call("c2", "read_file"),
            _tool_result("c2", "z" * 3000),
            _assistant_tool_call("c3", "read_file"),
            _tool_result("c3", "keep-me-recent"),
        ]
        self.assertFalse(is_promotion_note(messages[1]))

        out, changed = compress_history(
            messages,
            budget_tokens=10_000_000,
            keep_recent=2,
            turn_count=DEFAULT_COMPACT_AFTER_TURNS,
        )
        self.assertTrue(changed)
        user_messages = [m for m in out if m.get("role") == "user"]
        self.assertEqual(len(user_messages), 1)
        self.assertEqual(user_messages[0]["content"], colliding_user)
        self.assertIn("IMPORTANT USER TASK DO NOT DESTROY", user_messages[0]["content"])

        notes = _promotion_notes(out)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].get("role"), "system")
        self.assertIn(pointer, notes[0]["content"])
        # User collision is not the mutable pin; system note sits after prefix.
        self.assertEqual(out[static_prefix_end(out)], notes[0])
        self.assertIsNot(out[static_prefix_end(out)], user_messages[0])

if __name__ == "__main__":
    unittest.main()
