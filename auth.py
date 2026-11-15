"""轻量多用户认证（零第三方依赖）。

设计：
- 密码用 PBKDF2-HMAC-SHA256（20 万次迭代）+ 随机盐哈希存储，等价 bcrypt 强度。
- 会话用「签名令牌」存放于 st.query_params["token"]，刷新后免登录；
  令牌 = base64(用户名|HMAC(会话密钥, 用户名))，无法被篡改或伪造。
- 凭证与会话密钥均落在持久化目录（config.settings.PERSIST_DIR），
  跨 Streamlit Cloud 重部署保留。

不使用 streamlit-authenticator：其安装需联网且云端依赖不可控，
本实现仅用标准库，部署零新增依赖、零风险。
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import subprocess
from typing import Optional, Tuple

import streamlit as st

from config.settings import CREDENTIALS_PATH, SESSION_SECRET_PATH
from data.storage import pg_store

PBKDF2_ITER = 200_000


# ============================================================
# 凭证存储
# ------------------------------------------------------------
# 配置了 DATABASE_URL（Supabase / Neon 等云 Postgres）时账号写入云数据库，
# 重部署不丢；否则回退到本地 JSON，保持本地开发行为不变。
# ============================================================
def _use_pg() -> bool:
    try:
        return pg_store.is_enabled()
    except Exception:
        return False


def _read_local_creds() -> dict:
    """读持久卷上的本地凭据缓存（毫秒级）。只含 PBKDF2 哈希，不含明文密码。"""
    path = str(CREDENTIALS_PATH)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("users"), dict):
                return data
        except Exception:
            pass
    return {"users": {}}


def _write_local_creds_cache(creds: dict) -> None:
    """把云库账号表写回本地缓存（原子写）。云库是权威，本地只是快速通道。"""
    if not isinstance(creds, dict) or not isinstance(creds.get("users"), dict):
        return
    path = str(CREDENTIALS_PATH)
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(creds, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass


_CREDS_SYNC_AT = {"ts": 0.0}


def _schedule_creds_sync() -> None:
    """后台异步把云库最新账号表同步回本地缓存（60 秒内不重复）。

    云库仍是权威：若账号在云端被删除，同步后本地缓存也会移除它，下次登录即失败。
    """
    import threading
    import time as _time
    now = _time.time()
    if now - float(_CREDS_SYNC_AT.get("ts", 0)) < 60:
        return
    _CREDS_SYNC_AT["ts"] = now

    def _worker():
        try:
            creds = pg_store.load_credentials(force=True)
            if creds and creds.get("users"):
                _write_local_creds_cache(creds)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True, name="creds-sync").start()


def _load_creds() -> dict:
    """取账号表。

    云库模式：**优先用持久卷上的本地凭据缓存**（毫秒级）。登录验证只是本地算
    PBKDF2 哈希，不需要等云库建连——而云库域名（孟买 pooler）在容器里 DNS 偶发
    抖动，一次建连可耗十几秒，这正是「点登录一直转圈」的主因。同时后台异步把云库
    最新账号表同步回缓存，保持「云库是权威」的语义（云端删号 → 缓存同步移除）。

    本地缓存为空（首次部署）时才同步查一次云库，之后缓存就绪，登录即秒开。
    """
    if _use_pg():
        local = _read_local_creds()
        if local.get("users"):
            _schedule_creds_sync()
            return local
        try:
            creds = pg_store.load_credentials()
        except Exception:
            # 云库暂时不可用时不静默放行，返回空集合让登录失败而非误放行
            return {"users": {}}
        _write_local_creds_cache(creds)
        return creds
    return _read_local_creds()


def _save_creds(creds: dict) -> None:
    path = str(CREDENTIALS_PATH)
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(creds, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ============================================================
# 密码哈希
# ============================================================
def hash_password(password: str) -> dict:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITER)
    return {"salt": salt.hex(), "hash": dk.hex(), "iter": PBKDF2_ITER}


def verify_password(password: str, rec: dict) -> bool:
    if not isinstance(rec, dict) or "salt" not in rec or "hash" not in rec:
        return False
    try:
        salt = bytes.fromhex(rec["salt"])
        it = int(rec.get("iter", PBKDF2_ITER))
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, it)
        return hmac.compare_digest(dk.hex(), rec["hash"])
    except Exception:
        return False


# ============================================================
# 会话签名
# ============================================================
_secret_cache: Optional[bytes] = None


def _get_secret() -> bytes:
    """取会话签名密钥（进程内缓存）。

    必须缓存：否则每次 rerun 都要打一次数据库，且云库偶发抖动时会退回本地随机密钥，
    导致此前签发的所有令牌集体失效、用户被莫名踢回登录页。
    """
    global _secret_cache
    if _secret_cache is not None:
        return _secret_cache

    if _use_pg():
        try:
            _secret_cache = pg_store.get_session_secret()
            return _secret_cache
        except Exception:
            pass  # 云库不可用时退回本地文件，至少不阻断登录界面渲染
    path = str(SESSION_SECRET_PATH)
    if os.path.exists(path):
        with open(path, "rb") as f:
            _secret_cache = f.read()
            return _secret_cache
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    s = secrets.token_bytes(32)
    with open(path, "wb") as f:
        f.write(s)
    _secret_cache = s
    return s


def reset_secret_cache() -> None:
    """清空密钥缓存（仅测试用）。"""
    global _secret_cache
    _secret_cache = None


def _make_token(username: str) -> str:
    secret = _get_secret()
    sig = hmac.new(secret, username.encode("utf-8"), hashlib.sha256).hexdigest()
    raw = f"{username}|{sig}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("utf-8")


def _verify_token(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        username, sig = raw.split("|", 1)
        secret = _get_secret()
        expected = hmac.new(secret, username.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected):
            # 账号被删除后令牌失效
            if username in _load_creds().get("users", {}):
                # 额外做整令牌回放校验，杜绝 base64 静默丢弃尾随字符导致的弱校验
                if hmac.compare_digest(_make_token(username), token):
                    return username
    except Exception:
        pass
    return None


# ============================================================
# 公开 API
# ============================================================
def register(username: str, password: str) -> Tuple[bool, str]:
    username = (username or "").strip()
    if not username:
        return False, "用户名不能为空"
    if not password or len(password) < 6:
        return False, "密码至少 6 位"
    rec = hash_password(password)
    if _use_pg():
        try:
            created = pg_store.add_user(username, rec)
        except Exception as e:
            return False, f"云数据库写入失败：{e}"
        if not created:
            return False, "该用户名已存在"
        # 登录走本地凭据快速通道，新账号必须同步进本地缓存，否则注册后无法登录
        try:
            _write_local_creds_cache(pg_store.load_credentials(force=True))
        except Exception:
            pass
        return True, "注册成功"
    creds = _load_creds()
    if username in creds["users"]:
        return False, "该用户名已存在"
    creds["users"][username] = rec
    _save_creds(creds)
    return True, "注册成功"


def login(username: str, password: str) -> Tuple[bool, str]:
    username = (username or "").strip()
    creds = _load_creds()
    rec = creds.get("users", {}).get(username)
    if not rec or not verify_password(password or "", rec):
        return False, "用户名或密码错误"
    return True, _make_token(username)


_SESSION_KEY = "auth_user"


def get_current_user() -> Optional[str]:
    """返回当前登录用户名。

    优先读 session_state：避免每次 rerun 都做一次令牌校验 + 查库，
    同时规避 query_params 在表单提交后写入延迟导致的「登录后又被弹回」。
    """
    cached = st.session_state.get(_SESSION_KEY)
    if cached:
        return str(cached)
    token = st.query_params.get("token")
    user = _verify_token(token) if token else None
    if user:
        st.session_state[_SESSION_KEY] = user
    return user


def set_session(username_or_token: str) -> None:
    """建立登录会话。

    兼容传入「用户名」或「已签名令牌」两种形态：调用方曾把 login() 返回的令牌
    直接传进来，若无脑再签一次名会得到「用户名=令牌串」的废令牌，
    校验时查无此人从而被弹回登录页。这里统一归一化，杜绝该类调用错误。
    """
    value = str(username_or_token or "")
    if not value:
        return
    resolved = _verify_token(value)  # 传进来的本身就是合法令牌时返回其用户名
    if resolved:
        username, token = resolved, value
    else:
        username, token = value, _make_token(value)
    st.session_state[_SESSION_KEY] = username
    st.query_params["token"] = token


def clear_session() -> None:
    try:
        st.session_state.pop(_SESSION_KEY, None)
    except Exception:
        pass
    if "token" in st.query_params:
        del st.query_params["token"]


# ============================================================
# 登录 / 注册界面
# ============================================================
def deploy_tag() -> str:
    """返回当前部署的代码版本（git 短哈希），便于一眼确认 Cloud 是否同步到最新。"""
    try:
        root = os.path.dirname(os.path.abspath(__file__))
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root, capture_output=True, text=True, timeout=3,
        )
        return (out.stdout or "").strip() or "unknown"
    except Exception:
        return "unknown"


def render_diagnostics_panel(in_sidebar: bool = False) -> None:
    """渲染一键全链路自检面板。

    线上排障不再靠「猜一个 → 让用户试一下」来回消耗：点一次按钮，
    环境 / 依赖 / 配置 / 数据库 / 认证 / 页面全部查完，并给出可直接复制的报告。
    """
    container = st.sidebar if in_sidebar else st
    label = "🩺 系统自检"
    with container.expander(label, expanded=False):
        st.caption("出现异常时点下面的按钮，一次性检查所有环节，把报告复制给开发者即可定位。")
        if not st.button("开始全面检查", key=f"diag_run_{'side' if in_sidebar else 'main'}"):
            return
        with st.spinner("正在逐层检查…"):
            try:
                import diagnostics
                report = diagnostics.run_all()
                text = diagnostics.format_text(report)
            except Exception as e:  # 诊断器本身异常也要能看到
                st.error(f"诊断器执行失败：{e}")
                st.exception(e)
                return

        counts = report.counts()
        c1, c2, c3 = st.columns(3)
        c1.metric("通过", counts["PASS"])
        c2.metric("隐患", counts["WARN"])
        c3.metric("阻断", counts["FAIL"])

        if report.failures:
            st.error(f"发现 {len(report.failures)} 个阻断性问题")
            for chk in report.failures:
                st.markdown(f"**{chk.category} / {chk.name}**  \n"
                            f"现象：{chk.detail}  \n"
                            f"处理：{chk.fix or '（见下方完整报告）'}")
        elif report.warnings:
            st.warning(f"可运行，但有 {len(report.warnings)} 处隐患")
            for chk in report.warnings:
                st.markdown(f"**{chk.category} / {chk.name}**：{chk.detail}  \n{chk.fix}")
        else:
            st.success("全部环节正常")

        st.caption("完整报告（可全选复制）")
        st.code(text, language="text")

    # 本地 → 云库 账本合并（2026-11-15）：Secrets 丢失导致系统降级本地存储期间，
    # 用户在本地账本上的新增流水需要在 DATABASE_URL 恢复后合并回云库。
    # 幂等差集插入（只增不删），重复点不会插重；云库未启用时隐藏。
    # 失败必须可见（原先 except: pass 会让入口静默消失，用户无从判断）。
    if in_sidebar:
        try:
            from data.storage.pg_store import is_enabled as _pg_enabled
            if _pg_enabled():
                _render_ledger_sync_block()
        except Exception as e:  # noqa: BLE001
            logger.warning("本地账本合并入口渲染失败: %s", e)
            try:
                st.caption(f"⚠️ 本地账本合并入口不可用：{e}")
            except Exception:
                pass


def _render_ledger_sync_block() -> None:
    """侧栏「本地 → 云库账本合并」按钮（仅在云库启用时由调用方显示）。"""
    st.markdown("---")
    user = st.session_state.get(_SESSION_KEY) or ""
    if not user:
        st.caption("💾 登录后可在此合并本地账本到云库。")
        return
    # 仅在本地与云库存在差异时才显示操作按钮（常态不打扰，见 portfolio 页同款逻辑）
    missing = 0
    try:
        from portfolio.ledger_sync import sync_local_ledger_to_pg
        r = sync_local_ledger_to_pg(user, dry_run=True)
        missing = int(r.get("inserted", 0))
    except Exception:
        return
    if missing <= 0:
        st.caption("💾 本地与云库账本一致，无需合并。")
        return
    with st.expander(f"🔁 本地账本合并到云库（{missing} 笔仅存在于本地）"):
        st.caption(
            "把本地存储模式下新增的持仓流水合并进云库：逐笔比对，只补云库缺失的，"
            "不覆盖不删除；重复点击不会插重。适用于「云库配置丢失降级本地」的恢复场景。"
        )
        col1, col2 = st.columns(2)
        with col1:
            do_dry = st.button("先查差异", key="ledger_sync_dry")
        with col2:
            do_sync = st.button("执行合并", key="ledger_sync_run")
        if not (do_dry or do_sync):
            return
        with st.spinner("正在比对两侧账本…"):
            try:
                from portfolio.ledger_sync import sync_local_ledger_to_pg
                r = sync_local_ledger_to_pg(user, dry_run=bool(do_dry and not do_sync))
            except Exception as e:
                st.error(f"同步执行失败：{e}")
                return
        if r.get("ok"):
            verb = "将插入" if (do_dry and not do_sync) else "已插入"
            st.success(
                f"{verb} {r.get('inserted', 0)} 笔 ｜ "
                f"本地 {r.get('local', 0)} 笔 ｜ 云库原有 {r.get('cloud', 0)} 笔 ｜ "
                f"跳过重复 {r.get('skipped', 0)} 笔"
            )
        else:
            st.error(f"同步未完全成功（{r.get('errors', 0)} 笔失败），详情见下方")
        for d in (r.get("detail") or [])[:10]:
            st.caption("· " + str(d))


@st.cache_data(ttl=300, show_spinner=False)
def _cloud_banner_cached() -> Tuple[bool, str, Optional[dict]]:
    """登录页云库状态横幅（5 分钟缓存）。

    背景（2026-11-15 用户反馈「每次登录都慢」）：healthcheck + count_cloud_rows
    每次渲染登录页都新建 2 次海外 DB 连接（每次 TLS 握手 1-3 秒），打开登录页
    就白等好几秒。横幅是纯展示信息，5 分钟内允许略旧；注册/登录/持仓读写
    均不走此缓存，不受影响。返回 (ok, msg, counts|None)，None=计数查询失败。

    2026-11-16 再优化：改用 pg_store.cloud_status() **一次连接**同时完成
    「探活 + 统计」。原先两次独立 connect() = 两次 TLS 握手，实测海外库
    单次建连约 5 秒 → 登录页白等约 10 秒（Streamlit 一直转圈）；合并后只建
    一次连，约省一半等待。
    """
    try:
        return pg_store.cloud_status()
    except Exception as e:  # noqa: BLE001
        return False, f"读取云库状态失败：{e}", None


def _render_auth() -> None:
    st.title("🔐 登录 / 注册")
    st.caption("不同使用者使用独立账号，持仓互不干扰。密码本地哈希存储，不落明文。")
    st.caption(f"🔖 部署版本：{deploy_tag()}")

    # 运行状态：让后台正在做的事看得见（2026-11-16）。
    # 用户反馈「右上角一直转圈但不知道在跑什么」——这里把后台任务的当前步骤
    # 显示在登录页最上方，即使未登录也能看到进度。
    try:
        from dashboard.components.runtime_status import render_runtime_status
        render_runtime_status()
    except Exception:  # noqa: BLE001
        pass

    # 存储后端状态：让「数据会不会丢」一眼可见（5 分钟缓存，见 _cloud_banner_cached）
    if _use_pg():
        with st.spinner("正在连接云数据库…"):
            ok, msg, c = _cloud_banner_cached()
        if ok:
            if c is not None:
                st.success(
                    "💾 账号与持仓已接入云数据库，重新部署不会丢失。\n"
                    f"云端现有：账号 {c['users']} 个｜持仓 {c['positions']} 条｜流水 {c['transactions']} 笔",
                    icon="✅",
                )
                if c["transactions"] == 0 and c["users"] > 0:
                    st.warning(
                        "⚠️ 云库只有账号、没有持仓/流水——历史持仓从未写入云库，"
                        "已随上次 Reboot 永久丢失，需要重新录入。",
                        icon="⚠️",
                    )
                elif c["users"] == 0:
                    st.warning(
                        "⚠️ 云库完全为空，从未写入过任何账号或持仓——数据从未进入云库，已丢失。",
                        icon="⚠️",
                    )
            else:
                st.success("💾 账号与持仓已接入云数据库，重新部署不会丢失。", icon="✅")
                st.caption("（读取云库数据量失败）")
        else:
            st.error(f"💾 云数据库连接异常，账号无法保存：{msg}")
    else:
        st.warning(
            "💾 当前使用本地临时存储，Streamlit Cloud 重新部署后账号与持仓会被清空。"
            "请在后台 Secrets 中配置 DATABASE_URL 接入云数据库。",
            icon="⚠️",
        )

    # 首次使用提示
    try:
        has_user = bool(_load_creds().get("users"))
    except Exception:
        has_user = True
    if not has_user:
        st.info("👋 首次使用请先切换到「注册」页创建账号。", icon="ℹ️")

    tabs = st.tabs(["登录", "注册"])
    with tabs[0]:
        with st.form("auth_login"):
            u = st.text_input("用户名", key="login_u")
            p = st.text_input("密码", type="password", key="login_p")
            submitted = st.form_submit_button("登录")
        if submitted:
            try:
                # 登录耗时计时（2026-11-16）：开启新一轮，记录账号校验耗时。
                # 全部 try/except 包裹，计时失败绝不影响登录本身。
                try:
                    import time as _t
                    from dashboard.components.login_timing import begin_login, record
                    begin_login()
                    _t0 = _t.time()
                except Exception:  # noqa: BLE001
                    _t0 = None
                ok, payload = login(u, p)
                try:
                    if _t0 is not None:
                        record("账号密码校验", _t.time() - _t0)
                except Exception:  # noqa: BLE001
                    pass
                if ok:
                    set_session((u or "").strip())  # 传用户名，非令牌
                    st.rerun()
                else:
                    st.error(payload)
            except Exception as e:
                st.error(f"登录失败：{e}")
                st.exception(e)
    with tabs[1]:
        with st.form("auth_register"):
            u = st.text_input("用户名（自定义）", key="reg_u")
            p = st.text_input("密码（至少 6 位）", type="password", key="reg_p")
            p2 = st.text_input("确认密码", type="password", key="reg_p2")
            submitted = st.form_submit_button("注册并登录")
        if submitted:
            try:
                if p != p2:
                    st.error("两次输入的密码不一致")
                else:
                    ok, msg = register(u, p)
                    if ok:
                        ok2, payload = login(u, p)
                        if ok2:
                            set_session((u or "").strip())  # 传用户名，非令牌
                            st.rerun()
                        else:
                            st.error(payload)
                    else:
                        st.error(msg)
            except Exception as e:
                st.error(f"注册失败：{e}")
                st.exception(e)

    st.markdown("---")
    render_diagnostics_panel()


def guard() -> Optional[str]:
    """返回已登录用户名；未登录则渲染登录/注册界面并返回 None。

    在 main() 中作为守卫调用：未登录时只显示登录界面，不渲染任何业务页面。
    """
    user = get_current_user()
    if user:
        return user
    _render_auth()
    return None


def logout_control() -> None:
    """在侧边栏渲染退出登录按钮。"""
    if st.sidebar.button("🚪 退出登录", key="auth_logout"):
        clear_session()
        st.rerun()
