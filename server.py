#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
考公时政知识库系统 - 后端服务
启动: python server.py
访问: http://localhost:5678

目录结构:
  shizheng_kb/
  ├── server.py          # 本文件
  ├── static/            # 前端静态文件
  │   └── index.html
  └── data/
      ├── news_archive/  # 爬取的新闻 markdown
      ├── daily_reports/ # 日报/周报
      ├── knowledge_db/  # ChromaDB 向量库
      └── pdf_uploads/   # 上传的 PDF 文件
"""

import os
import re
import html
import json
import glob
import time
import hashlib
import secrets
import io
import threading
import logging
import fitz  # PyMuPDF
import requests
import chromadb
import markdown
from flask import Flask, request, jsonify, send_from_directory, send_file
from datetime import datetime, timedelta, timezone
from typing import List
from werkzeug.utils import secure_filename

logger = logging.getLogger("beikaobao")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# 北京时间时区:云端平台(如 Render)默认 UTC,统一用 UTC+8 保证日报/晨读卡日期不错位
CN_TZ = timezone(timedelta(hours=8))


def _now() -> datetime:
    """返回北京时间(UTC+8)当前时间,替代 _now()。"""
    return datetime.now(CN_TZ)

# ========== 路径配置 ==========
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 云端部署时使用 /data 持久化目录，本地开发使用项目内 data/
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
NEWS_ARCHIVE_DIR = os.path.join(DATA_DIR, "news_archive")
DAILY_REPORTS_DIR = os.path.join(DATA_DIR, "daily_reports")
KNOWLEDGE_DB_DIR = os.path.join(DATA_DIR, "knowledge_db")
PDF_UPLOADS_DIR = os.path.join(DATA_DIR, "pdf_uploads")
IMAGE_UPLOADS_DIR = os.path.join(DATA_DIR, "essay_images")
TOPICS_DIR = os.path.join(DATA_DIR, "topics")
MORNING_CARDS_DIR = os.path.join(DATA_DIR, "morning_cards")
STATIC_DIR = os.path.join(BASE_DIR, "static")
ESSAY_VAULT_DIR = os.path.join(BASE_DIR, "essay_vault")
ESSAY_MATERIALS_COLLECTION = "essay_materials"
ESSAY_KNOWLEDGE_DB_DIR = os.path.join(DATA_DIR, "essay_knowledge_db")
ESSAY_TEMP_DIR = os.path.join(DATA_DIR, "essay_temp")
# 真题库运行时根目录:exam_bank/<paper_id>.json(种子) < imported/ < answers/
EXAM_BANK_DIR = os.path.join(DATA_DIR, "exam_bank")

# 确保目录存在
for d in [NEWS_ARCHIVE_DIR, DAILY_REPORTS_DIR, KNOWLEDGE_DB_DIR, PDF_UPLOADS_DIR, IMAGE_UPLOADS_DIR, TOPICS_DIR, MORNING_CARDS_DIR, ESSAY_TEMP_DIR]:
    os.makedirs(d, exist_ok=True)


def _cleanup_old_files(directory: str, max_age_seconds: int = 1800):
    """Remove expired transient uploads so a free deployment does not fill its disk."""
    now = time.time()
    for filepath in glob.glob(os.path.join(directory, "*")):
        try:
            if os.path.isfile(filepath) and now - os.path.getmtime(filepath) > max_age_seconds:
                os.remove(filepath)
        except OSError:
            continue


_cleanup_old_files(ESSAY_TEMP_DIR)
_cleanup_old_files(IMAGE_UPLOADS_DIR)

# 用户数据文件
USER_DATA_FILE = os.path.join(DATA_DIR, "user_data.json")

# ========== 本地开发环境变量 ==========
# 本地调试时把密钥写进项目根目录 .env(已在 .gitignore 中),这里做最小解析,
# 不引入 python-dotenv;已存在的真实环境变量优先,不会被 .env 覆盖。
def _load_local_env(path: str = os.path.join(BASE_DIR, ".env")) -> None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if not key or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[key] = value


_load_local_env()

# ========== API 配置 ==========
SILICONFLOW_API_KEY = os.environ.get("SILICONFLOW_API_KEY", "")
VISION_API_KEY = os.environ.get("VISION_API_KEY", SILICONFLOW_API_KEY)
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = os.environ.get("DEEPSEEK_API_URL", "https://api.deepseek.com/v1/chat/completions")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
# 按任务分模型:REVIEW_MODEL 用于批改(默认跟随 DEEPSEEK_MODEL),
# PREPARE_MODEL 用于审题/要点提取(默认跟随 REVIEW_MODEL,可配 glm-4-flash 等快模型)
REVIEW_MODEL = os.environ.get("REVIEW_MODEL", DEEPSEEK_MODEL)
PREPARE_MODEL = os.environ.get("PREPARE_MODEL", REVIEW_MODEL)
VISION_MODEL = os.environ.get("VISION_MODEL", "Qwen/Qwen3-VL-8B-Instruct")
VISION_API_URL = os.environ.get("VISION_API_URL", "https://api.siliconflow.cn/v1/chat/completions")
VISION_MAX_TOKENS = int(os.environ.get("VISION_MAX_TOKENS", "6144"))

# 嵌入配置：支持 EMBEDDING_API_KEY / EMBEDDING_API_URL / EMBEDDING_MODEL 环境变量；
# 未显式配置时，若视觉或对话端点已指向阿里百炼 DashScope，则自动复用百炼 Key 走 text-embedding-v3（1024 维）
_DASHSCOPE_EMBED_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
_dashscope_key = ""
if VISION_API_KEY and "dashscope.aliyuncs.com" in VISION_API_URL:
    _dashscope_key = VISION_API_KEY
elif DEEPSEEK_API_KEY and "dashscope.aliyuncs.com" in DEEPSEEK_API_URL:
    _dashscope_key = DEEPSEEK_API_KEY

if any(os.environ.get(k) for k in ("EMBEDDING_API_KEY", "EMBEDDING_API_URL", "EMBEDDING_MODEL")):
    EMBEDDING_API_KEY = os.environ.get("EMBEDDING_API_KEY") or _dashscope_key or SILICONFLOW_API_KEY
    EMBEDDING_API_URL = os.environ.get("EMBEDDING_API_URL") or (
        _DASHSCOPE_EMBED_URL if _dashscope_key and not SILICONFLOW_API_KEY else "https://api.siliconflow.cn/v1/embeddings"
    )
    EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL") or (
        "text-embedding-v3" if "dashscope.aliyuncs.com" in EMBEDDING_API_URL else "BAAI/bge-m3"
    )
elif _dashscope_key:
    EMBEDDING_API_KEY = _dashscope_key
    EMBEDDING_API_URL = _DASHSCOPE_EMBED_URL
    EMBEDDING_MODEL = "text-embedding-v3"
else:
    EMBEDDING_API_KEY = SILICONFLOW_API_KEY
    EMBEDDING_API_URL = "https://api.siliconflow.cn/v1/embeddings"
    EMBEDDING_MODEL = "BAAI/bge-m3"

EMBEDDING_DIMENSIONS = int(os.environ.get("EMBEDDING_DIMENSIONS", "1024"))
EMBEDDING_BATCH_SIZE = int(
    os.environ.get("EMBEDDING_BATCH_SIZE", "10" if "dashscope.aliyuncs.com" in EMBEDDING_API_URL else "32")
)

# Rerank 仅在显式配置 RERANK_API_KEY 或走硅基流动嵌入时启用，避免失效旧 Key 拖慢检索
RERANK_API_KEY = os.environ.get(
    "RERANK_API_KEY",
    "" if "dashscope.aliyuncs.com" in EMBEDDING_API_URL else SILICONFLOW_API_KEY,
)
RERANK_MODEL = os.environ.get("RERANK_MODEL", "BAAI/bge-reranker-v2-m3")
RERANK_API_URL = os.environ.get("RERANK_API_URL", "https://api.siliconflow.cn/v1/rerank")

# 仅当部署在可信代理(如 Cloudflare/Render)后才信任转发头,否则限流 IP 可被伪造绕过
_trust_proxy_raw = os.environ.get("TRUST_PROXY", "").strip().lower()
if _trust_proxy_raw:
    TRUST_PROXY = _trust_proxy_raw in {"1", "true", "yes"}
else:
    TRUST_PROXY = (
        os.environ.get("RENDER", "").strip().lower() in {"1", "true"}
        or bool(os.environ.get("RENDER_EXTERNAL_URL", "").strip())
    )
# 手动触发类接口(爬取/生成)的可选访问密钥;未配置时保持开放以兼容现有前端
MANUAL_SECRET = os.environ.get("MANUAL_SECRET", "").strip()


def _env_nonnegative_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


ESSAY_MAX_CHARS = _env_nonnegative_int("ESSAY_MAX_CHARS", 12000)
AI_RATE_LIMIT_PER_HOUR = _env_nonnegative_int("AI_RATE_LIMIT_PER_HOUR", 60)
OCR_RATE_LIMIT_PER_HOUR = _env_nonnegative_int("OCR_RATE_LIMIT_PER_HOUR", 120)
CRAWL_RATE_LIMIT_PER_HOUR = _env_nonnegative_int("CRAWL_RATE_LIMIT_PER_HOUR", 4)
_RATE_LIMIT_BUCKETS = {}
_RATE_LIMIT_LOCK = threading.Lock()

_AI_RATE_LIMIT_PATHS = frozenset({
    "/api/pdf/extract",
    "/api/pdf/check",
    "/api/pdf/questions/analyze",
    "/api/query/explain",
    "/api/essay/review",
    "/api/essay/assist",
    "/api/essay/polish",
    "/api/essay/extract-topic",
    "/api/essay/full-review",
    "/api/essay/compare",
    "/api/essay/image-review",
})
_OCR_RATE_LIMIT_PATHS = frozenset({"/api/essay/ocr-image"})
_CRAWL_RATE_LIMIT_PATHS = frozenset({"/api/crawl"})


def _request_client_ip() -> str:
    if TRUST_PROXY:
        forwarded = request.headers.get("CF-Connecting-IP", "").strip()
        if not forwarded:
            forwarded = (
                request.headers.get("X-Forwarded-For", "")
                .split(",", 1)[0]
                .strip()
            )
        if forwarded:
            return forwarded[:64]
    return (request.remote_addr or "unknown")[:64]


def _enforce_rate_limit(scope: str, limit: int, window_seconds: int = 3600):
    if limit <= 0:
        return None
    now = time.monotonic()
    key = (scope, _request_client_ip())
    cutoff = now - window_seconds
    with _RATE_LIMIT_LOCK:
        hits = [
            timestamp
            for timestamp in _RATE_LIMIT_BUCKETS.get(key, ())
            if timestamp > cutoff
        ]
        if len(hits) >= limit:
            retry_after = max(1, int(window_seconds - (now - hits[0])) + 1)
            _RATE_LIMIT_BUCKETS[key] = hits
            response = jsonify({
                "error": f"请求过于频繁，请{retry_after}秒后再试",
                "retry_after": retry_after,
            })
            response.status_code = 429
            response.headers["Retry-After"] = str(retry_after)
            return response
        hits.append(now)
        _RATE_LIMIT_BUCKETS[key] = hits
        if len(_RATE_LIMIT_BUCKETS) > 2048:
            stale_keys = [
                bucket_key
                for bucket_key, values in _RATE_LIMIT_BUCKETS.items()
                if not values or values[-1] <= cutoff
            ]
            for bucket_key in stale_keys:
                _RATE_LIMIT_BUCKETS.pop(bucket_key, None)
            if len(_RATE_LIMIT_BUCKETS) > 2048:
                oldest_key = min(
                    _RATE_LIMIT_BUCKETS,
                    key=lambda bucket_key: _RATE_LIMIT_BUCKETS[bucket_key][-1],
                )
                _RATE_LIMIT_BUCKETS.pop(oldest_key, None)
    return None


def enforce_expensive_api_rate_limits():
    if request.method != "POST":
        return None
    path = request.path.rstrip("/") or "/"
    if path in _OCR_RATE_LIMIT_PATHS:
        return _enforce_rate_limit("ocr", OCR_RATE_LIMIT_PER_HOUR)
    if path in _CRAWL_RATE_LIMIT_PATHS:
        return _enforce_rate_limit("crawl", CRAWL_RATE_LIMIT_PER_HOUR)
    if path in _AI_RATE_LIMIT_PATHS:
        return _enforce_rate_limit("ai", AI_RATE_LIMIT_PER_HOUR)
    # 真题库的写接口(生成答案/仿写/导入)全部走 AI 限流桶,前缀判断避免逐条枚举
    if path.startswith("/api/exam/"):
        return _enforce_rate_limit("ai", AI_RATE_LIMIT_PER_HOUR)
    return None


# GitHub 自动同步配置
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "zt130035-lang/shizheng-kb")

# 嵌入向量本地缓存（按文本md5），避免重建时重复请求同一段文本
_EMBED_CACHE = {}
_EMBED_CACHE_LOCK = threading.Lock()

app = Flask(__name__, static_folder=STATIC_DIR)
app.before_request(enforce_expensive_api_rate_limits)
# 全局上传大小上限,兜底各路由的显式检查
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024


@app.errorhandler(413)
def _too_large(_err):
    return jsonify({"error": "上传文件过大,超过30MB限制"}), 413


def _check_cron_secret():
    """统一校验 cron 管理接口密钥;未配置时直接拒绝,避免接口裸奔。"""
    if not CRON_SECRET:
        return jsonify({"error": "cron service is not configured"}), 503
    provided = (
        request.headers.get("X-Cron-Secret", "").strip()
        or request.args.get("secret", "").strip()
    )
    if not provided or not secrets.compare_digest(provided, CRON_SECRET):
        return jsonify({"error": "unauthorized"}), 401
    return None


def _require_manual_access():
    """手动触发类接口的可选鉴权:配置了 MANUAL_SECRET 才要求携带密钥。"""
    if not MANUAL_SECRET:
        return None
    provided = (
        request.headers.get("X-Manual-Secret", "").strip()
        or request.args.get("secret", "").strip()
    )
    if not provided or not secrets.compare_digest(provided, MANUAL_SECRET):
        return jsonify({"error": "unauthorized"}), 401
    return None


@app.route("/api/health", methods=["GET"])
def api_health():
    version = (
        os.environ.get("RENDER_GIT_COMMIT")
        or os.environ.get("APP_VERSION")
        or "dev"
    )[:12]
    return jsonify({
        "status": "ok",
        "service": "beikaobao",
        "version": version,
        "models": {
            "review": REVIEW_MODEL,
            "prepare": PREPARE_MODEL,
            "vision": VISION_MODEL,
            "embedding": EMBEDDING_MODEL,
        },
        "limits": {
            "essay_max_chars": ESSAY_MAX_CHARS,
            "ai_per_hour": AI_RATE_LIMIT_PER_HOUR,
            "ocr_per_hour": OCR_RATE_LIMIT_PER_HOUR,
        },
    })

# ========== 工具函数 ==========

_GIT_SYNC_LOCK = threading.Lock()
SYNC_STATE_FILE = os.path.join(DATA_DIR, ".sync_state.json")


def _load_sync_state() -> dict:
    try:
        with open(SYNC_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_sync_state(state: dict):
    try:
        with open(SYNC_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
    except OSError as e:
        print(f"[GIT-SYNC] 保存同步状态失败: {e}")


def _collect_sync_files() -> list:
    """收集需要推送到 GitHub 的数据文件(本地绝对路径, 仓库相对路径)。

    真题库三层(种子 / imported / answers)一并同步: Render 免费版 /data 不持久,
    生成的参考答案和导入的整卷只能靠仓库恢复; jobs/ 下的任务进度不参与同步。"""
    sync_files = []

    # 新闻归档
    for f in glob.glob(os.path.join(NEWS_ARCHIVE_DIR, "*.md")):
        sync_files.append((f, f"data/news_archive/{os.path.basename(f)}"))

    # 日报
    for f in glob.glob(os.path.join(DAILY_REPORTS_DIR, "*.md")):
        sync_files.append((f, f"data/daily_reports/{os.path.basename(f)}"))

    # 时政热点专题
    for f in glob.glob(os.path.join(TOPICS_DIR, "*.md")):
        sync_files.append((f, f"data/topics/{os.path.basename(f)}"))

    # 时政晨读卡
    for f in glob.glob(os.path.join(MORNING_CARDS_DIR, "*.json")):
        sync_files.append((f, f"data/morning_cards/{os.path.basename(f)}"))

    # 题库 JSON
    pdf_q_dir = os.path.join(DATA_DIR, "pdf_questions")
    if os.path.isdir(pdf_q_dir):
        for f in glob.glob(os.path.join(pdf_q_dir, "*.json")):
            sync_files.append((f, f"data/pdf_questions/{os.path.basename(f)}"))

    # 真题库: 种子卷 + 用户导入 + AI 答案覆盖
    if os.path.isdir(EXAM_BANK_DIR):
        for f in sorted(glob.glob(os.path.join(EXAM_BANK_DIR, "*.json"))):
            sync_files.append((f, f"data/exam_bank/{os.path.basename(f)}"))
        for layer in ("imported", "answers"):
            for f in sorted(glob.glob(os.path.join(EXAM_BANK_DIR, layer, "*.json"))):
                sync_files.append((f, f"data/exam_bank/{layer}/{os.path.basename(f)}"))

    return sync_files


def git_sync_to_github(message: str = "auto: sync data"):
    """将数据文件增量同步到GitHub(通过API,无需本地git)。
    内容未变化的文件复用已上传的 blob sha,只为新增/变更文件发请求。"""
    if not GITHUB_TOKEN:
        print("[GIT-SYNC] 未配置 GITHUB_TOKEN，跳过同步")
        return False

    import base64
    api_base = f"https://api.github.com/repos/{GITHUB_REPO}"
    headers = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json"
    }

    # 收集需要同步的文件
    sync_files = _collect_sync_files()

    if not sync_files:
        print("[GIT-SYNC] 无文件需要同步")
        return True

    # 获取最新 commit SHA（main 分支）
    try:
        ref_resp = requests.get(f"{api_base}/git/ref/heads/main", headers=headers, timeout=15)
        if ref_resp.status_code != 200:
            print(f"[GIT-SYNC] 获取ref失败: {ref_resp.status_code}")
            return False
        latest_commit_sha = ref_resp.json()["object"]["sha"]

        # 获取该 commit 的 tree
        commit_resp = requests.get(f"{api_base}/git/commits/{latest_commit_sha}", headers=headers, timeout=15)
        base_tree_sha = commit_resp.json()["tree"]["sha"]
    except Exception as e:
        print(f"[GIT-SYNC] 获取仓库信息失败: {e}")
        return False

    # 增量同步:内容未变化的文件复用已上传的 blob,只为新增/变更文件发请求
    with _GIT_SYNC_LOCK:
        state = _load_sync_state()
        tree_entries = {}
        pending = []
        for local_path, repo_path in sync_files:
            try:
                with open(local_path, "rb") as f:
                    content = f.read()
            except OSError as e:
                print(f"[GIT-SYNC] 读取失败 {repo_path}: {e}")
                continue
            digest = hashlib.sha256(content).hexdigest()
            cached = state.get(repo_path)
            if cached and isinstance(cached, dict) and cached.get("sha256") == digest and cached.get("blob_sha"):
                tree_entries[repo_path] = cached["blob_sha"]
            else:
                pending.append((local_path, repo_path, content, digest))

        if not pending:
            print("[GIT-SYNC] 无文件变更,跳过同步")
            return True

        # 仅为变更文件创建 blob
        for local_path, repo_path, content, digest in pending:
            try:
                b64_content = base64.b64encode(content).decode("utf-8")
                blob_resp = requests.post(
                    f"{api_base}/git/blobs",
                    headers=headers,
                    json={"content": b64_content, "encoding": "base64"},
                    timeout=30
                )
                if blob_resp.status_code == 201:
                    blob_sha = blob_resp.json()["sha"]
                    tree_entries[repo_path] = blob_sha
                    state[repo_path] = {"sha256": digest, "blob_sha": blob_sha}
                else:
                    print(f"[GIT-SYNC] 上传blob失败 {repo_path}: HTTP {blob_resp.status_code}")
            except Exception as e:
                print(f"[GIT-SYNC] 上传blob失败 {repo_path}: {e}")

        if not tree_entries:
            print("[GIT-SYNC] 无文件上传成功")
            return False

        tree_items = [
            {"path": path, "mode": "100644", "type": "blob", "sha": sha}
            for path, sha in tree_entries.items()
        ]

    # 创建新 tree
    try:
        tree_resp = requests.post(
            f"{api_base}/git/trees",
            headers=headers,
            json={"base_tree": base_tree_sha, "tree": tree_items},
            timeout=30
        )
        if tree_resp.status_code != 201:
            print(f"[GIT-SYNC] 创建tree失败: {tree_resp.text[:200]}")
            return False
        new_tree_sha = tree_resp.json()["sha"]
    except Exception as e:
        print(f"[GIT-SYNC] 创建tree异常: {e}")
        return False

    # 创建 commit
    try:
        commit_data = {
            "message": message,
            "tree": new_tree_sha,
            "parents": [latest_commit_sha]
        }
        commit_resp = requests.post(
            f"{api_base}/git/commits",
            headers=headers,
            json=commit_data,
            timeout=15
        )
        if commit_resp.status_code != 201:
            print(f"[GIT-SYNC] 创建commit失败: {commit_resp.text[:200]}")
            return False
        new_commit_sha = commit_resp.json()["sha"]
    except Exception as e:
        print(f"[GIT-SYNC] 创建commit异常: {e}")
        return False

    # 更新 ref 指向新 commit
    try:
        ref_update = requests.patch(
            f"{api_base}/git/refs/heads/main",
            headers=headers,
            json={"sha": new_commit_sha},
            timeout=15
        )
        if ref_update.status_code == 200:
            _save_sync_state(state)
            print(f"[GIT-SYNC] ✅ 同步成功！{len(pending)}个文件变更已推送")
            return True
        else:
            print(f"[GIT-SYNC] 更新ref失败: {ref_update.text[:200]}")
            return False
    except Exception as e:
        print(f"[GIT-SYNC] 更新ref异常: {e}")
        return False

def get_embedding(texts: List[str]) -> List[List[float]]:
    """调用配置的 OpenAI 兼容嵌入接口（阿里百炼/SiliconFlow 等）获取文本向量。带本地缓存与分批重试。"""
    if not texts:
        return []
    # 未配置嵌入密钥时直接返回空让调用方降级,不做无谓重试
    if not EMBEDDING_API_KEY:
        return []

    # 先查缓存（包含模型名避免切换模型时混用），命中的直接复用，未命中的才请求
    keys = [hashlib.md5(f"{EMBEDDING_MODEL}\0{t}".encode("utf-8")).hexdigest() for t in texts]
    cached = {}
    misses, miss_idx = [], []
    with _EMBED_CACHE_LOCK:
        for i, (t, k) in enumerate(zip(texts, keys)):
            if k in _EMBED_CACHE:
                cached[i] = _EMBED_CACHE[k]
            else:
                misses.append(t)
                miss_idx.append(i)

    if misses:
        fresh = _embedding_request(misses)
        if not fresh or len(fresh) != len(misses):
            # 整批失败：若全部都靠这次请求，则返回空；否则放弃保证完整性也返回空
            return []
        for local_i, emb in zip(miss_idx, fresh):
            cached[local_i] = emb
            with _EMBED_CACHE_LOCK:
                _EMBED_CACHE[keys[local_i]] = emb

    return [cached[i] for i in range(len(texts))]


def _embedding_request(texts: List[str]) -> List[List[float]]:
    """按提供商批次上限分批发起嵌入请求（如百炼单次上限 10 条），失败时指数退避重试。"""
    headers = {
        "Authorization": f"Bearer {EMBEDDING_API_KEY}",
        "Content-Type": "application/json"
    }
    batch_size = max(1, EMBEDDING_BATCH_SIZE)
    all_embeddings: List[List[float]] = []
    for start in range(0, len(texts), batch_size):
        batch = texts[start:start + batch_size]
        payload = {"model": EMBEDDING_MODEL, "input": batch, "encoding_format": "float"}
        if "dashscope.aliyuncs.com" in EMBEDDING_API_URL and EMBEDDING_DIMENSIONS > 0:
            payload["dimensions"] = EMBEDDING_DIMENSIONS
        last_err = None
        batch_result = None
        for attempt in range(3):
            try:
                resp = requests.post(EMBEDDING_API_URL, headers=headers, json=payload, timeout=30)
                if resp.status_code in (401, 403):
                    print(f"[Embedding Error] auth failed status={resp.status_code} model={EMBEDDING_MODEL}")
                    return []
                resp.raise_for_status()
                items = resp.json().get("data") or []
                items = sorted(items, key=lambda item: item.get("index", 0))
                batch_result = [item["embedding"] for item in items]
                break
            except Exception as e:
                last_err = e
                if attempt < 2:
                    time.sleep(1.5 * (2 ** attempt))  # 1.5s, 3s
        if not batch_result or len(batch_result) != len(batch):
            print(f"[Embedding Error] {last_err}")
            return []
        all_embeddings.extend(batch_result)
    return all_embeddings


def rerank_documents(query: str, documents: List[str], top_n: int = 5) -> List[dict]:
    """用 rerank 模型对候选文档重排序。
    返回 [{'index': 原始下标, 'score': 相关性分数}, ...] 按分数降序。
    未配置 RERANK_API_KEY 或失败时返回空列表，调用方应回退到原始向量顺序。"""
    if not documents or not RERANK_API_KEY:
        return []
    headers = {
        "Authorization": f"Bearer {RERANK_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": RERANK_MODEL,
        "query": query,
        "documents": documents,
        "top_n": min(top_n, len(documents)),
    }
    for attempt in range(3):
        try:
            resp = requests.post(RERANK_API_URL, headers=headers, json=payload, timeout=30)
            if resp.status_code in (401, 403):
                print(f"[Rerank Error] auth failed status={resp.status_code}")
                return []
            resp.raise_for_status()
            results = resp.json().get("results", [])
            return [{"index": r["index"], "score": round(r.get("relevance_score", 0.0), 4)} for r in results]
        except Exception as e:
            if attempt < 2:
                time.sleep(1.5 * (2 ** attempt))
            else:
                print(f"[Rerank Error] {e}")
    return []


def _chroma_settings():
    # 关闭匿名遥测,避免 posthog 版本不兼容导致启动报错;也省一次外部请求
    try:
        return chromadb.config.Settings(anonymized_telemetry=False)
    except Exception:
        return None


def get_chroma_client():
    global _client_singleton
    if _client_singleton is None:
        _client_singleton = chromadb.PersistentClient(
            path=KNOWLEDGE_DB_DIR, settings=_chroma_settings()
        )
    return _client_singleton


_client_singleton = None
_essay_client_singleton = None


def get_essay_chroma_client():
    """Use a separate store so rebuilding essay materials cannot damage the legacy KB."""
    global _essay_client_singleton
    os.makedirs(ESSAY_KNOWLEDGE_DB_DIR, exist_ok=True)
    if _essay_client_singleton is None:
        _essay_client_singleton = chromadb.PersistentClient(
            path=ESSAY_KNOWLEDGE_DB_DIR, settings=_chroma_settings()
        )
    return _essay_client_singleton


# ========== 新闻爬取共享管线 ==========
# 扩充后的时政新闻源（priority 越小越权威，排序靠前）
NEWS_SOURCES = [
    ("求是网", "http://www.qstheory.cn/", 1),
    ("人民网", "http://politics.people.com.cn/", 2),
    ("新华网", "http://www.xinhuanet.com/politics/", 3),
    ("半月谈", "http://www.banyuetan.org/", 2),
    ("光明网时评", "https://guancha.gmw.cn/", 4),
    ("央视网", "http://news.cctv.com/", 5),
]

CRAWL_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'Accept': 'text/html,application/xhtml+xml',
    'Accept-Language': 'zh-CN,zh;q=0.9',
}


def fetch_news_from_sources(log_prefix: str = "CRAWL", per_source: int = 15) -> list:
    """从所有新闻源抓取标题，去重并按权威度排序。
    返回 [(title, {"source":..., "url":...}), ...]"""
    from urllib.parse import urljoin
    from bs4 import BeautifulSoup

    all_news = {}
    priority = {}
    for name, base_url, prio in NEWS_SOURCES:
        priority[name] = prio
        try:
            resp = requests.get(base_url, timeout=15, headers=CRAWL_HEADERS)
            if resp.status_code == 200:
                resp.encoding = 'utf-8'
                soup = BeautifulSoup(resp.text, 'html.parser')
                count = 0
                for a in soup.find_all('a', href=True):
                    text = a.get_text(strip=True)
                    href = a['href']
                    if 15 < len(text) < 100 and re.search(r'[一-鿿]', text):
                        exclude = ['登录', '注册', '搜索', '首页', '上一页', '下一页', '评论']
                        if not any(kw in text for kw in exclude):
                            if href.startswith('//'):
                                href = 'http:' + href
                            elif href.startswith('/'):
                                href = urljoin(base_url, href)
                            elif not href.startswith('http'):
                                href = urljoin(base_url, href)
                            if text not in all_news and count < per_source:
                                all_news[text] = {"source": name, "url": href}
                                count += 1
                print(f"[{log_prefix}] {name}: {count} 条")
        except Exception as e:
            print(f"[{log_prefix}] {name} 失败: {e}")

    if not all_news:
        return []
    sorted_news = sorted(all_news.items(), key=lambda x: priority.get(x[1]["source"], 99))
    return sorted_news


def build_topic_digest(log_prefix: str = "CRAWL", max_archives: int = 30) -> str:
    """聚合近期归档新闻，让AI生成「时政热点专题素材包」并落盘。
    返回生成的专题文件名（失败返回空串）。"""
    files = sorted(glob.glob(os.path.join(NEWS_ARCHIVE_DIR, "*.md")), reverse=True)[:max_archives]
    if not files:
        print(f"[{log_prefix}] 无归档，跳过专题聚合")
        return ""

    # 汇总归档标题与要点
    titles = []
    for fp in files:
        name = os.path.basename(fp)
        m = re.match(r'\d{4}-\d{2}-\d{2}_\d+_(.+)\.md', name)
        if m:
            titles.append(m.group(1))
    if not titles:
        return ""

    titles_text = "\n".join(f"- {t}" for t in titles[:30])
    prompt = f"""以下是近期时政新闻标题。请你按「考公时政主题」对它们归类，提炼出 3-5 个高频热点专题，每个专题输出一份可直接背诵的素材包。

