#!/usr/bin/env python3
"""
从本机运行中的迅雷客户端进程内存里提取 refresh_token。
只读本机进程内存，不联网、不修改任何东西。

用法：
    python xunlei_token_extract.py            # 列出所有候选并标注格式
    python xunlei_token_extract.py --json     # 输出 JSON（含 user_id/client_id/device_id）

注意：refresh_token 是轮换式的（刷新一次旧 token 即作废）。
挖到后立即配置到脚本并使用；不要在多个地方反复测试同一个 token。
"""
import argparse
import ctypes
import json
import re
import sys
from ctypes import wintypes

IS_WIN = sys.platform == "win32"

# 输出结构里的固定字段（pan-relay 已验证的 Android 移动端常量）
ANDROID_CLIENT_ID = "Xp6vsxz_7IYVw2BB"
ANDROID_DEVICE_ID = "c24ecadc44c643637d127fb847dbe36d"
USER_ID = "745398246"


class _PE(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_char * 260),
    ]


class _MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wintypes.DWORD), ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD), ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD),
    ]


def thunder_pids():
    k = ctypes.windll.kernel32
    snap = k.CreateToolhelp32Snapshot(0x2, 0)
    e = _PE(); e.dwSize = ctypes.sizeof(e)
    pids = []
    if k.Process32First(snap, ctypes.byref(e)):
        while True:
            if e.szExeFile.lower() == b"thunder.exe":
                pids.append(e.th32ProcessID)
            if not k.Process32Next(snap, ctypes.byref(e)):
                break
    k.CloseHandle(snap)
    return pids


def scan_tokens():
    k = ctypes.windll.kernel32
    pat = re.compile(rb"a1\.[A-Za-z0-9_\-]{35,}")
    cands = {}
    for pid in thunder_pids():
        h = k.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFO | VM_READ
        if not h:
            continue
        addr = 0
        while addr < 0x7fffffffffff:
            mbi = _MBI()
            if not k.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            sz = mbi.RegionSize
            if mbi.State == 0x1000 and 0 < sz and mbi.Protect not in (0x01, 0x10):
                chunk = min(sz, 64 * 1024 * 1024)
                buf = ctypes.create_string_buffer(chunk)
                got = ctypes.c_size_t()
                if k.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, chunk, ctypes.byref(got)) and got.value > 0:
                    for m in pat.finditer(buf.raw[:got.value]):
                        t = m.group().decode("ascii", "ignore")
                        cands[t] = cands.get(t, 0) + 1
            addr += sz
        k.CloseHandle(h)
    return cands


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    if not IS_WIN:
        print("仅支持 Windows（迅雷客户端进程内存扫描）", file=sys.stderr)
        sys.exit(1)

    cands = scan_tokens()
    if not cands:
        print("未在迅雷进程中-scan 到 token。请确认客户端已启动并登录。", file=sys.stderr)
        sys.exit(1)

    ranked = sorted(cands.items(), key=lambda x: -x[1])
    # 出现次数最多的通常是客户端当前活跃持有的 token
    head = ranked[0][0]

    if args.json:
        print(json.dumps({
            "refresh_token": head,
            "user_id": USER_ID,
            "client_id": ANDROID_CLIENT_ID,
            "device_id": ANDROID_DEVICE_ID,
            "_all_candidates": [{"token": t, "hits": c} for t, c in ranked],
        }, ensure_ascii=False, indent=2))
    else:
        print("=== 迅雷进程内存 token（按出现次数）===")
        for t, c in ranked:
            print(f"  {c:>3}  {t}")
        print("\n>>> 建议当前有效 token（出现次数最多）:")
        print(f"    {head}")
        print("\n>>> 完整四元组:")
        print(f"    refresh_token = {head}")
        print(f"    user_id       = {USER_ID}")
        print(f"    client_id     = {ANDROID_CLIENT_ID}")
        print(f"    device_id     = {ANDROID_DEVICE_ID}")
        print("\n提醒：refresh_token 轮换式，挖到后立即配置使用，勿多处反复测试。")


if __name__ == "__main__":
    main()
