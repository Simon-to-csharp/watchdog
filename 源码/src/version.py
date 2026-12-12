# -*- coding: utf-8 -*-
# 管什么：版本号唯一来源（app.py / server.py / ui_app.py / build.py 都从这里取，杜绝三处写死不一致）。
# 不管什么：不读文件、不联网；打包期 build.py 会与 VERSION.txt 交叉校验。
"""本版版本号。改版本只改这里 + VERSION.txt。"""

from __future__ import annotations

VERSION = "2.1.21"
