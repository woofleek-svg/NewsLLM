import sys
import os
import json
import pytest
from unittest.mock import patch, MagicMock

# Ensure we can import main
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Set up environment for module initialization
os.environ["MINIFLUX_URL"] = "http://miniflux"
os.environ["MINIFLUX_API_KEY"] = "key"
os.environ["OUTPUT_DB_URL"] = "postgres://db"
os.environ["LLM_URL"] = "http://llm"

import main
import requests


def _llm_response(payload=None, status=200, headers=None, text="response body"):
    response = MagicMock()
    response.status_code = status
    response.headers = headers or {}
    response.text = text
    response.json.return_value = payload
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(
            f"HTTP {status}", response=response
        )
    return response


def _valid_llm_body(content=None):
    valid_json = {"summary": "test", "tags": ["a"], "entities": [], "urgency_score": 1}
    return {"choices": [{"message": {"content": content or json.dumps(valid_json)}}]}


class TestCallLLM:
    @pytest.fixture(autouse=True)
    def _start_at_first_endpoint(self):
        with patch.object(main, "get_next_llm_url", side_effect=lambda: main.LLM_URLS[0]):
            yield

    @patch("main.requests.post")
    def test_call_llm_success_litellm(self, mock_post):
        mock_response = MagicMock()
        valid_json = {"summary": "test", "tags": ["a"], "entities": [], "urgency_score": 1}
        mock_response.json.return_value = {
            "choices": [{"message": {"content": json.dumps(valid_json)}}]
        }
        mock_post.return_value = mock_response

        # Test with default litellm backend
        main.LLM_BACKEND = "litellm"
        result_json, raw_text = main.call_llm("Tech", "Title", "Feed", "Content")
        
        assert result_json == valid_json
        assert raw_text == json.dumps(valid_json)
        
        # Verify payload
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        payload = kwargs["json"]
        assert payload["max_tokens"] == 1024
        assert "Content" in payload["messages"][1]["content"]

    @patch("main.requests.post")
    def test_call_llm_backends(self, mock_post):
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "choices": [{"message": {"content": '{"summary": "x"}'}}]
        }
        mock_post.return_value = mock_response

        # llama.cpp
        main.LLM_BACKEND = "llama.cpp"
        main.call_llm("Tech", "Title", "Feed", "Content")
        payload = mock_post.call_args[1]["json"]
        assert payload["chat_template_kwargs"]["enable_thinking"] is False

        mock_post.reset_mock()
        # vllm
        main.LLM_BACKEND = "vllm"
        main.call_llm("Tech", "Title", "Feed", "Content")
        payload = mock_post.call_args[1]["json"]
        assert payload["max_tokens"] == 1024

        mock_post.reset_mock()
        # ollama
        main.LLM_BACKEND = "ollama"
        main.call_llm("Tech", "Title", "Feed", "Content")
        payload = mock_post.call_args[1]["json"]
        assert payload["options"]["num_predict"] == 1024

    @patch("main.requests.post")
    def test_call_llm_strips_thinking(self, mock_post):
        mock_response = MagicMock()
        valid_json = {"summary": "test", "tags": ["a"], "entities": [], "urgency_score": 1}
        raw_output = "<think>some internal thought</think>\n" + json.dumps(valid_json)
        mock_response.json.return_value = {
            "choices": [{"message": {"content": raw_output}}]
        }
        mock_post.return_value = mock_response

        result_json, raw_text = main.call_llm("Tech", "Title", "Feed", "Content")
        assert result_json == valid_json
        assert raw_text == raw_output

    @patch("main.requests.post")
    def test_call_llm_strips_markdown_fences(self, mock_post):
        mock_response = MagicMock()
        valid_json = {"summary": "test", "tags": ["a"], "entities": [], "urgency_score": 1}
        raw_output = "```json\n" + json.dumps(valid_json) + "\n```"
        mock_response.json.return_value = {
            "choices": [{"message": {"content": raw_output}}]
        }
        mock_post.return_value = mock_response

        result_json, raw_text = main.call_llm("Tech", "Title", "Feed", "Content")
        assert result_json == valid_json
        assert raw_text == raw_output

    @patch("main.requests.post")
    def test_call_llm_json_parse_error(self, mock_post):
        mock_response = MagicMock()
        raw_output = "I am not JSON"
        mock_response.json.return_value = {
            "choices": [{"message": {"content": raw_output}}]
        }
        mock_post.return_value = mock_response

        result_json, raw_text = main.call_llm("Tech", "Title", "Feed", "Content")
        assert result_json is None
        assert raw_text == raw_output

    @patch("main.requests.post")
    def test_call_llm_network_error(self, mock_post):
        mock_post.side_effect = requests.RequestException("Timeout")
        with pytest.raises(requests.RequestException):
            main.call_llm("Tech", "Title", "Feed", "Content")

    @patch("main._sleep_before_retry", create=True)
    @patch("main.requests.post")
    def test_call_llm_failover_after_500(self, mock_post, mock_sleep):
        success = _llm_response(_valid_llm_body())
        mock_post.side_effect = [_llm_response(status=500), success]

        with patch.object(main, "LLM_URLS", ["http://one", "http://two"]):
            result, _ = main.call_llm("Tech", "Title", "Feed", "Content")

        assert result["summary"] == "test"
        assert [call.args[0] for call in mock_post.call_args_list] == ["http://one", "http://two"]
        mock_sleep.assert_called_once()

    @patch("main._sleep_before_retry", create=True)
    @patch("main.requests.post")
    def test_call_llm_failover_after_connection_error(self, mock_post, mock_sleep):
        mock_post.side_effect = [requests.ConnectionError("down"), _llm_response(_valid_llm_body())]

        with patch.object(main, "LLM_URLS", ["http://one", "http://two"]):
            result, _ = main.call_llm("Tech", "Title", "Feed", "Content")

        assert result["summary"] == "test"
        assert mock_post.call_count == 2

    @patch("main.requests.post")
    def test_call_llm_400_is_permanent(self, mock_post):
        mock_post.return_value = _llm_response(status=400, text="bad request")

        with patch.object(main, "LLM_URLS", ["http://one", "http://two"]):
            with pytest.raises(main.LLMPermanentError) as exc_info:
                main.call_llm("Tech", "Title", "Feed", "Content")

        assert exc_info.value.response.text == "bad request"
        mock_post.assert_called_once()

    @patch("main._sleep_before_retry", create=True)
    @patch("main.requests.post")
    def test_call_llm_429_honors_retry_after(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            _llm_response(status=429, headers={"Retry-After": "120"}),
            _llm_response(_valid_llm_body()),
        ]

        with patch.object(main, "LLM_URLS", ["http://one", "http://two"]):
            main.call_llm("Tech", "Title", "Feed", "Content")

        mock_sleep.assert_called_once_with(120.0, 0)

    @pytest.mark.parametrize("payload", [
        {},
        {"choices": []},
        {"choices": None},
        {"choices": [{}]},
        {"choices": [{"message": None}]},
        {"choices": [{"message": {"content": None}}]},
    ])
    @patch("main.requests.post")
    def test_call_llm_malformed_success_response(self, mock_post, payload):
        mock_post.return_value = _llm_response(payload, text="malformed")

        with patch.object(main, "LLM_URLS", ["http://one"]):
            result, raw_text = main.call_llm("Tech", "Title", "Feed", "Content")

        assert result is None
        assert raw_text in ("", "malformed")

    @patch("main.requests.post")
    def test_call_llm_reasoning_only_json(self, mock_post):
        valid_json = {"summary": "test", "tags": [], "entities": [], "urgency_score": 1}
        body = {"choices": [{"message": {
            "content": None,
            "reasoning_content": json.dumps(valid_json),
        }}]}
        mock_post.return_value = _llm_response(body)

        with patch.object(main, "LLM_URLS", ["http://one"]):
            result, raw_text = main.call_llm("Tech", "Title", "Feed", "Content")

        assert result == valid_json
        assert raw_text == json.dumps(valid_json)

    @patch("main.requests.post")
    def test_call_llm_reasoning_only_without_json(self, mock_post):
        body = {"choices": [{"message": {"content": None, "reasoning_content": "thinking only"}}]}
        mock_post.return_value = _llm_response(body)

        with patch.object(main, "LLM_URLS", ["http://one"]):
            result, raw_text = main.call_llm("Tech", "Title", "Feed", "Content")

        assert result is None
        assert raw_text == "thinking only"

    def test_retry_backoff_is_bounded(self):
        with patch("main.random.uniform", return_value=0), patch("main.time.sleep") as mock_sleep:
            main._sleep_before_retry(120, 10)
        mock_sleep.assert_called_once_with(main.LLM_RETRY_BACKOFF_MAX)