【近期新闻标题】
{titles_text}

请按以下 Markdown 格式输出（每个专题一节）：

## 专题：[主题名，如 新质生产力 / 乡村振兴 / 基层治理]

**📖 背景概述**
[3-4句说清这个主题的来龙去脉和重要性]

**🎯 核心官方表述**
- [可直接引用的规范表述1]
- [规范表述2]
- [规范表述3]

**📌 可用案例**
- [关联的新闻事件/数据]

**✍️ 申论金句**
- [适合写进文章的句子1]
- [句子2]

**🧩 行测考点**
- [可能的客观题考查角度]

---
（重复以上结构输出每个专题）"""

    digest = call_deepseek(prompt, "你是公考时政教研专家，擅长把零散新闻归纳成可背诵的主题素材包。表述权威、贴合考点。")
    if not digest or digest.startswith("AI调用失败"):
        print(f"[{log_prefix}] 专题聚合失败")
        return ""

    today = _now().strftime("%Y-%m-%d")
    fname = f"topics_{today}.md"
    fpath = os.path.join(TOPICS_DIR, fname)
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(f"# 🔥 {today} 时政热点专题\n\n")
        f.write(f"> 由近 {len(titles)} 条时政新闻智能聚合而成\n\n")
        f.write(digest)
    print(f"[{log_prefix}] 专题素材包已生成: {fname}")
    return fname


def build_morning_card(log_prefix: str = "CRON") -> dict:
    """生成「3分钟晨读卡」：当天最该记的3条时政+1句金句+1道自测题。
    返回结构化 dict（含 markdown 与 bark 推送文本），失败返回 {}。"""
    today = _now().strftime("%Y-%m-%d")
    # 优先用当天归档，没有则用最近的
    files = sorted(glob.glob(os.path.join(NEWS_ARCHIVE_DIR, f"{today}_*.md")), reverse=True)
    if not files:
        files = sorted(glob.glob(os.path.join(NEWS_ARCHIVE_DIR, "*.md")), reverse=True)[:8]
    if not files:
        print(f"[{log_prefix}] 无归档，跳过晨读卡")
        return {}

    # 汇总素材（标题+正文片段）
    materials = []
    for fp in files[:8]:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                materials.append(f.read()[:600])
        except Exception:
            continue
    material_text = "\n\n---\n\n".join(materials)

    prompt = f"""下面是今天的时政新闻素材。请你为备考公务员的考生制作一张「3分钟晨读卡」，内容要精炼、好记、适合通勤路上速览。

【今日时政素材】
{material_text}

请严格输出 JSON（不要任何额外文字、不要代码块包裹）：
{{
  "points": [
    {{"title": "最该记的时政点1（15字内）", "detail": "一句话核心内容（40字内，含关键数据/表述）"}},
    {{"title": "时政点2", "detail": "..."}},
    {{"title": "时政点3", "detail": "..."}}
  ],
  "golden_sentence": "1句可直接用于申论的规范金句（30-50字）",
  "quiz": {{
    "question": "1道与今日时政相关的单选题题干",
    "options": {{"A": "选项A", "B": "选项B", "C": "选项C", "D": "选项D"}},
    "answer": "正确选项字母",
    "explain": "一句话解析"
  }}
}}"""
    raw = call_deepseek(prompt, "你是公考时政辅导专家，擅长把时政浓缩成易记的晨读卡。表述权威精炼。只输出合法JSON。")
    card = _parse_json_loose(raw)
    if not card or "points" not in card:
        print(f"[{log_prefix}] 晨读卡生成失败")
        return {}

    # 强制精简到3条，保证"3分钟"可读性
    card["points"] = card.get("points", [])[:3]
    card["date"] = today

    # 组织 markdown（前端展示用）
    md_lines = [f"# ☀️ {today} 时政晨读卡\n"]
    md_lines.append("## 📌 今日必记")
    for i, p in enumerate(card.get("points", []), 1):
        md_lines.append(f"{i}. **{p.get('title','')}** — {p.get('detail','')}")
    md_lines.append(f"\n## 💎 今日金句\n> {card.get('golden_sentence','')}")
    quiz = card.get("quiz", {})
    if quiz:
        md_lines.append("\n## ❓ 今日自测")
        md_lines.append(f"{quiz.get('question','')}\n")
        for k in ["A", "B", "C", "D"]:
            if k in quiz.get("options", {}):
                md_lines.append(f"- {k}. {quiz['options'][k]}")
        md_lines.append(f"\n<details><summary>查看答案</summary>\n\n**答案：{quiz.get('answer','')}** — {quiz.get('explain','')}\n\n</details>")
    card["markdown"] = "\n".join(md_lines)

    # 组织 Bark 推送文本（纯文本、精简）
    bark_lines = ["📌 今日必记"]
    for i, p in enumerate(card.get("points", []), 1):
        bark_lines.append(f"{i}. {p.get('title','')}：{p.get('detail','')}")
    bark_lines.append(f"\n💎 金句：{card.get('golden_sentence','')}")
    if quiz:
        opts = " ".join(f"{k}.{v}" for k, v in quiz.get("options", {}).items())
        bark_lines.append(f"\n❓ 自测：{quiz.get('question','')}\n{opts}\n（答案见App）")
    card["bark_body"] = "\n".join(bark_lines)

    # 落盘 JSON
    fpath = os.path.join(MORNING_CARDS_DIR, f"card_{today}.json")
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)
    print(f"[{log_prefix}] 晨读卡已生成: card_{today}.json")
    return card


def send_bark(title: str, body: str, group: str = "考公时政") -> bool:
    """发送 Bark 推送，成功返回 True。Bark key 必须通过环境变量 BARK_DEVICE_KEY 配置。"""
    bark_key = os.environ.get("BARK_DEVICE_KEY", "").strip()
    bark_server = os.environ.get("BARK_SERVER", "https://api.day.app").rstrip("/")
    if not bark_key:
        print("[BARK] 未配置 BARK_DEVICE_KEY，跳过推送")
        return False
    try:
        resp = requests.post(f"{bark_server}/{bark_key}", json={
            "title": title,
            "body": body[:3500],
            "group": group,
        }, timeout=10)
        if resp.status_code >= 400:
            print(f"[BARK] 推送失败: HTTP {resp.status_code} {resp.text[:200]}")
            return False
        return True
    except Exception as e:
        print(f"[BARK] 推送失败: {e}")
        return False

def call_deepseek(prompt: str, system: str = "", timeout: int = 120, max_tokens: int = None, model: str = None) -> str:
    """调用 OpenAI 兼容的 chat/completions 接口(默认 DeepSeek)。
    timeout 默认 120s(长批改任务请显式传更大的值);
    max_tokens 传值时限制输出长度,避免长输出被截断;
    model 传值时覆盖全局 DEEPSEEK_MODEL(用于审题/批改分模型)。"""
    headers = {
        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
        "Content-Type": "application/json"
    }
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload = {"model": model or DEEPSEEK_MODEL, "messages": messages, "temperature": 0.3}
    if max_tokens:
        payload["max_tokens"] = max_tokens
    try:
        resp = requests.post(
            DEEPSEEK_API_URL,
            headers=headers, json=payload, timeout=timeout
        )
        if resp.status_code >= 400:
            detail = resp.text[:500] if resp.text else ""
            return f"AI调用失败: HTTP {resp.status_code}，模型={model or DEEPSEEK_MODEL}，{detail}"
        return resp.json()["choices"][0]["message"]["content"]
    except Exception as e:
        return f"AI调用失败: {e}"


def chunk_text(text: str, chunk_size: int = 500, overlap: int = 100) -> List[str]:
    """将长文本按自然边界(段落/句号)分块,避免在句子中间硬切。
    overlap 参数保留以兼容调用方;超长单元(如无标点的长段落)才硬切。"""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]

    units = [u.strip() for u in re.split(r"\n|(?<=[。！？；;])", text) if u.strip()]
    chunks = []
    current = ""
    for unit in units:
        if len(unit) > chunk_size:
            if current:
                chunks.append(current)
                current = ""
            for start in range(0, len(unit), chunk_size):
                chunks.append(unit[start:start + chunk_size])
            continue
        if len(current) + len(unit) <= chunk_size:
            current += unit
        else:
            if current:
                chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    return chunks


def _parse_note_frontmatter(content: str) -> dict:
    """Read simple Obsidian frontmatter without adding a YAML dependency."""
    match = re.match(r"^\ufeff?---\s*\n([\s\S]*?)\n---\s*", content)
    if not match:
        return {}
    result = {}
    for line in match.group(1).splitlines():
        item = re.match(r"^([A-Za-z_][\w-]*):\s*(.*?)\s*$", line)
        if item:
            result[item.group(1)] = item.group(2).strip().strip("'\"")
    return result


def _essay_source_files() -> list:
    """Return high-value essay sources; news archives remain the fallback source."""
    files = []
    for directory in [TOPICS_DIR, DAILY_REPORTS_DIR]:
        files.extend(glob.glob(os.path.join(directory, "*.md")))

    # Read only curated Obsidian folders so the linked raw data is not indexed twice.
    for subdir in ["评分标准", "批改风格", "批改案例", "素材", "问题标签"]:
        files.extend(glob.glob(os.path.join(ESSAY_VAULT_DIR, subdir, "*.md")))
    return sorted(set(files))


def _essay_source_kind(filepath: str) -> str:
    normalized = os.path.normcase(filepath)
    if normalized.startswith(os.path.normcase(TOPICS_DIR)):
        return "topic"
    if normalized.startswith(os.path.normcase(DAILY_REPORTS_DIR)):
        return "daily_report"
    return "obsidian"


def _essay_section_kind(title: str) -> str:
    if any(word in title for word in ("评分", "规则", "总则", "风格")):
        return "rubric"
    if any(word in title for word in ("金句", "规范", "表述", "语言")):
        return "expression"
    if any(word in title for word in ("案例", "事例", "实践")):
        return "case"
    if any(word in title for word in ("问题", "原因", "影响", "背景")):
        return "analysis"
    if any(word in title for word in ("对策", "措施", "路径", "建议")):
        return "solution"
    return "material"


def _essay_section_chunks(content: str) -> list:
    """Split Markdown by headings while retaining section context."""
    lines = content.splitlines()
    sections = []
    current_title = "正文"
    current_lines = []
    for line in lines:
        heading = re.match(r"^\s{0,3}#{1,3}\s+(.+?)\s*$", line)
        if heading:
            if current_lines and "\n".join(current_lines).strip():
                sections.append((current_title, "\n".join(current_lines).strip()))
            current_title = heading.group(1).strip()
            current_lines = [line]
        else:
            current_lines.append(line)
    if current_lines and "\n".join(current_lines).strip():
        sections.append((current_title, "\n".join(current_lines).strip()))

    if not sections:
        sections = [("正文", content.strip())]

    result = []
    for section_index, (title, body) in enumerate(sections):
        for chunk_index, chunk in enumerate(chunk_text(body, chunk_size=700, overlap=120)):
            result.append({
                "section": title,
                "section_kind": _essay_section_kind(title),
                "section_index": section_index,
                "chunk_index": chunk_index,
                "text": chunk,
            })
    return result


_GUIDANCE_CACHE = {"key": None, "content": ""}


# 批改缓存:完全相同的输入在 TTL 内直接返回,重复提交/重复练习秒回。
# 内存 + 磁盘双写(原子落盘、多 worker 按 mtime 合并同步),重启进程或跨 Gunicorn worker 不丢缓存。
_REVIEW_CACHE = {}
_REVIEW_CACHE_LOCK = threading.Lock()
_REVIEW_CACHE_FILE = os.path.join(DATA_DIR, "review_cache.json")
_REVIEW_CACHE_FILE_SIG = None
_REVIEW_CACHE_TTL = int(os.environ.get("REVIEW_CACHE_TTL", "600"))
# 审题要点缓存:同一试卷换作答复用时复用,价值高,用长 TTL
_PREPARE_CACHE_TTL = int(os.environ.get("PREPARE_CACHE_TTL", "86400"))
# 政治理论单题 AI 讲题/快捷追问稳定性高,默认共享 7 天
_POLITICS_AI_CACHE_TTL = int(os.environ.get("POLITICS_AI_CACHE_TTL", str(7 * 86400)))
_REVIEW_CACHE_MAX = int(os.environ.get("REVIEW_CACHE_MAX", "400"))


def _read_review_cache_disk():
    """读取磁盘缓存中未过期的条目，返回 (sig, dict)。"""
    try:
        st = os.stat(_REVIEW_CACHE_FILE)
        sig = (st.st_mtime_ns, st.st_size)
        with open(_REVIEW_CACHE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None, {}
    if not isinstance(raw, dict):
        return sig, {}
    now = time.time()
    loaded = {}
    for key, entry in raw.items():
        if not isinstance(entry, dict) or "payload" not in entry:
            continue
        try:
            exp = float(entry.get("exp", 0))
            ts = float(entry.get("ts", 0))
        except (TypeError, ValueError):
            continue
        if exp > now:
            loaded[key] = (ts, entry["payload"], exp)
    return sig, loaded


def _sync_review_cache_from_disk(force: bool = False):
    """检测磁盘缓存文件变化并合并其他 worker 写入的新条目。"""
    global _REVIEW_CACHE_FILE_SIG
    try:
        st = os.stat(_REVIEW_CACHE_FILE)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return 0
    if not force and sig == _REVIEW_CACHE_FILE_SIG:
        return 0
    disk_sig, loaded = _read_review_cache_disk()
    if disk_sig is None:
        return 0
    merged = 0
    with _REVIEW_CACHE_LOCK:
        for key, entry in loaded.items():
            cur = _REVIEW_CACHE.get(key)
            if cur is None or entry[2] > cur[2]:
                _REVIEW_CACHE[key] = entry
                merged += 1
        _REVIEW_CACHE_FILE_SIG = disk_sig
    return merged


def _load_review_cache():
    """启动时从磁盘加载持久化缓存,丢弃已过期条目。"""
    count = _sync_review_cache_from_disk(force=True)
    if count:
        print(f"[CACHE] 已加载 {count} 条批改缓存")


def _save_review_cache():
    """原子落盘:合并磁盘上其他 worker 的条目后写入唯一临时文件再 rename,避免多 worker 互相覆盖。"""
    global _REVIEW_CACHE_FILE_SIG
    _, disk_loaded = _read_review_cache_disk()
    now = time.time()
    with _REVIEW_CACHE_LOCK:
        merged = dict(disk_loaded)
        for key, entry in _REVIEW_CACHE.items():
            if entry[2] > now:
                cur = merged.get(key)
                if cur is None or entry[2] >= cur[2]:
                    merged[key] = entry
        if len(merged) > _REVIEW_CACHE_MAX:
            keep_keys = sorted(merged.keys(), key=lambda k: merged[k][0], reverse=True)[:_REVIEW_CACHE_MAX]
            merged = {k: merged[k] for k in keep_keys}
        _REVIEW_CACHE.clear()
        _REVIEW_CACHE.update(merged)
        snapshot = dict(merged)
    data = {
        key: {"ts": ts, "exp": exp, "payload": payload}
        for key, (ts, payload, exp) in snapshot.items()
        if exp > now
    }
    tmp = f"{_REVIEW_CACHE_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _REVIEW_CACHE_FILE)
        st = os.stat(_REVIEW_CACHE_FILE)
        _REVIEW_CACHE_FILE_SIG = (st.st_mtime_ns, st.st_size)
    except OSError as e:
        print(f"[CACHE] 落盘失败: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _review_cache_key(*parts) -> str:
    return hashlib.md5("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()


def _review_cache_get(key: str):
    now = time.time()
    with _REVIEW_CACHE_LOCK:
        entry = _REVIEW_CACHE.get(key)
        if entry:
            if now <= entry[2]:
                return entry[1]
            _REVIEW_CACHE.pop(key, None)
    # 内存未命中时检查磁盘(捕获其他 Gunicorn worker 刚写入的共享缓存)
    if _sync_review_cache_from_disk():
        with _REVIEW_CACHE_LOCK:
            entry = _REVIEW_CACHE.get(key)
            if entry and time.time() <= entry[2]:
                return entry[1]
    return None


def _review_cache_set(key: str, value, ttl: int = None):
    if ttl is None:
        ttl = _REVIEW_CACHE_TTL
    with _REVIEW_CACHE_LOCK:
        _REVIEW_CACHE[key] = (time.time(), value, time.time() + ttl)
        if len(_REVIEW_CACHE) > _REVIEW_CACHE_MAX:
            oldest = min(_REVIEW_CACHE, key=lambda k: _REVIEW_CACHE[k][0])
            _REVIEW_CACHE.pop(oldest, None)
    _save_review_cache()


_load_review_cache()


def _load_essay_guidance(max_chars: int = 7000) -> str:
    """Load reviewed Obsidian rules and style as fixed essay-review guidance."""
    paths = []
    for directory in [os.path.join(ESSAY_VAULT_DIR, "评分标准"), os.path.join(ESSAY_VAULT_DIR, "批改风格")]:
        paths.extend(sorted(glob.glob(os.path.join(directory, "*.md"))))

    # mtime 指纹:文件变化才重读,避免每次请求都读盘
    try:
        fingerprint = tuple((p, os.path.getmtime(p)) for p in paths)
    except OSError:
        fingerprint = tuple(paths)
    if fingerprint == _GUIDANCE_CACHE.get("key"):
        return _GUIDANCE_CACHE["content"][:max_chars]

    parts = []
    for filepath in paths:
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()
            metadata = _parse_note_frontmatter(content)
            if metadata.get("status", "draft").lower() not in {"reviewed", "published"}:
                continue
            title = os.path.splitext(os.path.basename(filepath))[0]
            parts.append(f"【申论规则：{title}】\n{content}")
        except Exception:
            continue
    content = "\n\n".join(parts)
    _GUIDANCE_CACHE["key"] = fingerprint
    _GUIDANCE_CACHE["content"] = content
    return content[:max_chars]


def _rebuild_essay_materials() -> dict:
    """Rebuild the essay-specific vector collection from source and Obsidian notes."""
    files = _essay_source_files()
    if not files:
        return {"success": False, "error": "没有找到申论素材文件"}

    errors = []
    records = []
    for filepath in files:
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()
            metadata = _parse_note_frontmatter(content)
            if _essay_source_kind(filepath) == "obsidian" and metadata.get("status", "draft").lower() not in {"reviewed", "published"}:
                continue
            title = os.path.splitext(os.path.basename(filepath))[0]
            date_match = re.search(r"(20\d{2}-\d{2}-\d{2})", title)
            for part in _essay_section_chunks(content):
                record_id = hashlib.md5(
                    f"{filepath}|{part['section_index']}|{part['chunk_index']}".encode("utf-8")
                ).hexdigest()
                records.append({
                    "id": f"essay_{record_id}",
                    "text": part["text"],
                    "metadata": {
                        "title": title,
                        "date": date_match.group(1) if date_match else metadata.get("date", ""),
                        "source": _essay_source_kind(filepath),
                        "section": part["section"],
                        "section_kind": part["section_kind"],
                        "status": metadata.get("status", "source"),
                        "path": os.path.relpath(filepath, BASE_DIR),
                    },
                })
        except Exception as e:
            errors.append(f"{os.path.basename(filepath)}: {str(e)[:120]}")

    if not records:
        return {"success": False, "error": "没有找到可发布的申论素材", "files_processed": len(files)}

    try:
        client = get_essay_chroma_client()
        try:
            client.delete_collection(ESSAY_MATERIALS_COLLECTION)
        except Exception:
            pass
        collection = client.get_or_create_collection(
            name=ESSAY_MATERIALS_COLLECTION,
            metadata={"description": "申论专题素材、评分规则、批改案例和表达风格", "hnsw:space": "cosine"},
        )

        batch_size = 30
        for start in range(0, len(records), batch_size):
            batch = records[start:start + batch_size]
            texts = [item["text"] for item in batch]
            embeddings = get_embedding(texts)
            if not embeddings or len(embeddings) != len(batch):
                errors.append(f"批次 {start}-{start + len(batch)} 嵌入失败")
                continue
            collection.add(
                ids=[item["id"] for item in batch],
                documents=texts,
                embeddings=embeddings,
                metadatas=[item["metadata"] for item in batch],
            )

        return {
            "success": True,
            "collection": ESSAY_MATERIALS_COLLECTION,
            "files_processed": len(files),
            "records": len(records),
            "total_chunks": collection.count(),
            "errors": errors[:10],
        }
    except Exception as e:
        return {"success": False, "error": f"申论向量库重建失败: {e}", "details": errors[:10]}


def extract_pdf_text(filepath: str) -> str:
    """从PDF提取全部文本"""
    doc = fitz.open(filepath)
    text_parts = []
    for page in doc:
        text_parts.append(page.get_text())
    doc.close()
    return "\n".join(text_parts)


def extract_docx_text(filepath: str) -> str:
    """从Word(.docx)文档提取全部文本，含表格"""
    from docx import Document
    document = Document(filepath)
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def extract_document_text(filepath: str, filename: str = "") -> str:
    """根据扩展名自动提取文档文本，支持 PDF / Word(.docx) / 纯文本"""
    name = (filename or filepath).lower()
    if name.endswith(".pdf"):
        return extract_pdf_text(filepath)
    if name.endswith(".docx"):
        return extract_docx_text(filepath)
    if name.endswith(".doc"):
        raise ValueError("暂不支持旧版 .doc 格式，请另存为 .docx 或 PDF 后上传")
    if name.endswith((".txt", ".md")):
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    # 兜底：按文本读取
    with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


def _parse_json_loose(text: str):
    """从AI返回中宽松解析JSON对象，兼容代码块包裹/前后多余文本"""
    if not text:
        return None
    t = text.strip()
    # 去掉markdown代码块标记
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t).strip()
    try:
        return json.loads(t)
    except Exception:
        pass
    # 提取第一个 {...} 块
    match = re.search(r"\{.*\}", t, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except Exception:
            return None
    return None


def _full_review_markdown(report: dict) -> str:
    """Render the structured full-paper review into stable Markdown for clients."""
    overview = report.get("overview") or {}
    lines = ["## 申论整套批改结果", ""]
    total = overview.get("total_score", "未给出")
    if total is None or total == "":
        total = "未评分"
    maximum = overview.get("total_score_max", "")
    score = f"{total}/{maximum}" if maximum else str(total)
    lines.extend([f"**总评估分：{score}**", ""])
    if overview.get("overall"):
        lines.extend(["## 总体评价", str(overview["overall"]), ""])
    if overview.get("scoring_note"):
        lines.extend([f"> [!warning] 评分说明\n> {overview['scoring_note']}", ""])

    questions = report.get("questions") or []
    for index, item in enumerate(questions, 1):
        question_id = item.get("id") or index
        title = item.get("task") or item.get("type") or "小题"
        q_score = item.get("score", "未给出")
        if q_score is None or q_score == "":
            q_score = "未评分"
        q_max = item.get("max_score", "")
        q_score_text = f"{q_score}/{q_max}" if q_max else str(q_score)
        lines.extend([f"## 第{question_id}题：{title}", f"**得分：{q_score_text}**", ""])
        if item.get("type"):
            lines.append(f"题型：{item['type']}")
        if item.get("score_reason"):
            lines.extend([f"评分依据：{item['score_reason']}", ""])
        points = item.get("key_points") or []
        if points:
            lines.extend(["### 材料要点核对", ""])
            for point_index, point in enumerate(points, 1):
                if isinstance(point, str):
                    lines.extend([f"**要点 {point_index}**　{point}", ""])
                    continue
                lines.extend([
                    f"**要点 {point_index}**　{point.get('point', '')}",
                    f"- 作答状态：{point.get('status', '未判断')}",
                ])
                if point.get("evidence"):
                    lines.append(f"- 材料依据：{point['evidence']}")
                if point.get("comment"):
                    lines.append(f"- 核对说明：{point['comment']}")
                lines.append("")
        answer_label = "参考修改答案" if report.get("_has_answers", True) else "参考答案"
        for label, key in (("答案评价", "answer_evaluation"), ("主要问题", "problems"),
                           ("修改建议", "modification"), (answer_label, "suggested_answer")):
            value = item.get(key)
            if isinstance(value, list):
                value = "；".join(str(v) for v in value)
            if value:
                lines.extend([f"### {label}", str(value), ""])

    fixes = overview.get("priority_fixes") or report.get("priority_fixes") or []
    if fixes:
        lines.extend(["## 优先修改事项"])
        lines.extend([f"{index}. {value}" for index, value in enumerate(fixes, 1)])
        lines.append("")
    return "\n".join(lines).strip()


def _resolve_within(directory: str, name: str) -> str:
    """把 name 安全解析到 directory 内,防路径穿越;越界返回空串。"""
    base = os.path.realpath(directory)
    target = os.path.realpath(os.path.join(directory, os.path.normpath(name or "")))
    if target == base or target.startswith(base + os.sep):
        return target
    return ""


def _distance_to_score(space: str, dist: float) -> float:
    """把向量距离映射为 0-1 展示分数(仅用于展示,不参与排序)。"""
    try:
        dist = float(dist)
    except (TypeError, ValueError):
        return 0.0
    if space == "cosine":
        return max(0.0, min(1.0, round(1.0 - dist, 4)))
    # L2:单调映射到 [0,1],保持"距离越小越相关"的语义
    return max(0.0, min(1.0, round(1.0 / (1.0 + dist), 4)))


def sanitize_collection_name(name: str) -> str:
    """将用户输入的名称转为ChromaDB合法集合名
    ChromaDB要求: 3-512字符, [a-zA-Z0-9._-], 首尾必须是[a-zA-Z0-9]
    """
    # 如果已经是合法名称直接返回
    if re.match(r'^[a-zA-Z0-9][a-zA-Z0-9._-]{1,510}[a-zA-Z0-9]$', name):
        return name
    # 否则用 kb_ + hash 前8位作为ID
    h = hashlib.md5(name.encode()).hexdigest()[:8]
    return f"kb_{h}"


def _request_uid() -> str:
    """从请求解析用户标识(Header X-User-Id 或 body/query 的 user_id);空串=匿名(使用全局文件,兼容现状)。"""
    uid = request.headers.get("X-User-Id", "").strip()
    if not uid and request.args.get("user_id"):
        uid = request.args.get("user_id", "").strip()
    if not uid and request.is_json:
        data = request.get_json(silent=True) or {}
        uid = str(data.get("user_id", "") or "").strip()
    return uid[:64]


def _user_data_path(uid: str = "") -> str:
    if uid:
        return os.path.join(DATA_DIR, f"user_data_{hashlib.md5(uid.encode('utf-8')).hexdigest()[:12]}.json")
    return USER_DATA_FILE


def load_user_data(uid: str = "") -> dict:
    """加载用户数据;传入 uid 时按用户隔离,避免多用户互相覆盖。"""
    path = _user_data_path(uid)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"wrong_questions": [], "quiz_history": [], "favorites": []}


def save_user_data(data: dict, uid: str = ""):
    """保存用户数据(原子写:先写临时文件再 rename,避免并发写损坏)。"""
    path = _user_data_path(uid)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ========== API 路由 ==========

@app.route("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/politics")
@app.route("/politics/")
def politics_page():
    """独立的「行测·政治理论」公开学习页面，供多人免登录浏览器刷题与记忆复习。"""
    return send_from_directory(STATIC_DIR, "politics.html")


_DAILY_POLITICS_CACHE = {"sig": None, "payload": None}


def _parse_daily_report_quizzes(content: str, date_str: str) -> list:
    """从单篇时政日报 Markdown 解析【今日随堂测验】，同时兼容单行与多行选项格式。"""
    quiz_match = re.search(r"今日随堂测验.*?\n(.*?)(?=━━━|📌\s*\*\*明日预告|$)", content, re.DOTALL)
    if not quiz_match:
        return []

    # 顺带提取当日高频关键词与核心要点作为题目背景解析
    kw_match = re.search(r"高频关键词\*\*\s*\n([^\n]+)", content)
    keywords = kw_match.group(1).strip() if kw_match else ""
    points_match = re.search(r"今日时政核心要点\*\*[^\n]*\n(.*?)(?=\n\s*\n|📝|🔑|$)", content, re.DOTALL)
    core_points = ""
    if points_match:
        bullet_lines = [ln.strip() for ln in points_match.group(1).splitlines() if ln.strip().startswith("-")]
        core_points = " ".join(bullet_lines[:2])[:260]

    quiz_text = quiz_match.group(1).strip()
    blocks = re.split(r"\*\*题目\d+\*\*\s*\n?", quiz_text)
    parsed = []
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        m_a = re.search(r"(?:^|\n)\s*A[\.．、\)]", block)
        if not m_a:
            continue
        stem = re.sub(r"\s+", " ", block[:m_a.start()]).strip()
        opt_body = re.split(r"(?:参考)?答案[：:]", block[m_a.start():])[0]
        opt_matches = list(re.finditer(r"(?:^|\s)([A-D])[\.．、\)]\s*", opt_body))
        options = {}
        for idx, om in enumerate(opt_matches):
            key = om.group(1)
            start = om.end()
            end = opt_matches[idx + 1].start() if idx + 1 < len(opt_matches) else len(opt_body)
            val = re.sub(r"\s+", " ", opt_body[start:end]).strip()
            if val:
                options[key] = val
        ans_match = re.search(r"(?:参考)?答案[：:]\s*\[?([A-D])\]?", block)
        answer = ans_match.group(1) if ans_match else ""
        if not (stem and len(options) == 4 and answer in options):
            continue
        exp_match = re.search(r"解析[：:]\s*(.+)", block, re.DOTALL)
        parsed_exp = re.sub(r"\s+", " ", exp_match.group(1)).strip()[:360] if exp_match else ""
        qid = "daily_" + hashlib.md5(stem.encode("utf-8")).hexdigest()[:10]
        if parsed_exp:
            analysis = f"{parsed_exp}\n（源自 {date_str} 每日时政考点日报）"
        else:
            analysis = f"本题选自 {date_str} 每日时政考点日报随堂测验，正确答案为 {answer}（{options[answer]}）。"
            if core_points:
                analysis += f"\n当日背景要点：{core_points}"
        parsed.append({
            "id": qid,
            "module": "daily_auto",
            "difficulty": "时政热题",
            "tags": [date_str, "每日时政"],
            "date": date_str,
            "stem": stem,
            "options": options,
            "answer": answer,
            "analysis": analysis,
            "memory_tip": f"{date_str} 高频关键词：{keywords}" if keywords else f"源自 {date_str} 时政日报，可点击下方 AI 讲题展开干扰项辨析。",
        })
    return parsed


@app.route("/api/politics/daily-bank", methods=["GET"])
def politics_daily_bank():
    """自动汇聚全部每日时政日报中的随堂测验题，按日期倒序去重，支持内存签名缓存。"""
    files = sorted(glob.glob(os.path.join(DAILY_REPORTS_DIR, "daily_news_*.md")), reverse=True)
    sig = (len(files), os.path.getmtime(files[0]) if files else 0)
    if _DAILY_POLITICS_CACHE["sig"] == sig and _DAILY_POLITICS_CACHE["payload"] is not None:
        return jsonify(_DAILY_POLITICS_CACHE["payload"])

    questions = []
    seen_ids = set()
    latest_date = ""
    for path in files:
        m_date = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(path))
        date_str = m_date.group(1) if m_date else ""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                content = fh.read()
        except OSError:
            continue
        for item in _parse_daily_report_quizzes(content, date_str):
            if item["id"] in seen_ids:
                continue
            seen_ids.add(item["id"])
            if not latest_date and date_str:
                latest_date = date_str
            questions.append(item)

    payload = {
        "latest_date": latest_date,
        "total": len(questions),
        "questions": questions,
    }
    _DAILY_POLITICS_CACHE["sig"] = sig
    _DAILY_POLITICS_CACHE["payload"] = payload
    return jsonify(payload)


_POLITICS_EXPLAIN_STYLES = {
    "concise": {
        "label": "极速速记版",
        "max_tokens": 700,
        "instructions": """请严格按以下 3 点极简输出（Markdown 格式，总字数控制在 180 字以内，适合考前速记）：
