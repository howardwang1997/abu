# abu

给只会说湖南话的奶奶 Abu 用 Fun-ASR 1.5 做的语音识别测试服务。
V1 只验证 ASR 效果,不做 AI 助手。

## 架构

两条 ASR 通道,前端可按需挑:

| 端点 | 模型 | 适用 | 延迟 |
|---|---|---|---|
| `POST /api/transcribe` | `fun-asr`(文件识别) | 一次性的"按住说话"完整识别 | 单次 5-8s |
| `WS /ws/asr` | `fun-asr-realtime`(流式) | 边说边出字 / 长会话 / 灵活客户端 | 部分结果 <1s |

文件识别那条:浏览器按住说话 → HTTPS(Caddy) → FastAPI → DashScope 拉文件 → 返回文字。DashScope 需要从公网拉音频文件,后端用本机一个带 uuid 的临时静态路由暴露,识别完立刻删。

流式那条:客户端 → WS → FastAPI → DashScope SDK Realtime → 增量结果回推。详见下方"流式接口协议"。

## 本地开发

DashScope 拉不到 `localhost`,所以本地只能跑通"前端录音 → 后端收到文件"这部分,实际识别要部署到公网或用 frp/ngrok 临时暴露。

```bash
conda create -n abu python=3.11 -y
conda run -n abu pip install -e ./server

cp server/.env.example server/.env
# 填好 DASHSCOPE_API_KEY,本地调试 PUBLIC_BASE_URL 可设置成 ngrok 临时 URL

cd server && conda run -n abu --live-stream uvicorn main:app --reload --port 8000
# localhost 浏览器允许非 HTTPS 用麦克风,直接访问 http://localhost:8000
```

## 服务器部署(阿里云轻量应用服务器)

前提:Ubuntu/Debian 系统;阿里云控制台"防火墙规则"已开放 80 和 443。

**一键部署:**

```bash
# 1. 把仓库放到 /opt/abu(任选其一)
#    a) 本地:在 Mac 上 scp -r /Users/howardwang/Desktop/playground/abu root@<IP>:/opt/abu
#    b) 服务器:git clone <你的 repo> /opt/abu

# 2. 服务器上执行(替换成你真实的 IP 和 API key)
sudo bash /opt/abu/deploy/install.sh 47.100.200.30 sk-xxxxxxxxxxxxxxxxx

# 完成后访问 https://47-100-200-30.sslip.io
```

`install.sh` 会自动:
- 装 caddy / ffmpeg / Miniconda
- 创建 conda 环境 `abu`,装 server 依赖
- 写好 `/etc/abu.env`
- 配置 Caddy(用 `<ip>.sslip.io` 自动申请 Let's Encrypt 证书)
- 配置 systemd 自启动
- 起 `caddy` 和 `abu` 两个服务

**查看日志:**

```bash
journalctl -u abu -f      # 看应用日志(每次识别请求都会 print)
journalctl -u caddy -f    # 看反代/证书签发
```

发链接给妈妈:`https://<ip-with-dashes>.sslip.io`,iPhone 用 Safari,Android 用 Chrome,首次问麦克风权限选"允许"。

## 怎么收集 Abu 的测试数据

让妈妈让 Abu 录 10-20 句日常湖南话,妈妈把"实际想说的话 + 屏幕显示的识别文字"记下来发给我。
重点关注:数字/时间、家人名字、地名、生活高频动词("吃饭""睡觉""煮饭")的识别准确率。

## 流式接口协议(`WS /ws/asr`)

预留给后续灵活调用 — 现有前端只用 `POST /api/transcribe`,以后做长对话 / 多端接入时切到这里。

**客户端 → 服务器**

| 帧类型 | 内容 | 说明 |
|---|---|---|
| 文本 JSON(可选,首帧) | `{"format":"pcm","sample_rate":16000}` | 不发就用默认值 |
| 二进制 | 音频数据 | 推荐 100ms/帧,1-16KB |
| 文本 JSON | `{"action":"stop"}` | 结束(也可以直接关 ws) |

支持的 `format`: `pcm/wav/mp3/opus/aac/amr/speex`。
要 8kHz 模型把 model 改成 `fun-asr-flash-8k-realtime` 即可(改 `main.py`)。

**服务器 → 客户端**(都是文本 JSON)

| event | 字段 | 含义 |
|---|---|---|
| `started` | — | 已经连上 DashScope,可以开始发音频 |
| `partial` | `text` | 一句话还没说完时的中间结果 |
| `final` | `text` | 一句话识别完毕 |
| `complete` | — | 整个会话结束 |
| `error` | `message` | 出错(详细见消息) |

**Python demo**(快速验证接口)

```bash
# 准备一段 16kHz 单声道 16-bit PCM wav
say -v Tingting -o /tmp/say.aiff "测试一下"
afconvert -f WAVE -d LEI16@16000 -c 1 /tmp/say.aiff /tmp/test.wav

# 调本地接口
conda run -n abu python server/ws_demo.py /tmp/test.wav
# 调线上接口
conda run -n abu python server/ws_demo.py /tmp/test.wav wss://your-host/ws/asr
```

## 计费

- `fun-asr`(文件识别)¥0.00022/秒 ≈ ¥0.79/小时音频
- `fun-asr-realtime`(流式)价格类似量级,以 DashScope 控制台实时计费为准

验证阶段都可以忽略。
