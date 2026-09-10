#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Web-Packer MCP 服务器
====================

把本项目的打包能力（Web 资源 → Android APK / Windows EXE 压缩包）暴露为
标准 MCP (Model Context Protocol) 工具，供 AI 客户端 (WorkBuddy / Claude /
Cursor 等) 直接调用，无需打开 GUI。

核心打包逻辑全部复用 pack_tool_gui.py（单一事实来源），本文件只做:
  1. 无 GUI 的同步编排（对应 GUI 中 PackWorker.run 的流水线）
  2. 参数校验（与应用内 _on_start 的拦截规则一致）
  3. MCP 工具暴露 (FastMCP, stdio 传输)

运行依赖: pip install mcp PyQt5 py7zr Pillow
启动方式: python pack_mcp_server.py   (MCP 客户端以 stdio 方式拉起)
"""
import sys
import shutil
import tempfile
from pathlib import Path
from typing import List, Optional

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# 复用 GUI 的核心打包函数与常量 (导入无副作用, 不会启动界面)
import pack_tool_gui as core  # noqa: E402

# ---------------------------------------------------------------
# stdout/stderr 编码强制为 UTF-8
# MCP 客户端以 stdio 拉起本进程时，Windows 下 sys.stdout 默认是 GBK(cp936)。
# 核心流水线里存在 emoji 日志（"✅" 等），GBK 编码不了 → 抛 UnicodeEncodeError
# 会整条打包中断。同时 MCP stdio 协议本就要求 UTF-8，这里统一改掉。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, ValueError, OSError):
        pass

try:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP
except ImportError:  # mcp 2.x: FastMCP 更名为 MCPServer
    from mcp.server.mcpserver import MCPServer as FastMCP

mcp = FastMCP("web-packer")


# =========================================================
# 内部: 同步执行完整打包流水线 (对应 PackWorker.run)
# =========================================================
def _do_pack(
    source_path: str,
    app_name: str,
    app_id: str,
    app_version: str,
    formats: List[str],
    output_dir: str,
    icon_path: str,
    keep_workdir: bool,
    inject_f2_restart: bool = True,
    exe_f4_fullscreen: bool = True,
    apk_inject_keyboard: bool = True,
    apk_inject_touch_emulator: bool = False,
) -> dict:
    logs: List[str] = []

    def log(msg, level='info'):
        logs.append(msg)

    # ---- 1. 参数校验 (与 GUI 前端拦截规则完全一致) ----
    name_error = core.validate_app_name(app_name)
    if name_error:
        return {'success': False, 'error': f"应用名不合法: {name_error}", 'logs': logs}
    if 'apk' in formats:
        pkg_error = core.validate_android_package(app_id)
        if pkg_error:
            return {'success': False, 'error': f"包名不合法: {pkg_error}", 'logs': logs}
    if not formats:
        return {'success': False, 'error': "未选择任何输出格式 (可选 exe / apk)", 'logs': logs}
    if not core.PACKAGER_TEMPLATE.exists():
        return {'success': False, 'error': f"找不到打包器模板目录: {core.PACKAGER_TEMPLATE}", 'logs': logs}

    # ---- 2. 工作目录准备 ----
    safe_name = ''.join(c if c not in r'\/:*?"<>| ' else '_' for c in app_name) or 'App'
    out_root = Path(output_dir).expanduser() if output_dir else Path.home()
    out_root.mkdir(parents=True, exist_ok=True)
    work_root = out_root / f"{safe_name}_build"
    if work_root.exists():
        shutil.rmtree(work_root, ignore_errors=True)
    work_root.mkdir(parents=True, exist_ok=True)

    results = {}
    overall_ok = True
    try:
        # ==========================================================
        # 【公共准备阶段】生成 _prepared/www + 图标
        # ==========================================================
        prepared_root = work_root / '_prepared'
        prepared_root.mkdir(parents=True, exist_ok=True)
        apk_template = None
        shutil.copytree(core.PACKAGER_TEMPLATE, prepared_root / 'template')
        prepared_www = prepared_root / 'www'
        prepared_www.mkdir(parents=True, exist_ok=True)
        tmpl_www = prepared_root / 'template' / 'www'
        if tmpl_www.exists():
            for it in tmpl_www.iterdir():
                if it.is_dir():
                    dst = prepared_www / it.name
                    if dst.exists():
                        shutil.rmtree(dst)
                    shutil.copytree(it, dst)
                else:
                    shutil.copy2(it, prepared_www / it.name)

        # ---- 资源拷贝/解压 ----
        src_path = Path(source_path).expanduser()
        if not src_path.exists():
            return {'success': False, 'error': f"资源路径不存在: {src_path}", 'logs': logs}
        tmp_extract = None
        if src_path.is_file():
            if src_path.suffix.lower() in ('.html', '.htm'):
                shutil.copy2(src_path, prepared_www / 'index.html')
                log("已将单HTML作为入口复制为 www/index.html")
            else:
                tmp_extract = Path(tempfile.mkdtemp(prefix='res_'))
                log(f"检测为压缩包，正在解压到 {tmp_extract} ...")
                ok, msg = core.extract_archive(src_path, tmp_extract)
                log(msg)
                if not ok:
                    return {'success': False, 'error': msg, 'logs': logs}
                src_path = tmp_extract
        if src_path.is_dir():
            cur = src_path
            for _ in range(3):
                subs = [x for x in cur.iterdir() if x.is_dir() and not x.name.startswith('__') and x.name != 'www']
                htmls_here = [x for x in cur.glob('*.html') if x.is_file()]
                if subs and not htmls_here and len(subs) == 1:
                    cur = subs[0]
                else:
                    break
            log(f"Web 资源根目录定位: {cur}")
            for item in cur.iterdir():
                core._copy_web_item_for_prepare(item, prepared_www / item.name)
            if tmp_extract:
                shutil.rmtree(tmp_extract, ignore_errors=True)

        # ---- 确保入口 index.html ----
        ok, msg = core.ensure_index_html(prepared_www, log)
        log(msg)
        if not ok:
            return {'success': False, 'error': msg, 'logs': logs}

        # ---- Scratch / Construct 补丁 ----
        ok, msg = core.inject_scratch_patch_if_needed(prepared_www, log, inject_f2_restart)
        log(msg)
        if not ok:
            return {'success': False, 'error': msg, 'logs': logs}
        if inject_f2_restart:
            ok, msg = core.inject_f2_restart_patch_if_needed(prepared_www, log)
            log(msg)
            if not ok:
                return {'success': False, 'error': msg, 'logs': logs}
        ok, msg = core.patch_construct3_export_if_needed(prepared_www, log)
        log(msg)
        if not ok:
            return {'success': False, 'error': msg, 'logs': logs}
        ok, msg = core.remove_cordova_web_assets_if_not_construct3(prepared_www, log)
        log(msg)
        if not ok:
            return {'success': False, 'error': msg, 'logs': logs}

        if 'apk' in formats:
            apk_template, msg = core.select_apk_template(prepared_www)
            log(msg)
            ok, msg = core.seed_apk_template_www(prepared_www, apk_template)
            log(msg)
            if not ok:
                return {'success': False, 'error': msg, 'logs': logs}
            ok, msg = core.patch_construct3_export_if_needed(prepared_www, log)
            log("[APK] " + msg)
            if not ok:
                return {'success': False, 'error': msg, 'logs': logs}

        # ---- 图标 ----
        user_icon = None
        has_custom_icon = False
        if icon_path:
            user_icon = Path(icon_path).expanduser()
            if not user_icon.exists():
                log(f"用户图标不存在，将使用模板默认图标: {user_icon}")
                user_icon = None
            else:
                has_custom_icon = True
        ok, msg, _png = core.generate_icons(prepared_www / 'icons', user_icon, app_name, log)
        log(msg)
        if not ok:
            return {'success': False, 'error': msg, 'logs': logs}
        ok, msg = core.patch_construct3_icon_references_if_needed(prepared_www, log)
        log(msg)
        if not ok:
            return {'success': False, 'error': msg, 'logs': logs}

        # ==========================================================
        # 【EXE 分支】模板拷贝 → package.json → 7z
        # ==========================================================
        if 'exe' in formats:
            exe_work = work_root / safe_name
            shutil.copytree(prepared_root / 'template', exe_work)
            exe_www = exe_work / 'www'
            if exe_www.exists():
                shutil.rmtree(exe_www, ignore_errors=True)
            shutil.copytree(prepared_www, exe_www)
            if exe_f4_fullscreen:
                ok, msg = core.inject_exe_f4_patch_if_needed(exe_www, log)
                log("[EXE] " + msg)
                if not ok:
                    return {'success': False, 'error': f"[EXE] {msg}", 'logs': logs}
            pjson_path = exe_work / 'package.json'
            if pjson_path.exists():
                pjson = core.load_json(pjson_path)
                pjson['name'] = safe_name.lower() or app_name
                pjson.setdefault('window', {})
                pjson['window']['title'] = app_name
                pjson['window']['icon'] = "www\\icons\\icon-512.png"
                if 'project-details' in pjson:
                    pjson['project-details']['name'] = app_name
                    pjson['project-details']['version'] = app_version
                elif 'version' in pjson:
                    pjson['version'] = app_version
                core.save_json(pjson_path, pjson)
                log(f"[EXE] package.json 已更新: displayName={app_name}, version={app_version}")
            exe_archive = out_root / f"{safe_name}.7z"
            ok, msg = core.make_7z(exe_work, exe_archive, log)
            log("[EXE] " + msg)
            if ok:
                results['exe'] = {'archive': str(exe_archive if core.HAS_PY7ZR else exe_archive.with_suffix('.zip'))}
            else:
                overall_ok = False
                results['exe'] = {'error': msg}

        # ==========================================================
        # 【APK 分支】template.APK → assets/www → manifest patch → 签名
        # ==========================================================
        if 'apk' in formats:
            apk_params = {
                'app_name': app_name,
                'app_id': app_id.strip(),
                'app_version': app_version.strip(),
                'android_min_sdk': 23,
                'android_target_sdk': 34,
                'android_arch': 'arm64-v8a,armeabi-v7a',
                'keystore_path': '',
                'keystore_alias': 'androiddebugkey',
                'keystore_pass': 'android',
                'keystore_alias_pass': 'android',
            }
            apk_path, ok, msg = core.build_apk_from_template(
                work_root,
                prepared_www,
                apk_params,
                has_custom_icon,
                log,
                apk_template,
                inject_controls=apk_inject_keyboard,
                inject_touch_emulator=apk_inject_touch_emulator,
            )
            log("[APK] " + msg)
            if ok:
                results['apk'] = {'archive': str(apk_path)}
            else:
                overall_ok = False
                results['apk'] = {'error': msg}

        # ---- 清理工作副本 ----
        if not keep_workdir:
            shutil.rmtree(work_root, ignore_errors=True)
        else:
            log(f"按用户要求保留工作副本目录: {work_root}")
    except Exception as e:
        import traceback
        logs.append(f"[未捕获异常] {e}\n{traceback.format_exc()}")
        return {'success': False, 'error': f"未预期错误: {e}", 'logs': logs[-50:]}

    summary_parts = []
    for k, v in results.items():
        if v.get('archive'):
            summary_parts.append(f"{k.upper()} → {v['archive']}")
        elif v.get('error'):
            summary_parts.append(f"{k.upper()} 失败: {v['error']}")
    return {
        'success': overall_ok,
        'message': ("\n".join(summary_parts) if summary_parts else "无输出"),
        'results': results,
        'logs': logs[-50:],
    }


# =========================================================
# MCP 工具定义
# =========================================================
@mcp.tool()
def validate_android_package(package_name: str) -> str:
    """校验 Android 应用包名是否合法。

    规则: 至少两段（用点分隔）、每段只能含英文字母/数字/下划线、
    且必须以英文字母开头、不能是 Java 保留字。
    例如 com.37hou 不合法（数字开头），com.hou37 合法。

    Returns:
        合法时返回 "OK"，不合法时返回具体的中文错误说明。
    """
    err = core.validate_android_package(package_name)
    return "OK" if err is None else err


@mcp.tool()
def validate_app_name(app_name: str) -> str:
    """校验应用名称是否合法。

    规则: 非空，且不能包含 \\ / : * ? " < > | 及控制字符。

    Returns:
        合法时返回 "OK"，不合法时返回具体的中文错误说明。
    """
    err = core.validate_app_name(app_name)
    return "OK" if err is None else err


@mcp.tool()
def pack_web_app(
    source_path: str,
    app_name: str,
    app_id: str = "com.example.myapp",
    app_version: str = "1.0.0",
    formats: Optional[List[str]] = None,
    output_dir: str = "",
    icon_path: str = "",
    keep_workdir: bool = False,
    inject_f2_restart: bool = True,
    exe_f4_fullscreen: bool = True,
    apk_inject_keyboard: bool = True,
    apk_inject_touch_emulator: bool = False,
) -> dict:
    """把 Web 资源一键打包为 Android APK 和/或 Windows EXE 压缩包。

    支持的输入: Web 项目文件夹、压缩包 (.zip/.7z/.tar 等)、单个 HTML 文件、
    Scratch 导出、Construct 2/3 导出（自动识别并打兼容补丁）。
    打包过程全自动: 入口检测 → Scratch/C2/C3 补丁 → 图标 → 签名。

    Args:
        source_path: Web 资源路径（文件夹/压缩包/单个 .html 文件的绝对路径）。
        app_name: 应用名称（会显示为桌面图标下的名字，不能含 \\ / : * ? " < > |）。
        app_id: Android 包名，如 com.example.myapp。每段必须以字母开头，
            com.37hou 这类数字开头的包名会被拒绝。仅打包 APK 时必填。
        app_version: 应用版本号，如 1.0.0。
        formats: 输出格式列表，可选 "apk"、"exe" 的一项或多项；默认 ["apk"]。
        output_dir: 输出目录（绝对路径）。留空则输出到用户主目录。
        icon_path: 自定义图标文件路径 (PNG/JPG/BMP/ICO)，留空用模板默认图标。
        keep_workdir: 是否保留中间工作目录（调试用），默认 False。
        inject_f2_restart: 注入 F2 快捷键（Scratch=绿旗重开，C2/C3=重载页面），
            仅对 Scratch/Construct 项目生效，默认 True。
        exe_f4_fullscreen: EXE 版本注入 F4 进入/退出全屏（仅 Scratch 项目），
            默认 True。
        apk_inject_keyboard: APK 版本注入 controls.js 触屏键盘/摇杆支持，
            默认 True。
        apk_inject_touch_emulator: APK 版本注入 touch-emulator.js 触屏模拟，
            仅非 Scratch 项目生效，默认 False。

    Returns:
        dict: {success: bool, message: str, results: {apk: {archive|error}, exe: {archive|error}}, logs: [...]}
    """
    formats = formats or ['apk']
    formats = [f.lower().strip() for f in formats if f.lower().strip() in ('exe', 'apk')]
    return _do_pack(
        source_path=source_path,
        app_name=app_name,
        app_id=app_id,
        app_version=app_version,
        formats=formats,
        output_dir=output_dir,
        icon_path=icon_path,
        keep_workdir=keep_workdir,
        inject_f2_restart=inject_f2_restart,
        exe_f4_fullscreen=exe_f4_fullscreen,
        apk_inject_keyboard=apk_inject_keyboard,
        apk_inject_touch_emulator=apk_inject_touch_emulator,
    )


if __name__ == "__main__":
    mcp.run()
