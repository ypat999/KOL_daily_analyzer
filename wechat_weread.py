# -*- coding: utf-8 -*-
"""微信读书桥接：用普通微信号抓取公众号文章（替代 mp 后台 appmsg 接口）

原理：个人微信扫码登录"微信读书"web 端（weread.qq.com），官方接口
/web/mp/articles 按公众号 bookId（MP_WXS_xxx）拉取文章列表，
正文优先用真实 Chrome 打开 mp.weixin.qq.com/s/ 抓取（网页优先，requests 兜底）。
与 mp 后台的 appmsg freq control 完全隔离。
此前依赖的 wewe-rss 中转平台 weread.111965.xyz 已下线，不再使用。

前置要求：
- 待抓公众号必须先在该微信读书账号中「关注」（手机 App：书架 → 公众号 → 添加，
  且该公众号须先在微信中关注过）。未订阅时文章接口返回 -2041（无权限），
  网页端同一接口同样失败，非登录/抓取方式问题，无法用浏览器绕过。
- -2041 的另一种情形：bookId 已在书架仍返回 -2041，属「需要过人机验证」（不是等冷却），
  程序会弹出浏览器页面请你点击完成（实测有效）。区分方式：按书架订阅列表判断——
  未订阅才跳过；已订阅即弹页面，登录校验阶段与抓取过程中命中都会弹。
- 凭据：运行 weread_web_login.py 扫码登录一次，cookie 保存到 weread_web_cookies.json 长期复用。
- mp id：公众号名 → bookId（MP_WXS_xxx）缓存在 weread_mpids.json，需手动维护
  （平台 wxs2mp 解析接口已下线，新公众号把 id 手动加入该文件）。

配置文件 wechat_weread_accounts.json:
{
  "accounts": [
    {"name": "公众号名", "example_link": "https://mp.weixin.qq.com/s/xxx"}
  ]
}
关注状态核对：python check_weread_follows.py（列出哪些账号仍未关注/可正常拉取）。
"""
import json, os, re, sys, time, random
import requests
from datetime import datetime
from urllib.parse import quote

from date_utils import get_current_analysis_date, ensure_archive_folder, print_date_info, get_friday_date_for_weekend
from deepseek_summary import deepseek_summary
from prediction_recorder import record_predictions_from_advice
from stage_timer import stage, timed

# 微信读书官方 web 端直连（替代 wewe-rss 中转平台，平台 weread.111965.xyz 已下线）
# 凭据：运行 weread_web_login.py 扫码登录一次，cookie 保存到 weread_web_cookies.json 长期复用
WEB_COOKIE_FILE = os.path.join("state", "weread_web_cookies.json")
WEREAD_BASE = "https://weread.qq.com"

# ===== 微信任务总开关（微信读书桥接版）=====
# 新链路基于普通微信号+微信读书平台，与 mp 后台 appmsg 接口(freq control)完全隔离。
# 不需要 mp 后台 cookie。改为 False 可整体禁用微信任务。
WECHAT_ENABLED = True

AUTH_FILE = os.path.join("state", "weread_auth.json")            # 扫码登录凭据 {vid, token, username}
MPID_CACHE_FILE = os.path.join("state", "weread_mpids.json")     # 公众号名 -> mp id 缓存
CONFIG_FILE = os.path.join("config", "wechat_weread_accounts.json")
TIMEOUT = 30
LIMIT_HOURS = 18  # 平时限定 18 小时（与 wechat_get.py 一致）
# 每页 20 篇（官方接口固定），MAX_PAGES 覆盖当日文章即可
MAX_PAGES = 2

# 进程内只自动重登一次（每次 run_wechat_task 开始重置），避免循环弹扫码窗
_AUTO_RELOGINED = False
# 已确认「未关注/无权限」(-2041) 的 mp_id 集合：本轮跳过该账号，不进重试轮（关注前重试无意义）
_DENIED_MP_IDS = set()
# 人机验证：任一「已订阅却 -2041」= 微信读书要求过人机验证（点击/滑块），不是"等冷却"。
# 命中后立即弹出浏览器页面请你点击完成，通过后重试该账号。
_VERIFY_ABORTED = False   # 验证页面被关掉（本轮未完成验证）→ 停止本轮剩余账号，避免逐个弹窗
_VERIFIED_MP_IDS = set()  # 本轮流已过人机验证的 mp_id，同一轮内不再重复弹窗


def _is_login_error(data):
    """判断微信读书接口错误是否因登录失效（-2010 登录超时/未登录）。

    -2041 为「未订阅 / 需要人机验证」，非登录失效，由 get_mp_articles 单独处理。
    """
    code = data.get("errCode")
    msg = str(data.get("errMsg", "") or "")
    return code in (-2010,) or any(k in msg for k in ("登录", "超时", "未登录", "登录态"))


def load_config():
    """读取公众号配置（公众号名 -> 示例文章链接）"""
    if not os.path.exists(CONFIG_FILE):
        print(f"错误: 未找到配置文件 {CONFIG_FILE}")
        return []
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("accounts", [])


def load_auth():
    """读取已保存的登录凭据"""
    if not os.path.exists(AUTH_FILE):
        return None
    with open(AUTH_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_auth(auth):
    with open(AUTH_FILE, "w", encoding="utf-8") as f:
        json.dump(auth, f, ensure_ascii=False, indent=2)


def _platform_request(method, path, headers=None, timeout=TIMEOUT, **kwargs):
    """微信读书官方接口请求（带 web 登录 cookie）"""
    cookies = load_web_cookies()
    if not cookies:
        return None
    jar = {c["name"]: c["value"] for c in cookies}
    url = f"{WEREAD_BASE}{path}"
    hdr = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36",
        "Referer": "https://weread.qq.com/",
    }
    if headers:
        hdr.update(headers)
    try:
        r = requests.request(method, url, timeout=timeout, headers=hdr, cookies=jar, **kwargs)
        return r
    except Exception as e:
        print(f"  微信读书请求异常: {e}")
        return None


