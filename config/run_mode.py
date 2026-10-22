"""
每晚作業的模式：測試（主辦方測試帳戶）或正式，由 main.py、settle.py 的必填參數 --mode 決定。

不做什麼：不決定各模式的路徑與參數（在 config/settings.py 依 TEST_MODE 帶出）。
上游：main.py、settle.py 的 `if __name__ == "__main__"`，要在 import settings 之前呼叫。
下游：設定環境變數 TEST_MODE，settings 讀它切換整組目錄、開賽日（ADR-0008）。
"""

import argparse
import os
import sys

MODE_TEST = "test"
MODE_FORMAL = "formal"
MODES = (MODE_TEST, MODE_FORMAL)


def add_mode_argument(parser: argparse.ArgumentParser) -> None:
    """main.py、settle.py 共用的 --mode 參數；必填，指令本身就看得出是測試還是正式。"""

    parser.add_argument(
        "--mode",
        required=True,
        choices=MODES,
        help="test＝主辦方測試帳戶（寫到 data/test、logs/test、reports/test）；formal＝正式比賽",
    )


def apply_mode_from_argv(argv: list[str] | None = None) -> str:
    """從命令列讀 --mode，設好 TEST_MODE。

    .env 或外部環境的 TEST_MODE 一律被覆蓋，模式只看指令。沒帶 --mode 時由
    argparse 報錯結束；settings 已經被 import 過就拋錯，因為那時路徑已經定了。

    Args:
        argv: 命令列參數（不含程式名），預設讀 sys.argv。

    Returns:
        MODE_TEST 或 MODE_FORMAL。
    """

    if "config.settings" in sys.modules:
        raise RuntimeError("apply_mode_from_argv() 必須在 import config.settings 之前呼叫")
    parser = argparse.ArgumentParser(add_help=False)
    add_mode_argument(parser)
    known, _ = parser.parse_known_args(sys.argv[1:] if argv is None else argv)
    os.environ["TEST_MODE"] = "true" if known.mode == MODE_TEST else "false"
    return known.mode
