"""Volcengine Ark shared official AsyncArk & OpenAI-compatible clients + error translation."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from arkruntime import AsyncArk
from openai import AsyncOpenAI

from app.core.config import Settings

ARK_OPEN_MANAGEMENT_URL = "https://console.volcengine.com/ark/region:ark+cn-beijing/openManagement"

VolcengineProbeCategory = Literal["llm", "image", "video", "audio"]
VolcengineProbeStatus = Literal[
    "available",
    "not_activated",
    "not_found",
    "auth_error",
    "quota_error",
    "error",
]

ARK_PROBE_MODELS: tuple[tuple[str, str, VolcengineProbeCategory], ...] = (
    ("doubao-seed-2-1-pro-260915", "Doubao Seed 2.1 Pro", "llm"),
    ("doubao-seed-2-1-lite-260915", "Doubao Seed 2.1 Lite", "llm"),
    ("doubao-seedream-5-5-261028", "Seedream 5.5", "image"),
    ("doubao-seedream-5-0-pro", "Seedream 5.0 Pro", "image"),
    ("doubao-seedream-5-0-flash", "Seedream 5.0 Flash", "image"),
    ("doubao-seedance-2-5-260628", "Seedance 2.5", "video"),
    ("doubao-seedance-2-5-flash-261115", "Seedance 2.5 Flash", "video"),
    ("doubao-seedance-2-0-260128", "Seedance 2.0", "video"),
    ("doubao-seed-audio-1-5-261128", "Seed Audio 1.5", "audio"),
)


def classify_ark_probe_response(
    status_code: int,
    body: Any,
) -> tuple[VolcengineProbeStatus, str]:
    """Classify a zero-cost Volcengine Ark probe HTTP response into `(status, detail)`."""
    err_obj = body.get("error") if isinstance(body, dict) else None
    if isinstance(err_obj, dict):
        code = str(err_obj.get("code") or "")
        message = str(err_obj.get("message") or "")
    elif isinstance(err_obj, str):
        code = ""
        message = err_obj
    else:
        code = ""
        message = ""

    code_low = code.lower()
    msg_low = message.lower()
    combined_low = f"{code_low} {msg_low}"

    if status_code == 200:
        return "available", "已开通可用"
    if status_code == 401 or "authentication" in combined_low or "invalidapikey" in combined_low:
        return "auth_error", "API Key 无效或无权限"
    if "modelnotopen" in combined_low or "has not activated" in msg_low:
        return "not_activated", "未开通（需在火山方舟『开通管理』启用）"
    if status_code == 404 or "notfound" in code_low:
        return "not_found", "模型未找到或当前地域未开放"
    if (
        any(
            k in combined_low
            for k in ("accountoverdue", "quotaexceeded", "balancenotenough", "insufficientquota")
        )
        or status_code == 402
    ):
        return "quota_error", "账户欠费或免费额度已用尽"
    if status_code == 400:
        return "available", "已开通可用"
    return "error", f"探测失败 ({status_code})"


async def probe_volcengine_models(
    api_key: str,
    *,
    base_url: str,
) -> dict[str, Any]:
    """Concurrently probe all 9 Ark models at ¥0.00 cost (0 tasks created, 0 images generated)."""
    clean_base = base_url.rstrip("/")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async def _probe_one(
        client: httpx.AsyncClient,
        model_id: str,
        label: str,
        category: VolcengineProbeCategory,
    ) -> dict[str, Any]:
        if category == "llm":
            url = f"{clean_base}/tokenization"
            req_json: dict[str, Any] = {"model": model_id, "text": ["ok"]}
        elif category == "image":
            url = f"{clean_base}/images/generations"
            req_json = {"model": model_id, "prompt": "", "size": "0x0"}
        elif category == "audio":
            url = f"{clean_base}/contents/generations"
            req_json = {"model": model_id, "content": []}
        else:
            url = f"{clean_base}/contents/generations/tasks"
            req_json = {"model": model_id, "content": []}

        try:
            resp = await client.post(url, headers=headers, json=req_json)
            try:
                body = resp.json()
            except Exception:
                body = {}
            status_val, detail = classify_ark_probe_response(resp.status_code, body)
        except Exception as exc:
            status_val, detail = "error", f"探测失败 ({type(exc).__name__})"

        return {
            "model_id": model_id,
            "label": label,
            "category": category,
            "status": status_val,
            "detail": detail,
        }

    async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
        results = await asyncio.gather(
            *(_probe_one(client, mid, lbl, cat) for mid, lbl, cat in ARK_PROBE_MODELS)
        )

    return {
        "checked_at": datetime.now(UTC).isoformat(),
        "open_management_url": ARK_OPEN_MANAGEMENT_URL,
        "models": list(results),
    }


def translate_volcengine_error(exc: Exception | str, *, model_id: str = "") -> RuntimeError | None:
    """Translate raw Volcengine Ark HTTP / async task errors into actionable Chinese guidance."""
    raw = str(exc)
    low = raw.lower()
    target_model = model_id
    if not target_model:
        m = re.search(r"model\s+([a-zA-Z0-9._-]+)", raw)
        if m:
            target_model = m.group(1)
    model_label = f"「{target_model}」" if target_model else ""

    # 1. Real-person portrait privacy rejection (Seedance 2.5 / 2.0 non-retryable input block)
    if (
        "inputimagesensitivecontentdetected.privacyinformation" in low
        or "inputvideosensitivecontentdetected.privacyinformation" in low
        or "privacyinformation" in low
        or "may contain real person" in low
    ):
        return RuntimeError(
            "输入素材触发火山方舟真人肖像合规拒审（InputSensitiveContentDetected.PrivacyInformation）："
            "Seedance 2.5 / 2.0 禁止直接上传未经授权的真人脸部图片或视频（修改提示词无法绕过）。"
            "请改用以下 3 条官方合规路径之一："
            "1）方舟体验中心免费虚拟人像库（在角色卡填写 `asset://...`）；"
            "2）30 天内同一方舟账号未经剪裁/压缩的纯 Seedream 文生图（T2I）原图，或 Seedance 生成视频及其原生尾帧；"
            "3）实名授权入库真人肖像后使用授权 `asset://...`。"
        )

    # 2. Output DeepFake / counterfeit credentials detection
    if (
        "outputimagesensitivecontentdetected.deepfake" in low
        or (".deepfake" in low and "sensitivecontentdetected" in low)
        or "counterfeit documents or credentials" in low
    ):
        return RuntimeError(
            "生成图片触发火山方舟伪造人像/证件风控（OutputImageSensitiveContentDetected.DeepFake）："
            "输出人像或画面可能涉及高仿真实人物或仿真证件风险，请调整提示词弱化写实证件/名人特征后重试。"
        )

    # 3. Copyright / IP PolicyViolation (distinguish input material vs generated output)
    if "policyviolation" in low:
        input_policy_modalities = (
            ("inputtextsensitivecontentdetected.policyviolation", "输入文本"),
            ("inputimagesensitivecontentdetected.policyviolation", "输入图片"),
            ("inputvideosensitivecontentdetected.policyviolation", "输入视频"),
            ("inputaudiosensitivecontentdetected.policyviolation", "输入音频"),
            ("inputfilesensitivecontentdetected.policyviolation", "输入字幕文件（SRT）"),
        )
        for code_key, mod_cn in input_policy_modalities:
            if code_key in low:
                return RuntimeError(
                    f"{mod_cn}触发火山方舟版权/IP 合规限制（PolicyViolation）："
                    f"请更换或修改受版权保护的{mod_cn}内容（如品牌、受保护角色、版权歌词/旋律）后重试。"
                )
        output_policy_modalities = (
            ("outputtextsensitivecontentdetected.policyviolation", "生成文本"),
            ("outputimagesensitivecontentdetected.policyviolation", "生成图片"),
            ("outputvideosensitivecontentdetected.policyviolation", "生成视频"),
            ("outputaudiosensitivecontentdetected.policyviolation", "生成音频"),
        )
        for code_key, mod_cn in output_policy_modalities:
            if code_key in low:
                return RuntimeError(
                    f"{mod_cn}触发火山方舟版权/IP 合规限制（Output PolicyViolation）："
                    "请弱化提示词中受版权保护的 IP、品牌、角色或旋律描述后重试。"
                )
        if "input" in low:
            return RuntimeError(
                "输入素材触发火山方舟版权/IP 合规限制（Input PolicyViolation），"
                "请更换受版权保护的输入素材或表述后重试。"
            )
        return RuntimeError(
            "生成结果触发火山方舟版权/IP 合规限制（Output PolicyViolation），请弱化受版权保护的 IP/品牌描述后重试。"
        )

    # 4. Content safety detection (strictly distinguish Input material rejection vs Output rejection)
    input_sensitive_modalities = (
        ("inputtextsensitivecontentdetected", "输入文本"),
        ("inputimagesensitivecontentdetected", "输入图片"),
        ("inputvideosensitivecontentdetected", "输入视频"),
        ("inputaudiosensitivecontentdetected", "输入音频"),
        ("inputfilesensitivecontentdetected", "输入字幕文件（SRT）"),
        ("inputtextriskdetection", "输入文本"),
        ("inputimageriskdetection", "输入图片"),
    )
    for code_key, mod_cn in input_sensitive_modalities:
        if code_key in low:
            return RuntimeError(
                f"{mod_cn}未通过火山方舟内容安全审核（InputSensitiveContentDetected）："
                f"属于输入侧素材或文案拒审，直接原样重试无效，请更换{mod_cn}或修改敏感表述后重试。"
            )

    output_sensitive_modalities = (
        ("outputtextsensitivecontentdetected", "生成文本"),
        ("outputimagesensitivecontentdetected", "生成图片"),
        ("outputvideosensitivecontentdetected", "生成视频"),
        ("outputaudiosensitivecontentdetected", "生成音频"),
        ("outputtextriskdetection", "生成文本"),
        ("outputimageriskdetection", "生成图片"),
    )
    for code_key, mod_cn in output_sensitive_modalities:
        if code_key in low:
            return RuntimeError(
                f"{mod_cn}未通过火山方舟输出内容安全审核（OutputSensitiveContentDetected）："
                "属于生成结果侧拦截，可微调提示词、弱化敏感画面或情绪表述后重试。"
            )

    if "sensitivecontentdetected" in low:
        return RuntimeError(
            "请求内容触发火山方舟内容安全审核（SensitiveContentDetected），"
            "请修改提示词去除敏感、违规或暴力表述后重试。"
        )

    # 5. Seedance 2.5 task-type vs parameter/prompt trigger conflicts
    if "invalidparameter.tasktypeconstraint" in low or "tasktypeconstraint" in low:
        return RuntimeError(
            "Seedance 2.5 任务类型与参数约束冲突（InvalidParameter.TaskTypeConstraint）："
            "edit 模式须锁定 ratio='adaptive' 且 duration=-1（输入视频 ≥4s），"
            "extend 与首尾帧模式须锁定 ratio='adaptive'，且首尾帧不可与 reference 混用；"
            "请检查对应参数后重试。"
        )
    if "invalidparameter.tasktypemismatch" in low or "tasktypemismatch" in low:
        return RuntimeError(
            "Seedance 2.5 任务类型与提示词/素材不匹配（InvalidParameter.TaskTypeMismatch）："
            "edit 模式提示词需含明确编辑触发词（「编辑视频 / 增加 / 加上 / 删除 / 去掉 / 修改 / 替换 / 改成」）"
            "并锁定 ratio='adaptive' 与 duration=-1；"
            "extend 模式提示词需含续写触发词（「延长 / 延续 / 续写」）并锁定 ratio='adaptive'；"
            "普通全能参考请切换回 reference 或 auto。"
        )

    # 6. Seed Audio 1.5 requires explicit spoken dialogue
    if (
        "speechcontentnotspecifiedbyprompt" in low
        or "speech content to be synthesized is not fully specified" in low
    ):
        return RuntimeError(
            "Seed Audio 1.5 未在提示词中检测到明确台词（SpeechContentNotSpecifiedByPrompt）："
            "Seed Audio 1.5 必须包含带引号的人声台词，不支持生成纯音乐或纯音效。"
            "请补充完整引号台词，或切换至 Seed Audio 1.0 生成纯背景音乐 / 纯音效。"
        )

    # 7. Unsupported parameters (e.g. service_tier=flex, legacy camera_fixed/seed, 2.5-only params on 2.0)
    if "invalidparameter.unsupportedparameter" in low or "unsupportedparameter" in low:
        if "service_tier" in low or "flex" in low:
            return RuntimeError(
                f"当前模型{model_label}不支持 `service_tier=flex` 参数（InvalidParameter.UnsupportedParameter），"
                "请删除 `service_tier` 或使用默认档位后重试。"
            )
        return RuntimeError(
            f"当前模型{model_label}不支持请求中的部分参数（InvalidParameter.UnsupportedParameter）："
            "例如在 Seedance 2.0 上使用了 2.5 专属参数（`omni_reference_task_type`/`output_format`/`draft`），"
            "或传入了已废弃参数（如 `camera_fixed`/`seed`/`service_tier=flex`），请核对模型能力后重试。"
        )

    # 8. TOS URL / Ark authorization / uploaded file state & quota errors
    if (
        "invalidparameter.tosurlinvalid" in low
        or "tosurlinvalid" in low
        or "tos uri invalid" in low
    ):
        return RuntimeError(
            "传入的火山 TOS 地址格式不合法（InvalidParameter.TosURLInvalid）："
            "请确认格式为 `tos://<bucket>/<object_key>`，且仅用于支持 TOS URI 的字段"
            "（如 Seed Audio 1.5 视频与翻配自定义字幕；Seedance 均不支持 `tos://`）。"
        )
    if "operationdenied.arkaccessrolenotfound" in low or "arkaccessrolenotfound" in low:
        return RuntimeError(
            "火山方舟尚未获得访问 TOS 存储桶的授权（OperationDenied.ArkAccessRoleNotFound）："
            "请前往火山方舟控制台「项目配置 → 项目授权」为目标 TOS 资源完成授权后重试。"
        )
    if "operationdenied.tosaccessdenied" in low or "tosaccessdenied" in low:
        return RuntimeError(
            "火山方舟无权访问指定的 TOS 资源（OperationDenied.TosAccessDenied）："
            "请确认账号/项目对该 TOS Bucket 拥有读取权限且对象路径存在。"
        )
    if "operationdenied.invalidstate" in low:
        return RuntimeError(
            "关联的方舟文件或上下文仍处于处理中/不可用状态"
            "（OperationDenied.InvalidState，例如刚上传的 File ID 尚在 InProgress），"
            "请稍候片刻待文件就绪后重试。"
        )
    if "operationdenied.filequotaexceeded" in low or "filequotaexceeded" in low:
        return RuntimeError(
            "当前火山方舟账号的文件存储额度已用尽（OperationDenied.FileQuotaExceeded），"
            "请前往火山方舟控制台删除历史上传文件释放额度后重试。"
        )

    # 9. Non-standard JPG / HEIC image chroma subsampling decode failure
    if "heic: decode failed" in low or ("heic" in low and "decode" in low):
        return RuntimeError(
            "参考图片解码失败（heic: decode failed）：该图片可能使用了 HEIC 编码或非标准色度采样的 JPEG，"
            "请将其重新保存为标准 PNG 或标准 `yuvj420p` 编码的 JPEG 后重试。"
        )

    # 10. Concurrency & burst traffic protection
    if (
        "modelaccountconcurrentrequestslimitexceeded" in low
        or "concurrent requests limit" in low
    ):
        return RuntimeError(
            f"当前账号在模型{model_label}上的并发请求数已达上限（429 ModelAccountConcurrentRequestsLimitExceeded）："
            "注意 Seedance 4K 分辨率限并发 1 / 15 RPM，请等待在途任务完成后重试，或改用 720p/1080p。"
        )
    if "requestbursttoofast" in low or "request burst" in low:
        return RuntimeError(
            "请求量短时激增触发火山方舟系统突发流量保护（429 RequestBurstTooFast），"
            "请放缓并发提交速度、稍候片刻后逐步重试。"
        )

    # 11. Model activation / endpoint / authentication / web search / quota errors
    if (
        "modelnotopen" in low
        or "has not activated the model" in low
        or "operationdenied.servicenotopen" in low
    ):
        return RuntimeError(
            f"当前火山方舟账号尚未开通模型{model_label}（404 ModelNotOpen）。"
            f"请前往火山方舟控制台「开通管理」（{ARK_OPEN_MANAGEMENT_URL}）启用该模型，或在节点中切换已开通模型后重试。"
        )
    if "modelidaccessdisabled" in low:
        return RuntimeError(
            f"当前火山方舟账号不允许直接通过 Model ID 调用模型{model_label}（404 ModelIDAccessDisabled），"
            "请在节点模型中填写有权限的自定义推理接入点 ID（`ep-...`）。"
        )
    if "invalidendpointormodel.notfound" in low or (
        "404" in low and ("notfound" in low or "not found" in low) and ("model" in low or "endpoint" in low)
    ):
        return RuntimeError(
            f"火山方舟未找到模型或推理接入点{model_label}（404 NotFound）。"
            f"请前往火山方舟控制台「开通管理」（{ARK_OPEN_MANAGEMENT_URL}）确认该模型已开通并可用。"
        )
    if "doubaosearchfreequotaexceeded" in low or "access denied for web search" in low:
        return RuntimeError(
            "火山方舟联网搜索（web_search）尚未开通或免费额度已用尽，请前往方舟控制台开通或关闭联网开关后重试。"
        )
    if "setlimitexceeded" in low:
        return RuntimeError(
            f"当前火山方舟账号已达到模型{model_label}设置的用量上限（429 SetLimitExceeded），"
            f"请前往火山方舟控制台「开通管理」（{ARK_OPEN_MANAGEMENT_URL}）调整用量上限或关闭「安心体验模式」。"
        )
    if any(
        k in low
        for k in (
            "accountoverdue",
            "serviceoverdue",
            "quotaexceeded",
            "balancenotenough",
            "insufficientquota",
        )
    ):
        return RuntimeError("火山方舟账号余额或免费额度不足，请前往火山引擎控制台充值或检查额度后重试。")
    if (
        re.search(r"(?:http|status(?:[_\s]?code)?|code)\s*[:=]?\s*401\b", low)
        or "unauthorized" in low
        or "authenticationerror" in low
        or "invalidapikey" in low
    ):
        return RuntimeError("火山方舟 API Key 无效或已失效（401），请前往「个人设置 → 模型服务」检查更新。")
    return None


def build_volcengine_ark_client(settings: Settings) -> AsyncArk:
    """Create the official Volcengine Ark async runtime client (`arkruntime.AsyncArk`)."""
    return AsyncArk(
        api_key=settings.volcengine_ark_api_key or "UNSET_ARK_API_KEY",
        base_url=settings.volcengine_ark_base_url,
        timeout=180.0,
    )


def build_volcengine_openai_client(settings: Settings) -> AsyncOpenAI:
    """Create an AsyncOpenAI client pointed at Ark v3 for PydanticAI OpenAIChatModel."""
    return AsyncOpenAI(
        api_key=settings.volcengine_ark_api_key or "UNSET_ARK_API_KEY",
        base_url=settings.volcengine_ark_base_url,
        timeout=180.0,
    )
