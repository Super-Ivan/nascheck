#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞牛自检助手 (nascheck) 后端
- 运行身份: root（由 cmd/main 启动，config/privilege run-as=root）
- 监听: 127.0.0.1:PORT
- 接口:
    GET  /api/ping    健康探测
    GET  /api/check   执行全部自检，返回 JSON
    POST /api/repair  body {"id": "<check-id>" | "all"} 执行修复
    GET  /            静态 UI（便于直接访问调试）
本应用为 453Bmini + fnOS 定制，检查项与修复动作针对本机既有服务（immortalwrt2 容器、
iwrt-* systemd 服务、qnap8528 风扇驱动）编写。存储部分按 2026-12 迁移后的四卷格局
（SSD 系统盘 + /vol1 数据 + /vol2 备份 + /vol3 冷备 + /vol4 应用卷）与「官方备份优先、
dd 兜底」的备份体系检查，不写死盘符。
"""
import argparse
import glob
import ipaddress
from pathlib import Path
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONTAINER = "immortalwrt2"
HOST_IP = CONT_IP = BACKUP_ROOT = DD_DIR = DD_CRON_HINT = None
DD_SCRIPT = "/usr/local/bin/backup_dd_all.sh"


def site_settings(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("请先准备本机配置文件")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict) or set(cfg) != {"host_ip","container_ip","backup_root","image_folder"}:
        raise ValueError("本机配置字段不完整")
    if not all(isinstance(value, str) for value in cfg.values()):
        raise ValueError("配置值应为字符串")
    host, peer = (ipaddress.IPv4Address(cfg[k]) for k in ("host_ip", "container_ip"))
    ranges = [ipaddress.IPv4Network(v) for v in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
    if host == peer or not all(any(ip in net for net in ranges) for ip in (host, peer)):
        raise ValueError("请核对两端的内网 IPv4 地址")
    root, folder = cfg["backup_root"], cfg["image_folder"]
    if (not re.fullmatch(r"/vol[1-9][0-9]*(?:/[\w.-]+)+", root)
            or not re.fullmatch(r"[\w.-]+", folder)
            or any(x in (".","..") for x in root.split("/") + [folder])):
        raise ValueError("请核对备份卷路径与镜像子目录")
    return str(host), str(peer), root, root + "/" + folder


def configure(path):
    global HOST_IP, CONT_IP, BACKUP_ROOT, DD_DIR, DD_CRON_HINT
    HOST_IP, CONT_IP, BACKUP_ROOT, DD_DIR = site_settings(path)
    DD_CRON_HINT = "0 2 * * 0 %s >> %s/dd_history.log 2>&1" % (DD_SCRIPT, DD_DIR)


BACKUP_DB = "/usr/trim/var/backup_service/basic_backup.db3"

# 挂载点 -> (用途, warn 阈值, fail 阈值)
VOLUMES = (
    ("/", "系统盘", 85, 95),
    ("/vol1", "数据主盘", 85, 95),
    ("/vol2", "备份盘", 85, 95),
    ("/vol3", "冷备/影视", 85, 95),
    ("/vol4", "应用卷", 80, 95),
)

KNOWN_IGNORED_FAILED = ("nut-monitor", "nut-server", "pwm-fancontrol", "smbftpd")
APP_DIR = os.environ.get("NASCHECK_APP_DIR", "/vol4/@appcenter/nascheck")
VAR_DIR = APP_DIR.replace("@appcenter", "@appdata")
APPCENTER_SOCK = "/var/run/com.trim.app.center.web.sock"
APPCENTER_UNIT = "trim_app_center.service"

# 应用中心参考线（只做提示，不触发动作）
AC_RSS_MB = 1536
AC_THREADS = 500
AC_PROBE_SEC = 2.0

_HELP_CACHE = {"mtime": 0, "data": {"about": {}, "items": {}}}


def load_help():
    path = os.path.join(APP_DIR, "knowledge", "help.json")
    try:
        m = os.path.getmtime(path)
    except OSError:
        return _HELP_CACHE["data"]
    if m != _HELP_CACHE["mtime"]:
        try:
            with open(path, encoding="utf-8") as f:
                _HELP_CACHE["data"] = json.load(f)
            _HELP_CACHE["mtime"] = m
        except Exception:  # noqa
            pass
    return _HELP_CACHE["data"]

# ----------------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------------

def sh(cmd, timeout=30):
    """执行 shell 命令，返回 (returncode, 合并输出)"""
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode, out.strip()
    except subprocess.TimeoutExpired:
        return 124, "超时: %s" % cmd
    except Exception as e:  # noqa
        return 1, "执行失败: %s (%s)" % (cmd, e)


def docker_exec(cmd, timeout=30):
    return sh("docker exec %s sh -c %s" % (CONTAINER, shlex_quote(cmd)), timeout)


def shlex_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


def uname_r():
    return sh("uname -r")[1].strip()


def kernel_glob():
    return glob.glob("/lib/modules/%s/updates/dkms/qnap8528.ko*" % uname_r())


def qnap_hwmon():
    for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        try:
            if open(os.path.join(d, "name")).read().strip() == "qnap8528":
                return d
        except Exception:  # noqa
            pass
    return None


def read_file(p):
    try:
        with open(p) as f:
            return f.read().strip()
    except Exception:  # noqa
        return ""


def sysctl_get(k):
    return sh("sysctl -n %s" % k)[1].strip()


def service_state(name):
    rc, out = sh("systemctl is-active %s 2>/dev/null" % name)
    return out.strip() or "unknown"


def first_existing(paths):
    for p in paths:
        if p and os.path.exists(p):
            return p
    return ""


def db_rows(path, sql):
    """只读打开 sqlite，返回行列表；失败返回 None。"""
    import sqlite3
    con = None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=4)
        return con.cursor().execute(sql).fetchall()
    except Exception:  # noqa
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:  # noqa
                pass


def human_gb(n):
    try:
        v = float(n) / (1024.0 ** 3)
    except Exception:  # noqa
        return "?"
    return "%.2f TB" % (v / 1024) if v >= 1024 else "%.2f GB" % v


def age_hours(ts):
    return (time.time() - float(ts)) / 3600.0


def ago_text(hours):
    if hours < 1:
        return "%.0f 分钟前" % (hours * 60)
    if hours < 48:
        return "%.1f 小时前" % hours
    return "%.1f 天前" % (hours / 24.0)


# ----------------------------------------------------------------------------
# 自检项
# ----------------------------------------------------------------------------

def c_kernel():
    kr = uname_r()
    ko = kernel_glob()
    rc, lsmod = sh("lsmod | grep '^qnap8528'")
    loaded = rc == 0
    hw = qnap_hwmon()
    fan = ""
    if hw:
        fan = read_file(os.path.join(hw, "fan1_input"))
    detail = "内核 %s；模块文件 %s；已加载 %s；hwmon %s；风扇 %s RPM" % (
        kr, "存在" if ko else "缺失", "是" if loaded else "否",
        hw or "未找到", fan or "N/A")
    ok = bool(ko) and loaded and bool(hw)
    return item("kernel", "内核 & qnap8528 风扇驱动", "ok" if ok else "fail", detail, True)


def c_coolercontrol():
    rc, running = sh("docker inspect -f '{{.State.Running}}' coolercontrol 2>/dev/null")
    run = running.strip() == "true"
    rc2, logs = sh("docker logs --tail 300 coolercontrol 2>&1")
    applied = "Successfully applied:: qnap8528" in logs
    detail = "容器运行=%s；策略已应用(日志)=%s" % ("是" if run else "否", "是" if applied else "否")
    ok = run and applied
    # 驱动缺失时 CoolerControl 无法看到风扇，会 fail
    return item("coolercontrol", "CoolerControl 风扇策略", "ok" if ok else "fail", detail, True)


def c_ipv6_service():
    st = service_state("iwrt-ip6")
    return item("ipv6_service", "iwrt-ip6 服务（容器 IPv6 开关）",
                "ok" if st == "active" else "fail",
                "systemctl is-active = %s" % st, True)


def c_container_ipv6():
    rc, out = docker_exec("ip -6 addr show dev eth0 2>/dev/null | grep 'scope global'")
    ips = [l.split()[1] for l in out.splitlines() if l.strip()]
    ok = len(ips) > 0
    return item("container_ipv6", "容器全局 IPv6 地址",
                "ok" if ok else "fail",
                "地址: %s" % (", ".join(ips) if ips else "无"), True)


def c_hostlink():
    rc, mp = sh("ip -br addr show macvlan-proxy 2>/dev/null")
    up = "UP" in mp
    arp = sysctl_get("net.ipv4.conf.macvlan-proxy.arp_ignore")
    rc1, _ = sh("ping -c1 -W2 %s >/dev/null 2>&1" % CONT_IP)
    rc2, _ = docker_exec("ping -c1 -W2 %s >/dev/null 2>&1" % HOST_IP)
    h2c = rc1 == 0
    c2h = rc2 == 0
    ok = up and (arp == "1") and h2c and c2h
    detail = "接口=%s；arp_ignore=%s；宿主→容器=%s；容器→宿主=%s" % (
        "UP" if up else "DOWN", arp or "?", "通" if h2c else "不通", "通" if c2h else "不通")
    return item("hostlink", "宿主 ↔ 容器 互通 (macvlan-proxy)",
                "ok" if ok else "fail", detail, True)


def c_dnsmasq():
    st = service_state("iwrt-dnsmasq")
    rc, listen = docker_exec("netstat -tuln 2>/dev/null | grep ':53 '")
    listening = bool(listen.strip())
    rc2, ns = docker_exec("nslookup www.google.com 127.0.0.1 2>&1")
    fakeip = ("28." in ns) or ("198.18" in ns)
    ok = (st == "active") and listening and fakeip
    detail = "服务=%s；容器 53 监听=%s；fake-ip=%s" % (
        st, "是" if listening else "否", "是" if fakeip else "否(返回真实IP?)")
    return item("dnsmasq", "容器 dnsmasq + fake-ip DNS",
                "ok" if ok else "fail", detail, True)


def c_openclash():
    rc, proc = docker_exec("pgrep -f 'openclash/clash' 2>/dev/null")
    running = bool(proc.strip())
    rc2, rules = docker_exec("nft list chain ip nat OUTPUT 2>/dev/null")
    has_redirect = "28.0.0.0/8" in rules and "redirect" in rules
    ok = running and has_redirect
    detail = "clash 进程=%s；nat OUTPUT 本机出站重定向=%s" % (
        "运行" if running else "未运行", "存在" if has_redirect else "缺失")
    return item("openclash", "OpenClash + 本机出站重定向规则",
                "ok" if ok else "fail", detail, True)


def c_ssserver():
    st = service_state("iwrt-ssserver2")
    rc, listen = docker_exec("netstat -tuln 2>/dev/null | grep ':19091'")
    listening = bool(listen.strip())
    ok = (st == "active") and listening
    return item("ssserver", "ssserver 跳板 (19091)",
                "ok" if ok else "fail",
                "服务=%s；容器监听 19091=%s" % (st, "是" if listening else "否"), True)


def c_lucky():
    st = service_state("iwrt-lucky")
    rc, listen = docker_exec("netstat -tuln 2>/dev/null | grep ':16601'")
    listening = bool(listen.strip())
    ok = (st == "active") and listening
    return item("lucky", "Lucky (反代/DDNS, 16601)",
                "ok" if ok else "fail",
                "服务=%s；容器监听 16601=%s" % (st, "是" if listening else "否"), True)


def c_container_ts():
    rc, proc = docker_exec("pgrep -a tailscaled 2>/dev/null")
    running = bool(proc.strip())
    rc2, link = docker_exec("ip -4 addr show tailscale0 2>/dev/null | grep -w inet")
    has_if = bool(link.strip())
    rc3, prefs = docker_exec("tailscale debug prefs 2>/dev/null")
    route_all = '"RouteAll": true' in prefs
    advertising = ('"AdvertiseRoutes": [' in prefs) and ('"AdvertiseRoutes": []' not in prefs)
    rc4, auto = docker_exec("ls /etc/rc.d/ 2>/dev/null | grep -i tailscale")
    autostart = bool(auto.strip())
    ok = running and has_if and route_all and (not advertising) and autostart
    detail = "进程=%s；tailscale0=%s；接受路由=%s；通告路由=%s；开机自启=%s" % (
        "运行" if running else "未运行", "有" if has_if else "无",
        "开" if route_all else "关", "有(异常)" if advertising else "无",
        "有" if autostart else "无")
    return item("container_ts", "容器 Tailscale（LAN 经 %s 上 tailnet）" % CONT_IP,
                "ok" if ok else "fail", detail, True)


def c_host_ts():
    rc, out = sh("pgrep -f '@appcenter/tailscale/bin/tailscaled' 2>/dev/null")
    running = bool(out.strip())
    return item("host_ts", "宿主 Tailscale (飞牛 App)",
                "ok" if running else "warn",
                "tailscaled %s" % ("运行中" if running else "未运行"), False)


def _dt(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa
        return "?"


def c_official_backup():
    """飞牛官方「用户数据备份」：每天 02:00 全量比对同步到 /vol2，只留最新一份。"""
    db = first_existing([BACKUP_DB])
    if not db:
        return item("official_backup", "官方用户数据备份（每日 02:00）", "fail",
                    "找不到备份库 %s" % BACKUP_DB, False)
    rows = db_rows(db, "select cast(start_time as integer), error_code, status,"
                       " files_count, total_size from operations"
                       " order by cast(start_time as integer) desc limit 1")
    if rows is None:
        return item("official_backup", "官方用户数据备份（每日 02:00）", "fail",
                    "备份库读不出来（可能权限或文件损坏）: %s" % db, False)
    if not rows:
        return item("official_backup", "官方用户数据备份（每日 02:00）", "fail",
                    "备份库里还没有任何记录", False)
    start, err, status, files, size = rows[0]
    h = age_hours(start)
    detail = "上次 %s（%s），err=%s，%s 个文件 / %s" % (
        _dt(start), ago_text(h), err, files or "?", human_gb(size or 0))
    if str(err) not in ("0", "") or str(status) != "3":
        return item("official_backup", "官方用户数据备份（每日 02:00）", "fail",
                    detail + "；本次报错，看应用中心 → 备份 的运行记录", False)
    if h > 72:
        return item("official_backup", "官方用户数据备份（每日 02:00）", "fail",
                    detail + "；超过 3 天没有成功记录", False)
    if h > 26:
        return item("official_backup", "官方用户数据备份（每日 02:00）", "warn",
                    detail + "；超过 26 小时，今天 02:00 那次可能没跑", False)
    return item("official_backup", "官方用户数据备份（每日 02:00）", "ok", detail, False)


def c_snapshots():
    """官方快照：/vol1 每周三、六 05:00 各一次，保留 3 份。"""
    db = first_existing(
        ["/usr/local/apps/@appdata/trim.snapshots/db/snapshots.db"]
        + sorted(glob.glob("/vol*/@appdata/trim.snapshots/db/snapshots.db"))
    )
    if not db:
        return item("snapshots", "Btrfs 快照（周三/周六 05:00）", "fail",
                    "找不到快照库 snapshots.db", False)
    rows = db_rows(db, "select cast(generated_at as integer), name, status, storage_path"
                       " from storage_snapshots order by cast(generated_at as integer) desc")
    if rows is None:
        return item("snapshots", "Btrfs 快照（周三/周六 05:00）", "fail",
                    "快照库读不出来: %s" % db, False)
    plan = db_rows(db, "select frequency, week_days, daily_start_at, status"
                       " from storage_snapshot_plans limit 1")
    keep = db_rows(db, "select value from storage_snapshot_remain_strategies"
                       " where status='active' limit 1")
    keep_n = int(keep[0][0]) if keep and str(keep[0][0]).isdigit() else 3
    plan_ok = bool(plan) and str(plan[0][3]) == "active"
    plan_txt = ""
    if plan:
        freq, days, start_at = plan[0][0], plan[0][1], plan[0][2]
        wd = {"1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六", "7": "日"}
        days_txt = "/".join(
            "周" + wd.get(d.strip(), d.strip()) for d in str(days).split(",") if d.strip()
        )
        try:
            hh = int(start_at) // 3600
            plan_txt = "；计划 %s%s %02d:00%s" % (
                "每" if freq == "weekly" else freq,
                days_txt,
                hh,
                "" if plan_ok else "（已停用）")
        except Exception:  # noqa
            plan_txt = ""
    if not rows:
        return item("snapshots", "Btrfs 快照（周三/周六 05:00）", "fail",
                    "还没有任何快照记录" + plan_txt, False)
    latest = rows[0]
    h = age_hours(latest[0])
    detail = "%d 份（策略保留 %d），最新 %s（%s，%s）%s" % (
        len(rows), keep_n, latest[1], ago_text(h), latest[2], plan_txt)
    if str(latest[2]) != "success":
        return item("snapshots", "Btrfs 快照（周三/周六 05:00）", "fail",
                    detail + "；最近一次没成功", False)
    if h > 96:
        return item("snapshots", "Btrfs 快照（周三/周六 05:00）", "warn",
                    detail + "；超过 4 天，最近两次计划可能漏了", False)
    if len(rows) > keep_n:
        return item("snapshots", "Btrfs 快照（周三/周六 05:00）", "warn",
                    detail + "；份数超过保留策略", False)
    if not plan_ok:
        return item("snapshots", "Btrfs 快照（周三/周六 05:00）", "warn",
                    detail + "；快照计划不是启用状态", False)
    return item("snapshots", "Btrfs 快照（周三/周六 05:00）", "ok", detail, False)


def _next_sunday():
    now = datetime.now()
    days = (6 - now.weekday()) % 7
    if days == 0 and now.hour >= 2:
        days = 7
    return (now + timedelta(days=days)).replace(hour=2, minute=0, second=0, microsecond=0)


def c_dd_backup():
    """非官方兜底：每周日 02:00 dd 系统盘与 /vol4，外加 pg_dumpall。"""
    problems = []
    fatal = False
    if not os.path.exists(DD_SCRIPT):
        problems.append("脚本 %s 缺失" % DD_SCRIPT)
        fatal = True
    elif not os.access(DD_SCRIPT, os.X_OK):
        problems.append("脚本不可执行")
    rc, cron = sh("crontab -l 2>/dev/null | grep -v '^#' | grep backup_dd_all.sh")
    if rc != 0 or not cron.strip():
        problems.append("crontab 里没有这条任务，应补：%s" % DD_CRON_HINT)

    def latest(prefix):
        best = None
        for p in glob.glob(os.path.join(DD_DIR, prefix + "*")):
            if not os.path.isdir(p):
                continue
            m = re.search(r"(\d{8})_(\d{6})", os.path.basename(p))
            ts = None
            if m:
                try:
                    ts = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").timestamp()
                except Exception:  # noqa
                    ts = None
            if ts is None:
                ts = os.path.getmtime(p)
            if best is None or ts > best[1]:
                best = (p, ts)
        return best

    sysd = latest("fnOS_system_")
    v4d = latest("fnOS_vol4_")
    n_sys = len([p for p in glob.glob(os.path.join(DD_DIR, "fnOS_system_*")) if os.path.isdir(p)])
    n_v4 = len([p for p in glob.glob(os.path.join(DD_DIR, "fnOS_vol4_*")) if os.path.isdir(p)])
    pg = os.path.join(DD_DIR, "pg_dump", "latest.sql.gz")

    if not sysd:
        problems.append("还没有系统盘镜像")
        fatal = True
    else:
        h = age_hours(sysd[1])
        if h > 8 * 24:
            problems.append("系统盘镜像 %s 前，超过 8 天" % ("%.1f 天" % (h / 24)))
        if not os.path.isfile(os.path.join(sysd[0], "SHA256SUMS")):
            problems.append("%s 缺 SHA256SUMS" % os.path.basename(sysd[0]))
    if not v4d:
        problems.append("还没有 /vol4 镜像")
    elif not os.path.isfile(os.path.join(v4d[0], "SHA256SUMS")):
        problems.append("%s 缺 SHA256SUMS" % os.path.basename(v4d[0]))
    if not os.path.exists(pg):
        problems.append("pg_dump 没有 latest.sql.gz")

    parts = []
    if sysd:
        parts.append("系统盘 %s（%s）" % (os.path.basename(sysd[0]), ago_text(age_hours(sysd[1]))))
    if v4d:
        parts.append("/vol4 %s" % os.path.basename(v4d[0]))
    parts.append("现有系统盘 %d 份 / vol4 %d 份" % (n_sys, n_v4))
    if os.path.exists(pg):
        parts.append("pg_dump %s（%s）" % (
            datetime.fromtimestamp(os.path.getmtime(pg)).strftime("%m-%d"),
            ago_text(age_hours(os.path.getmtime(pg)))))
    parts.append("下次周日 02:00（%s）" % _next_sunday().strftime("%m-%d"))
    detail = "；".join(parts)

    if fatal:
        status = "fail"
    elif problems:
        status = "warn"
    else:
        status = "ok"
    if problems:
        detail += "；问题: " + "，".join(problems)
    return item("dd_backup", "dd 兜底备份（每周日 02:00）", status, detail, False)


def c_failed_units():
    rc, out = sh("systemctl --failed --no-legend --plain 2>/dev/null")
    units = []
    for line in out.splitlines():
        name = line.split()[0] if line.split() else ""
        if name:
            units.append(name)
    real, ignored = [], []
    for u in units:
        if any(u.startswith(k) for k in KNOWN_IGNORED_FAILED):
            ignored.append(u)
            continue
        en = sh("systemctl is-enabled %s 2>/dev/null" % u)[1].strip()
        if en in ("enabled", "enabled-runtime", "static", "alias"):
            real.append(u)
        else:
            ignored.append("%s(已禁用)" % u)
    status = "ok" if not real else "warn"
    detail = "失败单元: %s" % (", ".join(real) if real else "无")
    if ignored:
        detail += "（已忽略: %s）" % ", ".join(ignored)
    return item("failed_units", "systemd 失败单元", status, detail, False)


def c_disks():
    rc, out = sh("df -P %s 2>/dev/null" % " ".join(v[0] for v in VOLUMES))
    rows = {}
    for line in out.splitlines()[1:]:
        p = line.split()
        if len(p) < 6:
            continue
        try:
            rows[p[-1]] = (int(p[4].rstrip("%")), int(p[3]))
        except Exception:  # noqa
            continue
    parts, worst, worst_mnt = [], "ok", ""
    for mnt, role, wth, fth in VOLUMES:
        if mnt not in rows:
            parts.append("%s 未挂载" % mnt)
            worst, worst_mnt = "fail", mnt
            continue
        pct, avail = rows[mnt]
        parts.append("%s %s %d%%（剩 %.0fG）" % (mnt, role, pct, avail / 1024.0 / 1024.0))
        if pct >= fth:
            worst, worst_mnt = "fail", mnt
        elif pct >= wth and worst != "fail":
            worst, worst_mnt = "warn", mnt
    detail = "；".join(parts)
    if worst != "ok":
        detail += "；%s 超过阈值，注意清理" % worst_mnt
    return item("disks", "存储空间水位", worst, detail, False)


CHECKS = [
    c_kernel, c_coolercontrol, c_ipv6_service, c_container_ipv6, c_hostlink,
    c_dnsmasq, c_openclash, c_ssserver, c_lucky, c_container_ts,
    c_host_ts, c_official_backup, c_snapshots, c_dd_backup,
    c_failed_units, c_disks,
]


def item(cid, title, status, detail, fixable):
    return {"id": cid, "title": title, "status": status,
            "detail": detail, "fixable": bool(fixable)}


# ----------------------------------------------------------------------------
# 负载采集 / 应用中心探针（只读，不做自动处置）
# ----------------------------------------------------------------------------

# 盘符会随插拔/换盘漂移，负载页按挂载点反查物理盘，不写死 sda/sdb
DISKS_FALLBACK = ("sda", "sdb", "sdc", "sdd")
SKIP_IFACE = ("lo", "docker", "veth", "br-", "virbr", "macvlan", "tun", "dummy", "ifb")
_DISK_MAP = {"t": 0.0, "data": None}
_AC = {"fails": 0, "restarting": False}


def _top_dev(src):
    """由 dm/md/分区反查最底层物理盘（lsblk -s 的最后一层）。"""
    rc, out = sh("lsblk -s -r -no NAME %s 2>/dev/null" % src)
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    if not lines:
        return os.path.basename(src)
    last = lines[-1]
    for ch in ("└─", "├─", "─", "|"):
        last = last.replace(ch, "")
    return last.strip()


def disk_roles():
    """挂载点 → 物理盘 + 用途；缓存 5 分钟。同一块盘承载多个卷时合并用途。"""
    now = time.time()
    if _DISK_MAP["data"] and now - _DISK_MAP["t"] < 300:
        return _DISK_MAP["data"]
    order, roles = [], {}
    for mnt, role, _w, _f in VOLUMES:
        rc, src = sh("findmnt -no SOURCE %s 2>/dev/null" % mnt)
        src = src.strip()
        if not src:
            continue
        dev = _top_dev(src)
        if not dev:
            continue
        if dev not in roles:
            order.append(dev)
            roles[dev] = role
        elif role not in roles[dev]:
            roles[dev] += "/" + role
    out = [(d, roles[d]) for d in order]
    if not out:
        out = [(d, "") for d in DISKS_FALLBACK]
    _DISK_MAP.update({"t": now, "data": out})
    return out


def probe_unix(sock_path, http_path, timeout=AC_PROBE_SEC):
    t0 = time.time()
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(sock_path)
        req = "GET %s HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n" % http_path
        s.sendall(req.encode("ascii"))
        data = s.recv(256)
        s.close()
        ms = round((time.time() - t0) * 1000, 1)
        first = data.split(b"\r\n", 1)[0].decode("latin1", "replace")
        parts = first.split()
        code = parts[1] if len(parts) > 1 else ""
        return {"ok": True, "code": code, "ms": ms}
    except Exception as e:  # noqa
        return {"ok": False, "code": "", "ms": round((time.time() - t0) * 1000, 1),
                "error": str(e)}


def appcenter_state(update=False):
    pid = 0
    rc, out = sh("pgrep -o -f '/usr/trim/bin/trim_app_center' 2>/dev/null")
    if out.strip().isdigit():
        pid = int(out.strip())
    rss = threads = 0
    if pid:
        try:
            st = open("/proc/%d/status" % pid).read()
            m = re.search(r"VmRSS:\s*(\d+)", st)
            if m:
                rss = int(m.group(1)) // 1024
            m = re.search(r"Threads:\s*(\d+)", st)
            if m:
                threads = int(m.group(1))
        except Exception:  # noqa
            pass
    pr = probe_unix(APPCENTER_SOCK, "/app-center/v1/sysconfig")
    if update:
        if pr["ok"]:
            _AC["fails"] = 0
        else:
            _AC["fails"] += 1
    status = "ok" if pr["ok"] else ("timeout" if pid else "down")
    return {
        "pid": pid, "rss_mb": rss, "threads": threads, "probe": pr,
        "status": status, "consecutive_failures": _AC["fails"],
        "thresholds": {"rss_mb": AC_RSS_MB, "threads": AC_THREADS, "probe_sec": AC_PROBE_SEC},
        "restarting": _AC["restarting"],
    }


def _cpu_total():
    p = open("/proc/stat").readline().split()[1:]
    v = [int(x) for x in p]
    return {"user": v[0] + v[1], "system": v[2], "idle": v[3], "iowait": v[4],
            "irq": (v[5] + v[6]) if len(v) > 6 else 0,
            "steal": v[7] if len(v) > 7 else 0, "total": sum(v[:8])}


def _pid_cpu():
    d, ds = {}, []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            s = open("/proc/%s/stat" % pid, "rb").read().decode("latin1")
            rest = s[s.rfind(")") + 2:].split()
            name = open("/proc/%s/comm" % pid).read().strip()
            if rest[0] == "D":
                ds.append((int(pid), name))
            d[int(pid)] = (name, int(rest[11]) + int(rest[12]))
        except Exception:  # noqa
            pass
    return d, ds


def _pid_io():
    d = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            t = open("/proc/%s/io" % pid).read()
            rb = int(re.search(r"read_bytes:\s*(\d+)", t).group(1))
            wb = int(re.search(r"write_bytes:\s*(\d+)", t).group(1))
            d[int(pid)] = (open("/proc/%s/comm" % pid).read().strip(), rb, wb)
        except Exception:  # noqa
            pass
    return d


def _disk_stats():
    d = {}
    for line in open("/proc/diskstats"):
        p = line.split()
        if len(p) < 14 or not re.match(r"^(sd[a-z]+|nvme\d+n\d+|mmcblk\d+)$", p[2]):
            continue
        d[p[2]] = (int(p[5]), int(p[9]), int(p[12]))
    return d


def _net_stats():
    d = {}
    for line in open("/proc/net/dev"):
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        p = rest.split()
        d[iface.strip()] = (int(p[0]), int(p[8]))
    return d


def _psi():
    out = {}
    for k in ("cpu", "io", "memory"):
        try:
            v = {}
            for line in open("/proc/pressure/%s" % k):
                parts = line.split()
                if parts:
                    v[parts[0]] = {x.split("=")[0]: float(x.split("=")[1]) for x in parts[1:]}
            out[k] = v
        except Exception:  # noqa
            pass
    return out


def _mem():
    m = {}
    for line in open("/proc/meminfo"):
        k, v = line.split(":", 1)
        m[k] = int(v.split()[0])
    total = m.get("MemTotal", 0)
    avail = m.get("MemAvailable", 0)
    swap_total = m.get("SwapTotal", 0)
    swap_free = m.get("SwapFree", 0)
    return {
        "total_mb": total // 1024,
        "used_mb": (total - avail) // 1024,
        "available_mb": avail // 1024,
        "swap_total_mb": swap_total // 1024,
        "swap_used_mb": (swap_total - swap_free) // 1024,
        "committed_mb": m.get("Committed_AS", 0) // 1024,
        "dirty_mb": m.get("Dirty", 0) // 1024,
    }


_LOAD_CACHE = {"t": 0.0, "data": None}


def sample_system():
    now = time.time()
    if _LOAD_CACHE["data"] and now - _LOAD_CACHE["t"] < 2.0:
        return _LOAD_CACHE["data"]

    cores = os.cpu_count() or 1
    c1, (p1, _d1), io1, d1, n1 = _cpu_total(), _pid_cpu(), _pid_io(), _disk_stats(), _net_stats()
    t0 = time.time()
    time.sleep(1.2)
    dt = max(0.2, time.time() - t0)
    c2, (p2, ds2), io2, d2, n2 = _cpu_total(), _pid_cpu(), _pid_io(), _disk_stats(), _net_stats()

    tc = max(1, c2["total"] - c1["total"])
    cpu = {k: round((c2[k] - c1[k]) / tc * 100, 1)
           for k in ("user", "system", "idle", "iowait", "irq", "steal")}

    hz = os.sysconf("SC_CLK_TCK")
    top_cpu = []
    for pid, (name, t) in p2.items():
        if pid in p1:
            d = (t - p1[pid][1]) / hz / dt * 100
            if d > 0.5:
                top_cpu.append({"pid": pid, "name": name, "pcpu": round(d, 1)})
    top_cpu.sort(key=lambda x: -x["pcpu"])
    top_cpu = top_cpu[:6]

    top_io = []
    for pid, (name, rb, wb) in io2.items():
        if pid in io1:
            r = (rb - io1[pid][1]) / dt / 1024
            w = (wb - io1[pid][2]) / dt / 1024
            if r > 20 or w > 20:
                top_io.append({"pid": pid, "name": name,
                               "read_kbs": round(r, 1), "write_kbs": round(w, 1)})
    top_io.sort(key=lambda x: -(x["read_kbs"] + x["write_kbs"]))
    top_io = top_io[:6]

    disks = []
    for name, role in disk_roles():
        if name in d1 and name in d2:
            rd = (d2[name][0] - d1[name][0]) * 512 / dt / 1024
            wr = (d2[name][1] - d1[name][1]) * 512 / dt / 1024
            busy = (d2[name][2] - d1[name][2]) / (dt * 10)
            disks.append({"name": name, "role": role,
                          "read_kbs": round(max(0, rd), 1),
                          "write_kbs": round(max(0, wr), 1),
                          "busy": round(min(100, max(0, busy)), 1)})

    net = {}
    ifaces = [i for i in n2 if not i.startswith(SKIP_IFACE)]
    if "tailscale0" in n2:
        ifaces = [i for i in ifaces if i != "tailscale0"] + ["tailscale0"]
    for iface in ifaces[:4]:
        if iface in n1:
            net[iface] = {
                "rx_kbs": round((n2[iface][0] - n1[iface][0]) / dt / 1024, 1),
                "tx_kbs": round((n2[iface][1] - n1[iface][1]) / dt / 1024, 1),
            }

    data = {
        "time": datetime.now().strftime("%H:%M:%S"),
        "uptime": sh("uptime -p")[1].strip(),
        "cores": cores,
        "load": [float(x) for x in open("/proc/loadavg").read().split()[:3]],
        "cpu": cpu, "mem": _mem(), "psi": _psi(),
        "disks": disks, "top_cpu": top_cpu, "top_io": top_io,
        "dstate": [{"pid": p, "name": n} for p, n in ds2][:8],
        "net": net,
        "appcenter": appcenter_state(),
    }
    _LOAD_CACHE.update({"t": now, "data": data})
    return data


def _log_path():
    return os.path.join(VAR_DIR, "appcenter.log")


def log_event(event, payload="", note=""):
    try:
        os.makedirs(VAR_DIR, exist_ok=True)
        p = _log_path()
        if os.path.exists(p) and os.path.getsize(p) > 1024 * 1024:
            os.replace(p, p + ".1")
        line = json.dumps({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event": event, "note": note,
            "payload": payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
        }, ensure_ascii=False)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa
        pass


def tail_log(n=30):
    try:
        with open(_log_path(), encoding="utf-8") as f:
            lines = f.readlines()[-n:]
        return [json.loads(x) for x in lines if x.strip()]
    except Exception:  # noqa
        return []


def restart_appcenter():
    _AC["restarting"] = True
    try:
        rc, out = sh("systemctl restart %s" % APPCENTER_UNIT, timeout=120)
        log_event("manual_restart", out[-800:], "rc=%d" % rc)
        return {"ok": rc == 0, "rc": rc, "out": out[-1500:]}
    finally:
        _AC["restarting"] = False


def guard_loop():
    """每 30 秒采样一次应用中心；只记录，不处置。"""
    last_key = None
    while True:
        try:
            st = appcenter_state(update=True)
            key = (st["status"], st["rss_mb"] // 256, st["threads"] // 100)
            if key != last_key:
                log_event("sample", st, "appcenter state changed")
                last_key = key
        except Exception as e:  # noqa
            log_event("error", "", str(e))
        time.sleep(30)


def do_check():
    items = []
    for fn in CHECKS:
        try:
            items.append(fn())
        except Exception as e:  # noqa
            items.append({"id": fn.__name__, "title": fn.__name__,
                          "status": "fail", "detail": "检查异常: %s" % e, "fixable": False})
    ok = sum(1 for i in items if i["status"] == "ok")
    warn = sum(1 for i in items if i["status"] == "warn")
    fail = sum(1 for i in items if i["status"] == "fail")
    help_data = load_help()
    hitems = help_data.get("items", {}) or {}
    for it in items:
        it["help"] = hitems.get(it["id"], {})
    return {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "host": sh("hostname")[1].strip(),
        "kernel": uname_r(),
        "about": help_data.get("about", {}) or {},
        "summary": {"ok": ok, "warn": warn, "fail": fail, "total": len(items)},
        "items": items,
    }


# ----------------------------------------------------------------------------
# 自愈
# ----------------------------------------------------------------------------

REPAIRS = {
    "kernel": [
        "dkms install qnap8528/1.22 -k $(uname -r)",
        "modprobe qnap8528 force_id=0x8528 skip_hw_check=true",
        "docker restart coolercontrol",
    ],
    "coolercontrol": [
        "docker restart coolercontrol",
    ],
    "ipv6_service": ["systemctl restart iwrt-ip6"],
    "container_ipv6": ["systemctl restart iwrt-ip6"],
    "hostlink": [
        "sysctl -w net.ipv4.conf.macvlan-proxy.arp_ignore=1",
        "systemctl restart iwrt-shim",
    ],
    "dnsmasq": ["systemctl restart iwrt-dnsmasq"],
    "openclash": ["docker exec %s /etc/init.d/openclash restart" % CONTAINER],
    "ssserver": ["systemctl restart iwrt-ssserver2"],
    "lucky": ["systemctl restart iwrt-lucky"],
    "container_ts": [
        "docker exec %s /etc/init.d/tailscale enable" % CONTAINER,
        "docker exec %s /etc/init.d/tailscale start" % CONTAINER,
    ],
}

# 修复顺序（all 模式）
REPAIR_ORDER = ["kernel", "ipv6_service", "container_ipv6", "hostlink",
                "dnsmasq", "openclash", "ssserver", "lucky", "container_ts"]


def run_repairs(ids):
    steps = []
    for cid in ids:
        cmds = REPAIRS.get(cid)
        if not cmds:
            continue
        steps.append({"section": cid, "cmds": []})
        for c in cmds:
            rc, out = sh(c, timeout=300)
            steps[-1]["cmds"].append({"cmd": c, "rc": rc, "out": out[-1500:]})
    ok = all(sc["rc"] == 0 for s in steps for sc in s["cmds"])
    return {"ids": ids, "ok": ok, "steps": steps}


def do_repair(rid):
    if rid == "all":
        result = do_check()
        failing = [i["id"] for i in result["items"]
                   if i["fixable"] and i["status"] in ("fail", "warn")]
        order = [x for x in REPAIR_ORDER if x in failing]
        if not order:
            return {"ok": True, "ids": [], "message": "没有需要修复的项", "steps": []}
        return run_repairs(order)
    ids = [rid] if rid in REPAIRS else []
    if not ids:
        return {"ok": False, "message": "未知或不可修复的项: %s" % rid, "steps": []}
    return run_repairs(ids)


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------

UI_DIR = os.environ.get("NASCHECK_UI_DIR", "")


class Handler(BaseHTTPRequestHandler):
    server_version = "nascheck/1.4"

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/ping":
            return self._json({"ok": True, "msg": "pong"})
        if path == "/api/check":
            return self._json(do_check())
        if path == "/api/load":
            return self._json(sample_system())
        if path == "/api/appcenter":
            return self._json(appcenter_state())
        if path == "/api/guardlog":
            return self._json({"items": tail_log(40)})
        # 静态
        return self._static(path)

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa
            data = {}
        if path == "/api/repair":
            rid = data.get("id", "all")
            return self._json(do_repair(rid))
        if path == "/api/appcenter/restart":
            return self._json(restart_appcenter())
        return self._json({"ok": False, "message": "not found"}, 404)

    def _static(self, path):
        if not UI_DIR:
            return self._json({"ok": False, "message": "static disabled"}, 404)
        rel = path.lstrip("/")
        if rel == "":
            rel = "index.html"
        target = os.path.normpath(os.path.join(UI_DIR, rel))
        if not target.startswith(UI_DIR) or not os.path.isfile(target):
            return self._json({"ok": False, "message": "not found"}, 404)
        ext = target.rsplit(".", 1)[-1].lower()
        mime = {"html": "text/html; charset=utf-8", "css": "text/css; charset=utf-8",
                "js": "application/javascript; charset=utf-8", "json": "application/json",
                "png": "image/png", "jpg": "image/jpeg", "svg": "image/svg+xml",
                "ico": "image/x-icon"}.get(ext, "application/octet-stream")
        with open(target, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    global APP_DIR, UI_DIR, VAR_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=58088)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--app-dir", default=APP_DIR)
    ap.add_argument("--ui-dir", default="")
    ap.add_argument("--site", type=Path, default=Path(__file__).resolve().parents[2] / "nascheck.local.json")
    args = ap.parse_args()
    try:
        configure(args.site)
    except (ValueError, OSError):
        ap.error("未加载有效的本机配置，已停止启动。请核对 --site。")

    APP_DIR = args.app_dir
    UI_DIR = args.ui_dir or os.path.join(APP_DIR, "ui")
    VAR_DIR = APP_DIR.replace("@appcenter", "@appdata")
    os.environ["NASCHECK_APP_DIR"] = APP_DIR
    os.environ["NASCHECK_UI_DIR"] = UI_DIR

    try:
        os.makedirs(VAR_DIR, exist_ok=True)
    except Exception:  # noqa
        pass
    threading.Thread(target=guard_loop, daemon=True).start()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    sys.stderr.write("nascheck backend on %s:%d, ui=%s\n" % (args.host, args.port, UI_DIR))
    sys.stderr.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
