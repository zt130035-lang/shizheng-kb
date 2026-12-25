import importlib
import os
import pytest

import server


@pytest.fixture
def isolated_ai_env(monkeypatch):
    """隔离缓存与限流状态，避免污染本地 review_cache.json 和其他用例。"""
    monkeypatch.setattr(server, "_REVIEW_CACHE", {})
    monkeypatch.setattr(server, "_RATE_LIMIT_BUCKETS", {})
    monkeypatch.setattr(server, "_save_review_cache", lambda: None)
    monkeypatch.setattr(server, "TRUST_PROXY", True)
    monkeypatch.setattr(server, "AI_RATE_LIMIT_PER_HOUR", 2)
    return server.app.test_client()


def test_explain_cache_hit_skips_rate_limit(isolated_ai_env, monkeypatch):
    calls = []

    def fake_deepseek(prompt, system="", **kwargs):
        calls.append((prompt, kwargs))
        return "1. **核心考点**：测试\n2. **排雷**：<script>alert(1)</script>\n\n| A | B |\n|---|---|\n| 1 | 2 |"

    monkeypatch.setattr(server, "call_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "AI_RATE_LIMIT_PER_HOUR", 1)

    payload = {
        "stem": "关于新质生产力的核心标志，下列说法正确的是？",
        "options": {"A": "全要素生产率大幅提升", "B": "传统要素投入增加", "C": "规模扩张", "D": "单一增长"},
        "answer": "A",
        "style": "standard",
    }
    headers = {"X-Forwarded-For": "203.0.113.10"}

    # 第 1 次：未命中缓存 -> 调模型并扣 1 次限流
    r1 = isolated_ai_env.post("/api/politics/explain", json=payload, headers=headers)
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["cached"] is False
    assert d1["style"] == "standard"
    assert "<script>" not in d1["html"]
    assert "&lt;script&gt;" in d1["html"]
    assert "<table>" in d1["html"]
    assert len(calls) == 1

    # 第 2 次：同题同风格命中缓存 -> 即使限流额度已满(1/1)，仍返回 200 且不调模型
    r2 = isolated_ai_env.post("/api/politics/explain", json=payload, headers=headers)
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2["cached"] is True
    assert len(calls) == 1

    # 第 3 次：切换不同风格(未命中缓存) -> 触发限流 429
    r3 = isolated_ai_env.post(
        "/api/politics/explain",
        json={**payload, "style": "concise"},
        headers=headers,
    )
    assert r3.status_code == 429

    # 第 4 次：不同客户端 IP -> 独立限流桶，可正常生成 concise 风格
    r4 = isolated_ai_env.post(
        "/api/politics/explain",
        json={**payload, "style": "concise"},
        headers={"X-Forwarded-For": "203.0.113.11"},
    )
    assert r4.status_code == 200
    assert r4.get_json()["style"] == "concise"
    assert r4.get_json()["cached"] is False
    assert len(calls) == 2


def test_explain_force_bypasses_cache(isolated_ai_env, monkeypatch):
    counter = {"n": 0}

    def fake_deepseek(prompt, system="", **kwargs):
        counter["n"] += 1
        return f"第 {counter['n']} 版讲解"

    monkeypatch.setattr(server, "call_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "AI_RATE_LIMIT_PER_HOUR", 5)

    payload = {
        "stem": "测试强制刷新题干",
        "options": {"A": "甲", "B": "乙", "C": "丙", "D": "丁"},
        "answer": "B",
        "style": "deep",
    }
    r1 = isolated_ai_env.post("/api/politics/explain", json=payload)
    assert r1.status_code == 200
    assert "第 1 版讲解" in r1.get_json()["explanation"]

    r2 = isolated_ai_env.post("/api/politics/explain", json={**payload, "force": True})
    assert r2.status_code == 200
    assert r2.get_json()["cached"] is False
    assert "第 2 版讲解" in r2.get_json()["explanation"]


def test_followup_cache_and_multiturn(isolated_ai_env, monkeypatch):
    prompts = []

    def fake_deepseek(prompt, system="", **kwargs):
        prompts.append(prompt)
        return "这是针对追问的回复\n- 要点1\n- 要点2"

    monkeypatch.setattr(server, "call_deepseek", fake_deepseek)
    monkeypatch.setattr(server, "AI_RATE_LIMIT_PER_HOUR", 1)

    base = {
        "stem": "测试追问题干",
        "options": {"A": "甲", "B": "乙", "C": "丙", "D": "丁"},
        "answer": "A",
        "user_choice": "B",
        "initial_explanation": "初始解析内容",
        "question": "请用简洁表格对比本题最易混淆的 2-3 个概念",
    }
    headers = {"X-Forwarded-For": "198.51.100.5"}

    # 首轮追问：调用模型
    r1 = isolated_ai_env.post("/api/politics/followup", json=base, headers=headers)
    assert r1.status_code == 200
    assert r1.get_json()["cached"] is False
    assert "<li>要点1</li>" in r1.get_json()["html"]
    assert len(prompts) == 1

    # 另一位选了不同选项的同学点同一个通用快捷追问 -> 共享缓存秒回，不消耗额度
    r2 = isolated_ai_env.post(
        "/api/politics/followup",
        json={**base, "user_choice": "C"},
        headers=headers,
    )
    assert r2.status_code == 200
    assert r2.get_json()["cached"] is True
    assert len(prompts) == 1

    # 另一 IP 发送带多轮历史的个性化追问
    r3 = isolated_ai_env.post(
        "/api/politics/followup",
        json={
            **base,
            "question": "那为什么不能选我选的B项？",
            "history": [
                {"role": "user", "content": "概念对比"},
                {"role": "assistant", "content": "对比内容"},
            ],
        },
        headers={"X-Forwarded-For": "198.51.100.6"},
    )
    assert r3.status_code == 200
    assert r3.get_json()["cached"] is False
    assert "此前追问记录" in prompts[-1]
    assert "考生作答】B" in prompts[-1]


def test_followup_validation(isolated_ai_env):
    r_empty = isolated_ai_env.post("/api/politics/followup", json={"stem": "题干", "question": ""})
    assert r_empty.status_code == 400

    r_long = isolated_ai_env.post("/api/politics/followup", json={"stem": "题干", "question": "问" * 301})
    assert r_long.status_code == 400


def test_render_safe_markdown_preserves_blockquote_and_blocks_xss():
    raw = "> 引用原文\n\n正常段落<img src=x onerror=alert(1)>\n第二行"
    rendered = server._render_safe_markdown(raw)
    assert "<blockquote>" in rendered
    assert "<img" not in rendered
    assert "&lt;img" in rendered
    assert "<br" in rendered


def test_cross_worker_disk_cache_sync(tmp_path, monkeypatch):
    cache_file = tmp_path / "review_cache.json"
    monkeypatch.setattr(server, "_REVIEW_CACHE_FILE", str(cache_file))
    monkeypatch.setattr(server, "_REVIEW_CACHE", {})
    monkeypatch.setattr(server, "_REVIEW_CACHE_FILE_SIG", None)

    # 模拟 Worker 1 写入缓存并落盘
    server._review_cache_set("k_shared", {"explanation": "跨进程共享内容"}, ttl=3600)
    assert cache_file.exists()

    # 模拟 Worker 2 初始内存为空且未读过最新磁盘签名
    monkeypatch.setattr(server, "_REVIEW_CACHE", {})
    monkeypatch.setattr(server, "_REVIEW_CACHE_FILE_SIG", None)

    hit = server._review_cache_get("k_shared")
    assert hit == {"explanation": "跨进程共享内容"}

