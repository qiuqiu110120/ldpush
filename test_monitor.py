import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from monitor import (
    Config,
    DEFAULT_TOPIC_BASE_URL,
    Topic,
    extract_topic_content,
    extract_topics,
    format_topic_message,
    parse_capture_file,
    parse_keywords,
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


if __name__ == "__main__":
    unittest.main()
