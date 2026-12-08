import pytest
from open_webui.utils.middleware import get_reasoning_format, get_reasoning_replay, process_messages_with_output
from open_webui.utils.misc import (
    REASONING_CONTENT_PLACEHOLDER,
    convert_output_to_messages,
    fill_reasoning_content,
    is_reasoning_echo_model,
)


@pytest.mark.parametrize(
    'model_id',
    [
        'deepseek-v4.1-flash',
        'router/deepseek-v4.1-flash',
        'prefix.deepseek-v4-pro',
        'deepseek-reasoner',
        'deepseek-r1:14b',
        'deepseek-ai/DeepSeek-R1-Distill-Qwen-32B',
        'deepseek-ai/DeepSeek-V3.1-Terminus',
        'deepseek/deepseek-chat-v3.1:free',
        'accounts/fireworks/models/deepseek-v3p2',
        'deepseek-v3.2-speciale',
        'deepseek-chat-thinking',
        'r1-1776',
        'reflection-70b',
        'commandcode/some-model',
        'beam-large',
    ],
)
def test_reasoning_echo_models(model_id):
    assert is_reasoning_echo_model(model_id)


@pytest.mark.parametrize(
    'model_id',
    [
        'grok-4-fast-reasoning',
        'gpt-4.1',
        'gpt-4o',
        'o3-mini',
        'command-r-plus',
        'deepseek-chat',
        'deepseek-v3',
        'deepseek-chat-v3-0324',
        'deepseek-coder-v2',
        'qwen3-235b-a22b',
        'gr1nder',
        'beamer',
        '',
        None,
    ],
)
def test_non_reasoning_echo_models(model_id):
    assert not is_reasoning_echo_model(model_id)


def test_workspace_alias_matches_base_model():
    assert is_reasoning_echo_model({'id': 'my-assistant', 'info': {'base_model_id': 'deepseek-v4.1-flash'}})
    assert not is_reasoning_echo_model({'id': 'my-assistant', 'info': {'base_model_id': 'gpt-4o'}})


def test_provider_formats_take_precedence_over_name():
    assert get_reasoning_format({'id': 'deepseek-r1', 'owned_by': 'ollama'}) == 'thinking'
    assert get_reasoning_format({'id': 'deepseek-r1', 'provider': 'openrouter'}) == 'reasoning'
    assert get_reasoning_format({'id': 'deepseek-r1', 'provider': 'vllm'}) == 'reasoning'
    assert get_reasoning_format({'id': 'deepseek-v4.1-flash'}) == 'reasoning_content'
    assert get_reasoning_format({'id': 'gpt-4o'}) is None


REASONING_OUTPUT = [
    {'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'thought'}]},
    {'type': 'message', 'content': [{'type': 'output_text', 'text': 'answer'}]},
]


def test_detection_from_stored_output_of_same_model():
    model = {'id': 'custom-thinker'}
    messages = [
        {'role': 'user', 'content': 'hi'},
        {'role': 'assistant', 'model': 'custom-thinker', 'output': REASONING_OUTPUT},
    ]
    assert get_reasoning_format(model, messages) == 'reasoning_content'
    # Reasoning stored by a different model in the same chat does not count.
    messages[1]['model'] = 'other-model'
    assert get_reasoning_format(model, messages) is None


def test_placeholder_on_every_turn_for_detected_models():
    replay = get_reasoning_replay({'id': 'deepseek-v4.1-flash'})
    assert replay == {'reasoning_format': 'reasoning_content', 'reasoning_placeholder': REASONING_CONTENT_PLACEHOLDER}
    messages = process_messages_with_output(
        [
            {'role': 'user', 'content': 'q1'},
            {'role': 'assistant', 'content': 'plain answer'},
            {'role': 'user', 'content': 'q2'},
            {'role': 'assistant', 'content': '', 'output': REASONING_OUTPUT},
        ],
        **replay,
    )
    assistants = [m for m in messages if m['role'] == 'assistant']
    assert [m['reasoning_content'] for m in assistants] == [REASONING_CONTENT_PLACEHOLDER, 'thought']


def test_plain_llama_cpp_keeps_upstream_tool_call_fill():
    replay = get_reasoning_replay({'id': 'qwen3', 'provider': 'llama.cpp'})
    assert replay['reasoning_placeholder'] is None
    output = [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': 'text only'}]},
    ]
    assert 'reasoning_content' not in convert_output_to_messages(output, raw=True, **replay)[0]
    output = [
        {
            'type': 'function_call',
            'call_id': 'c1',
            'name': 'f',
            'arguments': '{}',
            'status': 'completed',
        },
        {'type': 'function_call_output', 'call_id': 'c1', 'output': [{'type': 'input_text', 'text': 'ok'}]},
    ]
    assert convert_output_to_messages(output, raw=True, **replay)[0]['reasoning_content'] == ''


def test_cached_replay_in_metadata_wins():
    metadata = {'reasoning_replay': {'reasoning_format': 'reasoning_content', 'reasoning_placeholder': '...'}}
    assert get_reasoning_replay({'id': 'gpt-4o'}, metadata)['reasoning_format'] == 'reasoning_content'


def test_fill_reasoning_content_replaces_missing_and_empty():
    messages = [
        {'role': 'user', 'content': 'q'},
        {'role': 'assistant', 'content': 'a'},
        {'role': 'assistant', 'content': None, 'reasoning_content': ''},
        {'role': 'assistant', 'content': 'b', 'reasoning_content': 'real'},
    ]
    fill_reasoning_content(messages)
    assert 'reasoning_content' not in messages[0]
    assert [m['reasoning_content'] for m in messages[1:]] == ['...', '...', 'real']
    assert fill_reasoning_content(None) is None
