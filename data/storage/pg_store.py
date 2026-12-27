"""PostgreSQL 持久化存储（账号凭证 + 用户持仓）。

为什么需要它
------------
Streamlit Cloud 免费套餐没有 Persistent Storage，容器磁盘在每次重部署 / 重启后清空。
行情缓存丢了可以重新拉，但**账号和持仓是用户资产数据，绝不能丢**。
因此当环境中配置了 DATABASE_URL（例如 Supabase / Neon 的免费 Postgres）时，
账号凭证与持仓账本改为写入云数据库；未配置时自动回退到本地 SQLite / JSON，
本地开发与既有行为完全不变。

驱动兼容
--------
同时支持 psycopg（v3）与 psycopg2，二者占位符均为 %s，SQL 可共用。
优先 psycopg3（对新版 Python 的 wheel 支持更好）。
"""

import hashlib
import os
import secrets
import threading
import time

from typing import Any, List, Optional, Sequence, Tuple

import pandas as pd

# ------------------------------------------------------------
# 驱动加载（二选一，缺失时优雅降级）
# ------------------------------------------------------------
_DRIVER = None
_connect = None
# psycopg3 是否支持 prepare_threshold（关闭服务端预处理语句）
_supports_prepare_threshold = False

try:  # psycopg 3
    import psycopg as _pg3

    _DRIVER = "psycopg3"
    _connect = _pg3.connect
    _supports_prepare_threshold = True
except Exception:
    try:  # psycopg2
        import psycopg2 as _pg2

        _DRIVER = "psycopg2"
        _connect = _pg2.connect
    except Exception:
        _DRIVER = None
        _connect = None


# ------------------------------------------------------------
# 后端真实状态（避免「假云库」误导）
# ------------------------------------------------------------
# 当配置了 DATABASE_URL 但云库实际连不上时，代码会回退本地 SQLite。
# 这种「配了 URL 却用本地」的状态极其危险（Reboot 后数据丢失），必须暴露。
_pg_fallback_reason: Optional[str] = None


def record_pg_fallback(reason: str) -> None:
    """记录「配了 DATABASE_URL 但云库不可用、已回退本地」的危险状态。"""
    global _pg_fallback_reason
    _pg_fallback_reason = str(reason)


def storage_status() -> dict:
    """返回当前存储后端真实状态，让界面暴露「数据是否会丢」。

    返回字段：
      backend: "postgres" | "sqlite" | "sqlite-fallback" | "persist-volume"
      safe:    数据是否安全（重部署不丢）
      detail:  人类可读说明
    """
    if not is_enabled():
        # 没配云库时，先判断持久卷是否已接管（ModelScope /mnt/workspace 等）。
        # 若已接管，数据重启不丢，不应报「不安全」。
        try:
            from config.settings import PERSIST_DIR, PERSIST_DIR_SOURCE
            _path = str(PERSIST_DIR).replace("\\", "/").rstrip("/")
            if _path.startswith("/mnt/workspace") or _path == "/mnt/workspace":
                return {
                    "backend": "persist-volume",
                    "safe": True,
                    "detail": f"未配置 DATABASE_URL，但 ModelScope 持久卷 {_path} 已接管，"
                              f"重部署/Restart Studio 数据不丢，无需配置云库。",
                }
            if PERSIST_DIR_SOURCE == "PERSISTENT_STORAGE_DIR":
                return {
                    "backend": "persist-volume",
                    "safe": True,
                    "detail": f"未配置 DATABASE_URL，但持久目录 {PERSIST_DIR} 已生效，"
                              f"重启不丢数据，无需配置云库。",
                }
        except Exception:
            pass
        return {
            "backend": "sqlite",
            "safe": False,
            "detail": "未配置 DATABASE_URL，使用本地临时存储，重部署/Reboot 会清空数据。",
        }
    ok, msg = healthcheck()
    if ok:
        return {"backend": "postgres", "safe": True, "detail": msg}
    return {
        "backend": "sqlite-fallback",
        "safe": False,
        "detail": (
            f"已配置 DATABASE_URL 但云库不可用：{msg}。"
            "已回退本地临时存储，重部署/Reboot 会清空数据，请尽快修复连接。"
        ),
    }


# ------------------------------------------------------------
# 连接串获取
# ------------------------------------------------------------
def get_database_url() -> Optional[str]:
    """读取 DATABASE_URL。

    Streamlit Cloud 的 Secrets 会同时注入为环境变量，因此优先读 env；
    若拿不到则再尝试 st.secrets（本地 .streamlit/secrets.toml 场景）。
    """
    url = os.environ.get("DATABASE_URL")
    if url:
        return _normalize_url(url.strip())
    try:
        import streamlit as st  # 延迟导入，保证非 Streamlit 环境可用

        val = st.secrets.get("DATABASE_URL")  # type: ignore[attr-defined]
        if val:
            return _normalize_url(str(val).strip())
    except Exception:
        pass
    return None