1. **核心结论**：一句话点明正确项依据与考查文件/原理。
2. **最大避坑点**：一句话指出最易误选干扰项的陷阱。
3. **秒杀口诀**：给出 1 句顺口溜或关键词对应。""",
    },
    "standard": {
        "label": "标准 4 点精讲",
        "max_tokens": 1500,
        "instructions": """请严格按以下 4 点精炼输出（Markdown 格式，总字数控制在 450 字以内）：
1. **核心考点定位**：一句话指出考查的政策文件/理论原理。
2. **正确项依据**：简明阐释正确选项的权威表述或逻辑依据。
3. **逐项排雷**：逐条说明其余干扰项错在哪里（如偷换概念、绝对化、张冠李戴）。
4. **考场秒杀技巧**：给出 1-2 句易混词区分或记忆口诀。""",
    },
    "deep": {
        "label": "深度拓展版",
        "max_tokens": 2200,
        "instructions": """请按以下 4 部分做系统深讲（Markdown 格式，总字数控制在 750 字以内）：
1. **政策原文与理论脉络**：交代该考点的出处背景、核心逻辑与关键词。
2. **逐项深拆与陷阱归类**：逐个剖析 A/B/C/D 选项的对错依据及常见命题陷阱。
3. **易混概念对比表**：用简洁 Markdown 表格对比本题最易混淆的 2-3 组概念。
4. **高频延伸考点**：补充 2-3 个同类常考关联知识点，帮助举一反三。""",
    },
}


def _render_safe_markdown(text: str) -> str:
    """转义原始 HTML 标签后再渲染 Markdown，防止模型输出引入 XSS，同时规范列表/表格空行与换行。"""
    escaped = html.escape((text or "").strip(), quote=False)
    escaped = re.sub(r"(?m)^(&gt;)+\s?", lambda m: ">" * (len(m.group(0).strip()) // 4) + " ", escaped)
    # DeepSeek 常在段落后直接换行写列表或表格(中间无空行)，补全空行以便 python-markdown 正确解析
    lines = escaped.splitlines()
    normalized = []
    list_re = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
    table_re = re.compile(r"^\s*\|.+\|\s*$")
    for line in lines:
        if normalized:
            prev = normalized[-1]
            if prev.strip() and not list_re.match(prev) and list_re.match(line):
                normalized.append("")
            elif prev.strip() and not table_re.match(prev) and table_re.match(line):
                normalized.append("")
        normalized.append(line)
    return markdown.markdown("\n".join(normalized), extensions=["tables", "fenced_code", "nl2br"])


def _format_politics_options(options) -> str:
    if not isinstance(options, dict):
        return ""
    return "\n".join(
        f"{k}. {str(options.get(k, '') or '').strip()}"
        for k in ("A", "B", "C", "D")
        if str(options.get(k, "") or "").strip()
    )


@app.route("/api/politics/explain", methods=["POST"])
def politics_explain():
    """行测政治理论 AI 深度讲题（支持多风格 + 缓存命中不计限流，多人共学共享缓存不重复耗额度）。"""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "请求格式错误"}), 400
    stem = str(data.get("stem", "") or "").strip()
    options = data.get("options") if isinstance(data.get("options"), dict) else {}
    answer = str(data.get("answer", "") or "").strip().upper()
    user_choice = str(data.get("user_choice", "") or "").strip().upper()
    style = str(data.get("style", "standard") or "standard").strip().lower()
    force = bool(data.get("force", False))
    if style not in _POLITICS_EXPLAIN_STYLES:
        style = "standard"
    if not stem:
        return jsonify({"error": "缺少题干内容"}), 400
    if len(stem) > 1500:
        return jsonify({"error": "题干过长"}), 400

    opts_text = _format_politics_options(options)
    cache_key = _review_cache_key("politics_explain_v2", style, stem, opts_text, answer)
    if not force:
        cached = _review_cache_get(cache_key)
        if cached:
            return jsonify({**cached, "style": style, "user_choice": user_choice, "cached": True})

    # 仅在缓存未命中、真正需要调大模型时才计入限流，避免多人读缓存误触 429
    limited = _enforce_rate_limit("ai", AI_RATE_LIMIT_PER_HOUR)
    if limited is not None:
        return limited

    style_cfg = _POLITICS_EXPLAIN_STYLES[style]
    prompt = f"""请以公考行测「政治理论」名师身份，对下面这道选择题做结构化讲题。

【题干】
{stem}

【选项】
{opts_text}

【参考答案】{answer or '请判断'}

{style_cfg['instructions']}"""

    system = "你是资深公务员考试行测政治理论与时政命题研究专家，讲解严谨准确、直击干扰项陷阱、绝不编造文件表述。"
    explanation = call_deepseek(
        prompt,
        system,
        timeout=90,
        max_tokens=style_cfg["max_tokens"],
        model=REVIEW_MODEL,
    )
    if not explanation or explanation.lstrip().startswith("AI调用失败:"):
        return jsonify({"error": explanation or "AI 讲题服务暂时不可用，请稍后重试"}), 502

    cleaned = explanation.strip()
    result = {
        "explanation": cleaned,
        "html": _render_safe_markdown(cleaned),
        "style": style,
    }
    _review_cache_set(cache_key, result, ttl=_POLITICS_AI_CACHE_TTL)
    return jsonify({**result, "user_choice": user_choice, "cached": False})


@app.route("/api/politics/followup", methods=["POST"])
def politics_followup():
    """行测政治理论单题 AI 追问（支持针对干扰项/易混点/变式题继续发问；通用首轮追问共享缓存不限流）。"""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "请求格式错误"}), 400
    stem = str(data.get("stem", "") or "").strip()
    options = data.get("options") if isinstance(data.get("options"), dict) else {}
    answer = str(data.get("answer", "") or "").strip().upper()
    user_choice = str(data.get("user_choice", "") or "").strip().upper()
    question = str(data.get("question", "") or "").strip()
    initial_explanation = str(data.get("initial_explanation", "") or "").strip()[:1600]
    raw_history = data.get("history") if isinstance(data.get("history"), list) else []

    if not stem:
        return jsonify({"error": "缺少题干内容"}), 400
    if len(stem) > 1500:
        return jsonify({"error": "题干过长"}), 400
    if not question:
        return jsonify({"error": "请输入要追问的问题"}), 400
    if len(question) > 300:
        return jsonify({"error": "追问内容请控制在 300 字以内"}), 400

    history = []
    for item in raw_history[-6:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role", "") or "").strip().lower()
        content = str(item.get("content", "") or "").strip()[:800]
        if role in {"user", "assistant"} and content:
            history.append((role, content))

    opts_text = _format_politics_options(options)
    history_sig = "|".join(f"{r}:{c[:160]}" for r, c in history)
    choice_sig = user_choice if any(k in question for k in ("我选", "我的选项", "错选", "选了")) else ""
    cache_key = _review_cache_key("politics_followup_v1", stem, opts_text, answer, choice_sig, question, history_sig)
    cached = _review_cache_get(cache_key)
    if cached:
        return jsonify({**cached, "cached": True})

    limited = _enforce_rate_limit("ai", AI_RATE_LIMIT_PER_HOUR)
    if limited is not None:
        return limited

    history_block = ""
    if history:
        lines = []
        for role, content in history:
            prefix = "考生追问" if role == "user" else "名师解答"
            lines.append(f"- {prefix}：{content}")
        history_block = "\n\n【此前追问记录】\n" + "\n".join(lines)

    init_block = f"\n\n【已有基础讲解】\n{initial_explanation}" if initial_explanation else ""
    choice_note = f"\n【考生作答】{user_choice}" if user_choice else ""

    prompt = f"""请紧扣下面这道公考行测「政治理论」选择题，直接、精准回答考生的追问。

【题干】
{stem}

【选项】
{opts_text}

【参考答案】{answer or '请判断'}{choice_note}{init_block}{history_block}

【考生最新追问】
{question}

要求：
1. 直接回应追问重点，不要重复照搬已有讲解；
2. 权威严谨，不编造文件原文；
3. 如考生要求对比，优先用简洁 Markdown 表格；如要求出同类变式题，请给出题干、A-D 选项、参考答案与简短解析；
4. 控制在 450 字以内，条理清晰（Markdown 格式）。"""

    system = "你是资深公务员考试行测政治理论辅导名师，擅长一针见血解答考生对易混选项、政策表述和同类考点的追问。"
    reply = call_deepseek(prompt, system, timeout=90, max_tokens=1400, model=REVIEW_MODEL)
    if not reply or reply.lstrip().startswith("AI调用失败:"):
        return jsonify({"error": reply or "AI 追问服务暂时不可用，请稍后重试"}), 502

    cleaned = reply.strip()
    result = {
        "reply": cleaned,
        "html": _render_safe_markdown(cleaned),
    }
    _review_cache_set(cache_key, result, ttl=_POLITICS_AI_CACHE_TTL)
    return jsonify({**result, "cached": False})


# --- 手动爬取新闻 ---
def run_crawl_pipeline(log_prefix: str = "CRAWL", push_morning_card: bool = False):
    """共享爬取管线:抓取 → AI分析归档 → 日报 → 向量入库 → 晨读卡(可选) → 专题 → GitHub同步。
    手动触发与 cron 定时任务共用同一实现,避免两套逻辑漂移。"""
    today = _now().strftime("%Y-%m-%d")
    print(f"[{log_prefix}] 开始爬取 {today}")

    sorted_news = fetch_news_from_sources(log_prefix)
    if not sorted_news:
        print(f"[{log_prefix}] 未获取到新闻")
        if log_prefix == "CRON":
            send_bark("⚠️ 时政爬取失败", f"{today} 未获取到新闻,请检查新闻源", "系统告警")
        return
    sorted_news = sorted_news[:15]

    # 1. 保存新闻(AI分析),已存在则跳过
    saved_files = []
    for i, (title, info) in enumerate(sorted_news[:8]):
        safe_title = re.sub(r'[\\/*?:"<>|]', '', title)[:40]
        filename = f"{today}_{i+1:02d}_{safe_title}.md"
        filepath = os.path.join(NEWS_ARCHIVE_DIR, filename)
        if os.path.exists(filepath):
            continue
        prompt = f"请根据以下新闻标题，生成一份完整的时政新闻扩展分析（300-500字）：\n\n新闻标题：{title}\n\n请按以下格式输出：\n\n## 📌 新闻背景\n[2-3句背景介绍]\n\n## 📖 核心内容\n[新闻的具体内容扩展]\n\n## 🎯 考公考点\n- 申论角度：[可用主题]\n- 行测考点：[可能出题方向]\n\n## 💡 规范表述\n[2-3句官方标准表述]"
        analysis = call_deepseek(prompt, "你是公考时政分析专家")
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(f"# {title}\n\n")
            f.write(f"**日期**：{today}\n")
            f.write(f"**来源**：{info['source']}\n")
            if info['url']:
                f.write(f"**原文链接**：{info['url']}\n")
            f.write("\n---\n\n")
            f.write(analysis)
        saved_files.append(filepath)
        print(f"[{log_prefix}] 已保存: {filename}")

    # 2. 生成日报
    formatted = "\n".join([f"{i+1}. 【{info['source']}】{title}" for i, (title, info) in enumerate(sorted_news)])
    report_prompt = f"""请分析以下时政新闻，按指定格式输出。

【今日新闻】
{formatted}

请按以下格式输出：

📌 **今日时政核心要点**（3-5条）
- [新闻事件]：一句话概括+考公切入点

📝 **一句话考点总结**
1. 【来源】标题 → 考点方向：[具体考点]

🔑 **高频关键词**
关键词1 · 关键词2 · 关键词3

📖 **申论素材卡**
- 可用主题：[主题]
- 核心案例：[新闻事件]
- 规范表述：「官方表述」

🎯 **行测时政预测**
- 可能出题方向：[方向]

💪 **【今日随堂测验】**

请紧扣今日时政与公考行测「政治理论」考纲，生成5道高质量单选题（每题必须有4个选项A/B/C/D、明确单一答案及1-2句简明解析）：

**题目1**
[问题]
A. [选项1]  B. [选项2]  C. [选项3]  D. [选项4]
答案：[_]
解析：[1-2句核心依据]

**题目2**
[问题]
A. [选项1]  B. [选项2]  C. [选项3]  D. [选项4]
答案：[_]
解析：[1-2句核心依据]

**题目3**
[问题]
A. [选项1]  B. [选项2]  C. [选项3]  D. [选项4]
答案：[_]
解析：[1-2句核心依据]

**题目4**
[问题]
A. [选项1]  B. [选项2]  C. [选项3]  D. [选项4]
答案：[_]
解析：[1-2句核心依据]

