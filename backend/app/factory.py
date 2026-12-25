"""热重载入口（开发用，固定使用 dev 配置）。"""

from .config import set_profile

set_profile("dev")

from .main import create_app  # noqa: E402

app = create_app()
