# 手机 YouTube 的 DNS 打通说明（split DNS + 本机 DoH 转发器）

## 原理（为什么需要这一步）

手机把本机设为 Tailscale 出口节点后，路由层流量已经能被虚拟网卡（ProxyTun）
捕获并送进 Clash。但 **DNS 默认不走这条路**：Tailscale 的规则是「设备使用
出口节点时，所有域名都用出口节点的解析器」——也就是本机的运营商 DNS，它对
youtube.com 等返回的是被污染的假 IP，于是网页打不开。

解决办法（两层，本机系统 DNS 完全不动）：

1. **本机 DoH 转发器** `dns_forwarder.py`：开启「网络代理」时由提权脚本拉起，
   监听 `127.0.0.1:53` 和本机 Tailscale IP（`tailscale ip -4`，当前
   `100.95.223.59`）的 UDP/TCP 53。所有查询经 DoH（dns.google → cloudflare）
   **走 Clash 链路**解析，答案干净，带 TTL 缓存。关闭时由清理脚本/看护进程杀掉。
2. **tailnet 受限解析器（split DNS）**：告诉手机「这几个域名的查询发给
   100.95.223.59，并且开着出口节点时也要用」（Use with exit node）。

## 自动方式（推荐）：在 config.json 里填 API token

管理台 https://login.tailscale.com/admin/settings/keys → Generate API access
token（90 天，权限默认同账号）。把 token 填进程序目录 `config.json`：

```json
"tailscale_api_token": "tskey-api-xxxxx"
```

之后「网络代理」开启时会自动写入 split DNS（保留你已有的其它 DNS 配置），
关闭时自动只摘掉它自己加的那几条。

## 手动方式（一次性，无 token 时）

1. 打开 https://login.tailscale.com/admin/dns → **Nameservers**。
2. **Add nameserver** → **Custom** → 填 `100.95.223.59`（用 `tailscale ip -4`
   的实际输出）→ Save。
3. 在刚加的条目上点 **⋯ 菜单** → **Restrict to domains**（Split DNS），填入：

   ```
   youtube.com
   youtu.be
   googlevideo.com
   ytimg.com
   ggpht.com
   googleusercontent.com
   gstatic.com
   googleapis.com
   gvt1.com
   gvt2.com
   google.com
   ```

   （可用 config.json 的 `"proxy_dns_domains": [...]` 覆盖这份清单；填到
   管理台的清单要与之一致。）
4. 同一条目的 **⋯ 菜单 → Edit nameserver** → 打开 **Use with exit node** →
   Save。不开这个的话，手机用出口节点时该解析器不生效（Tailscale 默认行为）。

### 关闭「网络代理」后（仅手动方式需要）

手动加的规则不会自动摘除：关闭后转发器已停，手机的 YouTube 域名解析会超时。
到管理台把该 nameserver 的 Restrict to domains 清掉（或整条删掉）即可；
其余上网不受影响。有 token 的自动方式没这个问题。

## 验证

- 本机：`nslookup www.youtube.com 127.0.0.1`（开启时）应返回 Google 真实 IP
  （142.25x.x.x / 172.2xx.x.x 段），而不是 174.132.x.x / 157.240.x.x 等假 IP。
- 手机（连上出口节点后）：浏览器打开 youtube.com；或用网络工具查
  youtube.com 应拿到真实 IP。
- 转发器状态：`dns_forwarder_status.json`（查询数/缓存/失败计数），
  日志在 `dns_forwarder.log`。

## 安全边界（重要，曾经两次弄挂整机）

任何脚本都**不允许**修改本机的适配器 DNS、Dnscache 的 DoH 配置（EnableAutoDoh）
或其它系统解析器设置。所有 DNS 相关改动只发生在：转发器进程自身 +
tailnet 侧的 split DNS 规则。本机自己的解析始终走路由器 DHCP 下发的 DNS。