def _normalize_url(url: str) -> str:
    """补全 Supabase 等托管库必须的 sslmode，并统一 scheme。"""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if "sslmode=" not in url:
        url += ("&" if "?" in url else "?") + "sslmode=require"
    return url


# ------------------------------------------------------------
# DNS 预解析缓存（2026-11-15）
# ------------------------------------------------------------
# 容器出口 DNS 对云库域名（孟买 pooler）偶发「Temporary failure in name
# resolution」，而 socket.getaddrinfo **没有超时参数**——DNS 卡住时一次建连能耗
# 十几秒，页面每个要连库的操作都被拖住。这里做一层带墙钟超时的预解析：
# 解析成功则把 IP 写进连接串的 hostaddr 参数（libpq 用 hostaddr 建连、用 host
# 做 TLS 证书校验），后续连接完全绕过 DNS；解析超时/失败则退回普通连接，
# 行为不劣于原来。
_DNS_CACHE: dict = {"host": None, "ip": None, "at": 0.0}
_DNS_TTL = 600.0       # IP 缓存 10 分钟（pooler 节点会轮换，过期重解析）
_DNS_TIMEOUT = 3.0     # 预解析墙钟超时（秒）


def _url_host(url: str) -> str:
    """从连接串里取主机名（不做解析，纯字符串）。"""
    try:
        rest = url.split("://", 1)[-1]
        rest = rest.split("@", 1)[-1]
        hostport = rest.split("/", 1)[0]
        if hostport.startswith("["):        # IPv6 字面量
            return hostport.split("]")[0].lstrip("[")
        return hostport.split(":", 1)[0]
    except Exception:  # noqa: BLE001
        return ""


def _resolve_host_cached(host: str):
    """带墙钟超时的 DNS 预解析，返回 IP 或空串。"""
    import socket as _socket

    def _resolve():
        infos = _socket.getaddrinfo(host, None, _socket.AF_INET)
        return infos[0][4][0] if infos else ""

    box: dict = {}

    def _target():
        try:
            box["ip"] = _resolve()
        except Exception:  # noqa: BLE001
            box["ip"] = ""

    t = threading.Thread(target=_target, daemon=True, name="pgdns")
    t.start()
    t.join(_DNS_TIMEOUT)
    return str(box.get("ip") or "")


def _with_hostaddr(url: str) -> str:
    """给连接串补 hostaddr=<预解析 IP>（拿不到就不加）。"""
    import time as _time
    host = _url_host(url)
    if not host or host.replace(".", "").isdigit():
        return url
    now = _time.time()
    ip = None
    if _DNS_CACHE.get("host") == host and (now - float(_DNS_CACHE.get("at", 0))) < _DNS_TTL:
        ip = _DNS_CACHE.get("ip")
    else:
        ip = _resolve_host_cached(host)
        _DNS_CACHE.update(host=host, ip=ip, at=now)
    if not ip:
        return url
    if "hostaddr=" in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}hostaddr={ip}"


def is_enabled() -> bool:
    """当前是否应使用 Postgres 持久化。"""
    return bool(_DRIVER) and bool(get_database_url())


def driver_name() -> str:
    return _DRIVER or "none"


# ------------------------------------------------------------
# 建表
# ------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_users (
    username    TEXT PRIMARY KEY,
    salt        TEXT NOT NULL,
    pwd_hash    TEXT NOT NULL,
    iterations  INTEGER NOT NULL,
    created_at  TEXT DEFAULT to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
);

CREATE TABLE IF NOT EXISTS app_kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS portfolio_positions (
    user_id       TEXT NOT NULL DEFAULT '',
    security_code TEXT NOT NULL,
    security_name TEXT NOT NULL,
    asset_type    TEXT NOT NULL DEFAULT 'stock',
    sector_code   TEXT,
    sector_name   TEXT,
    quantity      DOUBLE PRECISION NOT NULL CHECK (quantity > 0),
    avg_cost      DOUBLE PRECISION NOT NULL CHECK (avg_cost >= 0),
    opened_date   TEXT,
    target_weight DOUBLE PRECISION,
    stop_loss     DOUBLE PRECISION,
    note          TEXT,
    created_at    TEXT DEFAULT to_char(now(), 'YYYY-MM-DD HH24:MI:SS'),
    updated_at    TEXT DEFAULT to_char(now(), 'YYYY-MM-DD HH24:MI:SS'),
    PRIMARY KEY (user_id, security_code)
);

CREATE TABLE IF NOT EXISTS portfolio_transactions (
    id            BIGSERIAL PRIMARY KEY,
    user_id       TEXT NOT NULL DEFAULT '',
    trade_date    TEXT NOT NULL,
    security_code TEXT NOT NULL,
    security_name TEXT NOT NULL,
    side          TEXT NOT NULL CHECK (side IN ('BUY', 'SELL', 'ADJUST')),
    quantity      DOUBLE PRECISION NOT NULL CHECK (quantity > 0),
    price         DOUBLE PRECISION NOT NULL CHECK (price >= 0),
    fee           DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (fee >= 0),
    note          TEXT,
    created_at    TEXT DEFAULT to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
);

