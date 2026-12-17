import json
import os
import time

PUSH_CONFIG_FILE = os.path.join("config", "push_config.json")
# PushPlus 实名用户正文上限为 2 万字；按 UTF-8 字节保守切分，
# 避免中文正文的字节数/请求体大小触发服务端校验。
PUSH_CONTENT_MAX_BYTES = 16000
_REQUEST_TIMESTAMPS = []


def load_push_config():
    """读取推送配置 push_config.json

    遵循项目文件存配置的约定（参考 deepseek_api_key.txt 模式）。

    Returns:
        dict 或 None: 配置字典；文件不存在/token为空/enabled=False 时返回 None
    """
    if not os.path.exists(PUSH_CONFIG_FILE):
        return None

    try:
        with open(PUSH_CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        if not cfg.get("enabled", False):
            return None

        token = (cfg.get("pushplus_token") or "").strip()
        if not token:
            return None

        return cfg
    except Exception as e:
        print(f"读取推送配置失败: {e}")
        return None


def _wait_for_rate_limit():
    """将本进程的发送请求控制在每分钟 4 次，给其他推送留 1 次余量。"""
    while True:
        now = time.monotonic()
        cutoff = now - 60
        while _REQUEST_TIMESTAMPS and _REQUEST_TIMESTAMPS[0] <= cutoff:
            _REQUEST_TIMESTAMPS.pop(0)

        if len(_REQUEST_TIMESTAMPS) < 4:
            break

        delay = max(0.5, 60 - (now - _REQUEST_TIMESTAMPS[0]) + 0.2)
        print(f"  接近 PushPlus 频率限制，等待 {delay:.1f} 秒后继续")
        time.sleep(delay)

    _REQUEST_TIMESTAMPS.append(time.monotonic())


def _split_content(content, max_bytes=PUSH_CONTENT_MAX_BYTES):
    """按 UTF-8 字节切分长文本，优先在段落或换行处断开，不截断 Unicode 字符。"""
    if len(content.encode("utf-8")) <= max_bytes:
        return [content]

    chunks = []
    remaining = content
    while remaining and len(remaining.encode("utf-8")) > max_bytes:
        cut = 0
        used = 0
        for index, char in enumerate(remaining):
            char_bytes = len(char.encode("utf-8"))
            if used + char_bytes > max_bytes:
                break
            used += char_bytes
            cut = index + 1

        if cut == 0:
            raise ValueError("单个字符超过推送内容字节上限")

        # 尽量在换行处切分，避免把表格行或段落从中间截断。
        window = remaining[:cut]
        newline_pos = max(window.rfind("\n\n"), window.rfind("\n"))
        if newline_pos >= max(1, cut // 2):
            cut = newline_pos + 1

        chunks.append(remaining[:cut])
        remaining = remaining[cut:]

    if remaining:
        chunks.append(remaining)
    return chunks


def _send_pushplus(token, title, content, template="markdown", max_retries=1):
    """通过 PushPlus 推送单段内容

    Args:
        token: PushPlus token
        title: 消息标题
        content: 消息内容（调用方需确保不超过平台限制）
        template: 模板类型（markdown / html / txt），
                  纯文本内容（如 JSON）用 txt（PushPlus 合法模板，text 不存在）
        max_retries: 失败重试次数（仅对网络错误/系统异常重试；参数校验错误不重试）

    Returns:
        tuple: (ok: bool, msg: str)。
        code=200 仅表示请求已受理，msg 中返回流水号，不代表最终送达。
    """
    import requests

    url = "https://www.pushplus.plus/send"
    data = {
        "token": token,
        "title": title,
        "content": content,
        "template": template,
    }
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}

    last_msg = ""
    for attempt in range(max_retries + 1):
        try:
            _wait_for_rate_limit()
            resp = requests.post(url, data=body, headers=headers, timeout=30)
            result = resp.json()
        except Exception as e:
            last_msg = f"网络/解析错误: {e}"
        else:
            code = result.get("code")
            if code == 200:
                receipt = result.get("data")
                if isinstance(receipt, dict):
                    receipt = receipt.get("shortCode") or receipt.get("messageId")
                receipt_text = f"，流水号 {receipt}" if receipt else ""
                return True, f"请求已受理{receipt_text}（非最终送达确认）"

            # 999 是服务端参数校验错误（例如正文过大），重试不会改变结果。
            detail = result.get("data")
            last_msg = f"code={code} {result.get('msg', '未知错误')}"
            if detail:
                last_msg += f"（{detail}）"
            if code != 500:
                return False, last_msg

        if attempt < max_retries:
            delay = 3
            print(f"  推送失败（{last_msg}），{delay} 秒后重试 {attempt + 1}/{max_retries}")
            time.sleep(delay)

    return False, last_msg


def push_to_wechat(title, content, template="markdown"):
    """推送消息到微信（PushPlus），超长正文自动分段。

    未配置或 token 为空时优雅跳过（打印提示，不报错），符合项目
    "每任务独立异常、不影响主流程" 的约定。

    Args:
        title: 消息标题
        content: 消息内容
        template: 模板类型（markdown / html / txt）

    Returns:
        tuple: (ok: bool, msg: str)。未配置时返回 (False, "未配置")。
        分段时任一段失败即返回失败；此前已受理的段会在 msg 中说明。
    """
    cfg = load_push_config()

    if cfg is None:
        print(
            "未配置微信推送，跳过。如需启用：\n"
            "  1. 关注「pushplus推送加」公众号，登录 pushplus.plus 获取 token\n"
            f"  2. 创建 {PUSH_CONFIG_FILE}:\n"
            '     {"channel":"pushplus","pushplus_token":"你的token","enabled":true}'
        )
        return False, "未配置"

    token = (cfg.get("pushplus_token") or "").strip()
    chunks = _split_content(content)
    total = len(chunks)
    if total > 1:
        print(f"推送内容较长，按 UTF-8 字节拆分为 {total} 段发送")

    receipts = []
    for index, chunk in enumerate(chunks, 1):
        chunk_title = title if total == 1 else f"{title}（{index}/{total}）"
        ok, msg = _send_pushplus(token, chunk_title, chunk, template)
        if not ok:
            prefix = f"第 {index}/{total} 段失败: {msg}"
            if receipts:
                prefix += f"；此前已受理 {len(receipts)} 段: {', '.join(receipts)}"
            return False, prefix

        print(f"  第 {index}/{total} 段: {msg}")
        receipts.append(msg)

    return True, f"{total} 段均已受理；" + " | ".join(receipts)


if __name__ == "__main__":
    # 手动测试: python wechat_push.py "标题" "内容"
    import sys
    test_title = sys.argv[1] if len(sys.argv) > 1 else "测试推送"
    test_content = sys.argv[2] if len(sys.argv) > 2 else "# 测试标题\n这是来自 wechat_push 的测试内容。"
    ok, msg = push_to_wechat(test_title, test_content)
    print(f"结果: ok={ok}, msg={msg}")
