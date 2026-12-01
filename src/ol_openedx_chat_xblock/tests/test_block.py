"""Tests for OLChatXBlock"""

import inspect
import json
from pathlib import Path
from unittest.mock import Mock, PropertyMock, patch

import requests
from ddt import data, ddt, unpack
from django.test import override_settings
from ol_openedx_chat_xblock.block import (
    OLChatXBlock,
    generate_canvas_course_id,
    get_resource_bytes,
    render_template,
)
from ol_openedx_chat_xblock.constants import (
    CHAT_XBLOCK_BLOCK_ID,
    CHAT_XBLOCK_SESSION_KEY,
    CHAT_XBLOCK_THREAD_ID,
    COOKIE_NAME_AI_SESSION,
    COOKIE_NAME_CHAT_XBLOCK,
    COOKIE_NAME_SYLLABUS_ANON,
    COOKIE_NAME_TUTOR_ANON,
    XBLOCK_TYPE_SYLLABUS,
    XBLOCK_TYPE_TUTOR,
)
from opaque_keys.edx.keys import UsageKey
from rest_framework import status as api_status
from web_fragments.fragment import Fragment
from webob.request import Request
from webob.response import Response
from xblock.field_data import DictFieldData
from xblock.fields import ScopeIds
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase


@override_settings(
    MIT_LEARN_AI_XBLOCK_CHAT_API_URL="http://mittestchat.com/api",
    MIT_LEARN_AI_XBLOCK_TUTOR_CHAT_API_URL="http://mittesttutor.com/api",
    MIT_LEARN_AI_XBLOCK_CHAT_RATING_URL="http://mittestchat.com/rating",
    MIT_LEARN_AI_XBLOCK_CHAT_API_TOKEN="test_token",  # noqa: S106
    MIT_LEARN_AI_XBLOCK_PROBLEM_SET_LIST_URL="http://mittestchat.com/list/",
)
@ddt
class OLChatXBlockTest(ModuleStoreTestCase):
    """Test cases for OLChatXBlock."""

    def setUp(self):
        """Set up test fixtures."""
        self.runtime = Mock()
        self.runtime.service.return_value = None
        usage_key = UsageKey.from_string(
            "block-v1:TestOrg+TestCourse+2024+type@yourxblock+block@test123"
        )

        self.scope_ids = ScopeIds(
            user_id="student",
            block_type=usage_key.block_type,
            def_id=usage_key,
            usage_id=usage_key,
        )
        self.field_data = DictFieldData({})

        self.xblock = OLChatXBlock(
            runtime=self.runtime,
            field_data=self.field_data,
            scope_ids=self.scope_ids,
        )
        self.xblock.course_id = "test_course_123"

    def test_block_defaults(self):
        """Test that course_id has correct default value."""
        test_xblock = OLChatXBlock(
            runtime=self.runtime,
            field_data=DictFieldData({}),
            scope_ids=self.scope_ids,
        )
        assert test_xblock.display_name == "OL Chat XBlock"
        assert test_xblock.course_id == ""
        assert not test_xblock.is_tutor_xblock
        assert test_xblock.learn_readable_course_id == ""

    def test_editable_fields(self):
        """Test that editable_fields contains expected fields."""
        assert self.xblock.editable_fields == (
            "display_name",
            "course_id",
            "is_tutor_xblock",
        )

    @patch("ol_openedx_chat_xblock.block.get_resource_bytes")
    @patch("ol_openedx_chat_xblock.block.render_template")
    def test_student_view(self, mock_render_template, mock_get_resource_bytes):
        """Test student_view method."""
        mock_render_template.return_value = "<div>Student View</div>"
        mock_get_resource_bytes.side_effect = ["js_content", "css_content"]

        fragment = self.xblock.student_view()
        assert isinstance(fragment, Fragment)
        mock_render_template.assert_called_once_with(
            "static/html/student_view.html",
            {"block_id": self.xblock.usage_key.block_id},
        )

    @patch("ol_openedx_chat_xblock.block.get_resource_bytes")
    @patch("ol_openedx_chat_xblock.block.render_template")
    def test_author_view(self, mock_render_template, mock_get_resource_bytes):
        """Test author_view method."""
        mock_render_template.return_value = "<div>Author View</div>"
        mock_get_resource_bytes.side_effect = ["js_content", "css_content"]

        fragment = self.xblock.author_view()

        assert isinstance(fragment, Fragment)
        mock_render_template.assert_called_once_with(
            "static/html/studio_view.html", {"block_id": self.xblock.usage_key.block_id}
        )

    def test_ol_chat_invalid_json(self):
        """Test ol_chat with invalid JSON request."""
        # Creating a real webob Request object
        environ = {
            "REQUEST_METHOD": "POST",
            "wsgi.input": Mock(),
            "CONTENT_TYPE": "application/json",
        }
        request = Request(environ)

        # Patch the .json property to raise an Exception
        with patch.object(Request, "json", new_callable=PropertyMock) as mock_json:
            mock_json.side_effect = Exception("Invalid JSON")
            response = self.xblock.ol_chat(request)
            assert isinstance(response, Response)
            assert response.status_int == api_status.HTTP_400_BAD_REQUEST
            assert b"Invalid request body. Expected JSON." in response.body

    @override_settings(
        MIT_LEARN_AI_XBLOCK_CHAT_API_URL="", MIT_LEARN_AI_XBLOCK_CHAT_API_TOKEN=""
    )
    def test_ol_chat_missing_api_config(self):
        """Test ol_chat with missing API configuration."""
        request_mock = Mock()
        request_mock.json = {"message": "test message"}

        response = self.xblock.ol_chat(request_mock)

        assert isinstance(response, Response)
        assert response.status_int == api_status.HTTP_400_BAD_REQUEST
        assert b"Missing AI Chat API configuration" in response.body

    def test_ol_chat_missing_course_id(self):
        """Test ol_chat with missing course_id."""
        self.xblock.course_id = ""
        request_mock = Mock()
        request_mock.json = {"message": "test message"}

        response = self.xblock.ol_chat(request_mock)

        assert isinstance(response, Response)
        assert response.status_int == api_status.HTTP_400_BAD_REQUEST
        assert b"Course ID is required" in response.body

    def test_ol_chat_empty_message(self):
        """Test ol_chat with empty message."""
        request_mock = Mock()
        request_mock.json = {"message": "   "}

        response = self.xblock.ol_chat(request_mock)

        assert isinstance(response, Response)
        assert response.status_int == api_status.HTTP_400_BAD_REQUEST
        assert b"Message field is required" in response.body

    @data(
        (
            False,  # is_tutor_xblock
            {"message": "Hello AI"},  # request_json
            COOKIE_NAME_SYLLABUS_ANON,  # expected_cookie_name
        ),
        (
            True,  # is_tutor_xblock
            {
                "message": "Hello AI tutor",
                "problem_set_title": "Problem Set 1",
            },  # request_json
            COOKIE_NAME_TUTOR_ANON,  # expected_cookie_name
        ),
    )
    @unpack
    @patch("ol_openedx_chat_xblock.block.requests.post")
    @patch.object(OLChatXBlock, "get_chat_cookie_values")
    def test_ol_chat_successful_request(
        self,
        is_tutor_xblock,
        request_json,
        expected_cookie_name,
        mock_get_cookies,
        mock_post,
    ):
        """Test successful ol_chat request for both syllabus and tutor xblocks."""
        # Setup
        self.xblock.is_tutor_xblock = is_tutor_xblock
        request_mock = Mock()
        request_mock.json = request_json

        # Mock the cookie parsing method directly to return the test values
        mock_get_cookies.return_value = (
            "test_thread_id",
            self.xblock.usage_key.block_id,
            None,
        )

        # Mock response
        mock_response = Mock()
        mock_response.content = b'{"response": "Hello human"}'
        mock_response.cookies = Mock()
        mock_response.cookies.get.return_value = "new_thread_id"
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        response = self.xblock.ol_chat(request_mock)

        assert isinstance(response, Response)
        mock_post.assert_called_once()
        call_args = mock_post.call_args
        assert call_args[1]["json"]["message"] == request_json["message"]
        if self.xblock.is_tutor_xblock:
            assert call_args[1]["json"]["run_readable_id"] == "test_course_123+canvas"
            assert call_args[1]["json"]["problem_set_title"] == "Problem Set 1"
        else:
            assert call_args[1]["json"]["course_id"] == "test_course_123"
            assert call_args[1]["json"]["collection_name"] == "content_files"
        assert call_args[1]["cookies"][expected_cookie_name] == "test_thread_id"

        if is_tutor_xblock:
            assert call_args[1]["json"]["problem_set_title"] == "Problem Set 1"

    @patch("ol_openedx_chat_xblock.block.requests.post")
    @patch.object(OLChatXBlock, "get_chat_cookie_values")
    def test_ol_chat_different_block_id_resets_session(
        self, mock_get_cookies, mock_post
    ):
        """Test that different block_id resets the session."""
        request_mock = Mock()
        request_mock.json = {"message": "Hello AI"}

        # Mock the cookie parsing method to return different block_id to trigger reset
        mock_get_cookies.return_value = ("old_thread_id", "different_block_id", None)

        # Mock response
        mock_response = Mock()
        mock_response.content = b'{"response": "Hello human"}'
        mock_response.cookies = Mock()
        mock_response.cookies.get.return_value = "new_thread_id"
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        self.xblock.ol_chat(request_mock)

        # Verify that session was reset (no thread cookie sent)
        call_args = mock_post.call_args
        assert COOKIE_NAME_SYLLABUS_ANON not in call_args[1]["cookies"]

    def _chat_request(self, body, chat_cookies):
        """Build a request carrying the given chat_xblock_cookies values."""
        request_mock = Mock()
        request_mock.json = body
        request_mock.cookies = Mock()
        request_mock.cookies.get.side_effect = lambda key, default=None: {
            COOKIE_NAME_CHAT_XBLOCK: json.dumps(chat_cookies),
        }.get(key, default)
        return request_mock

    @staticmethod
    def _learn_ai_response(cookies):
        """Build a successful learn-ai response that sets the given cookies."""
        mock_response = Mock()
        mock_response.content = b'{"response": "Hello human"}'
        mock_response.cookies = {
            name: value for name, value in cookies.items() if value is not None
        }
        mock_response.raise_for_status.return_value = None
        return mock_response

    @staticmethod
    def _stored_chat_cookies(response):
        """Read chat_xblock_cookies back the way the next request would."""
        set_cookie = next(
            header
            for header in response.headers.getall("Set-Cookie")
            if header.startswith(f"{COOKIE_NAME_CHAT_XBLOCK}=")
        )
        next_request = Request.blank("/", headers={"Cookie": set_cookie.split(";")[0]})
        return json.loads(next_request.cookies[COOKIE_NAME_CHAT_XBLOCK])

    @data(
        # (sent key, key learn-ai returns, key stored for the next request)
        ("key_1", "key_1", "key_1"),  # continuing: learn-ai echoes the key
        (None, "key_2", "key_2"),  # first message: learn-ai issues a key
        ("key_1", None, "key_1"),  # no key in the response: keep ours
    )
    @unpack
    @patch("ol_openedx_chat_xblock.block.requests.post")
    def test_ol_chat_forwards_and_stores_session_key(
        self, sent_key, returned_key, stored_key, mock_post
    ):
        """The session key goes to learn-ai and the returned one is kept."""
        block_id = self.xblock.usage_key.block_id
        request_mock = self._chat_request(
            {"message": "Hello AI"},
            {
                CHAT_XBLOCK_THREAD_ID: "thread_1",
                CHAT_XBLOCK_BLOCK_ID: block_id,
                CHAT_XBLOCK_SESSION_KEY: sent_key,
            },
        )
        mock_post.return_value = self._learn_ai_response(
            {
                COOKIE_NAME_SYLLABUS_ANON: "thread_1",
                COOKIE_NAME_AI_SESSION: returned_key,
            }
        )

        response = self.xblock.ol_chat(request_mock)

        sent_cookies = mock_post.call_args[1]["cookies"]
        assert sent_cookies.get(COOKIE_NAME_AI_SESSION) == sent_key
        assert sent_cookies[COOKIE_NAME_SYLLABUS_ANON] == "thread_1"
        assert self._stored_chat_cookies(response) == {
            CHAT_XBLOCK_THREAD_ID: "thread_1",
            CHAT_XBLOCK_BLOCK_ID: block_id,
            CHAT_XBLOCK_SESSION_KEY: stored_key,
        }

    @patch("ol_openedx_chat_xblock.block.requests.post")
    def test_ol_chat_first_request_sends_no_cookies(self, mock_post):
        """With no chat cookie yet, nothing is sent and the issued key is kept."""
        request_mock = Mock()
        request_mock.json = {"message": "Hello AI"}
        request_mock.cookies = {}
        mock_post.return_value = self._learn_ai_response(
            {
                COOKIE_NAME_SYLLABUS_ANON: "thread_1",
                COOKIE_NAME_AI_SESSION: "key_1",
            }
        )

        response = self.xblock.ol_chat(request_mock)

        assert mock_post.call_args[1]["cookies"] == {}
        assert self._stored_chat_cookies(response)[CHAT_XBLOCK_SESSION_KEY] == "key_1"

    @patch("ol_openedx_chat_xblock.block.requests.post")
    def test_ol_chat_different_block_keeps_session_key(self, mock_post):
        """A new block resets the thread but keeps the browser's session key."""
        request_mock = self._chat_request(
            {"message": "Hello AI"},
            {
                CHAT_XBLOCK_THREAD_ID: "old_thread",
                CHAT_XBLOCK_BLOCK_ID: "different_block_id",
                CHAT_XBLOCK_SESSION_KEY: "key_1",
            },
        )
        mock_post.return_value = self._learn_ai_response(
            {
                COOKIE_NAME_SYLLABUS_ANON: "new_thread",
                COOKIE_NAME_AI_SESSION: "key_1",
            }
        )

        response = self.xblock.ol_chat(request_mock)

        assert mock_post.call_args[1]["cookies"] == {COOKIE_NAME_AI_SESSION: "key_1"}
        assert self._stored_chat_cookies(response) == {
            CHAT_XBLOCK_THREAD_ID: "new_thread",
            CHAT_XBLOCK_BLOCK_ID: self.xblock.usage_key.block_id,
            CHAT_XBLOCK_SESSION_KEY: "key_1",
        }

    @data("key_1", None)
    @patch("ol_openedx_chat_xblock.block.requests.post")
    def test_ol_chat_rate_forwards_session_key(self, session_key, mock_post):
        """Ratings send the thread cookie and, when there is one, the key."""
        self.xblock.is_tutor_xblock = True
        request_mock = self._chat_request(
            {"rating": "like"},
            {
                CHAT_XBLOCK_THREAD_ID: "thread_1",
                CHAT_XBLOCK_BLOCK_ID: self.xblock.usage_key.block_id,
                CHAT_XBLOCK_SESSION_KEY: session_key,
            },
        )
        mock_post.return_value = self._learn_ai_response({})

        self.xblock.ol_chat_rate(request_mock, "thread/thread_1/checkpoint/456/")

        expected = {COOKIE_NAME_TUTOR_ANON: "thread_1"}
        if session_key:
            expected[COOKIE_NAME_AI_SESSION] = session_key
        assert mock_post.call_args[1]["cookies"] == expected

    @data(
        (
            requests.exceptions.RequestException("Network error"),
            api_status.HTTP_400_BAD_REQUEST,
            b"Something went wrong while contacting the AI service",
        ),
        (
            Exception("Unexpected error"),
            api_status.HTTP_500_INTERNAL_SERVER_ERROR,
            b"An unexpected error occurred",
        ),
    )
    @unpack
    @patch("ol_openedx_chat_xblock.block.requests.post")
    def test_ol_chat_exceptions(
        self, exception, expected_status, expected_message, mock_post
    ):
        """Test ol_chat with various exceptions."""
        request_mock = Mock()
        test_cookies = {
            CHAT_XBLOCK_THREAD_ID: "test_thread_id",
            CHAT_XBLOCK_BLOCK_ID: "different_block_id",
        }
        request_mock.json = {"message": "Hello AI"}
        request_mock.cookies = Mock()
        request_mock.cookies.get.side_effect = lambda key, default=None: {
            COOKIE_NAME_CHAT_XBLOCK: json.dumps(test_cookies),
        }.get(key, default)

        mock_post.side_effect = exception

        response = self.xblock.ol_chat(request_mock)

        assert isinstance(response, Response)
        assert response.status_int == expected_status
        assert expected_message in response.body

    def test_get_resource_bytes(self):
        """Test get_resource_bytes reads a packaged file as text."""
        path = "static/html/student_view.html"
        expected = (Path(inspect.getfile(OLChatXBlock)).parent / path).read_text(
            encoding="utf-8"
        )

        assert get_resource_bytes(path) == expected

    @patch("ol_openedx_chat_xblock.block.get_resource_bytes")
    def test_render_template(self, mock_get_resource_bytes):
        """Test render_template function."""
        mock_get_resource_bytes.return_value = "Hello {{ name }}!"

        result = render_template("test/template.html", {"name": "World"})

        assert result == "Hello World!"

    def test_get_xblock_chat_url(self):
        """
        Test that get_xblock_chat_url returns the tutor chat API URL when
        is_tutor_xblock is True.
        """
        for xblock_type in [XBLOCK_TYPE_TUTOR, XBLOCK_TYPE_SYLLABUS]:
            self.xblock.is_tutor_xblock = xblock_type == XBLOCK_TYPE_TUTOR
            with patch("ol_openedx_chat_xblock.block.settings") as settings:
                assert (
                    self.xblock.get_xblock_chat_url()
                    == settings.MIT_LEARN_AI_XBLOCK_CHAT_API_URL
                    if xblock_type == XBLOCK_TYPE_SYLLABUS
                    else settings.MIT_LEARN_AI_XBLOCK_TUTOR_CHAT_API_URL
                )

    def test_get_xblock_state(self):
        """Test that get_xblock_state returns the correct state based on
        is_tutor_xblock.
        """
        self.xblock.is_tutor_xblock = True
        assert self.xblock.get_xblock_state() == XBLOCK_TYPE_TUTOR
        self.xblock.is_tutor_xblock = False
        assert self.xblock.get_xblock_state() == XBLOCK_TYPE_SYLLABUS

    @data(
        (
            False,
            "canvas_course_id",
            "pset",
            "thread_123",
            "checkpoint_456",
        ),
        (
            True,
            "canvas_course_id",
            "tutor_pset",
            "tutor_thread_789",
            "tutor_checkpoint_101",
        ),
    )
    @unpack
    @patch("ol_openedx_chat_xblock.block.tracker.emit")
    def test_send_tracker_event_method(  # noqa: PLR0913, PLR0917
        self,
        is_tutor_xblock,
        canvas_course_id,
        problem_set,
        thread_id,
        checkpoint_pk,
        mock_emit,
    ):
        """Test that send_tracker_event calls the tracker emit function with the
        correct arguments for both tutor and syllabus xblocks."""
        self.xblock.is_tutor_xblock = is_tutor_xblock
        self.xblock.course_id = canvas_course_id
        self.xblock.send_tracker_event(
            "event", "value", canvas_course_id, problem_set, thread_id, checkpoint_pk
        )
        mock_emit.assert_called_once()
        args, kwargs = mock_emit.call_args  # noqa: RUF059
        assert "event" in args[0]
        assert args[1]["canvas_course_id"] == canvas_course_id
        assert args[1]["problem_set"] == problem_set
        assert args[1]["thread_id"] == thread_id
        assert args[1]["checkpoint_pk"] == checkpoint_pk

    @data(
        (
            "test_course_123",
            "",
            False,
            "Hello AI",
            "",
            "test_course_123",
        ),
        (
            "",
            "canvas_course_456",
            False,
            "Hello AI syllabus",
            "",
            "canvas_course_456",
        ),
        (
            "priority_course_789",
            "fallback_course_101",
            True,
            "Hello AI tutor",
            "Problem Set 1",
            "priority_course_789+canvas",
        ),
        (
            "",
            "auto_generated_course_112",
            True,
            "Tutor help please",
            "Advanced Calculus",
            "auto_generated_course_112+canvas",
        ),
    )
    @unpack
    @patch("ol_openedx_chat_xblock.block.tracker.emit")
    @patch("ol_openedx_chat_xblock.block.requests.post")
    @patch.object(OLChatXBlock, "get_chat_cookie_values")
    def test_ol_chat_tracker_events_submit_and_response(  # noqa: PLR0913, PLR0917
        self,
        course_id,
        learn_readable_course_id,
        is_tutor_xblock,
        message,
        problem_set_title,
        expected_canvas_course_id,
        mock_get_cookies,
        mock_post,
        mock_emit,
    ):
        """Test that ol_chat sends both submit and response tracker events for different
        course ID configurations."""
        # Setup xblock
        self.xblock.course_id = course_id
        self.xblock.learn_readable_course_id = learn_readable_course_id
        self.xblock.is_tutor_xblock = is_tutor_xblock

        # Setup request
        request_mock = Mock()
        request_data = {"message": message}
        if is_tutor_xblock:
            request_data["problem_set_title"] = problem_set_title
        request_mock.json = request_data

        # Mock cookie parsing
        mock_get_cookies.return_value = (
            "test_thread_id",
            self.xblock.usage_key.block_id,
            None,
        )

        # Mock successful API response
        mock_response = Mock()
        mock_response.content = b'{"response": "AI response"}'
        mock_response.cookies = Mock()
        mock_response.cookies.get.return_value = "new_thread_id"
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        # Execute the chat
        response = self.xblock.ol_chat(request_mock)

        # Verify successful response
        assert isinstance(response, Response)

        # Verify tracker events were emitted exactly twice
        assert mock_emit.call_count == 2  # noqa: PLR2004
        # Verify submit event (first call)
        submit_call = mock_emit.call_args_list[0]
        assert "OLChat.submit" in submit_call[0][0]
        submit_payload = submit_call[0][1]
        assert submit_payload["blockUsageKey"] == str(self.xblock.usage_key)
        assert submit_payload["canvas_course_id"] == expected_canvas_course_id
        assert submit_payload["xblock_state"] == (
            XBLOCK_TYPE_TUTOR if is_tutor_xblock else XBLOCK_TYPE_SYLLABUS
        )
        assert submit_payload["value"] == message
        if is_tutor_xblock:
            assert submit_payload["problem_set"] == problem_set_title
        else:
            assert submit_payload["problem_set"] == ""

        # Verify response event (second call)
        response_call = mock_emit.call_args_list[1]
        assert "OLChat.response" in response_call[0][0]
        response_payload = response_call[0][1]
        assert response_payload["blockUsageKey"] == str(self.xblock.usage_key)
        assert response_payload["canvas_course_id"] == expected_canvas_course_id
        assert response_payload["xblock_state"] == (
            XBLOCK_TYPE_TUTOR if is_tutor_xblock else XBLOCK_TYPE_SYLLABUS
        )
        assert response_payload["value"] == str(mock_response.content)
        if is_tutor_xblock:
            assert response_payload["problem_set"] == problem_set_title
        else:
            assert response_payload["problem_set"] == ""

    def test_get_ai_chat_init_js_args_syllabus(self):
        """Test that get_ai_chat_init_js_args returns the correct arguments for
        syllabus.
        """
        self.xblock.is_tutor_xblock = False
        args = self.xblock.get_ai_chat_init_js_args()
        assert args["block_id"] == "test123"
        assert "ask_tim_title" in args
        assert "bot_initial_message" in args

    def test_get_ai_chat_init_js_args_tutor(self):
        """Test that get_ai_chat_init_js_args returns the correct arguments for
        tutor.
        """
        self.xblock.is_tutor_xblock = True
        with patch.object(self.xblock, "get_problem_set_url", return_value="pset_url"):
            args = self.xblock.get_ai_chat_init_js_args()
            assert args["problem_list_url"] == "pset_url"
            assert "problem_set_initial_message" in args

    def test_get_chat_thread_cookie_name(self):
        """Test that get_chat_thread_cookie_name returns the correct cookie name based
        on is_tutor_xblock.
        """
        self.xblock.is_tutor_xblock = True
        assert self.xblock.get_chat_thread_cookie_name() == COOKIE_NAME_TUTOR_ANON
        self.xblock.is_tutor_xblock = False
        assert self.xblock.get_chat_thread_cookie_name() == COOKIE_NAME_SYLLABUS_ANON

    @data(
        (
            {
                "course_id": "",
                "learn_readable_course_id": "",
                "message": "msg",
                "problem_set": "pset",
                "is_tutor": False,
            },
            "Course ID is required.",
        ),
        (
            {
                "course_id": "cid",
                "learn_readable_course_id": "auto_id",
                "message": "",
                "problem_set": "pset",
                "is_tutor": False,
            },
            "Message field is required.",
        ),
        (
            {
                "course_id": "cid",
                "learn_readable_course_id": "auto_id",
                "message": "msg",
                "problem_set": "",
                "is_tutor": True,
            },
            "Problem set title is required.",
        ),
        (
            {
                "course_id": "cid",
                "learn_readable_course_id": "auto_id",
                "message": "msg",
                "problem_set": "pset",
                "is_tutor": False,
            },
            None,
        ),
    )
    @unpack
    def test_validate_required_api_params(self, params, expected_error):
        """Test validate_required_api_params with various parameter combinations."""
        self.xblock.learn_readable_course_id = params["learn_readable_course_id"]
        self.xblock.is_tutor_xblock = params["is_tutor"]

        error = self.xblock.validate_required_chat_api_params(
            params["course_id"], params["message"], params["problem_set"]
        )

        assert error == expected_error

    @patch("ol_openedx_chat_xblock.block.get_current_request")
    def test_generate_canvas_course_id_success(self, mock_get_req):
        """Test that generate_canvas_course_id returns the correct course ID."""
        mock_req = Mock()
        mock_req.GET.dict.return_value = {"custom_course_id": "cid"}
        mock_req.POST.dict.return_value = {"context_label": "label"}
        mock_get_req.return_value = mock_req
        result = generate_canvas_course_id()
        assert result == "cid-label"

    @patch("ol_openedx_chat_xblock.block.get_current_request")
    def test_generate_canvas_course_id_missing_request(self, mock_get_req):
        """Test that generate_canvas_course_id returns an empty string when the request
        is missing."""
        mock_get_req.return_value = None
        assert generate_canvas_course_id() == ""

    @patch("ol_openedx_chat_xblock.block.get_current_request")
    def test_generate_canvas_course_id_missing_param(self, mock_get_req):
        """Test that generate_canvas_course_id returns an empty string when the required
        parameters are missing."""
        mock_req = Mock()
        mock_req.GET.dict.return_value = {}
        mock_req.POST.dict.return_value = {}
        mock_get_req.return_value = mock_req
        assert generate_canvas_course_id() == ""

    @data(
        (
            "test_course_123",
            "",
            "http://mittestchat.com/list/",
            "http://mittestchat.com/list/?run_readable_id=test_course_123%2Bcanvas",
        ),
        (
            "test_course_123",
            "",
            "http://mittestchat.com/list",
            "http://mittestchat.com/list/?run_readable_id=test_course_123%2Bcanvas",
        ),
        (
            "",
            "canvas_course_123",
            "http://mittestchat.com/list/",
            "http://mittestchat.com/list/?run_readable_id=canvas_course_123%2Bcanvas",
        ),
        (
            "priority_course_123",
            "fallback_course_456",
            "http://mittestchat.com/list/",
            "http://mittestchat.com/list/?run_readable_id=priority_course_123%2Bcanvas",
        ),
    )
    @unpack
    def test_get_problem_set_url(
        self, course_id, learn_readable_course_id, base_url, expected
    ):
        """Test that get_problem_set_url returns the correct URL."""
        self.xblock.course_id = course_id
        self.xblock.learn_readable_course_id = learn_readable_course_id

        with patch("ol_openedx_chat_xblock.block.settings") as mock_settings:
            mock_settings.MIT_LEARN_AI_XBLOCK_PROBLEM_SET_LIST_URL = base_url
            url = self.xblock.get_problem_set_url()
            assert url == expected

    def test_get_xblock_rating_url(self):
        """Test that get_xblock_rating_url returns the correct URL format."""
        mock_rating_url = "http://local.openedx.io:8000/handler/test_handler"
        self.runtime.handler_url.return_value = mock_rating_url

        result = self.xblock.get_xblock_rating_url()

        expected_url = f"{mock_rating_url}/thread/:threadId/checkpoint/:checkpointPk/"
        assert result == expected_url
        self.runtime.handler_url.assert_called_once_with(self.xblock, "ol_chat_rate")

    @data(
        (
            {"message": "test message"},
            {"message": "test message"},
            None,
            None,
        ),
        (
            {},
            {},
            None,
            None,
        ),
        (
            {
                "message": "test message",
                "metadata": {"user": "test_user", "timestamp": 123456},
                "options": ["option1", "option2"],
            },
            {
                "message": "test message",
                "metadata": {"user": "test_user", "timestamp": 123456},
                "options": ["option1", "option2"],
            },
            None,
            None,
        ),
        (
            None,
            None,
            ValueError("Invalid JSON"),
            api_status.HTTP_400_BAD_REQUEST,
        ),
        (
            None,
            None,
            Exception("Some error"),
            api_status.HTTP_400_BAD_REQUEST,
        ),
    )
    @unpack
    def test_validate_request(
        self, json_data, expected_result, exception, expected_status
    ):
        """Test validate_request with various inputs and exceptions."""
        request_mock = Mock()

        if exception:
            type(request_mock).json = PropertyMock(side_effect=exception)
        else:
            request_mock.json = json_data

        result = self.xblock.validate_request(request_mock)

        if exception:
            assert isinstance(result, Response)
            assert result.status_int == expected_status
            assert b"Invalid request body. Expected JSON." in result.body
        else:
            assert result == expected_result

    @data(
        (
            "http://mittestchat.com/rating",
            "123",
            "456",
            "http://mittestchat.com/rating/123/messages/456/rate/",
        ),
        (
            "http://mittestchat.com/rating/",
            "123",
            "456",
            "http://mittestchat.com/rating/123/messages/456/rate/",
        ),
    )
    @unpack
    @patch("ol_openedx_chat_xblock.block.settings")
    def test_get_learn_ai_rating_url(
        self, base_url, thread_id, checkpoint_pk, expected_url, mock_settings
    ):
        """Test that get_learn_ai_rating_url returns the correct URL format."""
        mock_settings.MIT_LEARN_AI_XBLOCK_CHAT_RATING_URL = base_url

        result = self.xblock.get_learn_ai_rating_url(thread_id, checkpoint_pk)

        assert result == expected_url

    @data(
        (
            {"rating": "like"},
            "thread/123/checkpoint/456/",
            None,
            api_status.HTTP_200_OK,
            b'{"status": "success"}',
        ),
        (
            {"rating": "dislike"},
            "thread/123/checkpoint/456/",
            None,
            api_status.HTTP_200_OK,
            b'{"status": "success"}',
        ),
        (
            {"rating": "like"},
            "invalid/suffix/",
            None,
            api_status.HTTP_400_BAD_REQUEST,
            b"Invalid URL. Couldn't extract Thread ID and Checkpoint ID.",
        ),
        (
            None,
            "thread/123/checkpoint/456/",
            ValueError("Invalid JSON"),
            api_status.HTTP_400_BAD_REQUEST,
            b"Invalid request body. Expected JSON.",
        ),
    )
    @unpack
    @patch("ol_openedx_chat_xblock.block.requests.post")
    def test_ol_chat_rate_scenarios(  # noqa: PLR0913, PLR0917
        self,
        request_json,
        suffix,
        json_exception,
        expected_status,
        expected_content,
        mock_post,
    ):
        """Test ol_chat_rate with various scenarios."""
        request_mock = Mock()

        if json_exception:
            type(request_mock).json = PropertyMock(side_effect=json_exception)
        else:
            request_mock.json = request_json

        # Add proper cookie mocking for all scenarios
        test_cookies = {
            CHAT_XBLOCK_THREAD_ID: "test_thread_id",
            CHAT_XBLOCK_BLOCK_ID: self.xblock.usage_key.block_id,
        }
        request_mock.cookies = Mock()
        request_mock.cookies.get.side_effect = lambda key, default=None: {
            COOKIE_NAME_CHAT_XBLOCK: json.dumps(test_cookies),
        }.get(key, default)

        if expected_status == api_status.HTTP_200_OK:
            mock_response = Mock()
            mock_response.content = expected_content
            mock_response.raise_for_status.return_value = None
            mock_post.return_value = mock_response

        response = self.xblock.ol_chat_rate(request_mock, suffix)

        assert isinstance(response, Response)
        assert response.status_int == expected_status

        if expected_status == api_status.HTTP_200_OK:
            mock_post.assert_called_once()
            call_args = mock_post.call_args
            assert call_args[1]["json"]["rating"] == request_json["rating"]
            assert expected_content in response.body
        else:
            assert expected_content in response.body

    @override_settings(
        MIT_LEARN_AI_XBLOCK_CHAT_RATING_URL=None,
        MIT_LEARN_AI_XBLOCK_CHAT_API_TOKEN="test_token",  # noqa: S106
    )
    def test_ol_chat_rate_missing_rating_url(self):
        """Test ol_chat_rate with missing rating URL."""
        request_mock = Mock()
        request_mock.json = {"rating": "like"}

        response = self.xblock.ol_chat_rate(request_mock, "thread/123/checkpoint/456/")
        assert isinstance(response, Response)
        assert response.status_int == api_status.HTTP_400_BAD_REQUEST
        assert b"Missing Chat rating API configurations" in response.body

    @override_settings(
        MIT_LEARN_AI_XBLOCK_CHAT_API_TOKEN="",
    )
    def test_ol_chat_rate_missing_token(self):
        """Test ol_chat_rate with missing API token."""
        request_mock = Mock()
        request_mock.json = {"rating": "like"}

        response = self.xblock.ol_chat_rate(request_mock, "thread/123/checkpoint/456/")
        assert isinstance(response, Response)
        assert response.status_int == api_status.HTTP_400_BAD_REQUEST
        assert b"Missing Chat rating API configurations" in response.body

    @data(
        (
            requests.exceptions.RequestException("Network error"),
            api_status.HTTP_400_BAD_REQUEST,
            b"Something went wrong while contacting the AI service",
        ),
        (
            Exception("Unexpected error"),
            api_status.HTTP_500_INTERNAL_SERVER_ERROR,
            b"An unexpected error occurred",
        ),
    )
    @unpack
    @patch("ol_openedx_chat_xblock.block.requests.post")
    def test_ol_chat_rate_exceptions(
        self, exception, expected_status, expected_message, mock_post
    ):
        """Test ol_chat_rate with various exceptions."""
        request_mock = Mock()
        request_mock.json = {"rating": "like"}

        # Add proper cookie mocking
        test_cookies = {
            CHAT_XBLOCK_THREAD_ID: "test_thread_id",
            CHAT_XBLOCK_BLOCK_ID: self.xblock.usage_key.block_id,
        }
        request_mock.cookies = Mock()
        request_mock.cookies.get.side_effect = lambda key, default=None: {
            COOKIE_NAME_CHAT_XBLOCK: json.dumps(test_cookies),
        }.get(key, default)

        mock_post.side_effect = exception

        response = self.xblock.ol_chat_rate(request_mock, "thread/123/checkpoint/456/")
        assert isinstance(response, Response)
        assert response.status_int == expected_status
        assert expected_message in response.body

    @data(
        ("thread/123/checkpoint/456/", "123", "456"),
        ("/thread/789/checkpoint/101/", "789", "101"),
        ("thread/999/checkpoint/888", None, None),  # Missing trailing slash
        ("invalid/format/", None, None),
        ("thread/abc/checkpoint/def/", None, None),  # Non-numeric IDs
    )
    @unpack
    def test_ol_chat_rate_suffix_parsing(
        self, suffix, expected_thread, expected_checkpoint
    ):
        """Test ol_chat_rate suffix parsing with various formats."""
        request_mock = Mock()
        request_mock.json = {"rating": "5"}

        # Mock the cookies properly with a valid JSON string
        test_cookies = {
            CHAT_XBLOCK_THREAD_ID: "test_thread_id",
            CHAT_XBLOCK_BLOCK_ID: self.xblock.usage_key.block_id,
        }
        request_mock.cookies = Mock()
        request_mock.cookies.get.side_effect = lambda key, default=None: {
            COOKIE_NAME_CHAT_XBLOCK: json.dumps(test_cookies),
        }.get(key, default)

        with patch("ol_openedx_chat_xblock.block.requests.post") as mock_post:
            if expected_thread is None:
                # Should return error for invalid format
                response = self.xblock.ol_chat_rate(request_mock, suffix)
                assert isinstance(response, Response)
                assert response.status_int == api_status.HTTP_400_BAD_REQUEST
                mock_post.assert_not_called()
            else:
                # Should process successfully
                mock_response = Mock()
                mock_response.content = b'{"status": "success"}'
                mock_response.raise_for_status.return_value = None
                mock_post.return_value = mock_response

                with patch.object(self.xblock, "get_learn_ai_rating_url") as mock_url:
                    mock_url.return_value = "http://mittestchat.com/rating/url"
                    response = self.xblock.ol_chat_rate(request_mock, suffix)

                    assert isinstance(response, Response)
                    if response.status_int == api_status.HTTP_200_OK:
                        mock_url.assert_called_once_with(
                            expected_thread, expected_checkpoint
                        )

    @patch("ol_openedx_chat_xblock.block.tracker.emit")
    @patch("ol_openedx_chat_xblock.block.requests.post")
    def test_ol_chat_rate_tracking_events(self, mock_post, mock_emit):
        """Test that ol_chat_rate sends proper tracking events."""
        request_mock = Mock()
        request_mock.json = {"rating": "like"}

        # Add proper cookie mocking
        test_cookies = {
            CHAT_XBLOCK_THREAD_ID: "test_thread_id",
            CHAT_XBLOCK_BLOCK_ID: self.xblock.usage_key.block_id,
        }
        request_mock.cookies = Mock()
        request_mock.cookies.get.side_effect = lambda key, default=None: {
            COOKIE_NAME_CHAT_XBLOCK: json.dumps(test_cookies),
        }.get(key, default)

        mock_response = Mock()
        mock_response.content = b'{"status": "success"}'
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        self.xblock.ol_chat_rate(request_mock, "thread/123/checkpoint/456/")

        # Should emit both request and response events
        assert mock_emit.call_count == 2  # noqa: PLR2004

        # Check request event
        first_call = mock_emit.call_args_list[0]
        assert "OLChat.rating.request" in first_call[0][0]
        assert first_call[0][1]["value"] == "like"
        assert first_call[0][1]["thread_id"] == "123"
        assert first_call[0][1]["checkpoint_pk"] == "456"

        # Check response event
        second_call = mock_emit.call_args_list[1]
        assert "OLChat.rating.response" in second_call[0][0]
        assert second_call[0][1]["thread_id"] == "123"
        assert second_call[0][1]["checkpoint_pk"] == "456"

    @data(
        (
            # Test with valid suffix format
            None,
            "thread/123/checkpoint/456/",
            ("123", "456"),
        ),
        (
            # Test with suffix that has leading slash
            None,
            "/thread/789/checkpoint/101/",
            ("789", "101"),
        ),
        (
            # Test with invalid suffix format - missing trailing slash
            None,
            "thread/123/checkpoint/456",
            (None, None),
        ),
        (
            # Test with invalid suffix format - wrong pattern
            None,
            "invalid/format/here/",
            (None, None),
        ),
        (
            # Test with suffix containing non-numeric checkpoint
            None,
            "thread/123/checkpoint/abc/",
            (None, None),
        ),
        (
            # Test with content containing JSON comment
            (
                b"Hello! How can I help you?\n\n"
                b'<!-- {"checkpoint_pk": 789, "thread_id": "abc123"} -->\n\n'
            ),
            None,
            ("abc123", "789"),
        ),
        (
            # Test with content as string (already decoded)
            'Hello\n\n<!-- {"checkpoint_pk": 555, "thread_id": "xyz789"} -->\n\n',
            None,
            ("xyz789", "555"),
        ),
        (
            # Test with content missing JSON comment
            b"Hello! How can I help you?",
            None,
            (None, None),
        ),
        (
            # Test with content having malformed JSON
            b'Response\n\n<!-- {"checkpoint_pk": 123, "invalid_json"} -->\n\n',
            None,
            (None, None),
        ),
        (
            # Test with empty suffix
            None,
            "",
            (None, None),
        ),
        (
            # Test with None values for both content and suffix
            None,
            None,
            (None, None),
        ),
        (
            # Test with content containing multiple JSON comments (should match first)
            (
                b'Message\n\n<!-- {"checkpoint_pk": 111, "thread_id": "first"} -->\n\n'
                b'<!-- {"checkpoint_pk": 222, "thread_id": "second"} -->\n\n'
            ),
            None,
            ("first", "111"),
        ),
        (
            # Test with unicode content
            (
                'Response with unicode: café\n\n<!-- {"checkpoint_pk": 999, '
                '"thread_id": "unicode_test"} -->\n\n'
            ).encode(),
            None,
            ("unicode_test", "999"),
        ),
    )
    @unpack
    def test_get_checkpoint_and_thread_id(self, content, suffix, expected):
        """Test get_checkpoint_and_thread_id method with various inputs."""
        result = self.xblock.get_checkpoint_and_thread_id(
            content=content, suffix=suffix
        )

        # Convert result to tuple for easier comparison
        result_tuple = (result[0], result[1]) if isinstance(result, tuple) else result
        assert result_tuple == expected

    @patch("ol_openedx_chat_xblock.block.log")
    def test_get_checkpoint_and_thread_id_logs_error_on_exception(self, mock_log):
        """Test that get_checkpoint_and_thread_id logs appropriate message on parsing
        errors."""
        # Test with content that will cause JSON parsing error
        malformed_content = b'Response\n\n<!-- {"checkpoint_pk": 123, invalid} -->\n\n'

        result = self.xblock.get_checkpoint_and_thread_id(content=malformed_content)

        assert result == (None, None)
        mock_log.exception.assert_called_once()
        assert "Couldn't parse content/suffix" in mock_log.exception.call_args[0][0]