def load_web_cookies():
    """读取微信读书 web 端登录 cookie（weread_web_login.py 扫码生成）"""
    if not os.path.exists(WEB_COOKIE_FILE):
        return None
    with open(WEB_COOKIE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


_WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")


def _save_web_cookies_from_driver(driver):
    """把浏览器里的 weread cookie 回写 cookie 文件（保留 domain/path/expiry）

    人机验证/续期之后浏览器会更新 wr_skey 等 cookie，若不回写，下次运行仍用
    旧凭据，表现为反复要求人机验证、每天都要扫码。
    """
    try:
        cookies = driver.get_cookies()
    except Exception:
        return False
    out, seen = [], set()
    for c in cookies:
        if "weread.qq.com" not in (c.get("domain") or ""):
            continue
        name = c.get("name")
        if not name or name in seen:
            continue
        seen.add(name)
        item = {"name": name, "value": c.get("value", ""),
                "domain": c.get("domain") or ".weread.qq.com",
                "path": c.get("path") or "/"}
        if c.get("expiry"):
            item["expiry"] = c["expiry"]
        out.append(item)
    if not out:
        return False
    with open(WEB_COOKIE_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return True


def renew_web_session():
    """用 wr_rt 续期 wr_skey（/web/login/renewal），成功后回写 cookie 文件

    微信读书 wr_skey 很短命（续期响应里 Max-Age 仅 5400 秒 = 1.5 小时），过期后
    旧逻辑直接转去扫码，于是表现为"每天都要重新登录"；而 wr_rt 有约 360 天有效期。
    每次跑任务前调一次本函数即可在后台把 skey 续上，长期免扫码。

    Returns:
        bool: 续期成功并已回写 cookie
    """
    cookies = load_web_cookies()
    if not cookies:
        return False
    session = requests.Session()
    for c in cookies:
        try:
            session.cookies.set(c.get("name"), c.get("value", ""),
                                domain=c.get("domain") or ".weread.qq.com",
                                path=c.get("path") or "/")
        except Exception:
            continue
    try:
        r = session.post(f"{WEREAD_BASE}/web/login/renewal",
                         json={"rq": quote("/web/mp/articles", safe=""), "ql": False},
                         headers={"User-Agent": _WEB_UA, "Referer": f"{WEREAD_BASE}/web/shelf"},
                         timeout=TIMEOUT)
        data = r.json()
    except Exception as e:
        print(f"  微信读书续期请求异常: {e}")
        return False
    if data.get("succ") != 1:
        print(f"  微信读书续期失败: {data.get('errMsg') or data}")
        return False
    # 合并回写：优先用服务端新值/新过期时间，未返回的沿用原值
    fresh = {c.name: c for c in session.cookies if "weread.qq.com" in (c.domain or "")}
    out, seen = [], set()
    for c in cookies:
        name = c.get("name")
        if not name:
            continue
        nc = fresh.get(name)
        item = {"name": name,
                "value": nc.value if nc else c.get("value", ""),
                "domain": c.get("domain") or (nc.domain if nc else ".weread.qq.com"),
                "path": c.get("path") or (nc.path if nc else "/")}
        expiry = (nc.expires if nc and nc.expires else c.get("expiry"))
        if expiry:
            item["expiry"] = expiry
        out.append(item)
        seen.add(name)
    for name, nc in fresh.items():
        if name in seen or not nc.value:
            continue
        item = {"name": name, "value": nc.value,
                "domain": nc.domain or ".weread.qq.com", "path": nc.path or "/"}
        if nc.expires:
            item["expiry"] = nc.expires
        out.append(item)
    with open(WEB_COOKIE_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("  微信读书登录态已自动续期（wr_skey 有效期已刷新，无需扫码）")
    return True


def login_weread():
    """扫码登录微信读书 web 端（替代已下线的 wewe-rss 平台扫码）

    调用 weread_web_login.py 弹出 Chrome 窗口扫码，成功后 cookie 保存到 weread_web_cookies.json。
    """
    print("开始微信读书 web 端扫码登录（弹出 Chrome 窗口，请用手机微信扫码）...")
    try:
        import subprocess
        subprocess.run([sys.executable, "weread_web_login.py"], check=True)
    except Exception as e:
        print(f"扫码登录流程异常: {e}")
        return None
    cookies = load_web_cookies()
    if not cookies:
        print("扫码登录后未获得凭据")
        return None
    vid = next((c.get("value", "") for c in cookies if c.get("name") == "wr_vid"), "")
    # wr_skey 即微信读书 web 端凭据 token（wr_token 旧链路的等价物），校验逻辑依赖它非空
    wr_skey = next((c.get("value", "") for c in cookies if c.get("name") == "wr_skey"), "")
    auth = {"vid": vid, "token": wr_skey, "username": wr_skey[:6]}
    save_auth(auth)
    print(f"登录成功 (vid={vid})")
    return auth


def get_mp_id(auth, account_name, example_link):
    """公众号 mp id：优先使用 weread_mpids.json 缓存

    平台 wxs2mp 解析接口已随中转平台下线；新公众号需手动把 id 加入 weread_mpids.json。
    """
    cache = {}
    if os.path.exists(MPID_CACHE_FILE):
        with open(MPID_CACHE_FILE, "r", encoding="utf-8") as f:
            cache = json.load(f)
    if account_name in cache:
        return cache[account_name]
    print(f"  {account_name} 无 mp id 缓存（wxs2mp 平台已下线），请手动补充 {MPID_CACHE_FILE}")
    return None


def _wx_article_key(original_id):
    """微信读书 originalId → 微信文章短链 key

    老格式（22 位）里真实 key 的 '_' 会写成 '~'（base64url 变体），
    实测：'~' 换成 '_' 后，页面 msg_title/js_content 与目标文章完全一致
    （原样打开报参数错误），因此这里统一还原。
    新格式是加密不透明 id（WR1 开头，75 位），本函数对其无副作用，
    真实短链需从 /web/mp/content 返回的 HTML 里取（见 fetch_article_via_weread）。
    """
    return (original_id or "").replace("~", "_")


def get_mp_articles(auth, mp_id, page=1, max_retries=2):
    """拉取公众号文章列表 [{id, title, picUrl, publishTime, reviewId}]

    直连微信读书官方 web 接口 /web/mp/articles（cookie 认证，见 _platform_request）。
    响应结构: reviews[].subReviews[].review.mpInfo -> {originalId, title, pic_url, time}
    其中 originalId 为文章 id（新格式是加密不透明串），取正文/真实短链用 reviewId。
    分页: offset = (page-1) * 20，每页最多 20 篇。
    未登录/无 cookie 时返回 HTTP 200 + errCode(-2010)，须按 body 判断。
    """
    global _AUTO_RELOGINED
    offset = (page - 1) * 20
    for attempt in range(max_retries):
        r = _platform_request("GET", "/web/mp/articles",
                              params={"bookId": mp_id, "offset": offset})
        if r is not None and r.status_code == 200:
            try:
                data = r.json()
                if data.get("errCode"):
                    err = data.get("errMsg") or data.get("errCode")
                    # -2041：文章接口无权限，按书架订阅区分两种成因——
                    #  a) bookId 不在书架：公众号真未订阅（web 端无关注入口，需手机 App 添加），跳过
                    #  b) bookId 已订阅却 -2041：微信读书要求过人机验证（点击/滑块），
                    #     立即弹出浏览器页面请你点击，通过后重试该账号（不是"限频等冷却"）
                    if data.get("errCode") == -2041:
                        if _is_unsubscribed(mp_id, refresh=True):
                            _DENIED_MP_IDS.add(mp_id)
                            print("  接口返回错误: -2041（该公众号未在微信读书书架中订阅/收录："
                                  "请先在微信读书 App 关注；核对: python check_weread_follows.py）")
                            return []
                        if mp_id in _VERIFIED_MP_IDS:
                            _DENIED_MP_IDS.add(mp_id)  # 已验证过仍失败，本轮跳过，不再重复弹窗
                            print("  接口返回错误: -2041（已完成人机验证仍不可用），本轮跳过该账号")
                            return []
                        global _VERIFY_ABORTED
                        print("  接口返回错误: -2041（需要人机验证），弹出浏览器页面请点击完成验证...")
                        if open_weread_verify_page(mp_id=mp_id):
                            _VERIFIED_MP_IDS.add(mp_id)
                            continue  # 验证通过，重试当前页
                        _VERIFY_ABORTED = True
                        print("  未完成人机验证，本轮公众号任务中止")
                        return []
                    # 登录中途失效（开头登录校验通过、跑到一半 cookie 过期）：
                    # 自动重新扫码登录一次，用新凭据重试当前页
                    if _is_login_error(data) and not _AUTO_RELOGINED:
                        _AUTO_RELOGINED = True
                        print(f"  接口返回登录失效({err})，自动重新扫码登录一次...")
                        login_weread()
                        if load_web_cookies():
                            print("  已更新登录凭据，重试当前请求...")
                            continue
                    print(f"  接口返回错误: {err}")
                    return []
                result = []
                for rev in data.get("reviews") or []:
                    for sub in rev.get("subReviews") or []:
                        mp = (sub.get("review") or {}).get("mpInfo") or {}
                        if not mp:
                            continue
                        result.append({
                            "id": _wx_article_key(mp.get("originalId", "")),
                            # 微信读书已把 originalId 换成加密不透明 id（如 WR119HFNz…），
                            # 拼 mp.weixin.qq.com/s/<id> 会落到"参数错误"页；但该 id 正是
                            # reviewId 的后半段，正文与真实短链改由
                            # /web/mp/content?reviewId=<mp_id>_<originalId> 取（见 fetch_article_via_weread）
                            "reviewId": f"{mp_id}_{mp.get('originalId', '')}",
                            "title": mp.get("title", ""),
                            "picUrl": mp.get("pic_url", ""),
                            "publishTime": mp.get("time", rev.get("createTime", 0)),
                        })
                if result:
                    return result
                # 空结果：可能被限流，等待后重试
                if attempt < max_retries - 1:
                    print(f"    返回空列表（可能限流），{5*(attempt+1)}秒后重试({attempt+2}/{max_retries})...")
                    time.sleep(5 * (attempt + 1))
            except Exception as e:
                print(f"  文章列表解析异常: {e}")
                return []
        else:
            # 网络层失败（None/非200）重试 1 次、短等待即可
            print(f"  拉取文章列表失败: HTTP {r.status_code if r else 'None'}")
            if attempt < max_retries - 1:
                time.sleep(5 * (attempt + 1))
    return []


def _pick_probe_mp_id():
    """取探测用公众号 bookId：优先「书架已订阅且在配置缓存中」的号，其次缓存第一个

    用已订阅号探测，-2041 才能确定为需要人机验证；探测到未订阅号的 -2041 只是没关注。
    """
    subscribed = _fetch_subscribed_mp_ids() or set()
    ids = []
    try:
        if os.path.exists(MPID_CACHE_FILE):
            with open(MPID_CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
            ids = [v for v in cache.values() if isinstance(v, str) and v.startswith("MP_")]
    except Exception:
        ids = []
    for v in ids:
        if v in subscribed:
            return v
    if ids:
        return ids[0]
    return next(iter(subscribed), None)


# 书架公众号订阅缓存：{ts, ids}，区分 -2041 是「真未订阅」还是「已订阅但需要人机验证」
_SUBSCRIBED_CACHE = {"ts": 0.0, "ids": None}


def _fetch_subscribed_mp_ids(refresh=False):
    """拉取当前账号书架中的公众号订阅 bookId 集合（/web/shelf/sync，type=3），300秒缓存

    注意：会话异常时该接口可能返回 200 但 books 为空，这种情况按「未知」处理（返回 None
    且不写缓存）——否则会把"需要人机验证"误判成"未订阅"，从而跳过弹窗分支。
    """
    now = time.time()
    cache = _SUBSCRIBED_CACHE
    if not refresh and cache["ids"] and now - cache["ts"] < 300:
        return cache["ids"]
    ids = None
    try:
        r = _platform_request("GET", "/web/shelf/sync",
                              params={"synckey": 0, "listType": 1}, timeout=15)
        if r is not None and r.status_code == 200:
            d = r.json()
            ids = {b.get("bookId") for b in (d.get("books") or []) if b.get("type") == 3}
    except Exception:
        pass
    if ids:  # 空结果不缓存
        cache["ids"], cache["ts"] = ids, now
    return ids or None


def _is_unsubscribed(mp_id, refresh=False):
    """mp_id 是否确认为「未订阅」

    书架拉取失败或返回空（无法判断）时返回 False，即按"需要人机验证"处理并弹页面，
    避免把"需要验证"误判成"未订阅"而跳过弹窗。
    refresh=True 时忽略缓存重新拉一次书架，用于"即将判定为未订阅"前的复核。
    """
    subscribed = _fetch_subscribed_mp_ids(refresh=refresh)
    if not subscribed:
        return False
    return mp_id not in subscribed


def probe_auth(auth):
    """探测微信读书登录态，并识别是否需要过人机验证

    探测接口与抓取同源同强度（/web/mp/articles，严格校验 wr_skey）：
    未登录/登录失效返回 errCode=-2010（errMsg 登录超时/未登录）；
    返回文章列表、或探测号未订阅(-2041) 同样证明登录态有效。
    旧实现走 /api/user/notify 只是"半有效"探测——会话 cookie 在但 wr_skey
    已过期时它仍返回 success=1，导致"开始检测有效、跑一半才报登录失效"。

    Returns:
        str: "ok" 正常 / "verify" 已订阅却 -2041（需要过人机验证）
             / "invalid" cookie 失效 / "unknown" 网络异常无法判断
    """
    mp_id = _pick_probe_mp_id()
    if not mp_id:
        # 无可用 bookId 时退化为 notify 半有效检测
        r = _platform_request("GET", "/api/user/notify", timeout=15)
        if r is None:
            return "unknown"
        try:
            return "ok" if r.json().get("success") == 1 else "invalid"
        except Exception:
            return "invalid"
    r = _platform_request("GET", "/web/mp/articles",
                          params={"bookId": mp_id, "offset": 0}, timeout=15)
    if r is None:
        return "unknown"
    try:
        data = r.json()
    except Exception:
        return "invalid"
    if data.get("success") == 1 or "reviews" in data:
        return "ok"
    if _is_login_error(data):
        return "invalid"
    if data.get("errCode") == -2041:
        # 书架已订阅却 -2041 = 需要过人机验证；未订阅则登录态本身有效
        subscribed = _fetch_subscribed_mp_ids()
        return "verify" if subscribed and mp_id in subscribed else "ok"
    # 其它业务错误（参数类）也算登录态有效
    return "ok"


def _shelf_mp_books():
    """书架中的公众号条目（type=3，含 bookId / title / deepLink）"""
    try:
        r = _platform_request("GET", "/web/shelf/sync",
                              params={"synckey": 0, "listType": 1}, timeout=15)
        if r is not None and r.status_code == 200:
            return [b for b in (r.json().get("books") or []) if b.get("type") == 3]
    except Exception:
        pass
    return []


def _mp_reader_url(mp_id):
    """按 bookId 取该公众号的网页地址（deepLink 的 v 参数即 reader 页 hash）"""
    for b in _shelf_mp_books():
        if b.get("bookId") == mp_id:
            deep = b.get("deepLink") or ""
            m = re.search(r"[?&]v=([^&]+)", deep)
            return f"{WEREAD_BASE}/web/mp/reader/{m.group(1)}" if m else (deep or None)
    return None


def _pick_mp_reader_url():
    """取任一已订阅公众号的网页地址（不知道具体是哪个号时用），优先配置中的公众号"""
    books = _shelf_mp_books()
    if not books:
        return None
    prefer = set()
    try:
        if os.path.exists(MPID_CACHE_FILE):
            with open(MPID_CACHE_FILE, "r", encoding="utf-8") as f:
                prefer = {v for v in json.load(f).values() if isinstance(v, str)}
    except Exception:
        pass
    for b in books:
        if b.get("bookId") in prefer:
            return _mp_reader_url(b.get("bookId"))
    return _mp_reader_url(books[0].get("bookId"))


def _inject_web_cookies(driver):
    """把已保存的微信读书 web cookie 注入浏览器，保证验证页是同一登录账号"""
    try:
        driver.get(WEREAD_BASE)  # 先访问一次，add_cookie 才对本域生效
    except Exception:
        pass
    for c in load_web_cookies() or []:
        name = c.get("name")
        if not name:
            continue
        try:
            driver.add_cookie({"name": name, "value": c.get("value", ""),
                               "domain": c.get("domain") or ".weread.qq.com",
                               "path": c.get("path") or "/"})
        except Exception:
            continue


def _verify_target_ok(mp_id, use_probe=False):
    """人机验证是否已通过

    use_probe=True（拿不到该公众号页面时）退化为账号级探测：probe_auth 返回 ok 即视为已通过。
    """
    if use_probe or not mp_id:
        return probe_auth(load_auth()) == "ok"
    r = _platform_request("GET", "/web/mp/articles",
                          params={"bookId": mp_id, "offset": 0}, timeout=15)
    if r is None or r.status_code != 200:
        return False
    try:
        return r.json().get("errCode") != -2041
    except Exception:
        return False


def open_weread_verify_page(mp_id=None, max_wait=180):
    """弹出浏览器打开公众号页面，请你点击完成人机验证

    -2041（已订阅公众号却返回无权限）= 微信读书要求过人机验证。这里用真实 Chrome
    （注入已保存 cookie）打开对应公众号的 reader 页，你点完弹窗验证后程序自动检测到
    恢复即关闭窗口继续；直接关掉窗口则视为放弃（本轮不再逐个账号弹窗）。

    Args:
        mp_id: 需要验证的公众号 bookId；为 None 时打开任一已订阅公众号（登录校验阶段用）
        max_wait: 最长等待秒数

    Returns:
        bool: 是否已通过验证
    """
    url = None
    if mp_id:
        try:
            url = _mp_reader_url(mp_id)  # 只从书架定位，避免探测接口多打一次 -2041
        except Exception:
            url = None
    use_probe = url is None                     # 定位不到该公众号页面 → 用账号级探测判断
    url = url or _pick_mp_reader_url() or WEREAD_BASE
    driver = _create_content_browser(headless=False)
    if driver is None:
        print(f"  无法打开浏览器，请手动打开 {url} 完成人机验证后重跑")
        return False
    print("  " + "=" * 56)
    print("  已打开微信读书公众号页面：如出现人机验证/滑块，请点击完成验证。")
    print(f"  验证通过后自动继续（最多等待 {max_wait} 秒）；直接关闭窗口则本轮中止。")
    print("  " + "=" * 56)
    try:
        _inject_web_cookies(driver)
        driver.get(url)
        deadline = time.time() + max_wait
        while time.time() < deadline:
            time.sleep(8)
            try:
                if not driver.window_handles:  # 用户手动关闭浏览器
                    break
            except Exception:
                break
            if _verify_target_ok(mp_id, use_probe=use_probe):
                print("  人机验证已通过，继续抓取")
                return True
        print("  未检测到验证通过（等待超时或窗口已关闭）")
        return False
    except Exception as e:
        print(f"  人机验证页面异常: {e}")
        return False
    finally:
        # 验证/浏览过程中浏览器可能刷新了 wr_skey，回写持久化，下次不必重复验证
        _save_web_cookies_from_driver(driver)
        try:
            driver.quit()
        except Exception:
            pass


def is_today_article_ts(ts):
    """按发布时间戳判断是否限定时间内（与 wechat_get.is_today_article 规则一致）"""
    try:
        article_datetime = datetime.fromtimestamp(ts)
        now = datetime.now()
        if now.weekday() >= 5:  # 周末：只收录周五收盘后
            friday_date = get_friday_date_for_weekend(now)
            friday_close_time = friday_date.replace(hour=15, minute=0, second=0, microsecond=0)
            return article_datetime >= friday_close_time
        else:
            return (now - article_datetime).total_seconds() / 3600 <= LIMIT_HOURS
    except Exception:
        return False


def fetch_article_content(url):
    """从 mp.weixin.qq.com/s/ 抓取文章正文纯文本（requests 兜底通道）"""
    try:
        time.sleep(random.uniform(2, 4))
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
        }
        r = requests.get(url, headers=headers, timeout=30)
        if r.status_code != 200:
            print(f"  抓取正文失败: HTTP {r.status_code}")
            return None
        html = r.text
        m = re.search(r'id="js_content"[^>]*>(.*?)</div>\s*<script', html, re.S)
        if not m:
            m = re.search(r'id="js_content"[^>]*>(.*?)</div>', html, re.S)
        if not m:
            print("  未找到正文节点 js_content")
            return None
        content = re.sub(r'<script.*?</script>', '', m.group(1), flags=re.S)
        content = re.sub(r'<style.*?</style>', '', content, flags=re.S)
        content = re.sub(r'<[^>]+>', '', content)
        for k, v in [('&nbsp;', ' '), ('&lt;', '<'), ('&gt;', '>'), ('&amp;', '&'),
                     ('&quot;', '"'), ('&#39;', "'")]:
            content = content.replace(k, v)
        content = re.sub(r'\s+', ' ', content).strip()
        return content or None
    except Exception as e:
        print(f"  抓取正文异常: {e}")
        return None


def _create_content_browser(headless=True):
    """创建抓正文用的真实 Chrome（复用 bili 反爬配置；懒加载避免拖慢纯 API 流程）

    默认 headless 无窗口运行，不抢前台焦点；人机验证页需要用户看到并点击，传 headless=False。
    """
    try:
        from bili_summary import setup_browser
        return setup_browser(headless=headless)
    except Exception as e:
        print(f"  创建浏览器失败: {e}")
        return None


def _fetch_article_content_web(url, driver):
    """网页(浏览器)优先抓正文：真实 Chrome 打开 mp.weixin.qq.com/s/ 读 js_content。

    返回 None 时由调用方回退 requests 通道（页面可能触发微信安全校验/验证码/无正文）。
    """
    import random as _random
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    try:
        time.sleep(_random.uniform(2, 4))
        driver.get(url)
        try:
            content_el = WebDriverWait(driver, 15).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "#js_content")))
        except Exception:
            # 区分：微信安全校验页 vs 真无正文
            try:
                body_text = driver.find_element(By.TAG_NAME, "body").text[:200]
            except Exception:
                body_text = ""
            if any(k in body_text for k in ("环境异常", "验证", "防骚扰", "去验证")):
                print("  页面触发微信安全校验，改走 requests 兜底")
            else:
                print("  页面未渲染出正文节点 js_content")
            return None
        content = content_el.text.strip()
        if len(content) < 20:
            print("  网页正文过短，视为未渲染完整，改走 requests 兜底")
            return None
        return re.sub(r'\s+', ' ', content).strip()
    except Exception as e:
        print(f"  浏览器抓正文异常: {e}")
        return None


