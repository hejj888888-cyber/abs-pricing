"""发布平台默认以 `python main.py` 启动；这里转发到实际的 server.py。

server.main() 读取 PORT 环境变量并绑定 0.0.0.0，与发布沙箱要求一致。
本地开发仍用 `python web/server.py --port 8765`，不依赖本文件。
"""

from server import main

if __name__ == "__main__":
    main()