**题目5**
[问题]
A. [选项1]  B. [选项2]  C. [选项3]  D. [选项4]
答案：[_]
解析：[1-2句核心依据]
"""
    report = call_deepseek(report_prompt, "你是一个公考时政分析专家。请严格按照要求的格式输出分析结果。")
    report_path = os.path.join(DAILY_REPORTS_DIR, f"daily_news_{today}.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(f"# 📰 {today} 时政日报\n\n")
        f.write(report)
    print(f"[{log_prefix}] 日报已生成: {report_path}")

    # 3. 嵌入知识库(批量提交,避免逐 chunk 请求嵌入 API)
    if saved_files:
        try:
            collection = get_chroma_client().get_or_create_collection(
                name="shizheng_news",
                metadata={"description": "考公时政新闻知识库", "hnsw:space": "cosine"},
            )
            batch = []
            for filepath in saved_files:
                with open(filepath, "r", encoding="utf-8") as f:
                    content = f.read()
                fname = os.path.basename(filepath).replace(".md", "")
                date_match = re.match(r"(\d{4}-\d{2}-\d{2})", fname)
                for j, chunk in enumerate(chunk_text(content)):
                    batch.append((chunk, f"{fname}_chunk_{j}", {
                        "title": fname,
                        "date": date_match.group(1) if date_match else today,
                        "source": "新闻归档",
                    }))
            for start in range(0, len(batch), 30):
                sub = batch[start:start + 30]
                embs = get_embedding([item[0] for item in sub])
                if not embs or len(embs) != len(sub):
                    print(f"[{log_prefix}] 批次 {start}-{start + len(sub)} 嵌入失败,跳过")
                    continue
                collection.add(
                    ids=[item[1] for item in sub],
                    documents=[item[0] for item in sub],
                    embeddings=embs,
                    metadatas=[item[2] for item in sub],
                )
            print(f"[{log_prefix}] 知识库已更新,新增{len(saved_files)}篇")
        except Exception as e:
            print(f"[{log_prefix}] 知识库嵌入失败: {e}")

    # 4. 晨读卡 + Bark 推送(仅 cron 定时任务推送)
    if push_morning_card:
        try:
            card = build_morning_card(log_prefix)
            if card:
                send_bark(f"☀️ 时政晨读 {today}", card.get("bark_body", ""), "时政晨读")
                print(f"[{log_prefix}] 晨读卡已推送")
            else:
                send_bark(f"📰 时政日报 {today}", report[:3500], "时政日报")
        except Exception as e:
            print(f"[{log_prefix}] 晨读卡/推送失败: {e}")

    # 5. 生成时政热点专题素材包
    try:
        build_topic_digest(log_prefix)
    except Exception as e:
        print(f"[{log_prefix}] 专题聚合失败: {e}")

    # 6. 自动同步到GitHub(数据持久化)
    try:
        git_sync_to_github(f"auto: 手动爬取 {today}" if log_prefix == "CRAWL" else f"auto: 每日爬取 {today}")
    except Exception as e:
        print(f"[{log_prefix}] GitHub同步失败: {e}")

    print(f"[{log_prefix}] 爬取完成")


@app.route("/api/crawl", methods=["POST"])
def crawl_news():
    """手动触发一次新闻爬取（内置逻辑，无需外部脚本）"""
    denied = _require_manual_access()
    if denied:
        return denied
    thread = threading.Thread(target=run_crawl_pipeline, kwargs={"log_prefix": "CRAWL"}, daemon=True)
    thread.start()
    return jsonify({"success": True, "output": "爬取任务已启动，预计1-2分钟完成。刷新页面查看结果。"})


# --- 新闻归档 ---
@app.route("/api/archives")
def list_archives():
    """按日期分组列出新闻归档"""
    files = glob.glob(os.path.join(NEWS_ARCHIVE_DIR, "*.md"))
    grouped = {}
    for f in sorted(files, reverse=True):
        name = os.path.basename(f)
        match = re.match(r'(\d{4}-\d{2}-\d{2})_(\d+)_(.+)\.md', name)
        if match:
            date, idx, title = match.groups()
            if date not in grouped:
                grouped[date] = []
            grouped[date].append({"index": int(idx), "title": title, "filename": name})
    result = []
    for date in sorted(grouped.keys(), reverse=True):
        items = sorted(grouped[date], key=lambda x: x["index"])
        result.append({"date": date, "count": len(items), "items": items})
    return jsonify(result)


@app.route("/api/archives/<path:filename>")
def get_archive(filename):
    """获取单篇新闻全文，拆分为原文和解析两部分"""
    filepath = _resolve_within(NEWS_ARCHIVE_DIR, filename)
    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "文件不存在"}), 404
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()

    # 提取原文链接
    url_match = re.search(r'\*\*原文链接\*\*：(.+)', content)
    source_url = url_match.group(1).strip() if url_match else ""

    # 将原文链接转为可点击的超链接
    if source_url:
        content = content.replace(f"**原文链接**：{source_url}", f"**原文链接**：[{source_url}]({source_url})")

    # 拆分为原文部分和解析部分
    original_parts = []
    analysis_parts = []
    current_section = "original"
    for line in content.split("\n"):
        if re.match(r'^##\s*🎯\s*考公考点', line) or re.match(r'^##\s*💡\s*规范表述', line):
            current_section = "analysis"
        if current_section == "original":
            original_parts.append(line)
        else:
            analysis_parts.append(line)

    original_md = "\n".join(original_parts).strip()
    analysis_md = "\n".join(analysis_parts).strip()

    html = markdown.markdown(content, extensions=["tables", "fenced_code"])
    # 让所有链接在新标签页打开
    html = html.replace('<a href=', '<a target="_blank" href=')
    original_html = markdown.markdown(original_md, extensions=["tables", "fenced_code"])
    original_html = original_html.replace('<a href=', '<a target="_blank" href=')
    analysis_html = markdown.markdown(analysis_md, extensions=["tables", "fenced_code"])

    return jsonify({
        "filename": filename,
        "markdown": content,
        "html": html,
        "original_html": original_html,
        "analysis_html": analysis_html,
        "source_url": source_url
    })


# --- 日报 ---
@app.route("/api/reports")
def list_reports():
    """列出所有日报和周报，按月分组"""
    files = glob.glob(os.path.join(DAILY_REPORTS_DIR, "*.md"))
    reports = []
    for f in sorted(files, reverse=True):
        name = os.path.basename(f)
        match = re.search(r'(\d{4}-\d{2}-\d{2})', name)
        if match:
            date_str = match.group(1)
            rtype = "周报" if "weekly" in name else "日报"
            reports.append({
                "date": date_str,
                "year": int(date_str[:4]),
                "month": int(date_str[5:7]),
                "day": int(date_str[8:10]),
                "filename": name,
                "type": rtype
            })
    return jsonify(reports)


@app.route("/api/reports/<path:filename>")
def get_report(filename):
    """获取日报内容"""
    filepath = _resolve_within(DAILY_REPORTS_DIR, filename)
    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "文件不存在"}), 404
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()
    html = markdown.markdown(content, extensions=["tables", "fenced_code"])
    return jsonify({"filename": filename, "markdown": content, "html": html})


# --- 时政热点专题 ---
@app.route("/api/topics")
def list_topics():
    """列出所有时政热点专题，按日期倒序"""
    files = glob.glob(os.path.join(TOPICS_DIR, "*.md"))
    topics = []
    for f in sorted(files, reverse=True):
        name = os.path.basename(f)
        match = re.search(r'(\d{4}-\d{2}-\d{2})', name)
        if match:
            topics.append({"date": match.group(1), "filename": name})
    return jsonify(topics)


@app.route("/api/topics/<path:filename>")
def get_topic(filename):
    """获取单个专题素材包内容"""
    filepath = _resolve_within(TOPICS_DIR, filename)
    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "文件不存在"}), 404
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()
    html = markdown.markdown(content, extensions=["tables", "fenced_code"])
    return jsonify({"filename": filename, "markdown": content, "html": html})


@app.route("/api/topics/generate", methods=["POST", "GET"])
def generate_topic():
    """手动触发生成时政热点专题（同步执行，方便立即查看）"""
    denied = _require_manual_access()
    if denied:
        return denied
    fname = build_topic_digest("MANUAL")
    if not fname:
        return jsonify({"error": "暂无归档新闻可供聚合，请先爬取新闻"}), 400
    try:
        git_sync_to_github("auto: 生成专题素材")
    except Exception:
        pass
    return jsonify({"success": True, "filename": fname})


# --- 时政晨读卡 ---
@app.route("/api/morning-cards")
def list_morning_cards():
    """列出所有晨读卡，按日期倒序"""
    files = glob.glob(os.path.join(MORNING_CARDS_DIR, "*.json"))
    cards = []
    for f in sorted(files, reverse=True):
        name = os.path.basename(f)
        m = re.search(r'(\d{4}-\d{2}-\d{2})', name)
        if m:
            cards.append({"date": m.group(1), "filename": name})
    return jsonify(cards)


@app.route("/api/morning-cards/<path:filename>")
def get_morning_card(filename):
    """获取单张晨读卡（结构化数据 + html）"""
    filepath = _resolve_within(MORNING_CARDS_DIR, filename)
    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "文件不存在"}), 404
    with open(filepath, "r", encoding="utf-8") as f:
        card = json.load(f)
    card["html"] = markdown.markdown(card.get("markdown", ""), extensions=["tables", "fenced_code"])
    return jsonify(card)


@app.route("/api/morning-cards/generate", methods=["POST", "GET"])
def generate_morning_card():
    """手动触发生成今日晨读卡"""
    denied = _require_manual_access()
    if denied:
        return denied
    card = build_morning_card("MANUAL")
    if not card:
        return jsonify({"error": "暂无归档新闻，请先爬取新闻"}), 400
    # 可选：手动生成也推送一次
    if request.args.get("push") == "1":
        send_bark(f"☀️ 时政晨读 {card['date']}", card.get("bark_body", ""), "时政晨读")
    try:
        git_sync_to_github("auto: 生成晨读卡")
    except Exception:
        pass
    card["html"] = markdown.markdown(card.get("markdown", ""), extensions=["tables", "fenced_code"])
    return jsonify({"success": True, "card": card})


# --- 知识库查询 ---
@app.route("/api/query", methods=["POST"])
def query_kb():
    """语义查询知识库"""
    data = request.json
    question = data.get("question", "").strip()
    collection_name = data.get("collection", "shizheng_news")
    try:
        top_k = max(1, min(int(data.get("top_k", 5)), 20))
    except (TypeError, ValueError):
        top_k = 5

    if not question:
        return jsonify({"error": "请输入查询问题"}), 400

    client = get_chroma_client()
    try:
        collection = client.get_collection(collection_name)
    except Exception:
        return jsonify({"error": f"知识库 '{collection_name}' 不存在"}), 404

    embeddings = get_embedding([question])
    if not embeddings:
        # 线上嵌入服务偶发失败时，不让小程序弹 500；返回空检索结果，其他功能仍可正常使用。
        return jsonify({
            "question": question,
            "results": [],
            "warning": "知识库检索暂时不可用，已跳过向量检索"
        })

    # 1. 向量召回更多候选（top_k 的 4 倍，至少20），再用 rerank 精排
    recall_n = max(top_k * 4, 20)
    results = collection.query(query_embeddings=embeddings, n_results=recall_n)
    docs = results["documents"][0]
    metas = results["metadatas"][0]
    dists = results["distances"][0]

    # 2. rerank 精排
    reranked = rerank_documents(question, docs, top_n=top_k)
    items = []
    if reranked:
        for r in reranked:
            idx = r["index"]
            items.append({
                "content": docs[idx],
                "title": metas[idx].get("title", ""),
                "date": metas[idx].get("date", ""),
                "source": metas[idx].get("source", ""),
                "score": r["score"],
                "reranked": True
            })
    else:
        # rerank失败时回退到向量相似度顺序
        space = (collection.metadata or {}).get("hnsw:space", "l2")
        for doc, meta, dist in list(zip(docs, metas, dists))[:top_k]:
            items.append({
                "content": doc,
                "title": meta.get("title", ""),
                "date": meta.get("date", ""),
                "source": meta.get("source", ""),
                "score": _distance_to_score(space, dist),
                "reranked": False
            })
    return jsonify({"question": question, "results": items})


# --- PDF 做题模块 ---
@app.route("/api/pdf/list")
def list_pdfs():
    """列出已上传的PDF文件"""
    files = glob.glob(os.path.join(PDF_UPLOADS_DIR, "*.pdf"))
    result = []
    for f in sorted(files):
        name = os.path.basename(f)
        size_mb = round(os.path.getsize(f) / 1024 / 1024, 1)
        result.append({"filename": name, "size_mb": size_mb})
    return jsonify(result)


@app.route("/api/pdf/upload", methods=["POST"])
def upload_pdf():
    """上传PDF文件并自动导入知识库"""
    if "file" not in request.files:
        return jsonify({"error": "未选择文件"}), 400
    file = request.files["file"]
    if not file.filename.lower().endswith(".pdf"):
        return jsonify({"error": "仅支持PDF文件"}), 400
    filename = secure_filename(file.filename) or f"upload_{_now().strftime('%Y%m%d%H%M%S')}.pdf"
    # 保留中文文件名
    if file.filename:
        filename = file.filename.replace("/", "_").replace("\\", "_")
    filepath = os.path.join(PDF_UPLOADS_DIR, filename)
    file.save(filepath)

    # 自动导入知识库
    import_result = import_pdf_to_kb(filepath, filename)
    return jsonify({"message": f"上传成功，{import_result}", "filename": filename})


@app.route("/api/pdf/import", methods=["POST"])
def import_pdf():
    """手动将已有PDF导入知识库"""
    data = request.json
    filename = data.get("filename", "")
    filepath = _resolve_within(PDF_UPLOADS_DIR, filename)
    if not filepath:
        return jsonify({"error": "非法文件名"}), 400
    if not os.path.exists(filepath):
        return jsonify({"error": "文件不存在"}), 404
    result = import_pdf_to_kb(filepath, filename)
    return jsonify({"message": result})


PDF_IMPORTED_INDEX_FILE = os.path.join(DATA_DIR, "pdf_imported_index.json")


def _load_pdf_imported_index() -> dict:
    try:
        with open(PDF_IMPORTED_INDEX_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_pdf_imported_index(index: dict):
    try:
        with open(PDF_IMPORTED_INDEX_FILE, "w", encoding="utf-8") as f:
            json.dump(index, f, ensure_ascii=False)
    except OSError:
        pass


def _ensure_pdf_imported_index(collection) -> dict:
    """首次运行:从现有集合的 ids 一次性迁移已导入的 PDF 前缀,之后增量维护。"""
    index = _load_pdf_imported_index()
    if index or not os.path.exists(PDF_IMPORTED_INDEX_FILE):
        return index
    try:
        existing = collection.get()
        for eid in existing.get("ids", []):
            prefix = re.sub(r"_p\d+$", "", eid)
            if prefix and prefix != eid:
                index[prefix] = True
        _save_pdf_imported_index(index)
    except Exception as e:
        print(f"[PDF-INDEX] 迁移索引失败: {e}")
    return index


def import_pdf_to_kb(filepath: str, filename: str) -> str:
    """将PDF全文向量化并存入知识库"""
    try:
        text = extract_pdf_text(filepath)
        if not text.strip():
            return "PDF无可提取文本，未入库"

        # 分块
        chunks = chunk_text(text, chunk_size=500, overlap=100)
        if not chunks:
            return "文本过短，未入库"

        client = get_chroma_client()
        collection = client.get_or_create_collection(
            name="shizheng_news",
            metadata={"description": "考公时政新闻知识库", "hnsw:space": "cosine"}
        )

        # 检查是否已导入过（用本地索引,避免每次全量拉取整个集合）
        index = _ensure_pdf_imported_index(collection)
        prefix = filename.replace(".pdf", "")
        if prefix in index:
            return "该PDF已导入过知识库"

        # 批量嵌入（每批20条）
        all_embeddings = []
        batch_size = 20
        for i in range(0, len(chunks), batch_size):
            batch = chunks[i:i + batch_size]
            embs = get_embedding(batch)
            if not embs:
                return f"嵌入API失败，已处理 {i}/{len(chunks)} 块"
            all_embeddings.extend(embs)

        # 写入
        chunk_ids = [f"{prefix}_p{i}" for i in range(len(chunks))]
        metadatas = [{"title": filename, "date": _now().strftime("%Y-%m-%d"), "source": "PDF导入"} for _ in chunks]
        collection.add(ids=chunk_ids, documents=chunks, embeddings=all_embeddings, metadatas=metadatas)
        index[prefix] = True
        _save_pdf_imported_index(index)
        return f"已将 {len(chunks)} 段内容导入知识库"
    except Exception as e:
        return f"导入失败: {e}"


@app.route("/api/pdf/extract", methods=["POST"])
def extract_pdf_questions():
    """从PDF中提取指定页范围的内容，让AI生成题目"""
    data = request.json
    filename = data.get("filename", "")
    page_start = data.get("page_start", 1)
    page_end = data.get("page_end", None)
    num_questions = data.get("num_questions", 5)

    filepath = _resolve_within(PDF_UPLOADS_DIR, filename)
    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "PDF文件不存在"}), 404

    # 提取指定页范围文本
    doc = fitz.open(filepath)
    total_pages = len(doc)
    page_start = max(1, min(page_start, total_pages))
    if page_end is None:
        page_end = total_pages
    page_end = max(page_start, min(page_end, total_pages))

    text_parts = []
    for i in range(page_start - 1, page_end):
        text_parts.append(doc[i].get_text())
    doc.close()

    content = "\n".join(text_parts).strip()
    if not content:
        return jsonify({"error": "该页范围内无可提取文本"}), 400

    # 截取前4000字避免超长
    if len(content) > 4000:
        content = content[:4000]

    prompt = f"""基于以下PDF文档内容，生成{num_questions}道单选题。

【文档内容】
{content}

请严格按以下JSON格式输出（不要输出其他内容）：
```json
[
  {{
    "id": 1,
    "question": "题目内容",
    "options": {{"A": "选项A", "B": "选项B", "C": "选项C", "D": "选项D"}},
    "answer": "正确答案字母",
    "explanation": "简要解析"
  }}
]
```"""

    system = "你是公务员考试出题专家。根据提供的材料出题，题目要有区分度，选项要有迷惑性。只输出JSON，不要其他文字。"
    result = call_deepseek(prompt, system)

    # 解析JSON
    try:
        # 提取JSON部分
        json_match = re.search(r'\[[\s\S]*\]', result)
        if json_match:
            questions = json.loads(json_match.group())
        else:
            questions = json.loads(result)
    except json.JSONDecodeError:
        return jsonify({
            "error": "AI返回格式异常，请重试",
            "raw": result
        }), 500

    return jsonify({
        "filename": filename,
        "pages": f"{page_start}-{page_end}",
        "total_pages": total_pages,
        "questions": questions
    })


@app.route("/api/pdf/check", methods=["POST"])
def check_answer():
    """AI判断用户答案并给出详细解析"""
    data = request.json
    question = data.get("question", "")
    options = data.get("options", {})
    correct_answer = data.get("correct_answer", "")
    user_answer = data.get("user_answer", "")
    explanation = data.get("explanation", "")

    is_correct = user_answer.upper() == correct_answer.upper()

    # 调用AI给出详细解析
    options_text = "\n".join([f"{k}. {v}" for k, v in options.items()])
    prompt = f"""题目：{question}
{options_text}

正确答案：{correct_answer}
用户选择：{user_answer}
用户{'回答正确' if is_correct else '回答错误'}。

请给出详细的解题分析：
1. 逐项分析每个选项的对错原因
2. 解释为什么正确答案是{correct_answer}
3. 给出相关知识点的记忆技巧"""

    system = "你是公务员考试辅导专家，请给出清晰、有条理的解题分析。"
    analysis = call_deepseek(prompt, system)
    analysis_html = markdown.markdown(analysis, extensions=["tables", "fenced_code"])

    return jsonify({
        "is_correct": is_correct,
        "correct_answer": correct_answer,
        "user_answer": user_answer,
        "analysis": analysis,
        "analysis_html": analysis_html
    })


# --- PDF题目提取刷题模块 ---
PDF_QUESTIONS_DIR = os.path.join(DATA_DIR, "pdf_questions")
os.makedirs(PDF_QUESTIONS_DIR, exist_ok=True)


def ai_generate_questions_from_pdf(filepath: str) -> list:
    """当PDF无可提取文本时，使用AI根据PDF内容生成题目
    对于扫描件等图片PDF，先尝试用fitz提取图片描述，再用AI出题
    """
    # 尝试提取PDF中每页的文本（即使很少）;with 保证异常时也关闭文档
    with fitz.open(filepath) as doc:
        page_count = len(doc)
        # 获取文件名作为主题参考
        filename = os.path.basename(filepath)
        topic = re.sub(r'\.(pdf|PDF)$', '', filename)
        topic = re.sub(r'[_\-]', ' ', topic)

        # 尝试提取少量文本作为上下文
        sparse_text = ""
        for page in doc:
            t = page.get_text().strip()
            if t:
                sparse_text += t + "\n"

    # 构建prompt
    if sparse_text and len(sparse_text) > 50:
        # 有部分文本但不足以直接提取题目
        context_hint = f"以下是从PDF中提取到的部分文本内容：\n{sparse_text[:3000]}\n\n"
    else:
        # 完全无文本（纯图片PDF）
        context_hint = f"这是一份名为《{topic}》的PDF文档（共{page_count}页），无法提取文本内容。\n\n"

    prompt = f"""{context_hint}请根据以上信息，生成20道公务员考试时政类选择题。

要求：
1. 每道题必须有4个选项（A、B、C、D）
2. 必须标注正确答案
3. 题目应涵盖时政热点、政策法规、重要会议等内容
4. 题目难度适中，符合公务员考试水平

