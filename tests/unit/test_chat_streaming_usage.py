"""Token counts that a streamed chat is billed with."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.api.v1.chat.chat_streaming import StreamingUsageAccumulator

PROVIDER = {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}
CONSUMER = {"prompt_tokens": 11, "completion_tokens": 22, "total_tokens": 33}


def _event(**fields):
    return f"data: {json.dumps(fields)}\n\n".encode()


# A session through a NEAR relay has no provider count: its provider cannot read
# the answer. The gateway's own node counts it instead, and the provider's count
# wins whenever both are sent.
@pytest.mark.parametrize(
    "chunks, billed",
    [
        ([_event(usage_from_provider=PROVIDER)], (10, 20)),
        ([_event(usage_from_consumer=CONSUMER)], (11, 22)),
        ([_event(usage_from_provider=PROVIDER, usage_from_consumer=CONSUMER)], (10, 20)),
        ([_event(usage_from_consumer=CONSUMER), _event(usage_from_provider=PROVIDER)], (10, 20)),
        ([_event(usage_from_provider=PROVIDER), _event(usage_from_consumer=CONSUMER)], (10, 20)),
        ([_event(choices=[{"delta": {"content": "hi"}}])], None),
    ],
)
def test_stream_is_billed_by_a_node_count(chunks, billed):
    accumulator = StreamingUsageAccumulator()
    for chunk in chunks:
        accumulator.note_usage_chunk(chunk)
    got = (accumulator.tokens_input, accumulator.tokens_output) if accumulator.provider_usage_seen else None
    assert got == billed
