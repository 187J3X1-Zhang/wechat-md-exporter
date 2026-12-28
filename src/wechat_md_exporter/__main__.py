"""支持 `python -m wechat_md_exporter` 直接运行。"""

import sys
from .cli import main

if __name__ == "__main__":
    sys.exit(main())
