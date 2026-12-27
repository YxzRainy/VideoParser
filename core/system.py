# -*- coding: utf-8 -*-
"""系统交互：调用系统自带的「选择文件夹」对话框。"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


def _clean(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    # osascript 返回的目录路径带尾斜杠
    if len(text) > 1:
        text = text.rstrip("/")
    return text


def pick_folder(prompt: str = "选择下载目录") -> str | None:
    """弹出系统文件夹选择框，返回绝对路径；用户取消返回 None。"""
    if sys.platform == "darwin":
        script = f'POSIX path of (choose folder with prompt "{prompt}")'
        try:
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=600,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("选择窗口超时") from exc
        if result.returncode != 0:
            # osascript 在用户点「取消」时返回非 0，不算错误
            return None
        return _clean(result.stdout) or None

    if sys.platform.startswith("win"):
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            f"$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
            f"$d.Description = '{prompt}';"
            "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.SelectedPath }"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True, text=True, timeout=600,
        )
        return _clean(result.stdout) or None

    # Linux：优先 zenity，其次 kdialog
    home = str(Path.home())
    if shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", "--directory", f"--title={prompt}"]
    elif shutil.which("kdialog"):
        cmd = ["kdialog", "--getexistingdirectory", home]
    else:
        raise RuntimeError("系统里没有 zenity / kdialog，请手动输入路径")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("选择窗口超时") from exc
    if result.returncode != 0:
        return None
    return _clean(result.stdout) or None
