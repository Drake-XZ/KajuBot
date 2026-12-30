"""各平台怎么接：B站、抖音、QQ 的客户端和规矩（不碰 AstrBot）。佳树本人在 kaju_core，AstrBot 外壳在 plugins。

- bili/：B站；douyin/：抖音；shared/：B站和抖音共用的（自己刷视频、私信的规矩）；qq/：QQ 上的动作。
- 和 kaju_core 一起部署到 AstrBot 旁边（core\\data\\kaju_lib），venv 的 kaju_core.pth 指过去。
- 插件热重载时调 kaju_platforms.fresh("bili", ...)：重新部署过的那块就重新读（没改过什么都不做）。本文件改了要重启 AstrBot。
"""

from kaju_core import refresh_parts


def fresh(*parts: str) -> list[str]:
    return refresh_parts(__name__, *parts)
