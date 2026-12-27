import json

import httpx
import pytest

from lumin.llm import LLM, Answer, LLMUnavailable, UnusableAnswer, parse_duration


class Colour(Answer):
    name: str


def reply(content='{"name": "blue"}', **headers) -> httpx.Response:
    body = {
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }
    return httpx.Response(200, json=body, headers=headers)


def make(*responses, max_calls=10) -> tuple[LLM, list[httpx.Request], list[float]]:
    """An AI client that gets these responses, plus records of its requests and waits."""
    queue, requests, waits = list(responses), [], []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        result = queue.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    client = httpx.Client(transport=httpx.MockTransport(answer))
    llm = LLM("key", "a-model", max_calls=max_calls, client=client, sleep=waits.append)
    return llm, requests, waits


def ask(llm: LLM) -> Colour:
    return llm.ask("test", "Pick a colour.", "sky", Colour, 100)


def test_answers_are_typed_and_counted():
    llm, requests, _ = make(reply())
    assert ask(llm) == Colour(name="blue")
    assert (llm.used[0].purpose, llm.used[0].input, llm.used[0].output) == ("test", 100, 20)
    assert llm.calls_left == 9

    sent = json.loads(requests[0].content)
    schema = sent["response_format"]["json_schema"]
    assert schema["strict"] is True
    assert schema["schema"]["additionalProperties"] is False
    assert sent["max_completion_tokens"] == 100


def test_waits_as_long_as_groq_asks():
    llm, _, waits = make(httpx.Response(429, headers={"retry-after": "12"}), reply())
    assert ask(llm).name == "blue"
    assert waits == [13]


def test_a_long_limit_stops_at_once():
    llm, requests, waits = make(httpx.Response(429, headers={"retry-after": "3600"}))
    with pytest.raises(LLMUnavailable, match="limit resets"):
        ask(llm)
    assert len(requests) == 1
    assert waits == []


@pytest.mark.parametrize(
    "problem",
    [
        httpx.ConnectError("down"),
        httpx.Response(503),
        httpx.Response(400, json={"error": {"code": "json_validate_failed"}}),
        reply("not json"),
        reply('{"name": 5}'),
        reply('{"name": "blue", "extra": 1}'),
    ],
)
def test_passing_problems_are_tried_again(problem):
    llm, requests, _ = make(problem, reply())
    assert ask(llm).name == "blue"
    assert len(requests) == 2


def test_repeated_bad_answers_only_fail_this_request():
    llm, requests, _ = make(reply("not json"), reply("not json"), reply())
    with pytest.raises(UnusableAnswer):
        ask(llm)
    assert len(requests) == 2
    assert ask(llm).name == "blue"


@pytest.mark.parametrize("status", [401, 403, 404, 413])
def test_lasting_problems_are_not_tried_again(status):
    llm, requests, _ = make(httpx.Response(status, json={"error": {"code": "nope"}}))
    with pytest.raises(LLMUnavailable, match=f"HTTP {status}: nope"):
        ask(llm)
    assert len(requests) == 1


def test_the_call_limit_includes_retries():
    llm, requests, _ = make(httpx.Response(503), httpx.Response(503), max_calls=2)
    with pytest.raises(LLMUnavailable, match="call limit"):
        ask(llm)
    assert len(requests) == 2


def limits(left: int) -> dict[str, str]:
    return {
        "x-ratelimit-limit-tokens": "8000",
        "x-ratelimit-remaining-tokens": str(left),
        "x-ratelimit-reset-tokens": "1m0s",
    }


def test_waits_only_until_enough_of_the_allowance_is_back():
    # 100 tokens are needed for the answer, plus a few for the question.
    llm, _, waits = make(reply(**limits(0)), reply(**limits(7000)), reply())
    ask(llm)
    ask(llm)
    ask(llm)
    assert len(waits) == 1
    assert 0 < waits[0] < 5


@pytest.mark.parametrize(
    ("text", "seconds"), [("7.66s", 7.66), ("2m59.5s", 179.5), ("120ms", 0.12), ("1h2m", 3720)]
)
def test_groq_durations(text, seconds):
    assert parse_duration(text) == pytest.approx(seconds)