CREATE INDEX IF NOT EXISTS idx_pg_tx_user_date
    ON portfolio_transactions (user_id, trade_date DESC, id DESC);
"""

_schema_lock = threading.Lock()
_schema_ready = False


class PGUnavailable(RuntimeError):
    """Postgres 不可用（未配置 / 无驱动 / 连不上）。"""


def _connect_once(url: str):
    """一次性建连（原 connect() 主体）：重试 1 次抗瞬时抖动 + statement_timeout 兜底。

    追加 TCP keepalive / tcp_user_timeout（2026-11-15）：网络设备静默丢弃半开
    连接时，任何查询读操作都会无限挂死——keepalive 让 OS 主动探活断链并报错，
    tcp_user_timeout（Linux/云端生效）给所有读加硬上限。参数不被 libpq 支持
    （旧版本/Windows）时自动退回普通建连，行为不劣于旧实现。
    """
    last_err: Optional[Exception] = None
    for attempt in range(2):
        try:
            # hostaddr：绕开 DNS 抖动（预解析 IP 已缓存在 _DNS_CACHE）
            target = _with_hostaddr(url)
            # prepare_threshold=None：关闭 psycopg3 服务端预处理语句。
            # Supabase 的 PgBouncer 跑在**事务池模式**，后端连接被回收复用，
            # 预处理语句名（_pg3_0 等）残留 → 复用同一后端时报
            # `prepared statement "_pg3_0" already exists`。
            # 连接池 + 预处理语句二者不可兼得，这是标准解法。
            extra = ({"prepare_threshold": None} if _supports_prepare_threshold else {})
            try:
                # psycopg3 / psycopg2 都支持 connect_timeout（秒）
                conn = _connect(
                    target, connect_timeout=5,
                    keepalives=1, keepalives_idle=30,
                    keepalives_interval=10, keepalives_count=3,
                    tcp_user_timeout=15000,  # 毫秒，libpq>=12；不支持则走 fallback
                    **extra,
                )
            except (TypeError, ValueError):
                conn = _connect(target, connect_timeout=5, **extra)
        except Exception as e:  # noqa: BLE001
            last_err = e
            # hostaddr 指向的节点可能已轮换 → 丢弃缓存，下一轮重新预解析
            _DNS_CACHE.update(host=None, ip=None, at=0.0)
            msg = f"{type(e).__name__}: {e}".lower()
            # 超时 / 网络层错误才重试，业务错误（认证失败等）直接放弃
            if "timeout" in msg or "operational" in msg or "network" in msg or "refused" in msg or "unreachable" in msg:
                if attempt == 0:
                    time.sleep(0.5)
                continue
            raise PGUnavailable(f"连接失败：{type(e).__name__}: {e}") from e
        # 关键：给连接级查询设硬超时，杜绝「建连成功但查询挂死」导致的无限转圈。
        # 场景：Supabase pooler / pgbouncer 在抖动时建连能成功，但随后的 SELECT 会卡
        # 住数分钟；connect_timeout 只覆盖建连阶段、(socket.setdefaulttimeout 对 psycopg
        # 不生效——它用自有 socket 超时)，都管不到查询阶段。这里用 statement_timeout
        # 兜底：任何一条 SQL 超过 20s 直接报错，由上层 try/except 降级而非无限阻塞前端。
        try:
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = 20000")
        except Exception:
            pass
        return conn
    raise PGUnavailable(f"连接失败（重试 2 次均超时/网络错误）：{last_err}")


# ============================================================
# 极简线程安全连接池（2026-11-15 登录/全站提速）
# ------------------------------------------------------------
# 原先 connect() 每次查询都新建 SSL 连接：到海外 Supabase/Neon 的 TCP+TLS
# 握手 1-3 秒/次，登录页、持仓页等高频查询白白叠加数秒延迟。
# 这里自建一个不依赖驱动版本的微型池（psycopg2/psycopg3 通用，无新依赖）：
#   - 空闲连接复用，取用时 SELECT 1 探活（一次 RTT 远低于重建 TLS）；
#   - 归还前无条件 rollback（未提交事务回滚——与旧 close() 行为一致）；
#   - 池满/探活失败/任何异常 → 退回一次性连接，行为不差于旧实现。
# close() 语义由 _PooledConn 代理改为「归还池」，所有调用方代码零改动。
# ============================================================
_POOL_MAXSIZE = 4
_POOL = None


# 探活/归还专用超时机制：云库（Supabase pgbouncer）闲置数分钟后会从服务端
# 断开连接，池中连接变成「半开」——在半开连接上执行 SELECT 1 / rollback 会
# 无限挂死（psycopg 用自有 socket 超时，不吃全局 setdefaulttimeout；服务端
# statement_timeout 也管不到已断开的会话）。所有池内网络动作都必须套墙钟超时，
# 超时即判定连接死亡并丢弃，绝不把挂死风险暴露给页面线程。
# 用一次性 daemon 线程而非线程池：挂死线程会永久占用池 worker，daemon 线程
# 则随进程退出自动回收，且 ping 是毫秒级低频操作，线程创建开销可忽略。
def _run_bounded(fn, seconds: float = 5.0) -> bool:
    """在带墙钟超时的 daemon 线程里跑 fn，seconds 秒内不完成视为失败。"""
    box: dict = {}

    def _target():
        try:
            box["ok"] = bool(fn())
        except Exception:  # noqa: BLE001
            box["ok"] = False

    t = threading.Thread(target=_target, daemon=True, name="pgpool-ping")
    t.start()
    t.join(seconds)
    return box.get("ok", False)


class _MiniPool:
    def __init__(self, url: str):
        self.url = url
        self._idle: list = []
        self._lock = threading.Lock()

    def _alive(self, conn) -> bool:
        def _ping():
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            cur.close()
            return True

        ok = _run_bounded(_ping, 5.0)
        if not ok:
            self._discard(conn)  # 挂死/报错的连接直接丢弃，绝不回池
        return ok

    def _discard(self, conn) -> None:
        try:
            conn.close()  # 半开连接 close 是本地操作，通常立即返回
        except Exception:  # noqa: BLE001
            pass

    def getconn(self):
        with self._lock:
            while self._idle:
                conn = self._idle.pop()
                if self._alive(conn):
                    return conn
                self._discard(conn)
        # 无空闲连接：锁外建连（建连可达数秒，不能持锁）
        return _connect_once(self.url)

    @staticmethod
    def _in_transaction(conn) -> bool:
        """探测连接是否处于未决事务（psycopg2 方法 / psycopg3 属性 / 桩连接 False）。"""
        try:
            return conn.get_transaction_status() != 0  # psycopg2; 0=IDLE
        except AttributeError:
            pass
        except Exception:  # noqa: BLE001
            return True  # 有方法但调用失败：按未决处理，回滚保安全
        try:
            return bool(conn.transaction_status != 0)  # psycopg3 property
        except Exception:  # noqa: BLE001
            return False  # 探测不到（测试桩）→ 视为已收尾，不额外回滚

    def putconn(self, conn) -> None:
        # 归还动作也可能踩到半开连接（rollback 读挂死），同样套墙钟超时：
        # 5 秒内没完成回滚视为连接已死，丢弃不回池，绝不让 close() 卡住调用方。
        if self._in_transaction(conn):
            ok = _run_bounded(lambda: (conn.rollback() or True), 5.0)
            if not ok:
                self._discard(conn)
                return
        with self._lock:
            if len(self._idle) < _POOL_MAXSIZE:
                self._idle.append(conn)
                return
        self._discard(conn)

    def clear(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            self._discard(conn)


class _PooledConn:
    """连接代理：close() 归还池而非真关，调用方 `connect(); ...; conn.close()` 零改动。"""

    def __init__(self, conn, pool: Optional[_MiniPool]):
        self._conn = conn
        self._pool = pool

    def close(self) -> None:
        conn, pool = self._conn, self._pool
        self._conn = None
        if conn is None:
            return
        if pool is not None:
            pool.putconn(conn)
        else:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


_pool_lock_obj = threading.Lock()


def reset_pool() -> None:
    """清空连接池（测试隔离 / 网络环境切换时用）。之后的 connect() 重新建连。"""
    global _POOL
    with _pool_lock_obj:
        if _POOL is not None:
            _POOL.clear()
            _POOL = None


def connect():
    """取一个连接（池化复用）；调用方负责 close()（= 归还池）。

    保留旧实现的全部保障：connect_timeout=5、瞬时抖动重试 1 次、
    statement_timeout=20s 查询硬超时。池不可用/异常时退回一次性连接，
    行为不差于旧实现。
    """
    global _POOL
    if not _DRIVER:
        raise PGUnavailable(
            "未安装 Postgres 驱动。请在 requirements.txt 中加入 psycopg[binary] 或 psycopg2-binary。"
        )
    url = get_database_url()
    if not url:
        raise PGUnavailable("未配置 DATABASE_URL。")
    pool = None
    conn = None
    try:
        with _pool_lock_obj:
            if _POOL is None:
                _POOL = _MiniPool(url)
            pool = _POOL
        conn = pool.getconn()
    except Exception:  # noqa: BLE001 池内建连失败：走一次性直连路径（含原重试逻辑）
        conn = None
    if conn is None:
        return _PooledConn(_connect_once(url), None)
    return _PooledConn(conn, pool)


def ensure_schema(force: bool = False) -> None:
    """幂等建表，进程内只跑一次。"""
    global _schema_ready
    if _schema_ready and not force:
        return
    with _schema_lock:
        if _schema_ready and not force:
            return
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute(_SCHEMA)
            conn.commit()
            _schema_ready = True
        finally:
            conn.close()


def _rows_to_df(cur) -> pd.DataFrame:
    cols = [d[0] for d in (cur.description or [])]
    rows = cur.fetchall()
    return pd.DataFrame(rows, columns=cols) if cols else pd.DataFrame()


def healthcheck() -> Tuple[bool, str]:
    """连通性自检，返回 (是否可用, 说明)。用于界面诊断。"""
    if not _DRIVER:
        return False, "未安装 Postgres 驱动（psycopg / psycopg2）"
    if not get_database_url():
        return False, "未配置 DATABASE_URL"
    try:
        ensure_schema()
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        finally:
            conn.close()
        return True, f"Postgres 已连通（驱动 {_DRIVER}）"
    except Exception as e:
        msg = str(e)
        hint = ""
        low = msg.lower()
        if "network is unreachable" in low or "could not translate host" in low or "timeout" in low:
            hint = (
                "  提示：Supabase 的直连地址（db.xxx.supabase.co）仅支持 IPv6，"
                "Streamlit Cloud 走 IPv4 连不上。请在 Supabase 的 Connect 弹窗里改用 "
                "「Session pooler」或「Transaction pooler」提供的连接串"
                "（形如 postgresql://postgres.xxxx:密码@aws-0-区域.pooler.supabase.com:5432/postgres）。"
            )
        elif "password authentication failed" in low:
            hint = "  提示：数据库密码不对，请回 Supabase 重置或复制正确密码。"
        return False, f"连接失败：{msg}{hint}"


def count_cloud_rows() -> dict:
    """返回云端各表行数，供登录页/诊断器直观判断「数据是否还在」。

    连不上或表不存在时返回全 0（不抛异常），由调用方决定如何提示。

    注意（2026-11-16）：登录页横幅此前调用 healthcheck() + count_cloud_rows()
    两个独立函数，各自 connect() 一次 → **两次 TLS 握手**。实测海外库单次建连
    约 5 秒，登录页因此白等约 10 秒（Streamlit 会一直显示 Stop 转圈）。
    现提供 cloud_status() 合并为**一次连接**完成「探活 + 统计」，横幅改用它。
    """
    out = {"users": 0, "positions": 0, "transactions": 0}
    if not is_enabled():
        return out
    try:
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM app_users")
                out["users"] = cur.fetchone()[0]
                cur.execute("SELECT count(*) FROM portfolio_positions")
                out["positions"] = cur.fetchone()[0]
                cur.execute("SELECT count(*) FROM portfolio_transactions")
                out["transactions"] = cur.fetchone()[0]
        finally:
            conn.close()
    except Exception:
        pass
    return out


def cloud_status() -> Tuple[bool, str, Optional[dict]]:
    """一次连接同时完成「探活 + 各表行数统计」。

    返回 (是否连通, 说明, 各表行数|None)。行数为 None 表示统计失败但连接正常。

    为什么需要它：登录页横幅（auth._cloud_banner_cached）原先分别调
    healthcheck() 和 count_cloud_rows()，两者各自建连 → 海外库上两次 TLS 握手
    ≈ 10 秒白等。合并后只建一次连，登录页快约 5 秒。
    """
    out = {"users": 0, "positions": 0, "transactions": 0}
    if not _DRIVER:
        return False, "未安装 Postgres 驱动（psycopg / psycopg2）", None
    if not get_database_url():
        return False, "未配置 DATABASE_URL", None
    try:
        ensure_schema()
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
                for key, table in (("users", "app_users"),
                                   ("positions", "portfolio_positions"),
                                   ("transactions", "portfolio_transactions")):
                    try:
                        cur.execute("SELECT count(*) FROM %s" % table)
                        out[key] = cur.fetchone()[0]
                    except Exception:
                        # 单表统计失败不影响整体（表可能还没建）
                        out[key] = 0
        finally:
            conn.close()
        return True, f"Postgres 已连通（驱动 {_DRIVER}）", out
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        hint = ""
        low = msg.lower()
        if "network is unreachable" in low or "could not translate host" in low or "timeout" in low:
            hint = (
                "  提示：Supabase 的直连地址（db.xxx.supabase.co）仅支持 IPv6，"
                "Streamlit Cloud 走 IPv4 连不上。请在 Supabase 的 Connect 弹窗里改用"
                "「Session pooler」或「Transaction pooler」提供的连接串"
                "（形如 postgresql://postgres.xxxx:密码@aws-0-区域.pooler.supabase.com:5432/postgres）。"
            )
        elif "password authentication failed" in low:
            hint = "  提示：数据库密码不对，请回 Supabase 重置或复制正确密码。"
        return False, f"连接失败：{msg}{hint}", None


# ============================================================
# 账号凭证
# ============================================================
_creds_cache: Optional[dict] = None
_creds_cache_at: float = 0.0
_CREDS_TTL = 20.0  # 秒；避免每次 rerun 都打一次数据库


def load_credentials(force: bool = False) -> dict:
    """返回 {"users": {username: {salt, hash, iter}}}，结构与本地 JSON 版一致。"""
    global _creds_cache, _creds_cache_at
    now = time.time()
    if not force and _creds_cache is not None and (now - _creds_cache_at) < _CREDS_TTL:
        return _creds_cache
    ensure_schema()
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT username, salt, pwd_hash, iterations FROM app_users")
            rows = cur.fetchall()
    finally:
        conn.close()
    users = {
        r[0]: {"salt": r[1], "hash": r[2], "iter": int(r[3])}
        for r in rows
    }
    _creds_cache = {"users": users}
    _creds_cache_at = now
    return _creds_cache


def invalidate_credentials_cache() -> None:
    global _creds_cache, _creds_cache_at
    _creds_cache = None
    _creds_cache_at = 0.0


def add_user(username: str, rec: dict) -> bool:
    """新增用户；用户名已存在返回 False。"""
    ensure_schema()
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO app_users (username, salt, pwd_hash, iterations)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (username) DO NOTHING
                """,
                (username, rec["salt"], rec["hash"], int(rec.get("iter", 200_000))),
            )
            inserted = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    invalidate_credentials_cache()
    return inserted > 0


