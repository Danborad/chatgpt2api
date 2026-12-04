from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any


def get_app_base_dir(anchor_file: str | Path) -> Path:
    """返回运行时基准目录：PyInstaller 打包后定位到 EXE 所在目录而非 _internal。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(anchor_file).resolve().parent


def format_card_line(item: dict[str, Any], include_token: bool = True) -> str:
    """格式化卡密行，支持控制是否附带第 4 段 access_token。"""
    parts = [
        str(item.get("email") or "").strip(),
        str(item.get("password") or "").strip(),
        str(item.get("two_factor_secret") or "").strip(),
    ]
    if include_token:
        token = str(item.get("access_token") or "").strip()
        if token:
            parts.append(token)
    return "----".join(parts)


def append_success_account(
    file_path: Path,
    item: dict[str, Any],
    server_name: str = "",
    note: str = "",
) -> None:
    """将登录成功的账号、密码与 2FA 密钥追加保存到本地记录文件。"""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    meta_parts = [f"[{ts}]"]
    if server_name:
        meta_parts.append(f"目标: {server_name}")
    if note:
        meta_parts.append(note)
    card_line = format_card_line(item, include_token=False)
    with open(file_path, "a", encoding="utf-8") as f:
        f.write(f"# {' | '.join(meta_parts)}\n{card_line}\n")