class TestValidateLLMOutput:
    def test_validate_success(self):
        valid_data = {"summary": "x", "tags": ["y"], "entities": [], "urgency_score": 1}
        assert main.validate_llm_output(valid_data) is None

    def test_validate_missing_fields(self):
        invalid_data = {"summary": "x"}
        error = main.validate_llm_output(invalid_data)
        assert "Missing fields:" in error

    @pytest.mark.parametrize("payload", [[], "not-an-object", None])
    def test_validate_non_object_output(self, payload):
        assert main.validate_llm_output(payload) == "LLM output must be a JSON object"

    def test_validate_tags_not_list(self):
        invalid_data = {"summary": "x", "tags": "y", "entities": [], "urgency_score": 1}
        error = main.validate_llm_output(invalid_data)
        assert error == "tags must be a list"

    def test_validate_entities_not_list(self):
        invalid_data = {"summary": "x", "tags": ["y"], "entities": "none", "urgency_score": 1}
        error = main.validate_llm_output(invalid_data)
        assert error == "entities must be a list"

    @pytest.mark.parametrize("score", [0, 4, "1", None])
    def test_validate_urgency_score_out_of_range(self, score):
        invalid_data = {"summary": "x", "tags": ["y"], "entities": [], "urgency_score": score}
        error = main.validate_llm_output(invalid_data)
        assert error.startswith("urgency_score must be 1-3")

