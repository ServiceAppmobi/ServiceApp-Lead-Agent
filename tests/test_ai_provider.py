import io
import json
import os
from unittest.mock import patch

from app.ai_provider import chinese_chat_json, chinese_provider, sanitize_for_chinese_ai


def test_sanitize_strips_email_and_phone():
    out = sanitize_for_chinese_ai("contato joao@gmail.com tel +55 11 99999-1234 preciso encanador")
    assert "joao@gmail.com" not in out and "99999" not in out
    assert "encanador" in out


def test_no_key_no_provider(monkeypatch):
    monkeypatch.delenv("QWEN_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert chinese_provider() is None


def test_deepseek_primary_even_with_qwen(monkeypatch):
    monkeypatch.setenv("QWEN_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.delenv("AI_TEXT_PROVIDER", raising=False)
    name, base, _key, model = chinese_provider()
    assert name == "deepseek" and "api.deepseek.com" in base and model == "deepseek-chat"


def test_qwen_default_singapore(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("QWEN_API_KEY", "test-key")
    name, base, _key, model = chinese_provider()
    assert name == "qwen" and "dashscope-intl" in base and model == "qwen-flash"


def test_chat_json_sanitizes_and_parses(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("QWEN_API_KEY", "test-key")
    captured = {}

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["body"] = req.data.decode()
        return FakeResp(json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}]}).encode())

    with patch("app.ai_provider.urllib.request.urlopen", fake_urlopen):
        text, engine, error = chinese_chat_json("sys", "mail a@b.com preciso pintor")
    assert text == '{"ok": true}' and engine == "qwen_chat" and error is None
    assert "a@b.com" not in captured["body"]
    assert captured["url"].endswith("/chat/completions")