_WR_OPAQUE_RE = re.compile(r"^WR1[0-9A-Za-z]{20,}$")

# JS 字符串字面量常见转义
_JS_ESCAPE_MAP = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
                  "v": "\v", "0": "\0", "'": "'", '"': '"', "\\": "\\", "/": "/"}


def _is_opaque_article_id(article_id):
    """微信读书给新文章的加密 originalId（WR1 开头长串）。

    拼成 mp.weixin.qq.com/s/<id> 打开只会显示"参数错误"，不能当作可访问链接。
    """
    return bool(_WR_OPAQUE_RE.match(article_id or ""))


def _is_opaque_mp_url(url):
    """判断 mp.weixin.qq.com/s/<id> 是否用了微信读书加密 id"""
    matched = re.search(r"/s/([^?#]+)", url or "")
    return bool(matched and _is_opaque_article_id(matched.group(1)))


def _js_unescape(text):
    """还原 JS 字符串字面量里的转义：\\x0a / \\n / \\' / \\u4e2d 等"""
    def _rep(matched):
        seq = matched.group(1)
        if seq.startswith("u") and len(seq) == 5:
            return chr(int(seq[1:], 16))
        if seq.startswith("x") and len(seq) == 3:
            return chr(int(seq[1:], 16))
        return _JS_ESCAPE_MAP.get(seq, seq)
    return re.sub(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", _rep, text)


def fetch_article_via_weread(review_id):
    """直接向微信读书要文章正文与真实原文短链（/web/mp/content）

    微信读书已把 originalId 换成加密不透明 id（如 WR119HFNz…），拼
    mp.weixin.qq.com/s/<id> 只会落到"参数错误"页；但这个 id 正是 reviewId 的后半段，
    微信读书自己的阅读页就是用 /web/mp/content?reviewId=<mp_id>_<originalId> 取正文的
    （返回的文章 HTML 里 og:url / msg_link 带着真实的原文链接）。

    正文有两种页面形态：
    - 普通图文：DOM 里有 id="js_content"
    - 纯文字消息（common_share.html）：没有 js_content，正文在 JS 的
      text_page_info.content / content_noencode 里

    Returns:
        (content_text, original_url)；失败时返回 (None, None)
    """
    if not review_id:
        return None, None
    try:
        r = _platform_request("GET", "/web/mp/content", params={"reviewId": review_id},
                              timeout=TIMEOUT)
    except Exception as e:
        print(f"    微信读书正文接口异常: {e}")
        return None, None
    if r is None or getattr(r, "status_code", 0) != 200:
        print(f"    微信读书正文接口失败: HTTP {getattr(r, 'status_code', None)}")
        return None, None
    html = r.text or ""
    if not any(k in html for k in ("js_content", "rich_media_content", "text_page_info")):
        print("    微信读书正文接口未返回正文（可能需人机验证或该文已删除）")
        return None, None
    # 真实原文链接：从 og:url / var msg_link 取
    # （形如 mp.weixin.qq.com/s?__biz=…&mid=…&idx=…&sn=…，HTML 内 &amp; 需反转义）。
    # 不能直接匹配 /s/<id>——那会命中页面里的"了解更多"争议横幅链接（每篇都一样）。
    url = None
    for pattern in (r'og:url"\s+content="([^"]*mp\.weixin\.qq\.com/s[^"]*)"',
                    r'var\s+msg_link\s*=\s*"([^"]*mp\.weixin\.qq\.com/s[^"]*)"'):
        matched = re.search(pattern, html)
        if matched:
            candidate = matched.group(1).replace("&amp;", "&").strip()
            # 排除微信读书加密 id（拼出来的链接必然"参数错误"）
            if not _is_opaque_mp_url(candidate):
                url = candidate
                break
    if not url:
        # 兜底：老格式 22 位短链（排除微信"了解更多"争议横幅）
        matched = re.search(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_\-~]{10,})", html)
        if (matched and matched.group(1) != "_2kC-fXw7UjneZSrsC9CVQ"
                and not _is_opaque_article_id(matched.group(1))):
            url = f"https://mp.weixin.qq.com/s/{matched.group(1)}"
    # 正文文本：与 fetch_article_content 同一套清洗（js_content 取到 </div><script 为止）
    content = ""
    for pattern in (r'id="js_content"[^>]*>(.*?)</div>\s*<script',
                    r'id="js_content"[^>]*>(.*?)</div>',
                    r'id="rich_media_content"[^>]*>(.*?)</div>'):
        found = re.search(pattern, html, re.S)
        if not found:
            continue
        candidate = re.sub(r'<script.*?</script>', '', found.group(1), flags=re.S)
        candidate = re.sub(r'<style.*?</style>', '', candidate, flags=re.S)
        candidate = re.sub(r'<[^>]+>', '', candidate)
        for k, v in (('&nbsp;', ' '), ('&lt;', '<'), ('&gt;', '>'), ('&amp;', '&'),
                     ('&quot;', '"'), ('&#39;', "'")):
            candidate = candidate.replace(k, v)
        candidate = re.sub(r'\s+', ' ', candidate).strip()
        if len(candidate) > len(content):
            content = candidate
    # 纯文字消息：正文在 text_page_info 的 JS 字符串里
    if len(content) < 20:
        for pattern in (r"text_page_info\s*:\s*\{.*?content_noencode\s*:\s*'((?:\\.|[^'\\])*)'",
                        r"text_page_info\s*:\s*\{.*?\bcontent\s*:\s*'((?:\\.|[^'\\])*)'"):
            found = re.search(pattern, html, re.S)
            if not found:
                continue
            candidate = _js_unescape(found.group(1))
            candidate = re.sub(r'<[^>]+>', '', candidate)
            for k, v in (('&nbsp;', ' '), ('&lt;', '<'), ('&gt;', '>'), ('&amp;', '&'),
                         ('&quot;', '"'), ('&#39;', "'")):
                candidate = candidate.replace(k, v)
            candidate = re.sub(r'\s+', ' ', candidate).strip()
            if len(candidate) > len(content):
                content = candidate
    if len(content) < 20:
        print(f"    微信读书正文过短（{len(content)} 字），视为未取到")
        return None, None
    return content, url


