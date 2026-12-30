# KajuBot 部署与维护

[返回项目首页和架构图](../README.md)

以下步骤适用于**已有的 Windows 版 AstrBot v4 实例**。所有 PowerShell 命令都从仓库根目录执行。部署工具会复制代码，账号登录、模型配置和角色数据需要自行准备。

## 1. 选定实例

先用 SnowLuma（OneBot v11）连接 AstrBot 的 `aiocqhttp` 适配器，确认 QQ 可以收发消息，再配置 AstrBot 的主模型。

在同一个 PowerShell 窗口里指定实例根目录。这个目录下应当能看到 `core\data` 和 `venv`。

```powershell
$env:ASTRBOT_INSTANCE_DIR = Read-Host '请输入 AstrBot 实例的绝对路径'
$py = Join-Path $env:ASTRBOT_INSTANCE_DIR 'venv\Scripts\python.exe'
& $py --version
```

也可以在 `kaju_data/accounts/panel.json` 中设置 `astrbot_instance_dir`。有多个实例时，建议显式指定目标，避免[自动发现](kaju_core/env.py)选中其他实例。

## 2. 准备本地配置

| 位置 | 用途 |
| --- | --- |
| `kaju_data/self/` | 角色、记忆、日记和表情包。主人的身份登记在 [`people/people.json`](kaju_core/people.py) |
| `kaju_data/accounts/` | 模型配置、密钥和平台登录信息。只在本机保存 |
| `kaju_data/cache/` | 下载文件、媒体处理缓存等。清理前用 `clean-cache --dry` 预览 |

**回复模型**　[回复器](kaju_core/voice/replyer.py)只使用兼容 OpenAI 接口的服务。以下模型配置都在 `kaju_data/accounts/` 下。

- 如果 `model_router.json` 中的 `tasks.replyer.models` 非空，按[任务路由](kaju_core/senses/omni.py)选择候选模型。
- 否则，在 `text_models.json` 的 `keys` 数组中按 [`rewrite.replyer_models`](plugins/kaju_style/_conf_schema.json) 匹配名称前缀。每项填写 `name`、`base_url`、`api_key` 和 `model`。
- 核对、选表情等任务的[模型槽位](kaju_core/slots.py)在 `model_slots.json` 中配置。

**本地检索**　默认连接 `127.0.0.1:7997` 的 Infinity，使用 `BAAI/bge-m3` 生成向量，使用 `BAAI/bge-reranker-v2-m3` 重排候选。仓库里的[启动脚本](../local_embed/runtime-launch.cmd)要求 CUDA 和已安装 Infinity 的 `local_embed/venv`。如需改用 Ollama，可给机器人进程设置 `KAJU_EMBED_BACKEND=ollama`，此时不提供上述重排服务。

**可选依赖**　多媒体依赖见 [requirements.txt](plugins/kaju_basics/requirements.txt)。[收藏表情](plugins/meme_saver/)需要第三方 `meme_manager`。内置长期记忆可独立工作，检测到旧版 Memorix 在运行时，[`kaju` 插件](plugins/kaju/main.py)会跳过自动注入，避免重复。

## 3. 备份并部署

先把运行目录里手动改过的代码保存到别处。`deploy` 会替换 `core/data/kaju_lib/` 下的三个库和 `core/data/plugins/` 下对应的自有插件目录。默认备份包含角色数据、AstrBot 数据库和相关插件配置，**不含运行目录里的源码**。

```powershell
& $py -I bot_setup\tools\botctl.py backup-self
if ($LASTEXITCODE -ne 0) { throw '备份失败，已停止部署' }
& $py -I bot_setup\tools\botctl.py deploy
```

备份写入 `_backup/`。如需一起保存登录信息和密钥，给 `backup-self` 加上 `--accounts`。请妥善保管备份。

准备好本地 Infinity 环境后，运行以下命令启动并检查服务。随后启动或重启 AstrBot，在插件页确认 `kaju`、`kaju_basics` 和 `kaju_style` 已加载。

```powershell
& $py -I bot_setup\tools\botctl.py embed start
& $py -I bot_setup\tools\botctl.py embed status
```

## 日常维护

热重载需要登录 AstrBot Dashboard。**切换实例目录不会自动切换 Dashboard**。使用 `--reload` 前，确认 `ASTRBOT_URL` 和 `ASTRBOT_DASHBOARD_PASSWORD` 对应目标实例。也可以在 `panel.json` 中配置 `dashboard_url` 和 `dashboard_password`。

| 目的 | 操作 |
| --- | --- |
| 更新三个共享库 | `& $py -I bot_setup\tools\botctl.py deploy kaju_core --reload` |
| 更新单个插件 | `& $py -I bot_setup\tools\botctl.py deploy kaju_style --reload` |
| 预览缓存清理范围 | `& $py -I bot_setup\tools\botctl.py clean-cache --dry` |
| 在本机查看记忆星海 | `& $py -I bot_setup\tools\memsea.py build --open` |

只指定 `kaju_core` 会更新共享库，不会复制插件源码。加上 `--reload` 会尝试重载受影响的插件。若工具提示需要重启，请重启 AstrBot。

[佳树控制台](佳树控制台.vbs)可以管理启停、群聊插话和表情包。启动器和[面板脚本](bot-panel.ps1)里有按 `D:\JiashuBot` 编写的本机路径，换目录后需先调整。计划任务目录提供的是[模板](scheduled-tasks/)。

## 离线检查

用实例的 Python 运行下列测试（建议 Python 3.12）。这些测试使用临时数据，无需启动机器人。

```powershell
& $py -I -B -X utf8 bot_setup\tests\test_p0_safety.py
& $py -I -B -X utf8 bot_setup\tests\test_p2_memory.py
& $py -I -B -X utf8 bot_setup\tests\test_p3_voice_and_bridge.py
```

另跑 [test_plugins.py](tests/test_plugins.py) 时，使用 `--in-process` 可避免脚本尝试启动本地 Ollama。

## 从哪里读代码

| 想了解的部分 | 入口 |
| --- | --- |
| 消息处理和群聊插话 | [基础事件](plugins/kaju_basics/) · [群聊判断](plugins/smart_chime_in/) · [回复钩子](plugins/kaju_style/) |
| 记忆与人物 | [记忆写入和注入](plugins/kaju/) · [事实提取](kaju_core/mem/extractor.py) · [混合检索](kaju_core/mem/search.py) · [工作记忆](kaju_core/memory/) |
| 回复生成 | [规划与核对](kaju_core/voice/mind.py) · [上下文去重](kaju_core/voice/continuation.py) · [表情选择](kaju_core/voice/meme.py) |
| 框架和平台 | [宿主接口](kaju_core/body.py) · [AstrBot 适配](kaju_astr/) · [QQ、B 站与抖音](kaju_platforms/) |
| 部署与备份 | [命令入口](tools/botctl.py) · [数据与代码管理](tools/kajudata.py) |
