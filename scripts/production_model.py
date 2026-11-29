"""Non-secret provider identity pinned to a production plan."""
from __future__ import annotations

import json
import os
import re
from urllib.parse import urlsplit

DEFAULT_MODEL = "deepseek-flash"
DEEPSEEK_ENDPOINT = "https://api.deepseek.com/anthropic"
BUILTIN_PICTURE = {"id": "builtin-deepseek", "base_url": DEEPSEEK_ENDPOINT, "model": DEFAULT_MODEL}
BINDING_KEY = "production_model"
BINDING_ENV = "MONTAGE_PRODUCTION_MODEL"
TOKEN_ENV = "MONTAGE_PRODUCTION_MODEL_KEY"
PICTURE_KEY = "picture_model"
PICTURE_ENV = "MONTAGE_PICTURE_MODEL"


def validate_binding(value):
    if not isinstance(value, dict) or set(value) != {"id", "base_url", "model"}:
        raise ValueError("剪辑模型配置无效。")
    identifier, base_url, model = (value[key] for key in ("id", "base_url", "model"))
    if (not isinstance(identifier, str)
            or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", identifier)
            or not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model)
            or not isinstance(base_url, str) or not re.fullmatch(r"https://[A-Za-z0-9.:-]+(?:/[A-Za-z0-9._~/-]+)?", base_url)):
        raise ValueError("剪辑模型地址或模型 ID 无效。")
    url = urlsplit(base_url)
    if (not url.hostname or any(segment in (".", "..") for segment in url.path.split("/"))
            or url.path.endswith("/v1") or url.path.endswith("/")):
        raise ValueError("填写 HTTPS API 基础地址，省略 /v1/messages。")
    return value


def environment_binding():
    raw = os.environ.get(BINDING_ENV)
    return validate_binding(json.loads(raw)) if raw else None


def plan_binding(plan):
    return validate_binding(plan[BINDING_KEY]) if BINDING_KEY in plan else None


def validate_picture_setting(value):
    if value == BUILTIN_PICTURE:
        return value
    binding = validate_binding(value)
    if binding["base_url"] == DEEPSEEK_ENDPOINT and binding["model"] == "deepseek-v4-pro":
        raise ValueError("DeepSeek V4 Pro 可用于选片，请为图检选择支持图片的模型。")
    return binding


def environment_picture_setting():
    raw = os.environ.get(PICTURE_ENV)
    return validate_picture_setting(json.loads(raw)) if raw else None


def picture_plan_setting(plan):
    return validate_picture_setting(plan[PICTURE_KEY]) if PICTURE_KEY in plan else None


def picture_plan_binding(plan):
    setting = picture_plan_setting(plan)
    if setting is None:
        return plan_binding(plan)
    return None if setting == BUILTIN_PICTURE else setting


def job_binding(job):
    path = job / "assembly-plan.json"
    if not os.path.lexists(path):
        return None
    from scripts.source_color_receipts import read_object_with_sha
    plan, _ = read_object_with_sha(path)
    binding = picture_plan_binding(plan)
    if BINDING_KEY in plan or PICTURE_KEY in plan:
        from scripts.openmontage_resolve import plan_sha256
        if plan.get("plan_sha256") != plan_sha256(plan):
            raise ValueError("任务绑定的剪辑模型或计划已变化。")
    return binding


def model_id(binding):
    return DEFAULT_MODEL if binding is None else binding["model"]


class ProviderCredential(str):
    def __new__(cls, value, binding):
        token = super().__new__(cls, value)
        token.binding = binding
        return token


def provider_credential(binding):
    if environment_binding() != binding:
        raise ValueError("无法使用此任务绑定的剪辑模型。请检查 API 设置后重试。")
    value = os.environ.get(TOKEN_ENV, "")
    if not value or any(ord(character) < 33 or ord(character) > 126 for character in value):
        raise ValueError("此任务缺少 API 密钥。")
    return ProviderCredential(value, binding)
