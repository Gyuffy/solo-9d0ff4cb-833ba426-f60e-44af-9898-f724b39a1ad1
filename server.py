#!/usr/bin/env python3
"""补绣台根目录入口：``python3 server.py [--host H] [--port P]``。

Docker Compose 与 ``run.sh`` 使用 ``python -m app.server`` 启动；
本文件为直接运行提供等价入口（Python 会把脚本所在目录加入 sys.path，
因此在任意当前目录下执行 ``python /workspace/server.py`` 都可导入 app 包）。
"""

from app.server import main

if __name__ == "__main__":
    raise SystemExit(main())
