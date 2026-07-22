import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from monitor import (
    configured_source_urls,
    fetch_json_payload,
    fetch_topics_from_sources,
    set_runtime_cookie,
    normalize_cookie_header,
    load_cookie_file_if_changed,
    cookies_list_to_header,
    Config,
    DEFAULT_TOPIC_BASE_URL,
    Topic,
    extract_topic_content,
    extract_topics,
    format_topic_message,
    parse_capture_file,
    parse_keywords,
    parse_monitor_sources,
    push_topic,
    run_once,
    topic_filter_result,
    topics_not_seen,
    truncate_content,
)


class MonitorTests(unittest.TestCase):
    @staticmethod
    def config(directory: str) -> Config:
        root = Path(directory)
        return Config(
            source_url="https://example.test/hot.json",
            topic_base_url=DEFAULT_TOPIC_BASE_URL,
            poll_interval=300,
            request_timeout=10,
            retry_interval=60,
            state_file=root / "state.json",
            heartbeat_file=root / "heartbeat",
            initial_push=False,
            max_initial_push=10,
            max_seen_topics=5000,
            cookie="",
            user_agent="",
            browser_impersonate="chrome",
            proxy_url="",
            tls_verify=True,
            whitelist_keywords=(),
            blacklist_keywords=(),
            filter_case_sensitive=False,
            include_content=False,
            content_max_length=1800,
            detail_url_template="https://linux.do/t/{id}.json?track_visit=true&forceLoad=true",
            cookie_file=root / "cookie.txt",
            cookie_auto_refresh=False,
            flaresolverr_url="",
            flaresolverr_timeout=60,
            cookie_refresh_min_interval=120,
        )

    def test_parse_provided_capture(self):
        response = {
            "topic_list": {
                "topics": [
                    {"id": 101, "title": "合成主题一"},
                    {"id": 102, "title": "合成主题二"},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "list-capture.txt"
            capture.write_text("curl https://example.test/hot.json\n\n" + json.dumps(response, ensure_ascii=False), encoding="utf-8")
            topics = extract_topics(parse_capture_file(capture))
        self.assertEqual([101, 102], [topic.topic_id for topic in topics])
        self.assertTrue(all(topic.link == f"{DEFAULT_TOPIC_BASE_URL}/{topic.topic_id}" for topic in topics))

    def test_parse_topic_detail_capture(self):
        response = {
            "post_stream": {
                "posts": [
                    {
                        "post_number": 1,
                        "cooked": "<h2>合成正文</h2><p>这是用于测试的首帖内容。</p><div class='meta'>图片尺寸信息</div>",
                    }
                ]
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "detail-capture.txt"
            capture.write_text("curl https://example.test/t/101.json\n\n" + json.dumps(response, ensure_ascii=False), encoding="utf-8")
            content = extract_topic_content(parse_capture_file(capture))
        self.assertIn("合成正文", content)
        self.assertIn("这是用于测试的首帖内容", content)
        self.assertNotIn("<h4>", content)
        self.assertNotIn("图片尺寸信息", content)

    def test_extract_and_deduplicate(self):
        payload = {
            "topic_list": {
                "topics": [
                    {"id": 2, "title": "B &amp; C", "created_at": "2026-01-02T00:00:00Z"},
                    {"id": 1, "fancy_title": "<b>A</b>", "created_at": "2026-01-01T00:00:00Z"},
                ]
            }
        }
        topics = extract_topics(payload)
        self.assertEqual("B & C", topics[0].title)
        self.assertEqual("A", topics[1].title)
        self.assertEqual([2], [topic.topic_id for topic in topics_not_seen(topics, {1})])

    def test_parse_monitor_sources(self):
        self.assertEqual(("hot", "latest", "new"), parse_monitor_sources("hot,latest,new,hot"))
        self.assertEqual((), parse_monitor_sources(""))
        with self.assertRaisesRegex(ValueError, "invalid values"):
            parse_monitor_sources("hot,unknown")

    def test_config_selects_multiple_sources(self):
        with patch.dict(
            os.environ,
            {"MONITOR_SOURCES": "latest,new", "SOURCE_URL": "https://example.test/custom.json"},
            clear=True,
        ):
            config = Config.from_env()
        self.assertEqual(
            ("https://linux.do/latest.json", "https://linux.do/new.json"),
            configured_source_urls(config),
        )

    def test_config_keeps_custom_source_url_compatibility(self):
        with patch.dict(
            os.environ,
            {"MONITOR_SOURCES": "", "SOURCE_URL": "https://example.test/custom.json"},
            clear=True,
        ):
            config = Config.from_env()
        self.assertEqual(("https://example.test/custom.json",), configured_source_urls(config))

    def test_multiple_sources_merge_topics_by_id(self):
        hot_payload = {
            "topic_list": {
                "topics": [
                    {"id": 1, "title": "Hot only"},
                    {"id": 2, "title": "Shared"},
                ]
            }
        }
        latest_payload = {
            "topic_list": {
                "topics": [
                    {"id": 2, "title": "Shared"},
                    {"id": 3, "title": "Latest only"},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                self.config(directory),
                source_urls=("https://linux.do/hot.json", "https://linux.do/latest.json"),
            )
            with patch("monitor.fetch_payload", side_effect=[hot_payload, latest_payload]):
                topics = fetch_topics_from_sources(config)
        self.assertEqual({1, 2, 3}, {topic.topic_id for topic in topics})

    def test_multiple_sources_continue_after_one_failure(self):
        payload = {"topic_list": {"topics": [{"id": 7, "title": "Available"}]}}
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                self.config(directory),
                source_urls=("https://linux.do/hot.json", "https://linux.do/new.json"),
            )
            with patch("monitor.fetch_payload", side_effect=[RuntimeError("hot failed"), payload]):
                topics = fetch_topics_from_sources(config)
        self.assertEqual([7], [topic.topic_id for topic in topics])

    def test_multiple_sources_fail_when_all_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                self.config(directory),
                source_urls=("https://linux.do/hot.json", "https://linux.do/new.json"),
            )
            with patch("monitor.fetch_payload", side_effect=RuntimeError("offline")):
                with self.assertRaisesRegex(RuntimeError, "all monitoring sources failed"):
                    fetch_topics_from_sources(config)

    def test_capture_without_response_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "capture.txt"
            capture.write_text("curl https://example.com", encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_capture_file(capture)

    def test_first_run_creates_baseline_without_push(self):
        payload = {"topic_list": {"topics": [{"id": 1, "title": "Existing"}]}}
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(directory)
            with patch("monitor.fetch_payload", return_value=payload), patch("monitor.push_topic") as push:
                self.assertEqual(0, run_once(config))
            push.assert_not_called()
            self.assertEqual([1], json.loads(config.state_file.read_text(encoding="utf-8"))["seen_ids"])

    def test_new_topic_is_pushed_and_saved(self):
        payload = {
            "topic_list": {
                "topics": [
                    {"id": 1, "title": "Existing", "created_at": "2026-01-01T00:00:00Z"},
                    {"id": 2, "title": "New", "created_at": "2026-01-02T00:00:00Z"},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(directory)
            config.state_file.write_text('{"seen_ids":[1]}', encoding="utf-8")
            with patch("monitor.fetch_payload", return_value=payload), patch("monitor.push_topic") as push:
                self.assertEqual(1, run_once(config))
            self.assertEqual(2, push.call_args.args[0].topic_id)
            self.assertEqual([1, 2], json.loads(config.state_file.read_text(encoding="utf-8"))["seen_ids"])

    def test_failed_push_is_not_marked_seen(self):
        payload = {
            "topic_list": {
                "topics": [
                    {"id": 1, "title": "Existing"},
                    {"id": 2, "title": "New"},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(directory)
            config.state_file.write_text('{"seen_ids":[1]}', encoding="utf-8")
            with patch("monitor.fetch_payload", return_value=payload), patch(
                "monitor.push_topic", side_effect=RuntimeError("push failed")
            ):
                with self.assertRaises(RuntimeError):
                    run_once(config)
            self.assertEqual([1], json.loads(config.state_file.read_text(encoding="utf-8"))["seen_ids"])

    def test_keyword_parsing_and_filter_precedence(self):
        self.assertEqual(("AI", "开源", "Python"), parse_keywords(" AI，开源; Python\n"))
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                self.config(directory),
                whitelist_keywords=("AI",),
                blacklist_keywords=("广告",),
            )
            self.assertTrue(topic_filter_result(Topic(1, "实用 ai 工具", "url"), config)[0])
            self.assertFalse(topic_filter_result(Topic(2, "AI 广告", "url"), config)[0])
            self.assertFalse(topic_filter_result(Topic(3, "Python 教程", "url"), config)[0])

    def test_filtered_topics_are_discarded_and_saved(self):
        payload = {
            "topic_list": {
                "topics": [
                    {"id": 1, "title": "Existing"},
                    {"id": 2, "title": "AI 工具"},
                    {"id": 3, "title": "AI 广告"},
                    {"id": 4, "title": "Python 教程"},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                self.config(directory),
                whitelist_keywords=("AI",),
                blacklist_keywords=("广告",),
                include_content=True,
            )
            config.state_file.write_text('{"seen_ids":[1]}', encoding="utf-8")
            with patch("monitor.fetch_payload", return_value=payload), patch(
                "monitor.fetch_topic_content", return_value="正文"
            ) as fetch_content, patch("monitor.push_topic") as push:
                self.assertEqual(1, run_once(config))
            self.assertEqual(2, fetch_content.call_args.args[0].topic_id)
            self.assertEqual(2, push.call_args.args[0].topic_id)
            saved_ids = json.loads(config.state_file.read_text(encoding="utf-8"))["seen_ids"]
            self.assertEqual({1, 2, 3, 4}, set(saved_ids))

    def test_matching_topic_fetches_content_before_push(self):
        payload = {"topic_list": {"topics": [{"id": 9, "title": "AI 工具"}]}}
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                self.config(directory),
                initial_push=True,
                include_content=True,
                whitelist_keywords=("AI",),
            )
            with patch("monitor.fetch_payload", return_value=payload), patch(
                "monitor.fetch_topic_content", return_value="这是首帖正文"
            ) as fetch_content, patch("monitor.push_topic") as push:
                self.assertEqual(1, run_once(config))
            fetch_content.assert_called_once()
            pushed_topic = push.call_args.args[0]
            self.assertEqual("这是首帖正文", pushed_topic.content)
            self.assertEqual(
                "AI 工具\n\n这是首帖正文\n\nhttps://linux.do/t/topic/9",
                format_topic_message(pushed_topic),
            )

    def test_failed_content_fetch_is_not_marked_seen(self):
        payload = {"topic_list": {"topics": [{"id": 1, "title": "Existing"}, {"id": 2, "title": "New"}]}}
        with tempfile.TemporaryDirectory() as directory:
            config = replace(self.config(directory), include_content=True)
            config.state_file.write_text('{"seen_ids":[1]}', encoding="utf-8")
            with patch("monitor.fetch_payload", return_value=payload), patch(
                "monitor.fetch_topic_content", side_effect=RuntimeError("detail failed")
            ), patch("monitor.push_topic") as push:
                with self.assertRaises(RuntimeError):
                    run_once(config)
            push.assert_not_called()
            self.assertEqual([1], json.loads(config.state_file.read_text(encoding="utf-8"))["seen_ids"])

    def test_content_truncation(self):
        content = truncate_content("正文" * 100, 100)
        self.assertLessEqual(len(content), 100)
        self.assertTrue(content.endswith("……（正文已截断）"))

    def test_wxpusher_payload(self):
        topic = Topic(9, "AI 工具", "https://linux.do/t/topic/9", content="这是首帖正文")
        environment = {
            "WXPUSHER_APP_TOKEN": "AT_test",
            "WXPUSHER_UIDS": "UID_one, UID_two",
            "WXPUSHER_TOPIC_IDS": "123,456",
        }
        with patch.dict(os.environ, environment, clear=True), patch(
            "monitor.request_json", return_value={"code": 1000, "success": True, "data": []}
        ) as request:
            push_topic(topic, 10)
        url, payload, timeout = request.call_args.args
        self.assertEqual("https://wxpusher.zjiecode.com/api/send/message", url)
        self.assertEqual("AT_test", payload["appToken"])
        self.assertEqual(["UID_one", "UID_two"], payload["uids"])
        self.assertEqual([123, 456], payload["topicIds"])
        self.assertEqual(1, payload["contentType"])
        self.assertIn("这是首帖正文", payload["content"])
        self.assertEqual(topic.link, payload["url"])
        self.assertEqual(10, timeout)

    def test_wxpusher_business_error_causes_retry(self):
        environment = {"WXPUSHER_APP_TOKEN": "AT_test", "WXPUSHER_UIDS": "UID_one"}
        with patch.dict(os.environ, environment, clear=True), patch(
            "monitor.request_json", return_value={"code": 1001, "success": False, "msg": "invalid token"}
        ):
            with self.assertRaisesRegex(RuntimeError, "WxPusher rejected"):
                push_topic(Topic(9, "Title", "https://linux.do/t/topic/9"), 10)


    def test_cookie_file_hot_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(directory)
            set_runtime_cookie("")
            config.cookie_file.write_text("a=1; b=2\n", encoding="utf-8")
            self.assertTrue(load_cookie_file_if_changed(config))
            self.assertFalse(load_cookie_file_if_changed(config))
            config.cookie_file.write_text("cf_clearance=new\n", encoding="utf-8")
            self.assertTrue(load_cookie_file_if_changed(config))

    def test_cookies_list_to_header(self):
        header = cookies_list_to_header(
            [
                {"name": "cf_clearance", "value": "abc"},
                {"name": "_t", "value": "token"},
                {"name": "", "value": "x"},
            ]
        )
        self.assertEqual("cf_clearance=abc; _t=token", header)
        self.assertEqual("a=1; b=2", normalize_cookie_header("Cookie: a=1;  b=2;"))

    def test_fetch_falls_back_to_flaresolverr(self):
        payload = {"topic_list": {"topics": [{"id": 9, "title": "After refresh"}]}}
        with tempfile.TemporaryDirectory() as directory:
            config = replace(
                self.config(directory),
                cookie_auto_refresh=True,
                flaresolverr_url="http://flaresolverr:8191",
            )
            class FailingSession:
                def get(self, *args, **kwargs):
                    raise RuntimeError("HTTP Error 403: Forbidden")

            with patch("monitor.get_browser_session", return_value=FailingSession()), patch(
                "monitor.warm_browser_session", return_value=None
            ), patch("monitor.fetch_json_via_flaresolverr", return_value=payload) as solver:
                result = fetch_json_payload(config, "https://linux.do/hot.json")
                self.assertEqual(9, result["topic_list"]["topics"][0]["id"])
                solver.assert_called_once_with(config, "https://linux.do/hot.json")


if __name__ == "__main__":
    unittest.main()
