# nascheck · 飞牛自检助手

在 fnOS 桌面查看 NAS 的散热、网络、存储、备份和应用中心状态。点开异常项，先看它在检查什么，再决定是否需要处理。

**1.4.1**　·　QNAP 453Bmini / x86　·　Python 3　·　飞牛第三方应用

| 检查面 | 关注点 |
| --- | --- |
| 散热与负载 | 风扇驱动、CoolerControl、资源占用 |
| 网络 | 宿主与容器互通、DNS、路由与 Tailscale |
| 数据保护 | 卷水位、备份任务、快照与镜像备份 |
| 应用中心 | 服务状态、响应与资源异常 |

## 先读，再装

> 这是针对特定机型和四卷布局编写的工具。后端以 **root** 运行，修复操作会改变系统状态。示例 IP、应用名、路径和服务策略必须按本机核对。其他硬件不要直接执行一键修复。

1. 打开[检查与修复逻辑](app/server/nascheck_server.py)，核对卷、备份位置、网卡和容器名。先逐项审查 `CHECKS` 与 `REPAIRS`。
2. 对照[权限声明](config/privilege)、[生命周期脚本](cmd/main)和[帮助文本](app/knowledge/help.json)。保留本机可用的备份和旧安装包。
3. 在有 `fnpack` 的隔离构建目录中执行 `chmod +x cmd/* app/ui/index.cgi`，再执行 `fnpack build -d .`。首次使用先只看检查结果。

[应用清单](manifest) · [界面源码](app/ui/) · [自检说明](app/knowledge/help.json)

此仓库只提供源码与图标，不含机器巡检结果、安装包和运行日志。

## 站点参数

复制 [配置模板](nascheck.example.json) 为本机的 nascheck.local.json。填写两端内网 IPv4、绝对备份卷路径和镜像目录名。此文件只保存参数，不允许提供命令。源码直接启动时从仓库根读取，也可用 --site 指定。

飞牛版启动前将已核对的配置放在应用持久目录 TRIM_PKGVAR 下，限制写权限。构建时使用干净克隆，不打包真实配置。新版本缺少有效配置会在守护线程启动前退出，升级旧安装前务必先备份并准备配置。帮助文字使用通用说明，manifest 维护链接指向代码仓库。

使用 python -B -m unittest discover -s tests 验证配置，不会启动服务或执行自愈。