def save_single_article_content(account_name, art, today, driver=None, prefer_web=True):
    """抓取单篇正文并落库（微信读书接口优先 → 网页/requests 兜底）。返回是否保存成功。"""
    title = art.get('title', '无标题')
    print(f"    抓取正文: {title}")
    content, original_url = timed(f"微信-正文接口 {str(title)[:12]}", fetch_article_via_weread,
                                  art.get("reviewId"), group="微信-正文抓取")
    # 微信读书加密 id 拼出来的 /s/<id> 打开必报"参数错误"，不能当原文链接用
    url = original_url
    if not url and not _is_opaque_article_id(art.get("id")):
        url = f"https://mp.weixin.qq.com/s/{art.get('id')}"
    if not content:
        print("    微信读书接口未取到正文，回退网页/requests 通道")
        if not url:
            print("    该文只有微信读书加密 id，无可用原文链接，跳过网页/requests 兜底")
        else:
            if prefer_web and driver is not None:
                content = timed(f"微信-正文(网页) {str(title)[:12]}", _fetch_article_content_web, url,
                                driver, group="微信-正文抓取")
                if not content:
                    print("    网页方式未取到正文，requests 兜底")
            if not content:
                content = timed(f"微信-正文 {str(title)[:12]}", fetch_article_content, url,
                                group="微信-正文抓取")
    if content:
        save_single_article(account_name, art, content, today, url=url)
        return True
    print(f"    正文获取失败: {title}")
    return False