请严格按照以下JSON格式输出（不要输出其他内容）：
[
  {{
    "id": 1,
    "question": "题干内容",
    "options": {{"A": "选项A", "B": "选项B", "C": "选项C", "D": "选项D"}},
    "answer": "正确答案字母"
  }},
  ...
]"""

    system = "你是公务员考试命题专家，擅长根据时政材料出选择题。请只输出JSON数组，不要输出任何其他文字。"
    result = call_deepseek(prompt, system)

    # 解析AI返回的JSON
    questions = _parse_ai_questions_response(result)
    return questions


def _parse_ai_questions_response(text: str) -> list:
    """解析AI返回的题目JSON(复用 _parse_json_loose 的宽松解析)"""
    def _valid(questions):
        valid = []
        for q in questions:
            if not isinstance(q, dict):
                continue
            if all(k in q for k in ("id", "question", "options", "answer")):
                if isinstance(q["options"], dict) and len(q["options"]) >= 2:
                    valid.append(q)
        return valid

    parsed = _parse_json_loose(text)
    if isinstance(parsed, list):
        return _valid(parsed)

    # 兜底:提取 JSON 数组片段
    match = re.search(r'\[[\s\S]*\]', text or "")
    if match:
        try:
            questions = json.loads(match.group())
            if isinstance(questions, list):
                return _valid(questions)
        except json.JSONDecodeError:
            pass
    return []


def parse_questions_from_text(text: str) -> list:
    """从PDF文本中提取完整的选择题，保证题目完整性
    支持两种格式：
    1. 题号在题干前面：1. 题干文本\nA.选项...
    2. 题号在题干后面（粉笔等）：题干文本\n1.\nA.选项...
    """
    questions = []
    lines = text.split('\n')

    # 先尝试检测格式：题号是否单独一行
    # 找所有 "数字." 单独成行的位置
    num_line_indices = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if re.match(r'^\d{1,3}\.\s*$', stripped):
            num_line_indices.append(i)

    if len(num_line_indices) >= 5:
        # 格式2：题号单独一行（粉笔格式）
        questions = _parse_format_fenbi(lines, num_line_indices)
    else:
        # 格式1：题号在题干开头
        questions = _parse_format_standard(text)

    return questions


def _parse_format_fenbi(lines: list, num_indices: list) -> list:
    """解析粉笔格式：题干在题号前面，选项在题号后面"""
    questions = []
    # 过滤掉页眉页脚行
    skip_patterns = [r'^·\s*本试卷', r'^第\s*\d+\s*页', r'^\d{4}年.*模考', r'^\d{4}年.*大赛', r'^.*执法类\）?\s*$']

    for idx_pos, line_idx in enumerate(num_indices):
        num_match = re.match(r'^(\d{1,3})\.\s*$', lines[line_idx].strip())
        if not num_match:
            continue
        num = int(num_match.group(1))

        # 提取选项（题号行之后）
        options = {}
        opt_end = line_idx + 1
        for j in range(line_idx + 1, min(line_idx + 20, len(lines))):
            opt_match = re.match(r'^([A-D])[.．]\s*(.+)', lines[j].strip())
            if opt_match:
                options[opt_match.group(1)] = opt_match.group(2).strip()
                opt_end = j + 1
            elif options and not re.match(r'^[A-D][.．]', lines[j].strip()):
                # 选项可能换行续接
                if lines[j].strip() and not re.match(r'^\d{1,3}\.\s*$', lines[j].strip()):
                    last_key = list(options.keys())[-1]
                    options[last_key] += lines[j].strip()
                else:
                    break

        if len(options) < 2:
            continue

        # 提取题干（从上一个题目的选项结束到当前题号之间）
        if idx_pos == 0:
            stem_start = 0
        else:
            # 从上一题的选项结束位置开始
            prev_num_idx = num_indices[idx_pos - 1]
            stem_start = prev_num_idx + 1
            # 跳过上一题的选项行
            for j in range(prev_num_idx + 1, line_idx):
                if re.match(r'^[A-D][.．]', lines[j].strip()):
                    stem_start = j + 1
                elif lines[j].strip() and stem_start <= j and not re.match(r'^[A-D][.．]', lines[j].strip()):
                    break

        # 收集题干行
        stem_lines = []
        for j in range(stem_start, line_idx):
            l = lines[j].strip()
            if not l:
                continue
            # 跳过页眉页脚
            if any(re.match(p, l) for p in skip_patterns):
                continue
            # 跳过章节标题（如 "一. 政治理论：..."）
            if re.match(r'^[一二三四五六七八九十]+[.．、]', l):
                continue
            # 跳过上一题的选项残留
            if re.match(r'^[A-D][.．]', l):
                continue
            stem_lines.append(l)

        stem = ' '.join(stem_lines).strip()
        # 清理多余空格
        stem = re.sub(r'\s+', ' ', stem)

        if len(stem) < 5:
            continue

        # 检查答案
        answer = ""
        for j in range(opt_end, min(opt_end + 3, len(lines))):
            ans_match = re.search(r'答案[：:]\s*\[?([A-D])\]?', lines[j] if j < len(lines) else "")
            if ans_match:
                answer = ans_match.group(1)
                break

        questions.append({
            "id": num,
            "question": stem,
            "options": options,
            "answer": answer
        })

    return questions


def _parse_format_standard(text: str) -> list:
    """解析标准格式：题号在题干开头"""
    questions = []
    parts = re.split(r'\n(?=\d{1,3}[.．]\s*[^\s\d])', text)

    for part in parts:
        part = part.strip()
        if not part:
            continue
        num_match = re.match(r'^(\d{1,3})[.．]\s*([\s\S]*)', part)
        if not num_match:
            continue

        num = int(num_match.group(1))
        body = num_match.group(2).strip()
        if not body:
            continue

        # 提取选项
        option_matches = re.findall(r'(?:^|\n)\s*([A-D])[.．、]\s*(.+?)(?=(?:\n\s*[A-D][.．、])|(?:\n\s*答案)|$)', body, re.DOTALL)
        if len(option_matches) < 2:
            continue

        # 题干
        first_opt = re.search(r'(?:^|\n)\s*A[.．、]\s*', body)
        if first_opt:
            stem = body[:first_opt.start()].strip()
        else:
            continue

        stem = re.sub(r'\s+', ' ', stem).strip()
        if len(stem) < 5:
            continue

        options = {}
        for key, val in option_matches:
            options[key] = re.sub(r'\s+', ' ', val).strip()

        if 'A' not in options or 'B' not in options:
            continue

        answer = ""
        ans_match = re.search(r'答案[：:]\s*\[?([A-D])\]?', body)
        if ans_match:
            answer = ans_match.group(1)

        questions.append({
            "id": num,
            "question": stem,
            "options": options,
            "answer": answer
        })

    return questions


def _extract_or_generate_questions(filepath: str):
    """从PDF提取题目;无文本或格式无法识别时改用AI生成。返回 (questions, ai_generated)。"""
    text = extract_pdf_text(filepath)
    if not text.strip():
        return ai_generate_questions_from_pdf(filepath), True
    questions = parse_questions_from_text(text)
    if questions:
        return questions, False
    return ai_generate_questions_from_pdf(filepath), True


@app.route("/api/pdf/extract-questions", methods=["POST"])
def extract_questions_from_pdf():
    """从PDF中提取所有选择题，保存到本地JSON"""
    data = request.json
    filename = data.get("filename", "")
    filepath = _resolve_within(PDF_UPLOADS_DIR, filename)
    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "PDF文件不存在"}), 404

    # 检查是否已提取过
    safe_name = re.sub(r'[^\w\-.]', '_', filename)
    json_path = os.path.join(PDF_QUESTIONS_DIR, safe_name + ".json")
    if os.path.exists(json_path):
        with open(json_path, "r", encoding="utf-8") as f:
            existing = json.load(f)
        return jsonify({"message": f"已提取过，共{len(existing)}题", "count": len(existing), "questions": existing})

    # 提取PDF全文(无文本或格式无法识别时自动改用AI生成)
    questions, ai_generated = _extract_or_generate_questions(filepath)

    if not questions:
        return jsonify({"error": "未能提取或生成题目，请检查PDF内容"}), 400

    # 保存
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(questions, f, ensure_ascii=False, indent=2)

    # 同步到GitHub
    try:
        import threading as _t
        _t.Thread(target=git_sync_to_github, args=(f"auto: 提取题目 {filename}",), daemon=True).start()
    except Exception:
        pass

    msg = f"AI生成{len(questions)}道题目" if ai_generated else f"成功提取{len(questions)}道题目"
    return jsonify({"message": msg, "count": len(questions), "questions": questions, "ai_generated": ai_generated})


@app.route("/api/pdf/questions")
def get_pdf_questions():
    """获取某PDF已提取的题目"""
    filename = request.args.get("filename", "")
    safe_name = re.sub(r'[^\w\-.]', '_', filename)
    json_path = _resolve_within(PDF_QUESTIONS_DIR, safe_name + ".json")
    if not json_path or not os.path.exists(json_path):
        return jsonify({"questions": [], "count": 0})
    with open(json_path, "r", encoding="utf-8") as f:
        questions = json.load(f)
    return jsonify({"questions": questions, "count": len(questions)})


@app.route("/api/pdf/questions/analyze", methods=["POST"])
def analyze_question():
    """AI解析单道题目"""
    data = request.json
    question = data.get("question", "")
    options = data.get("options", {})
    user_answer = data.get("user_answer", "")
    correct_answer = data.get("correct_answer", "")

    options_text = "\n".join([f"{k}. {v}" for k, v in options.items()])

    if correct_answer:
        prompt = f"""题目：{question}
{options_text}

正确答案：{correct_answer}
用户选择：{user_answer}

请给出详细解析：
1. 逐项分析每个选项
2. 解释正确答案的原因
3. 给出相关知识点和记忆技巧"""
    else:
        prompt = f"""题目：{question}
{options_text}

用户选择：{user_answer}

请分析这道题：
1. 判断正确答案应该是哪个
2. 逐项分析每个选项的对错
3. 给出解题思路和相关知识点"""

    system = "你是公务员考试辅导专家，请给出清晰、有条理的解题分析。"
    analysis = call_deepseek(prompt, system)
    analysis_html = markdown.markdown(analysis, extensions=["tables", "fenced_code"])

    # 如果没有标准答案，尝试从AI回复中提取
    ai_answer = ""
    if not correct_answer:
        ans_match = re.search(r'正确答案[是为：:]+\s*([A-D])', analysis)
        if ans_match:
            ai_answer = ans_match.group(1)

    return jsonify({
        "analysis": analysis,
        "analysis_html": analysis_html,
        "ai_answer": ai_answer
    })


@app.route("/api/pdf/questions/reextract", methods=["POST"])
def reextract_questions():
    """重新提取题目（删除旧缓存）"""
    data = request.json
    filename = data.get("filename", "")
    safe_name = re.sub(r'[^\w\-.]', '_', filename)
    json_path = os.path.join(PDF_QUESTIONS_DIR, safe_name + ".json")
    if os.path.exists(json_path):
        os.remove(json_path)
    # 重新提取
    filepath = _resolve_within(PDF_UPLOADS_DIR, filename)
    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "PDF文件不存在"}), 404
    questions, ai_generated = _extract_or_generate_questions(filepath)

    if not questions:
        return jsonify({"error": "未能提取或生成题目"}), 400
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(questions, f, ensure_ascii=False, indent=2)
    msg = f"AI重新生成{len(questions)}道题" if ai_generated else f"重新提取成功，共{len(questions)}道题"
    return jsonify({"message": msg, "count": len(questions), "questions": questions, "ai_generated": ai_generated})


# --- 知识库管理 ---
@app.route("/api/collections")
def list_collections():
    """列出所有知识库集合"""
    client = get_chroma_client()
    collections = client.list_collections()
    result = []
    for col in collections:
        c = client.get_collection(col.name)
        meta = col.metadata or {}
        display = meta.get("display_name", None)
        if not display:
            # 默认知识库显示中文名
            if col.name == "shizheng_news":
                display = "时政新闻库"
            else:
                display = col.name
        result.append({
            "name": col.name,
            "display_name": display,
            "count": c.count(),
            "metadata": meta
        })
    return jsonify(result)


@app.route("/api/collections", methods=["POST"])
def create_collection():
    """创建新的知识库集合"""
    data = request.json
    display_name = data.get("name", "").strip()
    description = data.get("description", "")
    if not display_name:
        return jsonify({"error": "请输入知识库名称"}), 400

    # 转换为合法的集合名
    col_name = sanitize_collection_name(display_name)

    client = get_chroma_client()
    try:
        collection = client.get_or_create_collection(
            name=col_name, metadata={"description": description, "display_name": display_name, "hnsw:space": "cosine"}
        )
        return jsonify({"name": col_name, "display_name": display_name, "count": collection.count(), "message": "创建成功"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/collections/<name>/upload", methods=["POST"])
def upload_to_collection(name):
    """上传文本到指定知识库"""
    data = request.json
    text = data.get("text", "").strip()
    title = data.get("title", "手动添加")
    if not text:
        return jsonify({"error": "请输入文本内容"}), 400

    client = get_chroma_client()
    try:
        collection = client.get_collection(name)
    except Exception:
        return jsonify({"error": f"知识库 '{name}' 不存在"}), 404

    chunks = chunk_text(text)
    chunk_ids = [f"{title}_{_now().strftime('%Y%m%d%H%M%S')}_{i}" for i in range(len(chunks))]
    metadatas = [{"title": title, "date": _now().strftime("%Y-%m-%d"), "source": "手动上传"} for _ in chunks]

    embeddings = get_embedding(chunks)
    if not embeddings:
        return jsonify({"error": "嵌入API调用失败"}), 500

    collection.add(ids=chunk_ids, documents=chunks, embeddings=embeddings, metadatas=metadatas)
    return jsonify({"message": f"已添加 {len(chunks)} 个文本块", "total": collection.count()})


@app.route("/api/collections/<name>", methods=["DELETE"])
def delete_collection(name):
    """删除知识库集合"""
    if name == "shizheng_news":
        return jsonify({"error": "默认知识库不可删除"}), 400
    client = get_chroma_client()
    try:
        client.delete_collection(name)
        return jsonify({"message": f"已删除知识库 '{name}'"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- 错题本 ---
@app.route("/api/wrong-book")
def get_wrong_book():
    """获取错题列表"""
    data = load_user_data(_request_uid())
    return jsonify(data.get("wrong_questions", []))


@app.route("/api/wrong-book", methods=["POST"])
def add_wrong_question():
    """添加错题"""
    uid = _request_uid()
    data = load_user_data(uid)
    item = request.json
    item.pop("user_id", None)
    item["id"] = hashlib.md5(f"{item.get('question','')}{_now()}".encode()).hexdigest()[:12]
    item["time"] = _now().strftime("%Y-%m-%d %H:%M:%S")
    data.setdefault("wrong_questions", []).insert(0, item)
    save_user_data(data, uid)
    return jsonify({"message": "已加入错题本"})


@app.route("/api/wrong-book/<qid>", methods=["DELETE"])
def remove_wrong_question(qid):
    """移除错题（已掌握）"""
    uid = _request_uid()
    data = load_user_data(uid)
    data["wrong_questions"] = [q for q in data.get("wrong_questions", []) if q.get("id") != qid]
    save_user_data(data, uid)
    return jsonify({"message": "已移除"})


# --- 做题记录 ---
@app.route("/api/quiz-history", methods=["POST"])
def add_quiz_history():
    """记录一次做题"""
    uid = _request_uid()
    data = load_user_data(uid)
    record = request.json
    record.pop("user_id", None)
    record["time"] = _now().strftime("%Y-%m-%d %H:%M:%S")
    data.setdefault("quiz_history", []).insert(0, record)
    # 只保留最近200条
    data["quiz_history"] = data["quiz_history"][:200]
    save_user_data(data, uid)
    return jsonify({"message": "已记录"})


# --- 收藏 ---
@app.route("/api/favorites")
def get_favorites():
    """获取收藏列表"""
    data = load_user_data(_request_uid())
    return jsonify(data.get("favorites", []))


@app.route("/api/favorites", methods=["POST"])
def add_favorite():
    """收藏文章"""
    uid = _request_uid()
    data = load_user_data(uid)
    item = request.json
    item.pop("user_id", None)
    # 去重
    existing = [f["filename"] for f in data.get("favorites", [])]
    if item.get("filename") in existing:
        return jsonify({"message": "已收藏过"})
    item["time"] = _now().strftime("%Y-%m-%d %H:%M:%S")
    data.setdefault("favorites", []).insert(0, item)
    save_user_data(data, uid)
    return jsonify({"message": "收藏成功"})


@app.route("/api/favorites/<path:filename>", methods=["DELETE"])
def remove_favorite(filename):
    """取消收藏"""
    uid = _request_uid()
    data = load_user_data(uid)
    data["favorites"] = [f for f in data.get("favorites", []) if f.get("filename") != filename]
    save_user_data(data, uid)
    return jsonify({"message": "已取消收藏"})


# --- 学习统计 ---
@app.route("/api/stats")
def get_stats():
    """获取学习统计"""
    data = load_user_data(_request_uid())
    history = data.get("quiz_history", [])
    wrong = data.get("wrong_questions", [])

    total_quizzes = len(history)
    total_questions = sum(h.get("total", 0) for h in history)
    total_correct = sum(h.get("correct", 0) for h in history)
    accuracy = round(total_correct / total_questions * 100, 1) if total_questions else 0

    # 近7天每日统计
    daily = {}
    for h in history:
        day = h.get("time", "")[:10]
        if day:
            if day not in daily:
                daily[day] = {"total": 0, "correct": 0}
            daily[day]["total"] += h.get("total", 0)
            daily[day]["correct"] += h.get("correct", 0)

    # 取最近7天
    from datetime import timedelta
    today = _now().date()
    week_data = []
    for i in range(6, -1, -1):
        d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        info = daily.get(d, {"total": 0, "correct": 0})
        week_data.append({"date": d, "total": info["total"], "correct": info["correct"]})

    return jsonify({
        "total_quizzes": total_quizzes,
        "total_questions": total_questions,
        "total_correct": total_correct,
        "accuracy": accuracy,
        "wrong_count": len(wrong),
        "week_data": week_data
    })


# --- 知识查询追问 ---
@app.route("/api/daily-quiz")
def get_daily_quiz():
    """从最新日报中提取今日随堂测验，返回结构化题目数据"""
    from datetime import timedelta
    for offset in range(3):
        d = (_now() - timedelta(days=offset)).strftime("%Y-%m-%d")
        filepath = os.path.join(DAILY_REPORTS_DIR, f"daily_news_{d}.md")
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()
            parsed = _parse_daily_report_quizzes(content, d)
            if parsed:
                questions = [
                    {
                        "id": idx + 1,
                        "question": item["stem"],
                        "options": item["options"],
                        "answer": item["answer"],
                    }
                    for idx, item in enumerate(parsed)
                ]
                return jsonify({"date": d, "questions": questions})
            quiz_match = re.search(r'今日随堂测验.*?\n(.*?)(?=━━━|📌\s*\*\*明日预告|$)', content, re.DOTALL)
            if not quiz_match:
                continue
            # 解析失败时降级:返回原文供前端展示,而不是静默空结果
            return jsonify({"date": d, "questions": [], "raw": quiz_match.group(1).strip()[:800], "note": "今日测验格式无法解析，已返回原文"})
    return jsonify({"date": "", "questions": []})


@app.route("/api/query/explain", methods=["POST"])
def query_explain():
    """对查询结果进行AI追问解读"""
    data = request.json
    question = data.get("question", "")
    context = data.get("context", "")

    prompt = f"""用户查询了"{question}"，以下是知识库中检索到的相关内容：

{context}

请基于以上内容，为用户做一个清晰的总结和深入解读：
1. 概括核心要点
2. 分析考公相关考点
3. 给出记忆建议"""

    system = "你是公务员考试辅导专家，请基于提供的材料给出精准、有条理的解读。"
    answer = call_deepseek(prompt, system)
    html = markdown.markdown(answer, extensions=["tables", "fenced_code"])
    return jsonify({"answer": answer, "html": html})


# ========== 申论训练模块 ==========

def _search_kb_for_essay(text: str, top_k: int = 5, use_rerank: bool = True) -> str:
    """Search essay materials first, then fall back to the original news collection."""
    query_text = text[:600] if len(text) > 600 else text
    embeddings = get_embedding([query_text])
    guidance = _load_essay_guidance()
    if not embeddings:
        return guidance

    candidates = []
    clients = []
    try:
        clients.append((get_essay_chroma_client(), ESSAY_MATERIALS_COLLECTION))
    except Exception as e:
        print(f"[ESSAY-KB] essay collection unavailable: {e}")
    try:
        clients.append((get_chroma_client(), "shizheng_news"))
    except Exception as e:
        print(f"[ESSAY-KB] legacy collection unavailable: {e}")

    for client, collection_name in clients:
        try:
            collection = client.get_collection(collection_name)
            count = collection.count()
            if not count:
                continue
            recall_n = min(max(top_k * 4, 20), count)
            result = collection.query(query_embeddings=embeddings, n_results=recall_n)
            docs = (result.get("documents") or [[]])[0]
            metadatas = (result.get("metadatas") or [[]])[0]
            for index, doc in enumerate(docs):
                metadata = metadatas[index] if index < len(metadatas) and metadatas[index] else {}
                source = metadata.get("source", collection_name)
                candidates.append({
                    "document": f"[{source}] {doc}",
                    "source": source,
                    "metadata": metadata,
                })
        except Exception as e:
            print(f"[ESSAY-KB] collection {collection_name} unavailable: {e}")

    materials = []
    if candidates:
        documents = [item["document"] for item in candidates]
        if use_rerank:
            reranked = rerank_documents(query_text, documents, top_n=min(top_k, len(documents)))
            if reranked:
                ordered = [candidates[item["index"]] for item in reranked]
            else:
                ordered = candidates[:top_k]
        else:
            ordered = candidates[:top_k]
        for index, item in enumerate(ordered):
            materials.append(f"【检索素材{index + 1}】{item['document'][:500]}")

    parts = []
    if guidance:
        parts.append("【申论批改规则与风格】\n" + guidance)
    if materials:
        parts.append("【申论参考素材】\n" + "\n\n".join(materials))
    return "\n\n".join(parts)


@app.route("/api/essay/review", methods=["POST"])
def essay_review():
    """申论批改打分"""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    essay = str(data.get("essay", "") or "").strip()
    topic = str(data.get("topic", "") or "").strip()

    if not essay:
        return jsonify({"error": "请输入申论内容"}), 400
    if len(essay) < 50:
        return jsonify({"error": "文章太短，至少50字"}), 400
    if ESSAY_MAX_CHARS and len(essay) > ESSAY_MAX_CHARS:
        return jsonify({"error": f"文章过长，最多支持{ESSAY_MAX_CHARS}字"}), 413
    if len(topic) > 500:
        return jsonify({"error": "申论题目不能超过500字"}), 413

    # 批改结果缓存:完全相同输入在 TTL 内秒回
    review_cache_key = _review_cache_key("review", essay, topic)
    cached = _review_cache_get(review_cache_key)
    if cached:
        return jsonify(cached)

    # 从知识库检索相关素材
    kb_materials = _search_kb_for_essay(essay)

    topic_line = f"\n申论题目：{topic}" if topic else ""
    materials_line = f"\n\n【知识库参考素材】\n{kb_materials}" if kb_materials else ""

    prompt = f"""请批改以下申论文章，按照公务员考试评分标准进行评价。{topic_line}

【用户文章】
{essay}
{materials_line}

请严格按以下格式输出：

## 📊 总体评分

| 维度 | 分数 | 简评 |
|------|------|------|
| 结构布局 | /20 | |
| 论点深度 | /25 | |
| 素材运用 | /20 | |
| 语言表达 | /20 | |
| 政策理论 | /15 | |
| **总分** | **/100** | |

## 📝 整体评价
[2-3句总结性评价]

## 🔍 逐段批注

[对文章各段落逐一给出具体修改建议，指出优点和问题]

## ✅ 修改建议

[列出3-5条最重要的改进方向]

## 💡 推荐素材

[基于知识库素材，推荐2-3个可以引用的时政案例/表述]"""

    system = "你是资深公考申论阅卷专家，有10年申论批改经验。请按照国考申论评分标准进行客观、专业的批改，指出不足的同时肯定优点。"
    answer = call_deepseek(prompt, system, timeout=240, max_tokens=8192, model=REVIEW_MODEL)
    if not answer or answer.lstrip().startswith("AI调用失败:"):
        return jsonify({"error": answer or "AI未返回批改结果"}), 502
    html = markdown.markdown(answer, extensions=["tables", "fenced_code"])
    result = {"answer": answer, "html": html, "has_kb_materials": bool(kb_materials)}
    _review_cache_set(review_cache_key, result)
    return jsonify(result)


@app.route("/api/essay/assist", methods=["POST"])
def essay_assist():
    """AI辅助写作"""
    data = request.json
    topic = data.get("topic", "").strip()
    material = data.get("material", "").strip()
    word_count = data.get("word_count", 1000)

    if not topic:
        return jsonify({"error": "请输入申论题目"}), 400

    # 从知识库检索相关素材
    kb_materials = _search_kb_for_essay(topic + " " + material)

    material_line = f"\n\n【背景材料】\n{material}" if material else ""
    kb_line = f"\n\n【知识库素材（请融入文章）】\n{kb_materials}" if kb_materials else ""

    prompt = f"""请根据以下申论题目撰写一篇示范申论。

【题目】{topic}{material_line}{kb_line}

要求：
1. 字数约{word_count}字
2. 严格按照申论格式：标题 → 开头（引出主题）→ 分论点（2-3个）→ 结尾（总结升华）
3. 融入时政热点和官方表述
4. 语言规范，逻辑清晰
5. 标注引用的素材来源

请按以下格式输出：

## ✍️ 示范申论

[完整申论文章]

---

## 📌 写作思路解析

- **标题**：[解释标题拟定思路]
- **结构**：[解释分论点设置逻辑]
- **素材运用**：[列出引用的时政案例]

## 🎯 关键表述参考

[列出3-5句可直接使用的官方规范表述]"""

    system = "你是公务员考试申论辅导名师，擅长撰写高分申论范文。请结合最新时政，写出逻辑严谨、语言规范、有深度的申论。"
    answer = call_deepseek(prompt, system)
    html = markdown.markdown(answer, extensions=["tables", "fenced_code"])
    return jsonify({"answer": answer, "html": html, "has_kb_materials": bool(kb_materials)})


@app.route("/api/essay/polish", methods=["POST"])
def essay_polish():
    """申论润色优化"""
    data = request.json
    essay = data.get("essay", "").strip()
    style = data.get("style", "政论")

    if not essay:
        return jsonify({"error": "请输入需要润色的文章"}), 400
    if len(essay) < 50:
        return jsonify({"error": "文章太短，至少50字"}), 400

    # 从知识库检索相关素材
    kb_materials = _search_kb_for_essay(essay)
    kb_line = f"\n\n【知识库参考素材（可用于补充）】\n{kb_materials}" if kb_materials else ""

    prompt = f"""请将以下文章按照「{style}」风格进行润色优化，使其更符合公务员申论写作规范。

【原文】
{essay}{kb_line}

润色要求：
1. 保持原文核心观点不变
2. 优化语言表达，使用官方规范用语
3. 加强论证逻辑，补充论据
4. 如有相关时政素材，适当融入
5. 纠正语病和不规范表述

请按以下格式输出：

## ✨ 润色后文章

[完整的润色后文章]

---

## 📋 修改说明

| 修改位置 | 原文 | 修改后 | 修改原因 |
|----------|------|--------|----------|
| ... | ... | ... | ... |

## 💎 提升要点

