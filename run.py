"""PyInstaller 可执行文件统一启动入口。"""

import os
import sys

# 开发环境下未 pip install 时自动补充 src 路径
_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from wechat_md_exporter.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