def save_single_article(account_name, art, content, today, url=None):
    """保存单篇文章到归档（格式与 wechat_get.save_single_article 一致）"""
    archive_dir = os.path.join("archive", today)
    os.makedirs(archive_dir, exist_ok=True)
    account_filename = f"{archive_dir}/wechat_{account_name}_{today}.txt"
    if not url and not _is_opaque_article_id(art.get('id')):
        url = f"https://mp.weixin.qq.com/s/{art.get('id')}"
    with open(account_filename, "a", encoding="utf-8") as f:
        f.write("文章:\n")
        f.write(f"标题: {art.get('title', '无标题')}\n")
        f.write(f"链接: {url or '(未获取到原文链接)'}\n")
        f.write(f"发布时间: {datetime.fromtimestamp(art.get('publishTime', 0)).strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write("-" * 30 + "\n")
        f.write("完整内容:\n")
        f.write(content or "")
        f.write("\n" + "=" * 80 + "\n\n")
    if content and len(content.strip()) > 50:
        record_predictions_from_advice(content, "wechat", account_name, today, archive_dir)


def collect_all_articles_content(today):
    """收集当日所有公众号文章内容（与 wechat_get.collect_all_articles_content 一致）"""
    archive_dir = os.path.join("archive", today)
    all_articles_content = []
    if not os.path.exists(archive_dir):
        return ""
    for filename in os.listdir(archive_dir):
        if filename.startswith('wechat_') and filename.endswith('.txt') and not filename.endswith('_summary.txt'):
            filepath = os.path.join(archive_dir, filename)
            try:
                with open(filepath, 'r', encoding='utf-8') as f:
                    content = f.read()
                    # 文件名形如 wechat_章叔论市_2026-08-06.txt，去掉前后缀取公众号名
                    account_name = filename[len('wechat_'):-len(f'_{today}.txt')]
                    all_articles_content.append(f"=== 公众号: {account_name} ===\n{content}")
            except Exception as e:
                print(f"读取文件失败 {filepath}: {e}")
    return '\n\n'.join(all_articles_content)


def generate_investment_advice(all_content, today):
    """基于所有文章内容生成投资建议（prompt 与 wechat_get 一致）"""
    print("开始生成投资分析建议...")
    archive_dir = os.path.join("archive", today)

    investment_advice = deepseek_summary(
        all_content,
        sysprompt=(
            "你是一位资深基本面研究分析师，专注于从微信公众号深度文章中提取机构级投资洞见。"
            "微信公众号文章通常比短视频更有深度和逻辑性，你需要深度挖掘其分析框架和价值判断。\n\n"
            "分析规则：\n"
            "1. 逻辑链追溯：识别每篇文章的「核心假设→推理过程→最终结论」，评估逻辑严密性\n"
            "2. 数据认证：区分「有数据支撑的结论」vs「纯观点输出」，前者赋予更高权重\n"
            "3. 产业链联动：当多篇文章分别提及同一产业链上下游时，标注产业链共振信号\n"
            "4. 政策敏感性：重点标注涉及政策变化、监管动向的文章，这些往往有超前信号价值\n"
            "5. 估值锚定：提取文章中关于估值水平（高估/合理/低估）的判断及其参照系\n\n"
            "输出风格：深度、结构化、逻辑严密，每个结论附支撑论据，避免空泛表述。"
        ),
        userprompt=(
            "以下是近期头部财经公众号的文章合集，请基于这些深度内容完成专业研判：\n\n"
            "请按以下结构输出完整分析报告：\n\n"
            "【一、宏观驱动因子拆解】\n"
            "- 当前影响市场的核心宏观变量有哪些？（利率/汇率/政策/外盘/地缘等）\n"
            "- 各因子的边际变化方向及影响权重\n"
            "- 机构主流预期的共识与分歧点\n\n"
            "【二、产业链深度研判】\n"
            "- 按产业链上下游梳理被提及最多的赛道\n"
            "- 各赛道所处生命周期阶段（导入/成长/成熟/衰退）\n"
            "- 关键催化剂和业绩验证时间节点\n\n"
            "【三、资金面与市场结构】\n"
            "- 增量资金来源分析（北向/两融/ETF/公募发行等）\n"
            "- 市场风格判断（大盘vs小盘、价值vs成长、防御vs进攻）\n"
            "- 筹码分布和关键阻力/支撑位\n\n"
            "【四、操作策略矩阵】\n"
            "- 短期（1-5日）：交易性机会和事件驱动策略\n"
            "- 中期（1-4周）：趋势跟踪和行业配置建议\n"
            "- 给出明确的持仓结构建议：核心仓位+卫星仓位\n"
            "- 每项建议标注置信度和最大回撤容忍度\n\n"
            "【五、尾部风险清单】\n"
            "- 被市场忽视但可能爆发的3个黑天鹅风险\n"
            "- 灰犀牛风险（已被认知但未充分定价的）\n"
            "- 风险对冲建议\n\n"
            "【六、标的清单（JSON）】\n"
            "将所有涉及的重点指数和股票以严格JSON格式输出：\n"
            "```json\n"
            "{\n"
            '    "indices": [\n'
            '        {"code": "000001", "name": "上证指数", "reason": "关注原因"}\n'
            "    ],\n"
            '    "stocks": [\n'
            '        {"code": "600519", "name": "贵州茅台", "reason": "关注原因"}\n'
            "    ]\n"
            "}\n"
            "```\n"
            "指数代码：上证000001/深证成指399001/创业板399006/科创50-000688/沪深300-000300\n"
            "股票代码：6位纯数字，只列明确推荐或强烈暗示的标的\n\n"
            "=== 以下为分析素材 ===\n\n"
        )
    )

    os.makedirs(archive_dir, exist_ok=True)
    advice_filename = f"{archive_dir}/wechat_投资建议_{today}.txt"
    with open(advice_filename, 'w', encoding='utf-8') as f:
        f.write(f"投资分析建议 - {today}\n")
        f.write(f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write("=" * 50 + "\n\n")
        f.write(investment_advice)
    print(f"投资建议已保存到: {advice_filename}")

    record_predictions_from_advice(investment_advice, "wechat", "微信综合", today, archive_dir)
    return investment_advice


def run_wechat_task(generate_advice=True, prefer_web_content=True):
    """运行微信公众号文章分析任务（微信读书桥接版）

    Args:
        generate_advice: 是否生成投资建议
        prefer_web_content: 正文抓取优先网页(真实Chrome)，requests 仅兜底。
            说明：文章列表接口 /web/mp/articles 返回 -2041 时按书架订阅区分——
            未订阅需先在微信读书 App 关注；已订阅则需要过人机验证，登录校验阶段
            和抓取过程中都会弹出页面请你点击完成。
    """
    global _AUTO_RELOGINED, _VERIFY_ABORTED
    _AUTO_RELOGINED = False  # 每轮任务重置"已自动重登"标记
    _VERIFY_ABORTED = False  # 每轮任务重置"验证未完成中止"标记
    _DENIED_MP_IDS.clear()   # 每轮任务重置"未关注/无权限"记录（关注后重跑即可被清除）
    _VERIFIED_MP_IDS.clear()

    print("\n" + "=" * 50)
    print("开始执行微信公众号文章分析任务（微信读书桥接）")
    print("=" * 50)

    today, date_reason, archive_folder = get_current_analysis_date()
    ensure_archive_folder(archive_folder)

    auth = load_auth()
    if not auth:
        print("未找到微信读书登录凭据，开始扫码登录...")
        auth = login_weread()
        if not auth:
            print("登录失败，微信任务中止")
            return None
    else:
        # 先用 wr_rt 在后台续期 wr_skey（只有 1.5 小时寿命），避免过期就转去扫码
        renew_web_session()
        # 登录校验即探测是否需要人机验证，命中就弹页面请你点（别等跑任务中途才发现）
        state = probe_auth(auth)
        if state == "invalid":
            print("微信读书凭据已失效（token过期），自动重新扫码登录...")
            auth = login_weread()
            if not auth:
                print("重新登录失败，微信任务中止")
                return None
            state = probe_auth(auth)
        elif state == "unknown":
            print("微信读书凭据有效性校验失败（网络异常），按有效继续执行...")
        if state == "verify":
            print("检测到微信读书要求人机验证（已订阅公众号仍返回 -2041），弹出页面请点击完成验证")
            if not open_weread_verify_page():
                print("未完成人机验证，微信任务中止")
                return None

    accounts = load_config()
    if not accounts:
        print(f"配置文件 {CONFIG_FILE} 为空，请先添加公众号（名称+示例文章链接）")
        return None

    total_saved = 0
    random.shuffle(accounts)
    failed_accounts = []  # 首轮返回空（可能限流）的账号，末轮统一重试

    driver = None  # 正文网页抓取复用浏览器（懒创建）

    def ensure_driver():
        """按需创建正文抓取浏览器，失败时正文自动全走 requests"""
        nonlocal driver
        if driver is None:
            print("准备正文网页抓取浏览器...")
            driver = _create_content_browser()
            if driver is None:
                print("浏览器创建失败，正文将全部走 requests 兜底")
        return driver

    for idx, acc in enumerate(accounts):
        name = acc.get("name", "")
        link = acc.get("example_link", "")
        if not name or not link:
            continue
        # 账号间延迟，避免连续请求触发平台限流
        if idx > 0:
            delay = random.uniform(5, 10)
            print(f"  账号间等待 {delay:.1f}秒...")
            with stage(f"微信-账号间限流等待 {name}", group="微信-限流等待"):
                time.sleep(delay)
        print(f"\n处理公众号: {name}")
        got = 0
        try:
            mp_id = timed(f"微信-账号定位 {name}", get_mp_id, auth, name, link,
                          group="微信-账号定位(bizid)")
            if not mp_id:
                continue
            today_articles = []
            for page in range(1, MAX_PAGES + 1):
                arts = timed(f"微信-文章列表 {name} p{page}", get_mp_articles, auth, mp_id, page=page,
                             group="微信-文章列表翻页")
                if _VERIFY_ABORTED:
                    break
                if not arts:
                    break
                page_today = [a for a in arts if is_today_article_ts(a.get("publishTime", 0))]
                today_articles.extend(page_today)
                if len(page_today) < len(arts):
                    break  # 本页已含非今日文章，无需继续翻页
                with stage(f"微信-翻页限流等待 {name}", group="微信-限流等待"):
                    time.sleep(random.uniform(2, 4))
            got = len(today_articles)
            print(f"  {name} 获取到 {got} 篇限定时间内文章")
            for art in today_articles:
                try:
                    if prefer_web_content:
                        ensure_driver()
                    if save_single_article_content(name, art, today, driver=driver,
                                                   prefer_web=prefer_web_content):
                        total_saved += 1
                except Exception as e:
                    print(f"    处理文章异常: {e}")
                    continue
        except Exception as e:
            print(f"  处理 {name} 异常: {e}")
        if _VERIFY_ABORTED:
            print("\n未完成人机验证，终止本轮剩余公众号处理")
            break
        if got == 0:
            failed_accounts.append(acc)

    # 末轮重试：首轮未获取到文章的账号（-2041 未关注的已在 get_mp_articles 中记录并跳过）
    if failed_accounts and not _VERIFY_ABORTED:
        print(f"\n首轮有 {len(failed_accounts)} 个账号未获取到文章，等待60秒后统一重试...")
        with stage("微信-重试轮等待60秒", group="微信-限流等待"):
            time.sleep(60)
        if prefer_web_content:
            ensure_driver()
        for acc in failed_accounts:
            if _VERIFY_ABORTED:
                print("未完成人机验证，放弃剩余重试")
                break
            name = acc.get("name", "")
            link = acc.get("example_link", "")
            print(f"\n重试公众号: {name}")
            with stage(f"微信-重试间隔等待 {name}", group="微信-限流等待"):
                time.sleep(random.uniform(5, 10))
            try:
                mp_id = get_mp_id(auth, name, link)
                if not mp_id:
                    continue
                if mp_id in _DENIED_MP_IDS:
                    print(f"  {name} 已确认为未关注(-2041)，跳过重试（请在微信读书 App 关注后再跑）")
                    continue
                got = 0
                for page in range(1, MAX_PAGES + 1):
                    arts = get_mp_articles(auth, mp_id, page=page)
                    if _VERIFY_ABORTED or not arts:
                        break
                    page_today = [a for a in arts if is_today_article_ts(a.get("publishTime", 0))]
                    for art in page_today:
                        if save_single_article_content(name, art, today, driver=driver,
                                                       prefer_web=prefer_web_content):
                            total_saved += 1
                            got += 1
                    if len(page_today) < len(arts):
                        break
                print(f"  {name} 重试后获取到 {got} 篇")
            except Exception as e:
                print(f"  {name} 重试异常: {e}")

    if driver is not None:
        try:
            driver.quit()
            print("已关闭正文抓取浏览器")
        except Exception:
            pass

    print(f"\n共保存 {total_saved} 篇今日文章内容")

    all_articles_content = collect_all_articles_content(today)
    if all_articles_content.strip():
        print(f"已收集文章内容，总长度：{len(all_articles_content)}字符")
        if generate_advice:
            investment_advice = timed("微信-投资建议LLM", generate_investment_advice,
                                      all_articles_content, today, group="平台-投资建议LLM")
            print("投资分析建议生成完成！")
            return investment_advice
        print("跳过投资建议生成（generate_advice=False）")
        return None
    else:
        print("未找到任何文章内容，跳过投资建议生成")
        return None


if __name__ == "__main__":
    # 用法: python wechat_weread.py [login|run]
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if mode == "login":
        login_weread()
    else:
        run_wechat_task()
