"""PyInstaller 用のエントリーポイント（wtm.spec から参照）。

パッケージ内の cli.py を直接スクリプトとして渡すと相対 import が壊れるため、
パッケージとして import してから main() を呼ぶ。
"""

from wt.cli import main

if __name__ == "__main__":
    main()