def get_kv(key: str) -> Optional[str]:
    ensure_schema()
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT v FROM app_kv WHERE k = %s", (key,))
            row = cur.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def set_kv_if_absent(key: str, value: str) -> str:
    """写入并返回最终生效的值（并发下也保证全局唯一）。"""
    ensure_schema()
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO app_kv (k, v) VALUES (%s, %s) ON CONFLICT (k) DO NOTHING",
                (key, value),
            )
            conn.commit()
            cur.execute("SELECT v FROM app_kv WHERE k = %s", (key,))
            row = cur.fetchone()
        return row[0] if row else value
    finally:
        conn.close()


_secret_cache: Optional[bytes] = None


def get_session_secret() -> bytes:
    """取会话签名密钥；不存在则生成并持久化。

    进程内缓存：每次 rerun 都查库既慢又放大连接抖动的影响。
    """
    global _secret_cache
    if _secret_cache is not None:
        return _secret_cache
    existing = get_kv("session_secret")
    if existing:
        _secret_cache = bytes.fromhex(existing)
        return _secret_cache
    generated = secrets.token_bytes(32).hex()
    final = set_kv_if_absent("session_secret", generated)
    _secret_cache = bytes.fromhex(final)
    return _secret_cache


# ============================================================
# 持仓账本（接口与 SQLiteStore 对齐）
# ============================================================
class PGStore:
    """Postgres 版持仓账本，方法签名与 SQLiteStore 保持一致，可直接替换。"""

    def __init__(self):
        ensure_schema()

    # -------- 读 --------
    def get_portfolio_positions(self, user_id: str = "") -> pd.DataFrame:
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM portfolio_positions WHERE user_id = %s "
                    "ORDER BY updated_at DESC, security_code",
                    (str(user_id),),
                )
                return _rows_to_df(cur)
        finally:
            conn.close()

    def get_portfolio_transactions(self, security_code: str = None, limit: int = 200,
                                   user_id: str = "") -> pd.DataFrame:
        conn = connect()
        try:
            sql = "SELECT * FROM portfolio_transactions WHERE user_id = %s"
            params: List[Any] = [str(user_id)]
            if security_code:
                sql += " AND security_code = %s"
                params.append(security_code)
            sql += " ORDER BY trade_date DESC, id DESC LIMIT %s"
            params.append(int(limit))
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return _rows_to_df(cur)
        finally:
            conn.close()

    def update_portfolio_metadata(self, user_id: str, security_code: str, **fields) -> None:
        """仅更新当前用户持仓元数据，不写交易流水、不改数量/成本。"""
        allowed = {"security_name", "asset_type", "sector_code", "sector_name", "target_weight", "stop_loss", "note"}
        changes = {k: v for k, v in fields.items() if k in allowed}
        if not changes:
            raise ValueError("没有可修改的持仓属性")
        if "asset_type" in changes and changes["asset_type"] not in {"stock", "etf", "fund"}:
            raise ValueError("资产类型只能是 stock、etf 或 fund")
        conn = connect()
        try:
            assignments = [f"{key} = %s" for key in changes]
            vals = list(changes.values()) + [str(user_id), str(security_code)]
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE portfolio_positions SET {', '.join(assignments)}, updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') "
                    "WHERE user_id = %s AND security_code = %s",
                    tuple(vals),
                )
                if cur.rowcount == 0:
                    raise ValueError("未找到要修改的持仓")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _rebuild_portfolio_position(self, conn, user_id: str, security_code: str) -> None:
        """按当前流水重新聚合某标的的持仓。

        历史实现用 ``row[4..7]`` 这种位置索引取 PG ``SELECT *`` 的列，
        实际上 PG 的列顺序是 id, user_id, trade_date, security_code,
        security_name, side, quantity, price, fee, note, created_at，
        索引与代码不一致会触发 ``could not convert string to float: 'BUY'``
        这类典型错误。这里改成显式列出列名并按列名解包，schema 变更也不会错位。
        """
        with conn.cursor() as cur:
            cur.execute(
                "SELECT trade_date, security_name, side, quantity, price, fee "
                "FROM portfolio_transactions WHERE user_id = %s AND security_code = %s ORDER BY id",
                (str(user_id), str(security_code)),
            )
            rows = cur.fetchall()
            cur.execute(
                "SELECT security_name, asset_type, sector_code, sector_name, opened_date, "
                "target_weight, stop_loss, note "
                "FROM portfolio_positions WHERE user_id = %s AND security_code = %s",
                (str(user_id), str(security_code)),
            )
            old = cur.fetchone()
            qty, cost_amount, opened_date, last_name = 0.0, 0.0, None, None
            for row in rows:
                # 列顺序：trade_date, security_name, side, quantity, price, fee
                trade_date, sec_name, side_raw, q, price, fee = row
                side = str(side_raw).upper()
                q, price, fee = float(q), float(price), float(fee)
                if side == "BUY":
                    qty += q
                    cost_amount += q * price + fee
                    opened_date = opened_date or trade_date
                elif side == "SELL":
                    if q > qty + 1e-8:
                        raise ValueError(f"流水重算失败：{security_code} 卖出数量超过累计买入")
                    avg = cost_amount / qty if qty > 1e-8 else 0.0
                    qty -= q
                    cost_amount = qty * avg
                elif side == "ADJUST":
                    qty = q
                last_name = sec_name or last_name

            cur.execute(
                "DELETE FROM portfolio_positions WHERE user_id = %s AND security_code = %s",
                (str(user_id), str(security_code)),
            )
            if qty <= 1e-8:
                return

            # old 列顺序：security_name, asset_type, sector_code, sector_name,
            # opened_date, target_weight, stop_loss, note
            old_name = old[0] if old else security_code
            old_type = old[1] if old else "stock"
            old_sector_code = old[2] if old else None
            old_sector_name = old[3] if old else None
            old_opened = old[4] if old else None
            old_target = old[5] if old else None
            old_stop = old[6] if old else None
            old_note = old[7] if old else None

            cur.execute(
                """INSERT INTO portfolio_positions
                    (user_id, security_code, security_name, asset_type, sector_code, sector_name,
                     quantity, avg_cost, opened_date, target_weight, stop_loss, note, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))""",
                (
                    str(user_id),
                    str(security_code),
                    last_name or old_name,
                    old_type,
                    old_sector_code,
                    old_sector_name,
                    qty,
                    cost_amount / qty if qty else 0.0,
                    opened_date or old_opened,
                    old_target,
                    old_stop,
                    old_note,
                ),
            )

    def update_portfolio_transaction(self, transaction_id: int, user_id: str = "", **fields) -> None:
        allowed = {"trade_date", "security_code", "security_name", "side", "quantity", "price", "fee", "note"}; updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if not updates: raise ValueError("没有可修改的流水字段")
        if "side" in updates and str(updates["side"]).upper() not in {"BUY", "SELL", "ADJUST"}: raise ValueError("操作必须是 BUY、SELL 或 ADJUST")
        if "quantity" in updates and float(updates["quantity"]) <= 0: raise ValueError("数量必须大于 0")
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT security_code FROM portfolio_transactions WHERE id = %s AND user_id = %s", (int(transaction_id), str(user_id))); before = cur.fetchone()
                if not before: raise ValueError("找不到这笔操作记录")
                old_code = before[0]; sets = ", ".join(f"{k} = %s" for k in updates); cur.execute(f"UPDATE portfolio_transactions SET {sets} WHERE id = %s AND user_id = %s", tuple(updates.values()) + (int(transaction_id), str(user_id)))
                new_code = updates.get("security_code", old_code); self._rebuild_portfolio_position(conn, user_id, old_code)
                if new_code != old_code: self._rebuild_portfolio_position(conn, user_id, new_code)
            conn.commit()
        except Exception: conn.rollback(); raise
        finally: conn.close()

    def delete_portfolio_transaction(self, transaction_id: int, user_id: str = "") -> None:
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT security_code FROM portfolio_transactions WHERE id = %s AND user_id = %s", (int(transaction_id), str(user_id))); row = cur.fetchone()
                if not row: raise ValueError("找不到这笔操作记录")
                cur.execute("DELETE FROM portfolio_transactions WHERE id = %s AND user_id = %s", (int(transaction_id), str(user_id))); self._rebuild_portfolio_position(conn, user_id, row[0])
            conn.commit()
        except Exception: conn.rollback(); raise
        finally: conn.close()

    def delete_portfolio_transactions_by_code(self, security_code: str, user_id: str = "") -> int:
        """按标的批量删除该用户此代码的全部流水，并重建（无流水则清除）持仓。

        返回删除笔数。用于一键清空已清仓标的的全部历史记录，避免逐笔删除。
        """
        code = str(security_code).strip()
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM portfolio_transactions WHERE user_id = %s AND security_code = %s",
                    (str(user_id), code),
                )
                n = cur.rowcount or 0
                self._rebuild_portfolio_position(conn, user_id, code)
            conn.commit()
            return n
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # -------- 写 --------
    def record_portfolio_transaction(
        self,
        trade_date: str,
        security_code: str,
        security_name: str,
        side: str,
        quantity: float,
        price: float,
        fee: float = 0.0,
        note: str = None,
        asset_type: str = "stock",
        sector_code: str = None,
        sector_name: str = None,
        target_weight: float = None,
        stop_loss: float = None,
        user_id: str = "",
    ) -> None:
        """原子记录成交并更新持仓，语义与 SQLite 版完全一致。"""
        side = str(side).upper()
        if side not in {"BUY", "SELL", "ADJUST"}:
            raise ValueError("side 必须是 BUY、SELL 或 ADJUST")
        quantity, price, fee = float(quantity), float(price), float(fee)
        if quantity <= 0 or price < 0 or fee < 0:
            raise ValueError("数量必须大于 0，价格和费用不能为负数")
        user_id = str(user_id)

        conn = connect()
        try:
            with conn.cursor() as cur:
                # 行级锁，避免并发下持仓被覆盖
                cur.execute(
                    "SELECT quantity, avg_cost FROM portfolio_positions "
                    "WHERE user_id = %s AND security_code = %s FOR UPDATE",
                    (user_id, security_code),
                )
                row = cur.fetchone()
                current_qty = float(row[0]) if row else 0.0
                current_cost = float(row[1]) if row else 0.0

                if side == "SELL" and quantity > current_qty + 1e-8:
                    raise ValueError(f"卖出数量 {quantity:g} 超过当前持仓 {current_qty:g}")
                if side == "ADJUST" and not row:
                    raise ValueError("调整持仓前需先存在当前头寸")

                if side == "BUY":
                    new_qty = current_qty + quantity
                    new_cost = ((current_qty * current_cost) + (quantity * price) + fee) / new_qty
                elif side == "SELL":
                    new_qty = current_qty - quantity
                    new_cost = current_cost
                else:
                    new_qty = quantity
                    new_cost = current_cost

                cur.execute(
                    """
                    INSERT INTO portfolio_transactions
                        (user_id, trade_date, security_code, security_name, side, quantity, price, fee, note)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (user_id, trade_date, security_code, security_name, side,
                     quantity, price, fee, note),
                )

                if new_qty <= 1e-8:
                    cur.execute(
                        "DELETE FROM portfolio_positions WHERE user_id = %s AND security_code = %s",
                        (user_id, security_code),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO portfolio_positions
                            (user_id, security_code, security_name, asset_type, sector_code, sector_name,
                             quantity, avg_cost, opened_date, target_weight, stop_loss, note, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
                        ON CONFLICT (user_id, security_code) DO UPDATE SET
                            security_name = EXCLUDED.security_name,
                            asset_type    = EXCLUDED.asset_type,
                            sector_code   = COALESCE(EXCLUDED.sector_code, portfolio_positions.sector_code),
                            sector_name   = COALESCE(EXCLUDED.sector_name, portfolio_positions.sector_name),
                            quantity      = EXCLUDED.quantity,
                            avg_cost      = EXCLUDED.avg_cost,
                            target_weight = COALESCE(EXCLUDED.target_weight, portfolio_positions.target_weight),
                            stop_loss     = COALESCE(EXCLUDED.stop_loss, portfolio_positions.stop_loss),
                            note          = COALESCE(EXCLUDED.note, portfolio_positions.note),
                            updated_at    = to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
                        """,
                        (user_id, security_code, security_name, asset_type, sector_code, sector_name,
                         new_qty, new_cost, trade_date, target_weight, stop_loss, note),
                    )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def get_transactions_for_dedup(self, user_id: str) -> list[tuple]:
        """返回该用户已有逐笔交易的去重原始字段：(trade_date, security_code, side, quantity, price)。

        供导入去重比对；去重键规则由 portfolio.trade_import.trade_dedup_key 统一计算。
        """
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT trade_date, security_code, side, quantity, price "
                    "FROM portfolio_transactions WHERE user_id = %s",
                    (str(user_id),),
                )
                return [(r[0], r[1], r[2], r[3], r[4]) for r in cur.fetchall()]
        finally:
            conn.close()