[总结3-5条主要提升点]"""

    system = f"你是资深申论写作教练，专长{style}类文体。请在保持原文核心观点的基础上进行专业润色，提升文章质量。"
    answer = call_deepseek(prompt, system)
    html = markdown.markdown(answer, extensions=["tables", "fenced_code"])
    return jsonify({"answer": answer, "html": html, "has_kb_materials": bool(kb_materials)})


@app.route("/api/essay/extract-topic", methods=["POST"])
def essay_extract_topic():
    """上传题目文件(PDF/Word)，提取并整理出申论题目与背景材料"""
    if "file" not in request.files:
        return jsonify({"error": "未选择文件"}), 400
    file = request.files["file"]
    fname = file.filename or ""
    if not fname.lower().endswith((".pdf", ".docx", ".txt", ".md")):
        return jsonify({"error": "仅支持 PDF、Word(.docx) 或文本文件"}), 400

    safe = fname.replace("/", "_").replace("\\", "_")
    filepath = os.path.join(ESSAY_TEMP_DIR, f"essay_topic_{_now().strftime('%Y%m%d%H%M%S')}_{safe}")
    file.save(filepath)

    try:
        raw_text = extract_document_text(filepath, fname)
    except Exception as e:
        return jsonify({"error": f"文件解析失败: {e}"}), 400
    finally:
        try:
            os.remove(filepath)
        except Exception:
            pass

    raw_text = raw_text.strip()
    if not raw_text:
        return jsonify({"error": "未能从文件中提取到文本（可能是扫描件图片）"}), 400

    # 截断，避免超长
    snippet = raw_text[:6000]
    prompt = f"""下面是从用户上传的申论题目文件中提取的原始文本，可能包含背景材料、作答要求等。请你整理出结构化的题目信息。

【原始文本】
{snippet}

请严格输出 JSON（不要任何额外解释、不要markdown代码块包裹）：
{{
  "topic": "申论作答的核心题目/写作要求（如果是大作文题，提炼出写作主题与要求）",
  "material": "题目附带的背景材料摘要（精简到400字以内，保留关键数据与事例）",
  "requirements": "字数、文体等具体作答要求"
}}"""
    system = "你是申论命题解析专家，擅长从题目文件中精准提取写作要求和背景材料。只输出合法JSON。"
    answer = call_deepseek(prompt, system)

    # 解析JSON
    parsed = _parse_json_loose(answer)
    if not parsed:
        # 兜底：把全文当material返回
        return jsonify({
            "topic": "",
            "material": raw_text[:2000],
            "requirements": "",
            "raw_len": len(raw_text),
            "note": "未能自动结构化，已返回原文供你手动确认"
        })
    parsed["raw_len"] = len(raw_text)
    return jsonify(parsed)


def _essay_temp_paper_path(paper_id: str) -> str:
    """Resolve a short-lived local-file upload token without path traversal."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,120}", paper_id or ""):
        return ""
    return os.path.join(ESSAY_TEMP_DIR, f"{paper_id}.json")


@app.route("/mobile-upload")
def mobile_upload_page():
    """Mobile web-view file picker used because Mini Programs cannot browse all local files natively."""
    return send_from_directory(STATIC_DIR, "mobile-upload.html")


@app.route("/api/essay/paper-upload", methods=["POST"])
def essay_paper_upload():
    """Parse a locally selected paper and return a short-lived token for full review."""
    _cleanup_old_files(ESSAY_TEMP_DIR)
    if "file" not in request.files:
        return jsonify({"error": "未选择整套试卷文件"}), 400
    file = request.files["file"]
    fname = file.filename or "essay_paper"
    if not fname.lower().endswith((".pdf", ".docx", ".txt", ".md")):
        return jsonify({"error": "整套试卷仅支持 PDF、Word(.docx)、TXT 或 Markdown"}), 400
    if request.content_length and request.content_length > 25 * 1024 * 1024:
        return jsonify({"error": "上传文件不能超过25MB"}), 413

    safe_name = secure_filename(fname) or "essay_paper"
    filepath = os.path.join(
        ESSAY_TEMP_DIR,
        f"essay_local_{_now().strftime('%Y%m%d%H%M%S%f')}_{safe_name}",
    )
    file.save(filepath)
    try:
        paper_text = extract_document_text(filepath, fname).strip()
    except Exception as exc:
        return jsonify({"error": f"整套试卷解析失败: {exc}"}), 400
    finally:
        try:
            os.remove(filepath)
        except OSError:
            pass

    if not paper_text:
        return jsonify({"error": "未能从文件中提取到文字，扫描件请先转为可识别文本或图片"}), 400
    paper_id = secrets.token_urlsafe(24)
    temp_path = _essay_temp_paper_path(paper_id)
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump({
            "filename": fname,
            "paper_text": paper_text,
            "created_at": time.time(),
        }, f, ensure_ascii=False)
    return jsonify({
        "paper_id": paper_id,
        "filename": fname,
        "chars": len(paper_text),
        "expires_minutes": 30,
    })


def _full_review_prepare(paper_text: str, topic: str):
    """阶段一:先审题,输出每题评分要点 JSON(不含作答)。
    结果按(试卷, 题目)缓存:同一试卷不同作答共用审题结果。失败返回 None(调用方降级为单阶段)。"""
    cache_key = _review_cache_key("prepare", paper_text, topic)
    cached = _review_cache_get(cache_key)
    if cached:
        return cached
    prompt = f"""请先审题,不要批改作答。根据以下申论试卷,识别包含的每道题并给出评分要点。

【试卷材料与题目】
{paper_text[:25000]}

【申论题目(可选)】
{topic or '未提供'}

请严格输出合法 JSON(不要 Markdown 代码块、不要额外解释):
{{
  "questions": [
    {{
      "id": "1",
      "type": "概括归纳/综合分析/提出对策/应用文/大作文/其他",
      "task": "题目要求简述",
      "max_score": 分值(未给出则填 0),
      "key_points": [
        {{"point": "材料要点", "evidence": "材料依据(原文或段落位置)"}}
      ]
    }}
  ]
}}"""
    system = "你是严谨的申论命题解析专家,只负责从材料中提炼评分要点,不得虚构材料内容。只输出合法JSON。"
    raw = call_deepseek(prompt, system, timeout=240, max_tokens=8192, model=PREPARE_MODEL)
    parsed = _parse_json_loose(raw)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("questions"), list):
        print("[FULL-REVIEW] 审题失败,降级为单阶段批改")
        return None
    _review_cache_set(cache_key, parsed, ttl=_PREPARE_CACHE_TTL)
    return parsed


def _load_essay_anchor(max_chars: int = 1400) -> str:
    """读取批改案例作为评分松紧度参照(锚定)。"""
    files = sorted(glob.glob(os.path.join(ESSAY_VAULT_DIR, "批改案例", "*.md")))
    if not files:
        return ""
    try:
        with open(files[0], "r", encoding="utf-8") as f:
            return f.read()[:max_chars]
    except OSError:
        return ""


_TYPE_STANDARDS = {
    "概括归纳": "小题-概括归纳.md",
    "综合分析": "小题-综合分析.md",
    "提出对策": "小题-提出对策.md",
    "应用文": "小题-应用文.md",
    "大作文": "大作文.md",
}


def _load_standard_for_type(qtype: str, max_chars: int = 1200) -> str:
    """按题型加载对应评分标准文件。"""
    fname = _TYPE_STANDARDS.get(qtype)
    if not fname:
        return ""
    path = os.path.join(ESSAY_VAULT_DIR, "评分标准", fname)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()[:max_chars]
    except OSError:
        return ""


def _load_problem_labels(max_chars: int = 1400) -> str:
    """加载问题标签索引,供批改输出按体系归类。"""
    path = os.path.join(ESSAY_VAULT_DIR, "问题标签", "问题标签索引.md")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()[:max_chars]
    except OSError:
        return ""


def _validate_full_review_report(report: dict) -> list:
    """评分自洽性校验:总分≈分项和、分数不超满分、要点状态合法。返回 warnings 列表。"""
    warnings = []
    if not isinstance(report, dict):
        return warnings
    overview = report.get("overview") or {}
    questions = report.get("questions") or []
    total = overview.get("total_score")
    try:
        total_f = float(total)
    except (TypeError, ValueError):
        total_f = None
    if total_f is not None and isinstance(questions, list) and questions:
        scored = []
        consistent = True
        for q in questions:
            try:
                scored.append(float(q.get("score")))
            except (TypeError, ValueError):
                consistent = False
                break
        if consistent:
            sum_f = round(sum(scored), 1)
            if abs(sum_f - total_f) > 15:
                warnings.append(f"总分({total_f})与分项之和({sum_f})偏差较大,建议复核")
    for q in questions if isinstance(questions, list) else []:
        if not isinstance(q, dict):
            continue
        qid = q.get("id") or "?"
        try:
            max_score = float(q.get("max_score"))
            score = float(q.get("score"))
            if max_score > 0 and score > max_score + 0.5:
                warnings.append(f"第{qid}题得分({score})超过满分({max_score})")
        except (TypeError, ValueError):
            pass
        for kp in q.get("key_points") or []:
            if isinstance(kp, dict):
                status = str(kp.get("status", ""))
                if status and status not in {"命中", "部分命中", "未命中", "材料外", "未结构化"}:
                    warnings.append(f"第{qid}题要点状态不合法: {status}")
    return warnings


@app.route("/api/essay/full-review", methods=["POST"])
def essay_full_review():
    """Review a complete essay paper: material, prompts and candidate answers."""
    data = request.get_json(silent=True) if request.is_json else request.form
    data = data or {}
    uploaded = request.files.get("file") or request.files.get("paper_file")
    paper_text = str(data.get("paper_text", "") or "").strip()
    paper_id = str(data.get("paper_id", "") or "").strip()
    reference_text = str(data.get("reference_text", "") or "").strip()
    reference_id = str(data.get("reference_id", "") or "").strip()
    source = "text"
    temporary_path = ""

    if uploaded and uploaded.filename:
        original_name = uploaded.filename
        if not original_name.lower().endswith((".pdf", ".docx", ".txt", ".md")):
            return jsonify({"error": "整套试卷仅支持 PDF、Word(.docx)、TXT 或 Markdown 文件"}), 400
        if request.content_length and request.content_length > 25 * 1024 * 1024:
            return jsonify({"error": "上传文件不能超过25MB"}), 413
        safe_name = secure_filename(original_name) or "essay_paper"
        temporary_path = os.path.join(
            ESSAY_TEMP_DIR,
            f"essay_full_{_now().strftime('%Y%m%d%H%M%S%f')}_{safe_name}",
        )
        uploaded.save(temporary_path)
        try:
            paper_text = extract_document_text(temporary_path, original_name).strip()
            source = "file"
        except Exception as exc:
            return jsonify({"error": f"整套试卷解析失败: {exc}"}), 400
        finally:
            try:
                os.remove(temporary_path)
            except OSError:
                pass

    if not paper_text and not uploaded and paper_id:
        temp_path = _essay_temp_paper_path(paper_id)
        try:
            with open(temp_path, "r", encoding="utf-8") as f:
                temp_paper = json.load(f)
            if time.time() - float(temp_paper.get("created_at", 0)) > 30 * 60:
                raise ValueError("本地文件上传已过期，请重新选择")
            paper_text = str(temp_paper.get("paper_text", "")).strip()
            source = "local_file"
        except FileNotFoundError:
            return jsonify({"error": "本地文件上传记录不存在，请重新选择文件"}), 400
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return jsonify({"error": str(exc)}), 400

    if not reference_text and reference_id:
        reference_path = _essay_temp_paper_path(reference_id)
        try:
            with open(reference_path, "r", encoding="utf-8") as f:
                reference_record = json.load(f)
            if time.time() - float(reference_record.get("created_at", 0)) > 30 * 60:
                raise ValueError("参考答案文件已过期，请重新选择")
            reference_text = str(reference_record.get("paper_text", "")).strip()
        except FileNotFoundError:
            return jsonify({"error": "参考答案文件不存在，请重新选择"}), 400
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return jsonify({"error": str(exc)}), 400

    answers = data.get("answers", "")
    if isinstance(answers, (dict, list)):
        answers = json.dumps(answers, ensure_ascii=False)
    answers = str(answers or "").strip()
    topic = str(data.get("topic", "") or "").strip()

    if not paper_text:
        return jsonify({"error": "请上传或粘贴申论材料与题目"}), 400
    has_answers = bool(answers)

    # 批改结果缓存:完全相同输入在 TTL 内秒回
    full_cache_key = _review_cache_key("full", paper_text, answers, topic, reference_text)
    cached = _review_cache_get(full_cache_key)
    if cached:
        return jsonify(cached)

    # Keep a complete enough context for ordinary national/provincial exam papers,
    # while avoiding an unbounded request from a scanned or duplicated document.
    paper_limit = 30000
    answer_limit = 20000
    paper_truncated = len(paper_text) > paper_limit
    answer_truncated = len(answers) > answer_limit
    paper_for_prompt = paper_text[:paper_limit]
    answers_for_prompt = answers[:answer_limit] if has_answers else "未提供考生作答，请只生成参考要点和参考答案。"
    retrieval_text = "\n".join([topic, paper_for_prompt[:1200], answers_for_prompt[:800]]).strip()
    kb_materials = _search_kb_for_essay(retrieval_text, top_k=5, use_rerank=True)
    reference_line = reference_text[:18000] if reference_text else "未提供官方参考答案或分值。"

    # 阶段一:先审题提炼评分要点(同一试卷不同作答可缓存复用)
    prepare = _full_review_prepare(paper_for_prompt, topic)
    guidance_blocks = []
    if prepare:
        prepare_json = json.dumps(prepare, ensure_ascii=False)
        guidance_blocks.append(f"【阶段一审题要点(必须逐题核对,不得遗漏要点;与材料冲突时以材料为准)】\n{prepare_json[:6000]}")
        standards = []
        for q in prepare.get("questions") or []:
            if not isinstance(q, dict):
                continue
            qtype = q.get("type", "")
            std = _load_standard_for_type(qtype)
            if std:
                standards.append(f"【第{q.get('id', '?')}题({qtype})评分标准】\n{std}")
        if standards:
            guidance_blocks.append("\n\n".join(standards))
    anchor = _load_essay_anchor()
    if anchor:
        guidance_blocks.append(f"【评分参照案例(用于校准评分松紧度,参照其严格程度)】\n{anchor}")
    labels = _load_problem_labels()
    if labels:
        guidance_blocks.append(f"【问题标签体系(problem_labels 必须从中取值)】\n{labels}")
    guidance_text = "\n\n".join(guidance_blocks)

    prompt = f"""请批改一整套申论试卷，必须同时依据【试卷材料与题目】、【考生作答】、【阶段一审题要点/评分标准】和【申论知识库规则】完成逐题评分与修改。

{guidance_text}

【试卷材料与题目】
{paper_for_prompt}

【考生作答】
{answers_for_prompt}

【官方参考答案与分值（可选）】
{reference_line}

【申论知识库规则与参考内容】
{kb_materials or '未检索到额外内容，请依据通用申论评分原则，并明确说明依据不足。'}

请完成以下任务：
0. 严格依据【阶段一审题要点】逐题核对评分要点,不得遗漏;按【评分标准】对应题型执行评分维度;评分松紧度参照【评分参照案例】。
1. 识别整套试卷包含的题目，判断每题题型（概括归纳、综合分析、提出对策、应用文、大作文或其他）。
2. 逐题从材料中提炼评分要点。{('如果已提供考生作答，逐项判断答案是“命中”“部分命中”“未命中”或“材料外”；如果未提供作答，则不要虚构考生表现。') if has_answers else '当前未提供考生作答，只输出参考要点、参考答案和评分点。'}
3. 优先使用官方参考答案和分值评分；没有官方评分细则时，必须标明“估算分”，不能伪装成官方分数。未提供考生作答时，得分字段填 null，并说明“待提交作答后评分”。
4. 给出每道题的参考答案；如果已提供考生作答，再给出参考修改答案。大作文给出立意、结构和关键段落方向，不要无依据杜撰材料事实。
5. 给出整套学习重点。

只输出合法 JSON，不要 Markdown 代码块，不要额外解释，结构必须符合：
{{
  "overview": {{
    "total_score": 0,
    "total_score_max": 0,
    "overall": "",
    "scoring_note": "",
    "priority_fixes": []
  }},
  "questions": [
    {{
      "id": "1",
      "type": "",
      "task": "",
      "score": 0,
      "max_score": 0,
      "score_reason": "",
      "key_points": [
        {{"point": "材料要点", "status": "命中/部分命中/未命中/材料外", "evidence": "材料依据", "comment": "核对说明"}}
      ],
      "answer_evaluation": "",
      "problems": [],
      "modification": "",
      "suggested_answer": "",
      "problem_labels": ["从问题标签体系中取值,如 内容/要点遗漏;没有则空数组"]
    }}
  ]
}}"""
    system = "你是严谨的国考、省考申论阅卷教师。必须先建立材料证据链，再评分和修改；不能把常识或知识库素材冒充题目材料要点。只输出合法JSON。"
    answer = call_deepseek(prompt, system, timeout=240, max_tokens=8192, model=REVIEW_MODEL)
    if not answer or answer.lstrip().startswith("AI调用失败:"):
        return jsonify({"error": answer or "AI未返回批改结果"}), 502

    report = _parse_json_loose(answer)
    if not isinstance(report, dict):
        # Preserve the raw response so a provider formatting issue does not hide
        # the result from the user; the next request can still be retried.
        report = {
            "overview": {
                "total_score": "未解析",
                "total_score_max": "",
                "overall": "AI已返回批改内容，但结构化结果解析失败。",
                "scoring_note": "请查看原始结果，建议重新提交一次。",
                "priority_fixes": [],
            },
            "questions": [],
            "_validation": {"warnings": []},
            "raw_answer": answer,
        }
        rendered = answer
    else:
        if not isinstance(report.get("overview"), dict):
            report["overview"] = {}
        if not isinstance(report.get("questions"), list):
            report["questions"] = []
        report["_has_answers"] = has_answers
        report["_validation"] = {"warnings": _validate_full_review_report(report)}
        rendered = _full_review_markdown(report)

    if paper_truncated or answer_truncated:
        note = "输入内容较长，已截取部分文本参与本次批改；建议拆分试卷后复核。"
        report.setdefault("overview", {})["truncation_note"] = note
        rendered = f"> [!warning] {note}\n\n{rendered}"

    html = markdown.markdown(rendered, extensions=["tables", "fenced_code"])
    response = jsonify({
        "answer": rendered,
        "html": html,
        "report": report,
        "has_kb_materials": bool(kb_materials),
        "has_reference": bool(reference_text),
        "has_answers": has_answers,
        "mode": "review" if has_answers else "reference",
        "paper_chars": len(paper_text),
        "answer_chars": len(answers),
        "source": source,
    })
    _review_cache_set(full_cache_key, response.get_json())
    return response


@app.route("/api/essay/export", methods=["POST"])
def essay_export():
    """Export a displayed review as a Chinese DOCX or PDF file."""
    data = request.get_json(silent=True) or {}
    answer = str(data.get("answer", "") or "").strip()
    title = str(data.get("title", "申论批改结果") or "申论批改结果").strip()
    export_format = str(data.get("format", "docx") or "docx").lower()
    if not answer:
        return jsonify({"error": "没有可导出的批改结果"}), 400
    if export_format not in {"docx", "pdf"}:
        return jsonify({"error": "仅支持 Word 或 PDF"}), 400

    safe_title = secure_filename(title) or "essay_review"
    if export_format == "docx":
        from docx import Document
        document = Document()
        document.add_heading(title, level=0)
        for line in answer.splitlines():
            clean = re.sub(r"^#{1,6}\s*", "", line).strip()
            if not clean or clean == "---":
                continue
            document.add_paragraph(clean)
        output = io.BytesIO()
        document.save(output)
        output.seek(0)
        return send_file(
            output,
            as_attachment=True,
            download_name=f"{safe_title}.docx",
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    from xml.sax.saxutils import escape
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    output = io.BytesIO()
    document = SimpleDocTemplate(output, pagesize=A4, rightMargin=18 * mm, leftMargin=18 * mm,
                                 topMargin=16 * mm, bottomMargin=16 * mm)
    styles = getSampleStyleSheet()
    body = ParagraphStyle("EssayBody", parent=styles["BodyText"], fontName="STSong-Light", fontSize=10,
                          leading=16, spaceAfter=6)
    heading = ParagraphStyle("EssayHeading", parent=body, fontSize=14, leading=22, spaceBefore=8,
                             spaceAfter=8)
    story = [Paragraph(escape(title), heading)]
    for line in answer.splitlines():
        clean = re.sub(r"^#{1,6}\s*", "", line).strip()
        if not clean or clean == "---":
            story.append(Spacer(1, 4))
            continue
        style = heading if line.lstrip().startswith("#") else body
        story.append(Paragraph(escape(clean).replace("  ", "&nbsp;&nbsp;"), style))
    document.build(story)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=f"{safe_title}.pdf", mimetype="application/pdf")


@app.route("/api/essay/compare", methods=["POST"])
def essay_compare():
    """根据题目生成范文，并与用户作文逐项对比、给出修改建议"""
    data = request.json
    topic = data.get("topic", "").strip()
    material = data.get("material", "").strip()
    user_essay = data.get("essay", "").strip()
    word_count = data.get("word_count", 1000)

    if not topic and not material:
        return jsonify({"error": "请先提供题目或背景材料"}), 400
    if not user_essay:
        return jsonify({"error": "请输入你的作文"}), 400
    if len(user_essay) < 50:
        return jsonify({"error": "你的作文太短，至少50字"}), 400

    # 从知识库检索相关时政素材
    kb_materials = _search_kb_for_essay((topic + " " + material + " " + user_essay)[:500])

    material_line = f"\n\n【背景材料】\n{material}" if material else ""
    kb_line = f"\n\n【知识库时政素材（写范文时请融入）】\n{kb_materials}" if kb_materials else ""

    prompt = f"""你将完成两项任务：先根据题目撰写一篇高分范文，再把它与用户的作文对比，给出精准的修改方案。

【题目/写作要求】
{topic}{material_line}{kb_line}

【用户的作文】
{user_essay}

请严格按以下 Markdown 格式输出：

## ✍️ 高分范文

[根据题目撰写一篇约{word_count}字的范文，标题居中，结构完整：开头引题 → 分论点(2-3个) → 结尾升华，融入时政素材]

---

## 🔍 对比分析

| 维度 | 你的作文 | 范文 | 差距 |
|------|----------|------|------|
| 立意角度 | | | |
| 结构布局 | | | |
| 论点深度 | | | |
| 素材运用 | | | |
| 语言表达 | | | |

## 📝 逐段修改建议

[针对用户作文的各段落，指出问题并给出具体改写示例，格式为：
**第X段问题**：...
**建议改为**：...]

## 🎯 提分要点

[列出3-5条最关键的提升方向，按重要性排序]

## 💎 可直接套用的金句

[从范文中提炼3-5句可背诵套用的规范表述]"""

    system = "你是国考申论阅卷名师，既能写出高分范文，又能精准诊断学员作文的差距。批改客观专业，修改建议具体可操作。"
    answer = call_deepseek(prompt, system)
    html = markdown.markdown(answer, extensions=["tables", "fenced_code"])
    return jsonify({"answer": answer, "html": html, "has_kb_materials": bool(kb_materials)})



# --- 图片申论批改 ---
def _extract_essay_text(answer: str) -> str:
    """Extract the OCR section from a vision response."""
    text = (answer or "").strip()
    match = re.search(
        r"##\s*识别原文\s*\n([\s\S]*?)(?=\n##\s*批改意见|\n##\s*润色后文章|$)",
        text,
    )
    extracted = match.group(1).strip() if match else text
    return re.split(r"\n##\s+", extracted, maxsplit=1)[0].strip()


def _image_mime(image_path: str) -> str:
    """根据扩展名返回图片 MIME 类型。"""
    ext = os.path.splitext(image_path)[1].lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


