# KajuBot · 温水佳树

佳树是一个基于 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 的 QQ 聊天机器人，原型是《败犬女主太多了！》里的温水佳树。她能在私聊里接着上次的话题聊，也会在群里看时机搭话。对话、心情和她对每个人的印象都会影响下一次回复。

[部署与维护](bot_setup/README.md) · [插件源码](bot_setup/plugins/) · [离线测试](bot_setup/tests/) · [架构决策](bot_setup/docs/adr/)

## 佳树怎样回复一条 QQ 消息

图中绿色是回复流程，橙色是群聊插话，蓝色是记忆和模型服务。[查看大图](bot_setup/docs/assets/kajubot-architecture.svg)

![QQ 经 SnowLuma 接入 AstrBot。群聊插件判断是否插话，记忆插件补充相关往事，回复经生成、去重和核对后交回 AstrBot 发送。](bot_setup/docs/assets/kajubot-architecture.svg)

- **什么时候接话**　[群聊插件](bot_setup/plugins/smart_chime_in/)会考虑最近谁在跟她说话、上次发言的时间和插话概率。等待时话题有了新进展，她可以放弃这次插话。
- **想起哪些事**　[记忆模块](bot_setup/kaju_core/mem/)先按平台、会话和可见范围筛选，再结合关键词和向量查找相关记录。排序时也会考虑重要性和记忆随时间的衰减。简短追问可以借用上一轮的话题。
- **怎么回**　主模型先规划内容，[回复器](bot_setup/kaju_core/voice/replyer.py)再用佳树的口吻写出来。发送前会对照双方最近说过的话，在本地删去重复片段。整条都在复述时，最多再写一次。主动配表情包还有频率和冷却限制。

## 还能做什么

| 功能 | 说明 |
| --- | --- |
| [看和听](bot_setup/kaju_core/senses/) | 识别图片和动图，从视频中选帧，听语音和音乐，读文件 |
| [心情](bot_setup/kaju_core/heart/)与[日常](bot_setup/kaju_core/life/) | 记录关系和喜好的变化，安排日程，写日记 |
| [学习](bot_setup/kaju_core/learn/) | 从聊天、阅读和视频中整理知识，定期复盘 |
| [平台接入](bot_setup/kaju_platforms/) | 解析 B 站、抖音链接。配置相应账号和权限后，还能收发私信、浏览 B 站和[发布 QQ 空间说说](bot_setup/plugins/qzone_post/) |
| [管理工具](bot_setup/README.md#日常维护) | 在 Windows 控制台调节插话频率、管理表情包，用「记忆星海」浏览记忆 |

## 运行前

这套代码用于已有的 Windows 环境。先准备 AstrBot v4、QQ、SnowLuma（OneBot v11）和模型服务，再按[部署指南](bot_setup/README.md)备份数据、安装插件。记忆检索默认使用本地 [Infinity](local_embed/runtime.ps1) 做向量计算和重排。

仓库不含账号凭据、聊天记录、角色记忆、原作文本、第三方程序或模型权重。请把私人数据和备份留在本机。

## 许可

这是个人兴趣项目，与原作及其版权方无关。项目暂未指定开源许可证，作者保留所有权利。