class TestImageExtraction:
    def test_optimize_image_url_passthrough(self):
        # No hostname
        assert main._optimize_image_url("file:///path") == "file:///path"
        # Unknown host
        assert main._optimize_image_url("https://example.com/img.jpg") == "https://example.com/img.jpg"

    def test_optimize_image_url_wordpress(self):
        url = "https://i0.wp.com/example.com/img.jpg?resize=100,100&fit=200,200"
        optimized = main._optimize_image_url(url)
        assert "w=600" in optimized
        assert "resize" not in optimized
        assert "fit" not in optimized

    def test_optimize_image_url_nbc_tegna(self):
        url = "https://media.nbcchicago.com/img.jpg?foo=bar"
        optimized = main._optimize_image_url(url)
        assert "fit=600%2C400" in optimized
        assert "quality=75" in optimized

    def test_optimize_image_url_atlantic_thumbor(self):
        url = "https://cdn.theatlantic.com/thumbor/ABC123xyz/100x200/img.jpg"
        optimized = main._optimize_image_url(url)
        assert "/thumbor/600x0/" in optimized

    def test_extract_image_url_enclosure(self):
        entry = {
            "enclosures": [{"mime_type": "image/jpeg", "url": "https://example.com/img.jpg"}]
        }
        assert main.extract_image_url(entry) == "https://example.com/img.jpg"

    def test_extract_image_url_enclosure_skips_invalid(self):
        entry = {
            "enclosures": [
                {"mime_type": "image/jpeg", "url": "javascript:alert(1)"},
                {"mime_type": "image/jpeg", "url": "https://example.com/img.jpg"}
            ]
        }
        assert main.extract_image_url(entry) == "https://example.com/img.jpg"

    def test_extract_image_url_fallback_img_tag(self):
        entry = {
            "content": '<p>Text</p><img src="https://example.com/content.jpg">'
        }
        assert main.extract_image_url(entry) == "https://example.com/content.jpg"

    def test_extract_image_url_fallback_img_tag_skips_invalid(self):
        entry = {
            "content": '<img src="data:image/png;base64,123"><img src="https://example.com/content.jpg">'
        }
        # The logic loops over all img tags and returns the first valid one
        assert main.extract_image_url(entry) == "https://example.com/content.jpg"

    def test_extract_image_url_none(self):
        entry = {"content": "<p>No images</p>"}
        assert main.extract_image_url(entry) is None

class TestMarkEntryRead:
    @patch("main._miniflux_session.put")
    @patch("main.log.warning")
    def test_mark_entry_read_error(self, mock_warning, mock_put):
        error = requests.RequestException("Connection timeout")
        mock_put.side_effect = error

        main.mark_entry_read(42)

        mock_put.assert_called_once_with(
            f"{main.MINIFLUX_URL}/entries",
            json={"entry_ids": [42], "status": "read"},
            timeout=15,
        )
        mock_warning.assert_called_once_with("Failed to mark entry %d as read: %s", 42, error)


    @patch("main._miniflux_session.put")
    def test_mark_entries_read_batch(self, mock_put):
        mock_resp = MagicMock()
        mock_put.return_value = mock_resp

        main.mark_entries_read([42, 43])

        mock_put.assert_called_once_with(
            f"{main.MINIFLUX_URL}/entries",
            json={"entry_ids": [42, 43], "status": "read"},
            timeout=15,
        )
        mock_resp.raise_for_status.assert_called_once()

    @patch("main._miniflux_session.put")
    def test_mark_entries_read_empty(self, mock_put):
        main.mark_entries_read([])
        mock_put.assert_not_called()

    @patch("main._miniflux_session.put")
    def test_mark_entry_read_success(self, mock_put):
        mock_resp = MagicMock()
        mock_put.return_value = mock_resp

        main.mark_entry_read(42)

        mock_put.assert_called_once_with(
            f"{main.MINIFLUX_URL}/entries",
            json={"entry_ids": [42], "status": "read"},
            timeout=15,
        )
        mock_resp.raise_for_status.assert_called_once()