def _encode_image(image_path: str) -> str:
    """读取图片并 base64 编码。"""
    import base64
    with open(image_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def _vision_payload(mime: str, b64: str, prompt: str, system_prompt: str, temperature: float, max_tokens: int) -> dict:
    """构造视觉模型请求 payload。"""
    return {
        "model": VISION_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }


def _call_vision_essay_ocr(image_path: str, page_number: int = 1) -> dict:
    """OCR one answer image without asking the model to grade or rewrite it."""
    mime = _image_mime(image_path)
    b64 = _encode_image(image_path)

    prompt = f"""请准确识别这张申论考生作答图片中的中文文字，这是第{page_number}页答案。

要求：
1. 保持原有行文顺序、段落和题号，不要评分、批改、润色或总结。
2. 看不清的字使用“□”，不要根据常识补写。
3. 只输出以下格式：

## 识别原文
[图片中的完整文字]
"""
    headers = {
        "Authorization": f"Bearer {VISION_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = _vision_payload(mime, b64, prompt, "你是中文申论答题图片 OCR 助手，只负责准确识别图片文字。", 0.1, max(VISION_MAX_TOKENS, 2400))
    resp = requests.post(VISION_API_URL, headers=headers, json=payload, timeout=120)
    if resp.status_code >= 400:
        body = resp.text[:500] if resp.text else ""
        raise RuntimeError(f"视觉OCR调用失败：状态码={resp.status_code}；返回={body}")
    answer = resp.json()["choices"][0]["message"]["content"]
    text = _extract_essay_text(answer)
    return {"text": text or answer.strip(), "page": page_number, "model": VISION_MODEL}


@app.route("/api/essay/ocr-image", methods=["POST"])
def essay_ocr_image():
    """OCR one page of a handwritten or printed essay answer."""
    if "file" not in request.files:
        return jsonify({"error": "未选择答案图片"}), 400

    file = request.files["file"]
    fname = file.filename or "answer.jpg"
    if not fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
        return jsonify({"error": "答案图片仅支持 JPG、PNG、WEBP"}), 400
    if request.content_length and request.content_length > 7 * 1024 * 1024:
        return jsonify({"error": "单张答案图片不能超过7MB"}), 413

    try:
        page_number = max(1, int(request.form.get("page", "1")))
    except (TypeError, ValueError):
        page_number = 1
    safe_name = secure_filename(fname) or "answer.jpg"
    filepath = os.path.join(
        IMAGE_UPLOADS_DIR,
        f"essay_ocr_{_now().strftime('%Y%m%d%H%M%S%f')}_{safe_name}",
    )
    file.save(filepath)
    try:
        result = _call_vision_essay_ocr(filepath, page_number=page_number)
        result["filename"] = safe_name
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": f"答案图片识别失败: {exc}"}), 500
    finally:
        try:
            os.remove(filepath)
        except OSError:
            pass


def _call_vision_essay_review(image_path: str, topic: str = "", mode: str = "review") -> dict:
    """Run fast one-pass review or deep OCR-plus-review for an essay image."""
    mime = _image_mime(image_path)
    b64 = _encode_image(image_path)

    deep_mode = mode == "deep"
    topic_line = f"\n申论题目：{topic}" if topic else ""
    if deep_mode:
        kb_materials = ""
        prompt = f"""你只负责准确识别图片中的中文申论作文文字。{topic_line}

要求：
1. 尽量保持原段落结构和标点；看不清的字用“□”标记。
2. 不要评分、批改、润色或解释，只做文字识别。
3. 不要补写图片中没有出现的内容。
4. 只输出以下格式：

## 识别原文
[从图片识别出的完整文字]
"""
        system_prompt = "你是中文申论作文 OCR 助手，只负责准确识别图片文字。"
    else:
        kb_materials = (
            _search_kb_for_essay(topic, top_k=3, use_rerank=False)
            if topic
            else _load_essay_guidance(max_chars=3500)
        )
        task_name = "润色优化" if mode == "polish" else "批改并润色"
        prompt = f"""请准确识别图片中的中文申论作文文字，并直接完成{task_name}。{topic_line}

要求：
1. 尽量保持原段落结构和标点；看不清的字用“□”标记。
2. 按公务员考试申论标准评价：立意、结构、论证、语言、素材和规范性。
3. 指出原文具体问题，给出修改理由和可执行的修改建议。
4. 不要补写图片中没有出现的原文内容。
5. 参考以下申论规则、批改风格和素材，但不要强行套用无关内容：

{kb_materials or '暂无额外知识库内容，请依据通用申论原则批改。'}

请严格按以下格式输出：

## 识别原文
[从图片识别出的完整文字]

## 批改意见
[具体评分、问题位置、失分原因和修改建议]

## 润色后文章
[完整润色稿]

## 提升建议
[3-5条]
"""
        system_prompt = "你是资深公务员考试申论阅卷专家，同时擅长从作文照片中识别中文文字。请一次完成识别和批改。"

    headers = {
        "Authorization": f"Bearer {VISION_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = _vision_payload(mime, b64, prompt, system_prompt, 0.2, VISION_MAX_TOKENS)

    resp = requests.post(VISION_API_URL, headers=headers, json=payload, timeout=120)
    if resp.status_code >= 400:
        body = ""
        try:
            body = resp.text[:500]
        except Exception:
            body = ""
        if resp.status_code == 401:
            raise RuntimeError(f"视觉API认证失败：VISION_API_KEY无效或未生效；当前模型={VISION_MODEL}；状态码=401")
        if resp.status_code == 403:
            raise RuntimeError(f"视觉API无权限：当前VISION_API_KEY没有调用该视觉模型权限；当前模型={VISION_MODEL}；状态码=403；返回={body}")
        raise RuntimeError(f"视觉API调用失败：状态码={resp.status_code}；当前模型={VISION_MODEL}；返回={body}")
    answer = resp.json()["choices"][0]["message"]["content"]

    extracted = _extract_essay_text(answer)
    final_answer = answer.strip()
    degraded = not extracted

    if deep_mode and extracted:
        kb_materials = _search_kb_for_essay(
            (topic + "\n" + extracted)[:900], top_k=5, use_rerank=True
        )
        refinement_prompt = f"""请基于以下已识别的申论原文，完成最终的批改和润色。

【题目】
{topic or '未提供'}

【识别出的原文】
{extracted[:7000]}

【申论规则、批改风格和参考素材】
{kb_materials or '未检索到额外素材，请仅依据通用申论评分规则完成。'}

要求：保留识别出的原文，不虚构看不清的内容；依据参考规则给出具体评分、问题位置、失分原因、修改理由和修改后答案。只输出最终结果，不要解释检索过程。"""
        refined = call_deepseek(
            refinement_prompt,
            "你是严谨、具体、克制的申论批改教师，必须依据题目、材料和评分规则批改。",
        )
        if refined and len(refined.strip()) > 100 and not refined.lstrip().startswith("AI调用失败:"):
            final_answer = refined.strip()
        else:
            final_answer = (
                f"## 识别原文\n{extracted}\n\n"
                "## 批改状态\n深度复核服务暂时不可用，请稍后重试。"
            )
            degraded = True

    return {
        "answer": final_answer,
        "html": markdown.markdown(final_answer, extensions=["tables", "fenced_code"]),
        "extracted_text": extracted,
        "has_kb_materials": bool(kb_materials),
        "degraded": degraded,
        "mode": "deep" if deep_mode else "fast",
        "model": VISION_MODEL
    }


@app.route("/api/essay/image-review", methods=["POST"])
def essay_image_review():
    """上传申论作文图片，OCR识别后批改/润色。"""
    if "file" not in request.files:
        return jsonify({"error": "未选择图片"}), 400

    file = request.files["file"]
    fname = file.filename or "essay.jpg"
    if not fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
        return jsonify({"error": "仅支持 JPG、PNG、WEBP 图片"}), 400

    max_upload_bytes = 6 * 1024 * 1024
    if request.content_length and request.content_length > max_upload_bytes:
        return jsonify({"error": "单张图片不能超过5MB"}), 413

    topic = request.form.get("topic", "").strip()
    mode = request.form.get("mode", "review").strip() or "review"
    safe = secure_filename(fname) or "essay.jpg"
    filename = f"essay_img_{_now().strftime('%Y%m%d%H%M%S%f')}_{safe}"
    filepath = os.path.join(IMAGE_UPLOADS_DIR, filename)
    try:
        file.save(filepath)
        result = _call_vision_essay_review(filepath, topic=topic, mode=mode)
        result["filename"] = filename
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": f"图片识别/申论批改失败: {e}", "filename": filename}), 500
    finally:
        try:
            os.remove(filepath)
        except OSError:
            pass

# ========== 真题库 ==========
# 数据分三层,后层覆盖前层:exam_bank/<paper_id>.json(种子)< imported/ < answers/
# answers/ 只覆盖答案字段,不改变题干等静态信息。
_EXAM_PAPER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EXAM_QUESTION_TYPES = ("归纳概括", "综合分析", "提出对策", "应用文", "大作文", "其他")
# 列表页题型筛选项不含"其他"
_EXAM_FILTER_TYPES = ("归纳概括", "综合分析", "提出对策", "应用文", "大作文")
_EXAM_ANSWER_KINDS = frozenset({"official", "imported", "ai"})
_EXAM_ANSWER_FIELDS = (
    "reference_answer",
    "answer_kind",
    "answer_source",
    "analysis",
    "score_points",
    "structure",
    "imitate_tips",
)
_EXAM_QUESTION_VIEW_FIELDS = (
    "id",
    "no",
    "type",
    "task",
    "max_score",
    "material_ref",
    "reference_answer",
    "answer_kind",
    "answer_source",
    "analysis",
    "score_points",
    "structure",
    "imitate_tips",
)
_EXAM_IMITATE_MODES = frozenset({"imitate", "outline", "phrases"})
# 常见卷别 -> 文件 slug;未知卷别用哈希兜底,保证 paper_id 唯一且只含安全字符
_EXAM_PAPER_SLUGS = {
    "行政执法": "xingzheng",
    "行政执法类": "xingzheng",
    "副省级": "fushengji",
    "副省级以上": "fushengji",
    "市地级": "shidiji",
    "地市级": "dishi",
    "地市及以下": "dishi",
    "贵州省考": "guizhou",
    "贵州省考A类": "guizhou-a",
    "贵州省考B类": "guizhou-b",
    "贵州A类": "guizhou-a",
    "贵州B类": "guizhou-b",
    "贵州统考": "guizhou",
}
# 多请求并发写同一份 answers/imported 文件时串行化
_EXAM_BANK_LOCK = threading.Lock()


def _is_valid_exam_id(value) -> bool:
    """校验 paper_id / qid:只允许 [A-Za-z0-9_-]{1,64},用于阻断路径穿越。"""
    if not isinstance(value, str):
        return False
    return _EXAM_PAPER_ID_RE.match(value) is not None


def _exam_text(value) -> str:
    """把任意值规范成去空白字符串,None 视为空串;列表按换行拼接避免出现 ['...']。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts = [_exam_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    return str(value).strip()


def _exam_text_list(value) -> list:
    """把列表/单值规范成字符串列表,过滤空项。"""
    if isinstance(value, (list, tuple)):
        return [text for text in (_exam_text(item) for item in value) if text]
    text = _exam_text(value)
    return [text] if text else []


def _exam_number(value):
    """分值规范:非法/负数返回 0,整数返回 int,其余保留 1 位小数。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if not (0 <= number <= 100000):
        return 0
    return int(number) if number.is_integer() else round(number, 1)


def _exam_bank_layer_dir(layer: str = "") -> str:
    """返回某层目录;layer 只接受 "", "imported", "answers"。"""
    if layer == "":
        return EXAM_BANK_DIR
    if layer in ("imported", "answers"):
        return os.path.join(EXAM_BANK_DIR, layer)
    return ""


def _exam_bank_file(layer: str, paper_id: str) -> str:
    """拼接读写路径:paper_id 非法或越界一律返回空串,调用方不得落盘。"""
    if not _is_valid_exam_id(paper_id):
        return ""
    directory = _exam_bank_layer_dir(layer)
    if not directory:
        return ""
    # _resolve_within 再做一次 realpath 兜底,防止软链接/编排错误导致越界
    return _resolve_within(directory, f"{paper_id}.json")


def _read_exam_json(path: str):
    """读取 JSON 对象;文件不存在/损坏返回 None。"""
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_exam_json(path: str, payload: dict) -> bool:
    """原子写:先写临时文件再 rename,避免并发或中断写坏 JSON。"""
    if not path:
        return False
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except OSError as exc:
        print(f"[EXAM] 写入失败 {os.path.basename(path)}: {exc}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _normalize_exam_question(raw, fallback_no: int) -> dict:
    """把原始题目规范成契约字段;未知扩展字段原样保留。"""
    raw = raw if isinstance(raw, dict) else {}
    qid = _exam_text(raw.get("id")) or str(fallback_no)
    if not _is_valid_exam_id(qid):
        qid = str(fallback_no)
    try:
        no = int(raw.get("no"))
    except (TypeError, ValueError):
        no = fallback_no
    if no <= 0:
        no = fallback_no
    qtype = _exam_text(raw.get("type"))
    if qtype not in _EXAM_QUESTION_TYPES:
        qtype = "其他"
    kind = _exam_text(raw.get("answer_kind"))
    if kind not in _EXAM_ANSWER_KINDS:
        kind = ""
    question = {
        "id": qid,
        "no": no,
        "type": qtype,
        "task": _exam_text(raw.get("task")),
        "max_score": _exam_number(raw.get("max_score")),
        "material_ref": _exam_text(raw.get("material_ref")),
        "reference_answer": _exam_text(raw.get("reference_answer")),
        "answer_kind": kind,
        "answer_source": _exam_text(raw.get("answer_source")),
        "analysis": _exam_text(raw.get("analysis")),
        "score_points": _exam_text_list(raw.get("score_points")),
        "structure": _exam_text_list(raw.get("structure")),
        "imitate_tips": _exam_text(raw.get("imitate_tips")),
    }
    for key, value in raw.items():
        if key not in question:
            question[key] = value
    return question


def _normalize_exam_paper(raw, paper_id: str) -> dict:
    """规范整卷字段;题目按 id 去重并补齐默认值。"""
    raw = raw if isinstance(raw, dict) else {}
    try:
        year = int(raw.get("year"))
    except (TypeError, ValueError):
        year = 0
    if year < 0 or year > 9999:
        year = 0
    raw_questions = raw.get("questions")
    questions = []
    seen = set()
    if isinstance(raw_questions, list):
        for index, item in enumerate(raw_questions, 1):
            if not isinstance(item, dict):
                continue
            question = _normalize_exam_question(item, index)
            if question["id"] in seen:
                continue
            seen.add(question["id"])
            questions.append(question)
    paper = {
        "id": paper_id,
        "year": year,
        "paper": _exam_text(raw.get("paper")),
        "title": _exam_text(raw.get("title")),
        "exam_date": _exam_text(raw.get("exam_date")),
        "materials": _exam_text(raw.get("materials")),
        "source": _exam_text(raw.get("source")),
        "source_url": _exam_text(raw.get("source_url")),
        "verified": bool(raw.get("verified")),
        "questions": questions,
    }
    for key, value in raw.items():
        if key not in paper:
            paper[key] = value
    return paper


def _merge_exam_questions(base_questions, override_questions) -> list:
    """按 id 合并题目:override 覆盖同 id 字段,新 id 追加到末尾。"""
    merged = []
    positions = {}
    for raw in base_questions if isinstance(base_questions, list) else []:
        if not isinstance(raw, dict):
            continue
        question = dict(raw)
        qid = _exam_text(question.get("id"))
        if qid:
            positions[qid] = len(merged)
        merged.append(question)
    for raw in override_questions if isinstance(override_questions, list) else []:
        if not isinstance(raw, dict):
            continue
        question = dict(raw)
        qid = _exam_text(question.get("id"))
        if qid and qid in positions:
            merged[positions[qid]].update(question)
        else:
            if qid:
                positions[qid] = len(merged)
            merged.append(question)
    return merged


def _merge_exam_paper(base, override) -> dict:
    """合并同层试卷文件(种子 < imported):顶层覆盖,questions 按 id 合并。"""
    merged = dict(base or {})
    if not isinstance(override, dict):
        return merged
    for key, value in override.items():
        if key == "questions":
            merged["questions"] = _merge_exam_questions(merged.get("questions"), value)
        else:
            merged[key] = value
    return merged


def _apply_exam_answers(paper: dict, answer_file) -> dict:
    """应用 answers 层:只覆盖答案字段,题干/材料等静态信息保持不变。"""
    if not isinstance(answer_file, dict):
        return paper
    answers = answer_file.get("answers")
    if not isinstance(answers, dict):
        return paper
    for question in paper.get("questions") or []:
        if not isinstance(question, dict):
            continue
        entry = answers.get(_exam_text(question.get("id")))
        if not isinstance(entry, dict):
            continue
        for field in _EXAM_ANSWER_FIELDS:
            if field in entry:
                question[field] = entry[field]
    return paper


def _load_exam_paper(paper_id: str):
    """加载三层数据并合并;试卷不存在返回 None。"""
    if not _is_valid_exam_id(paper_id):
        return None
    base = _read_exam_json(_exam_bank_file("", paper_id))
    imported = _read_exam_json(_exam_bank_file("imported", paper_id))
    answers = _read_exam_json(_exam_bank_file("answers", paper_id))
    if base is None and imported is None:
        return None
    paper = _merge_exam_paper(base, imported)
    paper = _normalize_exam_paper(paper, paper_id)
    paper = _apply_exam_answers(paper, answers)
    # 二次规范化:answers 层写入的原始值也要按契约清洗
    return _normalize_exam_paper(paper, paper_id)


def _exam_paper_ids() -> list:
    """扫描种子层与 imported 层的试卷 id;answers 层不单独成卷。"""
    paper_ids = []
    seen = set()
    for layer in ("", "imported"):
        directory = _exam_bank_layer_dir(layer)
        for path in sorted(glob.glob(os.path.join(directory, "*.json"))):
            paper_id = os.path.splitext(os.path.basename(path))[0]
            if not _is_valid_exam_id(paper_id) or paper_id in seen:
                continue
            seen.add(paper_id)
            paper_ids.append(paper_id)
    return paper_ids


def _find_exam_question(paper: dict, qid: str):
    """按 id 找题;找不到返回 None。"""
    for question in paper.get("questions") or []:
        if isinstance(question, dict) and _exam_text(question.get("id")) == qid:
            return question
    return None


def _exam_paper_summary(paper: dict) -> dict:
    """列表页试卷摘要。"""
    questions = [q for q in (paper.get("questions") or []) if isinstance(q, dict)]
    total_score = sum(_exam_number(q.get("max_score")) for q in questions)
    total_score = int(total_score) if float(total_score).is_integer() else round(total_score, 1)
    answered_count = 0
    ai_answered_count = 0
    types = []
    for question in questions:
        qtype = _exam_text(question.get("type"))
        if qtype and qtype not in types:
            types.append(qtype)
        if not _exam_text(question.get("reference_answer")):
            continue
        answered_count += 1
        if question.get("answer_kind") == "ai":
            ai_answered_count += 1
    return {
        "id": paper.get("id", ""),
        "year": paper.get("year", 0),
        "paper": paper.get("paper", ""),
        "title": paper.get("title", ""),
        "question_count": len(questions),
        "total_score": total_score,
        "answered_count": answered_count,
        "ai_answered_count": ai_answered_count,
        "types": types,
        "has_materials": bool(_exam_text(paper.get("materials"))),
        "source": paper.get("source", ""),
        "verified": bool(paper.get("verified")),
    }


def _exam_question_view(question) -> dict:
    """详情页题目对象:契约字段 + ai_generated 标记。"""
    question = question if isinstance(question, dict) else {}
    view = {field: question.get(field) for field in _EXAM_QUESTION_VIEW_FIELDS}
    view["ai_generated"] = question.get("answer_kind") == "ai"
    for key, value in question.items():
        if key not in view:
            view[key] = value
    return view


def _save_exam_answer(paper_id: str, qid: str, entry: dict) -> bool:
    """把单题答案合并进 answers/<paper_id>.json(原子写)。"""
    path = _exam_bank_file("answers", paper_id)
    if not path or not _is_valid_exam_id(qid):
        return False
    with _EXAM_BANK_LOCK:
        record = _read_exam_json(path) or {}
        answers = record.get("answers")
        if not isinstance(answers, dict):
            answers = {}
        answers[qid] = entry
        return _write_exam_json(path, {
            "paper_id": paper_id,
            "updated_at": _now().strftime("%Y-%m-%d %H:%M:%S"),
            "answers": answers,
        })


# --- 整卷答案批量生成:后台线程 + 文件进度,兼容 gunicorn 多 worker ---
_EXAM_JOB_STALE_SECONDS = 900
_EXAM_JOB_AUTHORITATIVE_KINDS = ("official", "imported")


def _exam_jobs_dir() -> str:
    """任务进度目录(不参与 GitHub 同步);运行时计算,便于测试替换 EXAM_BANK_DIR。"""
    return os.path.join(EXAM_BANK_DIR, "jobs")


def _exam_job_path(paper_id: str) -> str:
    """任务进度文件路径;jobs/ 不参与 GitHub 同步。"""
    if not _is_valid_exam_id(paper_id):
        return ""
    os.makedirs(_exam_jobs_dir(), exist_ok=True)
    return _resolve_within(_exam_jobs_dir(), f"{paper_id}.json")


def _exam_job_lock_path(paper_id: str) -> str:
    if not _is_valid_exam_id(paper_id):
        return ""
    os.makedirs(_exam_jobs_dir(), exist_ok=True)
    return _resolve_within(_exam_jobs_dir(), f"{paper_id}.lock")


def _read_exam_job(paper_id: str) -> dict:
    job = _read_exam_json(_exam_job_path(paper_id))
    return job if isinstance(job, dict) else {}


def _update_exam_job(paper_id: str, **fields) -> dict:
    """合并更新任务进度并落盘;updated_ts 用于判断任务是否已失联。"""
    job = _read_exam_job(paper_id)
    job.update(fields)
    job["paper_id"] = paper_id
    job["updated_ts"] = time.time()
    job["updated_at"] = _now().strftime("%Y-%m-%d %H:%M:%S")
    _write_exam_json(_exam_job_path(paper_id), job)
    return job


def _exam_job_is_running(paper_id: str) -> bool:
    job = _read_exam_job(paper_id)
    if job.get("status") != "running":
        return False
    try:
        return time.time() - float(job.get("updated_ts") or 0) < _EXAM_JOB_STALE_SECONDS
    except (TypeError, ValueError):
        return False


def _claim_exam_job(paper_id: str) -> bool:
    """用 O_EXCL 锁文件抢占任务,避免多 worker 重复生成;超过 15 分钟的锁视为失联可接管。"""
    lock_path = _exam_job_lock_path(paper_id)
    if not lock_path:
        return False
    for attempt in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            try:
                stale = time.time() - os.path.getmtime(lock_path) > _EXAM_JOB_STALE_SECONDS
            except OSError:
                stale = False
            if stale and attempt == 0:
                try:
                    os.remove(lock_path)
                except OSError:
                    pass
                continue
            return False
        except OSError as exc:
            print(f"[EXAM-JOB] 抢占任务锁失败: {exc}")
            return False
    return False


def _release_exam_job(paper_id: str) -> None:
    lock_path = _exam_job_lock_path(paper_id)
    if not lock_path:
        return
    try:
        os.remove(lock_path)
    except OSError:
        pass


def _exam_job_payload(paper_id: str) -> dict:
    """返回给前端的任务状态;没有任务文件时给 idle。"""
    job = _read_exam_job(paper_id)
    if not job:
        return {
            "paper_id": paper_id,
            "status": "idle",
            "total": 0,
            "done": 0,
            "failed": 0,
            "current": "",
            "message": "",
        }
    return {
        "paper_id": job.get("paper_id", paper_id),
        "status": job.get("status", "idle"),
        "total": int(job.get("total") or 0),
        "done": int(job.get("done") or 0),
        "failed": int(job.get("failed") or 0),
        "current": _exam_text(job.get("current")),
        "message": _exam_text(job.get("message")),
        "started_at": _exam_text(job.get("started_at")),
        "updated_at": _exam_text(job.get("updated_at")),
        "updated_ts": float(job.get("updated_ts") or 0),
    }


def _exam_job_targets(paper: dict, force: bool) -> list:
    """挑出需要生成的题目:官方/导入答案永不覆盖;force 时重生成 AI 答案。"""
    targets = []
    for question in paper.get("questions") or []:
        if not isinstance(question, dict):
            continue
        if _exam_text(question.get("answer_kind")) in _EXAM_JOB_AUTHORITATIVE_KINDS:
            continue
        if force or not _exam_text(question.get("reference_answer")):
            targets.append(question)
    return targets


def _run_exam_generate_job(paper_id: str, force: bool = False) -> dict:
    """后台线程主体:逐题生成参考答案,更新进度文件,完成后尝试同步 GitHub。"""
    status = "failed"
    message = ""
    total = 0
    done = 0
    failed = 0
    try:
        paper = _load_exam_paper(paper_id)
        if not paper:
            raise ValueError("试卷不存在")
        targets = _exam_job_targets(paper, force)
        total = len(targets)
        _update_exam_job(paper_id, status="running", total=total, done=0, failed=0,
                         current="", message="")
        for question in targets:
            qid = _exam_text(question.get("id"))
            _update_exam_job(paper_id, current=qid)
            generated = _generate_exam_answer(paper, question)
            if not generated or not _save_exam_answer(paper_id, qid, generated):
                failed += 1
                message = "部分题目生成失败，可重试"
            else:
                done += 1
            _update_exam_job(paper_id, done=done, failed=failed, current="", message=message)
        status = "failed" if failed else "done"
        if not targets:
            message = "该卷答案已齐全（官方/导入答案不覆盖）"
    except Exception as exc:
        print(f"[EXAM-JOB] 整卷生成失败 {paper_id}: {exc}")
        status = "failed"
        message = f"生成失败: {exc}"
    finally:
        _update_exam_job(paper_id, status=status, total=total, done=done, failed=failed,
                         current="", message=message)
        _release_exam_job(paper_id)
        if status == "done" and done:
            # 答案落盘后推一次仓库,避免 Render 重启丢失
            try:
                git_sync_to_github(f"auto: exam answers {paper_id} ({done} 题)")
            except Exception as exc:
                print(f"[EXAM-JOB] GitHub 同步失败: {exc}")
    return _exam_job_payload(paper_id)


def _exam_answer_prompt(paper: dict, question: dict) -> str:
    """拼装 AI 参考答案 prompt:注入评分规则 + 该题型评分标准 + 题干 + 材料。"""
    guidance = _load_essay_guidance(max_chars=6000)
    standard = _load_standard_for_type(question.get("type", ""))
    materials = _exam_text(paper.get("materials"))[:8000] or "（未提供材料）"
    exam_label = _exam_text(paper.get("title")) or f"{paper.get('year') or ''}年申论（{paper.get('paper') or '真题'}）"
    lines = [
        f"请根据公考申论评分规则，为「{exam_label}」中的下面这道真题撰写一份高质量参考答案与深度解析。",
        "要求：紧扣给定材料、按评分要点作答，不虚构材料内容；解析要拆透审题破题、采分逻辑与常见失分避坑点；此答案仅供练习参照，不是官方答案。",
        "",
        f"【题型】{question.get('type') or '其他'}",
        f"【题目】{_exam_text(question.get('task'))}",
    ]
    if question.get("max_score"):
        lines.append(f"【分值】{question['max_score']} 分")
    if _exam_text(question.get("material_ref")):
        lines.append(f"【对应材料】{_exam_text(question.get('material_ref'))}")
    lines.append("")
    lines.append(f"【给定材料（可能截断）】\n{materials}")
    if standard:
        lines.append(f"\n【该题型评分标准】\n{standard}")
    if guidance:
        lines.append(f"\n【申论评分规则与批改风格】\n{guidance}")
    lines.extend([
        "",
        "请严格输出合法 JSON（不要 Markdown 代码块、不要额外解释）：",
        "{",
        '  "reference_answer": "完整参考答案正文（符合题干字数、格式和身份要求）",',
        '  "analysis": "【审题破题】……\\n【采分逻辑】……\\n【避坑提示】……",',
        '  "score_points": ["要点1（采分关键词与分值权重说明）", "要点2（……）"],',
        '  "structure": ["开头：……", "主体1：……", "主体2：……", "结尾：……"],',
        '  "imitate_tips": "针对本题结构、动词与表达的仿写提分技巧（纯文本，不要输出数组）"',
        "}",
    ])
    return "\n".join(lines)


def _generate_exam_answer(paper: dict, question: dict):
    """调用 AI 生成参考答案;解析失败/内容为空返回 None(调用方回 502)。"""
    prompt = _exam_answer_prompt(paper, question)
    exam_label = _exam_text(paper.get("title")) or "公务员考试申论"
    system = (
        f"你是{exam_label}命题与阅卷专家，只能依据给定材料和评分标准作答，"
        "不得虚构材料内容。只输出合法 JSON。"
    )
    raw = call_deepseek(prompt, system, timeout=240, max_tokens=4096, model=REVIEW_MODEL)
    parsed = _parse_json_loose(raw)
    if not isinstance(parsed, dict):
        return None
    answer_value = parsed.get("reference_answer")
    # 模型偶尔把正文拆成字符串数组,这里兼容拼接;其他类型视为解析失败
    if isinstance(answer_value, (list, tuple)):
        answer = "\n".join(_exam_text_list(answer_value))
    elif isinstance(answer_value, str):
        answer = answer_value.strip()
    else:
        answer = ""
    if not answer:
        return None
    return {
        "reference_answer": answer,
        "answer_kind": "ai",
        "answer_source": "AI 按申论评分规则生成（非官方）",
        "analysis": _exam_text(parsed.get("analysis")),
        "score_points": _exam_text_list(parsed.get("score_points")),
        "structure": _exam_text_list(parsed.get("structure")),
        "imitate_tips": _exam_text(parsed.get("imitate_tips")),
    }


def _exam_imitate_prompt(paper: dict, question: dict, mode: str) -> str:
    """拼装仿写/结构拆解/句式提炼 prompt。"""
    qtype = question.get("type") or "其他"
    parts = [
        f"【题型】{qtype}",
        f"【题目】{_exam_text(question.get('task'))}",
    ]
    if question.get("max_score"):
        parts.append(f"【分值】{question['max_score']} 分")
    parts.append(f"【参考答案】\n{_exam_text(question.get('reference_answer'))}")
    analysis = _exam_text(question.get("analysis"))
    if analysis:
        parts.append(f"【答案解析】\n{analysis}")
    score_points = _exam_text_list(question.get("score_points"))
    if score_points:
        parts.append("【评分要点】\n" + "\n".join(f"- {point}" for point in score_points))
    structure = _exam_text_list(question.get("structure"))
    if structure:
        parts.append("【参考答案结构】\n" + "\n".join(f"- {item}" for item in structure))
    standard = _load_standard_for_type(qtype)
    if standard:
        parts.append(f"【该题型评分标准】\n{standard}")
    if mode == "outline":
        instruction = (
            "请拆解上面参考答案的结构：逐段说明各段承担什么功能、对应哪条得分点、"
            "为什么这样安排。用 Markdown 小标题和条目输出，不要重写整篇答案。"
        )
    elif mode == "phrases":
        instruction = (
            "请从参考答案中提炼可以直接套用的句式与表述，最多10条；"
            "每条一句话并注明适用场景。用 Markdown 列表输出。"
        )
    else:
        instruction = (
            "请以该参考答案为范本，写一篇同题型、同分值的【仿写示范】。"
            "要求：换一个相近但不同的申论话题情境（不要照抄原题材料），"
            "结构与得分点覆盖与参考答案一致；开头标注「仿写示范」。用 Markdown 输出。"
        )
    return "\n\n".join(parts) + f"\n\n【写作任务】\n{instruction}"


def _exam_import_prompt(text: str, year: int, paper: str, filename: str = "") -> str:
    """拼装整卷 AI 拆题 prompt(JSON 思路同 _full_review_prepare)。"""
    return f"""请从下面的国考申论试卷文字中拆解整卷信息和每道小题，不要批改作答，不要虚构题目和材料。

【年份（若用户已提供）】{year or '未知'}
【卷别（若用户已提供）】{paper or '未知'}
【文件名】{filename or '未提供'}

【试卷文字】
{text[:25000]}

请严格输出合法 JSON（不要 Markdown 代码块、不要额外解释）：
{{
  "title": "试卷完整标题",
  "year": 年份(未识别则填 0),
  "paper": "行政执法/副省级/市地级等",
  "exam_date": "考试日期 YYYY-MM-DD(未识别则空串)",
  "source": "来源说明(未识别则空串)",
  "questions": [
    {{
      "id": "1",
      "no": 1,
      "type": "归纳概括/综合分析/提出对策/应用文/大作文/其他",
      "task": "题目要求原文",
      "max_score": 分值(未给出则 0),
      "material_ref": "给定资料1"
    }}
  ]
}}"""


def _parse_exam_import_result(raw):
    """解析 AI 拆题结果;无效返回 None。"""
    parsed = _parse_json_loose(raw)
    if not isinstance(parsed, dict):
        return None
    raw_questions = parsed.get("questions")
    if not isinstance(raw_questions, list):
        return None
    questions = []
    for index, item in enumerate(raw_questions, 1):
        if not isinstance(item, dict):
            continue
        item = dict(item)
        if not _exam_text(item.get("task")):
            item["task"] = _exam_text(item.get("question") or item.get("requirement"))
        if not _exam_text(item.get("task")):
            continue
        if not _exam_text(item.get("id")):
            item["id"] = str(index)
        if not item.get("no"):
            item["no"] = index
        questions.append(_normalize_exam_question(item, index))
    if not questions:
        return None
    try:
        year = int(parsed.get("year"))
    except (TypeError, ValueError):
        year = 0
    return {
        "title": _exam_text(parsed.get("title")),
        "year": year,
        "paper": _exam_text(parsed.get("paper")),
        "exam_date": _exam_text(parsed.get("exam_date")),
        "source": _exam_text(parsed.get("source")),
        "questions": questions,
    }


def _exam_parse_year(value) -> int:
    """年份参数校验:非法或超范围返回 0。"""
    try:
        year = int(value)
    except (TypeError, ValueError):
        return 0
    return year if 1900 <= year <= 2100 else 0


def _exam_paper_slug(paper: str) -> str:
    """卷别 -> paper_id slug;未知中文卷别用哈希兜底避免冲突。"""
    text = _exam_text(paper) or "行政执法"
    if text in _EXAM_PAPER_SLUGS:
        return _EXAM_PAPER_SLUGS[text]
    ascii_slug = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    if ascii_slug:
        return ascii_slug[:32]
    return "paper-" + hashlib.md5(text.encode("utf-8")).hexdigest()[:8]


def _exam_build_paper_id(year: int, paper: str) -> str:
    """构造 {year}-{paper_slug} 并校验为安全 id;失败返回空串。"""
    paper_id = f"{year}-{_exam_paper_slug(paper)}"
    return paper_id if _is_valid_exam_id(paper_id) else ""


@app.route("/api/exam/papers", methods=["GET"])
def exam_list_papers():
    """真题库索引:按年份倒序返回试卷摘要、年份与题型筛选项。"""
    papers = []
    for paper_id in _exam_paper_ids():
        paper = _load_exam_paper(paper_id)
        if paper:
            papers.append(_exam_paper_summary(paper))
    papers.sort(key=lambda item: (item.get("year", 0), item.get("id", "")), reverse=True)
    years = sorted({item["year"] for item in papers if item.get("year")}, reverse=True)
    return jsonify({
        "papers": papers,
        "years": years,
        "types": list(_EXAM_FILTER_TYPES),
    })


@app.route("/api/exam/papers/<paper_id>", methods=["GET"])
def exam_get_paper(paper_id):
    """单卷详情:三层合并后的整卷与逐题答案字段。"""
    if not _is_valid_exam_id(paper_id):
        return jsonify({"error": "试卷ID不合法"}), 400
    paper = _load_exam_paper(paper_id)
    if not paper:
        return jsonify({"error": "试卷不存在"}), 404
    summary = _exam_paper_summary(paper)
    summary["materials"] = paper.get("materials", "")
    summary["source_url"] = paper.get("source_url", "")
    return jsonify({
        "paper": summary,
        "questions": [_exam_question_view(question) for question in paper.get("questions") or []],
    })


@app.route("/api/exam/papers/<paper_id>/questions/<qid>/answer", methods=["POST"])
def exam_generate_answer(paper_id, qid):
    """生成/读取单题 AI 参照答案;已有答案且非 force 时直接返回缓存。"""
    if not _is_valid_exam_id(paper_id):
        return jsonify({"error": "试卷ID不合法"}), 400
    if not _is_valid_exam_id(qid):
        return jsonify({"error": "题目ID不合法"}), 400
    paper = _load_exam_paper(paper_id)
    if not paper:
        return jsonify({"error": "试卷不存在"}), 404
    question = _find_exam_question(paper, qid)
    if question is None:
        return jsonify({"error": "题目不存在"}), 404
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    force = bool(data.get("force"))
    if _exam_text(question.get("reference_answer")) and not force:
        return jsonify({"question": _exam_question_view(question), "cached": True})

    generated = _generate_exam_answer(paper, question)
    if not generated:
        return jsonify({"error": "AI 未返回可用的参考答案，请重试"}), 502
    if not _save_exam_answer(paper_id, question["id"], generated):
        return jsonify({"error": "参考答案保存失败，请稍后重试"}), 500
    merged = dict(question)
    merged.update(generated)
    merged = _normalize_exam_question(merged, question.get("no") or 1)
    return jsonify({"question": _exam_question_view(merged), "cached": False})


@app.route("/api/exam/papers/<paper_id>/generate-all", methods=["POST"])
def exam_generate_all(paper_id):
    """后台批量生成整卷参考答案:立即返回任务,用 generate-status 轮询进度。

    一次请求会串行发起多次 AI 调用(每卷 5 题左右),限流只记 1 次;
    官方/导入答案不会被覆盖,force 只重生成 AI 答案和空答案。"""
    if not _is_valid_exam_id(paper_id):
        return jsonify({"error": "试卷ID不合法"}), 400
    paper = _load_exam_paper(paper_id)
    if not paper:
        return jsonify({"error": "试卷不存在"}), 404
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    force = bool(data.get("force"))
    targets = _exam_job_targets(paper, force)
    if not targets:
        return jsonify({
            "started": False,
            "job": _exam_job_payload(paper_id),
            "message": "该卷答案已齐全（官方/导入答案不覆盖）",
        })
    if _exam_job_is_running(paper_id) or not _claim_exam_job(paper_id):
        return jsonify({
            "started": False,
            "job": _exam_job_payload(paper_id),
            "message": "已有生成任务在进行，请稍后刷新",
        })
    _update_exam_job(
        paper_id,
        status="running",
        total=len(targets),
        done=0,
        failed=0,
        current="",
        message="",
        started_at=_now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    threading.Thread(target=_run_exam_generate_job, args=(paper_id, force), daemon=True).start()
    return jsonify({"started": True, "job": _exam_job_payload(paper_id)}), 202


@app.route("/api/exam/papers/<paper_id>/generate-status", methods=["GET"])
def exam_generate_status(paper_id):
    """查询整卷生成任务进度;没有任务时返回 status=idle。"""
    if not _is_valid_exam_id(paper_id):
        return jsonify({"error": "试卷ID不合法"}), 400
    return jsonify({"job": _exam_job_payload(paper_id)})


@app.route("/api/exam/imitate", methods=["POST"])
def exam_imitate():
    """按参考答案生成仿写示范/结构拆解/可套用句式,返回 markdown 与 html。"""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    paper_id = _exam_text(data.get("paper_id"))
    qid = _exam_text(data.get("qid"))
    mode = _exam_text(data.get("mode")) or "imitate"
    if not _is_valid_exam_id(paper_id) or not _is_valid_exam_id(qid):
        return jsonify({"error": "试卷或题目参数不合法"}), 400
    if mode not in _EXAM_IMITATE_MODES:
        return jsonify({"error": "mode 参数不合法，仅支持 imitate/outline/phrases"}), 400
    paper = _load_exam_paper(paper_id)
    if not paper:
        return jsonify({"error": "试卷不存在"}), 404
    question = _find_exam_question(paper, qid)
    if question is None:
        return jsonify({"error": "题目不存在"}), 404
    if not _exam_text(question.get("reference_answer")):
        return jsonify({"error": "请先生成或导入参考答案"}), 400

    prompt = _exam_imitate_prompt(paper, question, mode)
    exam_label = _exam_text(paper.get("title")) or "公务员考试申论"
    system = (
        f"你是{exam_label}辅导老师，只能依据给定参考答案与评分标准展开，"
        "不得虚构材料内容。"
    )
    answer = _exam_text(call_deepseek(prompt, system, timeout=180, max_tokens=3072, model=REVIEW_MODEL))
    if not answer or answer.startswith("AI调用失败:"):
        return jsonify({"error": "AI 服务暂时不可用，请稍后重试"}), 502
    return jsonify({
        "mode": mode,
        "answer": answer,
        "html": markdown.markdown(answer, extensions=["tables", "fenced_code"]),
    })


@app.route("/api/exam/import", methods=["POST"])
def exam_import_paper():
    """导入整卷:AI 拆题后写入 imported/<paper_id>.json(导入即覆盖同名种子)。"""
    data = request.get_json(silent=True) if request.is_json else {}
    data = data if isinstance(data, dict) else {}
    text = _exam_text(data.get("text"))
    year_hint = _exam_parse_year(data.get("year") or request.form.get("year"))
    paper_hint = _exam_text(data.get("paper") or request.form.get("paper"))
    filename = ""

    uploaded = request.files.get("file")
    if uploaded and uploaded.filename:
        original_name = uploaded.filename
        if not original_name.lower().endswith((".pdf", ".docx", ".txt", ".md")):
            return jsonify({"error": "仅支持 PDF、Word(.docx)、TXT 或 Markdown 文件"}), 400
        if request.content_length and request.content_length > 25 * 1024 * 1024:
            return jsonify({"error": "上传文件不能超过25MB"}), 413
        safe_name = secure_filename(original_name) or "exam_paper.txt"
        temp_path = os.path.join(
            ESSAY_TEMP_DIR,
            f"exam_import_{_now().strftime('%Y%m%d%H%M%S%f')}_{safe_name}",
        )
        try:
            uploaded.save(temp_path)
            text = extract_document_text(temp_path, original_name).strip()
            filename = original_name
        except Exception as exc:
            return jsonify({"error": f"试卷文件解析失败: {exc}"}), 400
        finally:
            try:
                os.remove(temp_path)
            except OSError:
                pass

    if not text:
        return jsonify({"error": "请上传试卷文件或粘贴整卷文字"}), 400
    if len(text) > 60000:
        text = text[:60000]

    prompt = _exam_import_prompt(text, year_hint, paper_hint, filename)
    system = (
        "你是严谨的申论命题解析专家，只负责从试卷文字中拆题，"
        "不得虚构题目和材料。只输出合法 JSON。"
    )
    raw = call_deepseek(prompt, system, timeout=240, max_tokens=8192, model=PREPARE_MODEL)
    parsed = _parse_exam_import_result(raw)
    if not parsed:
        return jsonify({"error": "AI 未能识别试卷题目，请检查文字是否完整后重试"}), 502

    year = year_hint or _exam_parse_year(parsed.get("year")) or _now().year
    paper_label = paper_hint or parsed.get("paper") or "行政执法"
    paper_id = _exam_build_paper_id(year, paper_label)
    if not paper_id:
        return jsonify({"error": "无法生成合法的试卷ID，请检查年份与卷别参数"}), 400
    title = parsed.get("title") or f"{year}年国家公务员考试申论（{paper_label}）"
    paper = _normalize_exam_paper({
        "id": paper_id,
        "year": year,
        "paper": paper_label,
        "title": title,
        "exam_date": parsed.get("exam_date", ""),
        "materials": text,
        "source": parsed.get("source") or "用户导入",
        "source_url": "",
        "verified": False,
        "questions": parsed["questions"],
    }, paper_id)
    if not _write_exam_json(_exam_bank_file("imported", paper_id), paper):
        return jsonify({"error": "试卷保存失败，请稍后重试"}), 500
    questions = [
        {
            "id": question["id"],
            "type": question["type"],
            "task": question["task"],
            "max_score": question["max_score"],
        }
        for question in paper.get("questions") or []
    ]
    return jsonify({
        "paper_id": paper_id,
        "title": paper["title"],
        "question_count": len(questions),
        "questions": questions,
    })


# ========== 定时爬取接口 ==========
CRON_SECRET = os.environ.get("CRON_SECRET", "").strip()

@app.route("/api/cron/daily-crawl", methods=["POST", "GET"])
def cron_daily_crawl():
    """定时爬取新闻，供外部cron服务调用"""
    denied = _check_cron_secret()
    if denied:
        return denied
    # 异步执行，避免超时
    thread = threading.Thread(
        target=run_crawl_pipeline,
        kwargs={"log_prefix": "CRON", "push_morning_card": True},
        daemon=True,
    )
    thread.start()
    return jsonify({"message": "爬取任务已启动", "time": _now().strftime("%Y-%m-%d %H:%M:%S")})


@app.route("/api/rebuild-kb", methods=["POST", "GET"])
def rebuild_knowledge_base():
    """重建知识库：将所有已有新闻归档重新嵌入向量库"""
    denied = _check_cron_secret()
    if denied:
        return denied

    result = _rebuild_kb_from_archives()
    if not result.get("success"):
        status = 404 if result.get("error", "").startswith("无新闻归档") else 500
        return jsonify(result), status
    return jsonify(result)


def _rebuild_kb_from_archives() -> dict:
    """从新闻归档重建向量库，返回结果字典。供API与启动自检共用。"""
    files = glob.glob(os.path.join(NEWS_ARCHIVE_DIR, "*.md"))
    if not files:
        return {"success": False, "error": "无新闻归档文件", "dir": NEWS_ARCHIVE_DIR}

    errors = []
    try:
        client = get_chroma_client()
        # 删除旧的再重建
        try:
            client.delete_collection("shizheng_news")
        except Exception:
            pass
        collection = client.get_or_create_collection(
            name="shizheng_news",
            metadata={"description": "考公时政新闻知识库", "hnsw:space": "cosine"}
        )
        # 集合已重建,旧的 PDF 已导入索引一并失效,避免误判重复导入
        try:
            os.remove(PDF_IMPORTED_INDEX_FILE)
        except OSError:
            pass

        # 1. 先收集所有文本块及元数据
        all_chunks, all_ids, all_metas = [], [], []
        for filepath in sorted(files):
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    content = f.read()
                if not content.strip():
                    continue
                chunks = chunk_text(content)
                if not chunks:
                    continue
                fname = os.path.basename(filepath).replace(".md", "")
                date_match = re.match(r'(\d{4}-\d{2}-\d{2})', fname)
                meta = {
                    "title": fname,
                    "date": date_match.group(1) if date_match else "",
                    "source": "新闻归档"
                }
                for j, chunk in enumerate(chunks):
                    all_chunks.append(chunk)
                    all_ids.append(f"{fname}_chunk_{j}")
                    all_metas.append(meta)
            except Exception as e:
                errors.append(f"{os.path.basename(filepath)}: {str(e)[:100]}")

        files_processed = len(files)

        # 2. 分批嵌入并写入（每批30条）
        batch_size = 30
        for i in range(0, len(all_chunks), batch_size):
            batch_chunks = all_chunks[i:i + batch_size]
            batch_ids = all_ids[i:i + batch_size]
            batch_metas = all_metas[i:i + batch_size]
            embs = get_embedding(batch_chunks)
            if not embs or len(embs) != len(batch_chunks):
                errors.append(f"批次 {i}-{i+len(batch_chunks)} 嵌入失败")
                continue
            collection.add(
                documents=batch_chunks,
                embeddings=embs,
                ids=batch_ids,
                metadatas=batch_metas
            )

        total = collection.count()
        return {
            "success": True,
            "files_processed": files_processed,
            "total_chunks": total,
            "errors": errors[:10]
        }
    except Exception as e:
        return {"success": False, "error": f"知识库重建失败: {str(e)}", "details": errors[:10]}


@app.route("/api/rebuild-essay-kb", methods=["POST", "GET"])
def rebuild_essay_knowledge_base():
    """Rebuild the essay-specific vector collection from source and Obsidian notes."""
    denied = _check_cron_secret()
    if denied:
        return denied
    result = _rebuild_essay_materials()
    return jsonify(result), (200 if result.get("success") else 500)


@app.route("/api/debug/embedding-test")
def debug_embedding():
    """测试嵌入API是否正常"""
    test_text = "习近平总书记关于全面依法治国的重要论述"
    try:
        result = get_embedding([test_text])
        if result:
            return jsonify({
                "success": True,
                "model": EMBEDDING_MODEL,
                "dim": len(result[0]),
                "first_5": result[0][:5],
            })
        else:
            return jsonify({"success": False, "model": EMBEDDING_MODEL, "error": "返回空结果"})
    except Exception as e:
        return jsonify({"success": False, "model": EMBEDDING_MODEL, "error": str(e)})


@app.route("/api/sync-github", methods=["POST", "GET"])
def manual_sync_github():
    """手动触发数据同步到GitHub"""
    denied = _check_cron_secret()
    if denied:
        return denied
    try:
        success = git_sync_to_github("auto: 手动触发同步")
        if success:
            return jsonify({"success": True, "message": "数据已同步到GitHub"})
        else:
            return jsonify({"success": False, "message": "同步失败，请检查GITHUB_TOKEN配置"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ========== 启动 ==========

def _startup_kb_autocheck():
    """启动自检：向量库为空且有归档时，自动后台重建。
    Render等免费平台重新部署会清空文件系统，导致向量库丢失，此处自动恢复。
    用锁文件避免 gunicorn 多 worker 并发重建互相打架。"""
    def _run():
        lock_path = os.path.join(DATA_DIR, ".kb_rebuild.lock")
        for attempt in range(2):
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                break
            except FileExistsError:
                # 锁可能因进程崩溃/被杀而残留:超过 10 分钟视为过期,接管重建
                try:
                    stale = time.time() - os.path.getmtime(lock_path) > 600
                except OSError:
                    stale = False
                if stale and attempt == 0:
                    try:
                        os.remove(lock_path)
                    except OSError:
                        pass
                    print("[STARTUP] 检测到过期重建锁,已接管")
                    continue
                print("[STARTUP] 已有进程在重建知识库,跳过")
                return
        try:
            client = get_chroma_client()
            try:
                count = client.get_collection("shizheng_news").count()
            except Exception:
                count = 0
            if count > 0:
                print(f"[STARTUP] 知识库已就绪，共 {count} 个文本块，跳过重建")
                return
            files = glob.glob(os.path.join(NEWS_ARCHIVE_DIR, "*.md"))
            if not files:
                print("[STARTUP] 知识库为空且无归档文件，跳过自动重建")
                return
            print(f"[STARTUP] 检测到知识库为空，开始从 {len(files)} 个归档自动重建...")
            result = _rebuild_kb_from_archives()
            if result.get("success"):
                print(f"[STARTUP] 知识库自动重建完成，共 {result.get('total_chunks')} 个文本块")
            else:
                print(f"[STARTUP] 知识库自动重建失败: {result.get('error')}")
        except Exception as e:
            print(f"[STARTUP] 知识库自检异常: {e}")
        finally:
            try:
                os.remove(lock_path)
            except OSError:
                pass

    threading.Thread(target=_run, daemon=True).start()


# 模块加载即触发（兼容 gunicorn，不依赖 __main__）
_startup_kb_autocheck()


if __name__ == "__main__":
    print("=" * 50)
    print("  考公时政知识库系统")
    port = int(os.environ.get("PORT", 5678))
    print(f"  访问地址: http://localhost:{port}")
    print("=" * 50)
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG", "0") == "1")

