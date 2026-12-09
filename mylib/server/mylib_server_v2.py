#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mylib_server_v2.py — 装配入口（v3 拆分后）
=========================================
本文件不再包含路由实现。它只负责：
  1) 从 _state 取得共享 app 和状态
  2) 导入 routes 包（触发所有路由注册）
  3) 提供 main() 启动 uvicorn

路由实现已拆分到 routes/ 下：pages / books / reader / media / collect /
journey / theme / quill / settings / admin。
共享状态（app / CONFIG / LIB / get_lib / load_config 等）在 _state.py。
前端 HTML/CSS/JS 已提取为 frontend/ 下的独立文件，由 frontend_loader.py 读取。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))

import os   # v4.7.5：原来没在顶层导入，_free_port 里的 os.getpid() 抛 NameError 被 except 吞掉 → 旧实例从来没被关掉过
import threading, webbrowser, socket, argparse
import uvicorn
from _state import (app, CONFIG, LIB, load_config, save_config, get_lib, Library)
import routes             # 导入触发所有路由注册到 app
import perf              # 压缩 + 协商缓存（加载速度）；页面同步脚本见 routes/prefs.py

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]; s.close(); return ip
    except Exception:
        return '127.0.0.1'

def _find_browser_win():
    """在 Windows 上稳妥地找到 Edge/Chrome。优先读注册表 App Paths（系统登记的真实安装路径），
    其次猜常见目录，最后看 PATH。找不到才返回 None。"""
    import os
    # 1) 注册表 App Paths（最可靠）
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for exe_name in ('msedge.exe', 'chrome.exe'):
                try:
                    with winreg.OpenKey(hive, r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\\' + exe_name) as k:
                        path, _ = winreg.QueryValueEx(k, None)  # 默认值=完整 exe 路径
                        if path:
                            path = os.path.expandvars(path.strip('"'))
                            if os.path.exists(path):
                                return path
                except Exception:
                    pass
    except Exception:
        pass
    # 2) 常见安装目录
    pf = os.environ.get('ProgramFiles', r'C:\Program Files')
    pfx86 = os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')
    local = os.environ.get('LocalAppData', '')
    for c in (os.path.join(pfx86, r'Microsoft\Edge\Application\msedge.exe'),
              os.path.join(pf, r'Microsoft\Edge\Application\msedge.exe'),
              os.path.join(local, r'Microsoft\Edge\Application\msedge.exe'),
              os.path.join(pf, r'Google\Chrome\Application\chrome.exe'),
              os.path.join(pfx86, r'Google\Chrome\Application\chrome.exe'),
              os.path.join(local, r'Google\Chrome\Application\chrome.exe')):
        if c and os.path.exists(c):
            return c
    # 3) PATH
    try:
        import shutil
        for name in ('msedge', 'chrome'):
            p = shutil.which(name)
            if p:
                return p
    except Exception:
        pass
    return None

def _open_app_window(port):
    """用 Edge / Chrome 的 --app 模式打开成「独立窗口」（无标签栏/地址栏，像本地应用）。
    关键：加一个独立的 --user-data-dir，这样即使你已经开着 Edge，也会**新开一个独立的应用窗口**，
    而不是在已有浏览器里多开一个标签页。找不到 Edge/Chrome 才退回默认浏览器。"""
    url = f'http://127.0.0.1:{port}/'
    try:
        import subprocess, shutil
        exe = None
        if sys.platform.startswith('win'):
            exe = _find_browser_win()
        elif sys.platform == 'darwin':
            for c in ('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
                      '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge'):
                if os.path.exists(c):
                    exe = c; break
        else:  # linux
            for name in ('google-chrome', 'chromium', 'chromium-browser', 'microsoft-edge'):
                p = shutil.which(name)
                if p:
                    exe = p; break
        if exe:
            base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
            profile = os.path.join(base, 'MyLibrary', 'appwindow')
            try:
                os.makedirs(profile, exist_ok=True)
            except Exception:
                profile = None
            args = [exe, f'--app={url}', '--window-size=1200,820',
                    '--no-first-run', '--no-default-browser-check']
            if profile:
                args.append(f'--user-data-dir={profile}')   # 独立配置目录 → 一定新开独立应用窗口
            try:
                print(f'  打开独立应用窗口：{exe}  --app={url}')
            except Exception:
                pass
            subprocess.Popen(args)
            return
        else:
            try:
                print('  ⚠ 没找到 Edge/Chrome，退回默认浏览器（会是标签页，不是独立窗口）')
            except Exception:
                pass
    except Exception as e:
        try:
            print(f'  ⚠ 打开独立窗口失败：{type(e).__name__}: {e}，退回默认浏览器')
        except Exception:
            pass
    try:
        webbrowser.open(url)   # 实在找不到浏览器：默认浏览器开标签页兜底
    except Exception:
        pass

def _identify_mylibrary(port):
    """端口上现在listen的到底是不是MyLibrary自己——打它自己的 /api/serverinfo，
    认 lan_url + version 两个字段都在才算数（别的服务凑巧返回类似 json 的概率极低）。
    v4.7.1 新增：以前 _free_port 不做这个判断，见下面的说明。"""
    import urllib.request, json as _json
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/serverinfo', timeout=0.6) as r:
            data = _json.loads(r.read().decode('utf-8', 'ignore'))
            return 'lan_url' in data and 'version' in data
    except Exception:
        return False

def _running_info(port):
    import urllib.request, json as _json
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/serverinfo', timeout=0.8) as r:
            d = _json.loads(r.read().decode('utf-8', 'ignore'))
            return d if ('lan_url' in d and 'version' in d) else None
    except Exception:
        return None

def _has_running_task(port) -> bool:
    try:
        import urllib.request, json as _json
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/admin/active', timeout=3) as r:
            return bool(_json.loads(r.read()).get('active'))
    except Exception:
        return False


def _free_port(port):
    """如果端口被一个旧的实例占着（pythonw 没窗口，你可能没发现它还在跑），
    先把它关掉，让这次启动用上磁盘上最新的代码（newest-wins）。否则新进程绑不上端口、
    你打开的还是旧服务、看到的就还是旧界面。

    v4.7.1 修复：以前这里不管端口上跑的是谁，看见端口被占就直接 taskkill——如果占用的
    是你电脑上别的、功能类似的项目，会被无差别杀掉，这正是"扫码端口总被别的项目占用"
    这条反馈的根因之一（不仅没绕开冲突，还顺手把别人杀了）。现在杀之前先探一下端口上
    跑的是不是真的 MyLibrary（认 /api/serverinfo），确认是自己的旧实例才杀；
    不是的话什么都不做，交给下面 main() 里的 _pick_port 老老实实换一个空闲端口。"""
    if not _identify_mylibrary(port):
        return   # 端口上不是（或探测不到）MyLibrary 自己——不碰，交给 _pick_port 换端口
    # 先礼后兵：请旧实例自己退出（跨平台、不需要管理员权限），等端口释放
    try:
        import urllib.request, time
        urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/api/shutdown', data=b'{}',
                               headers={'Content-Type': 'application/json'}, method='POST'), timeout=2)
        for _ in range(24):
            time.sleep(0.25)
            if _port_busy(port) is False:
                print(f'  已关闭旧的 MyLibrary 实例（端口 {port}）')
                return
    except Exception:
        pass
    if not sys.platform.startswith('win'):
        return
    try:
        import subprocess, time
        me = str(os.getpid())
        out = subprocess.run(['netstat', '-ano', '-p', 'tcp'],
                             capture_output=True, text=True, timeout=6).stdout
        pids = set()
        for line in out.splitlines():
            up = line.upper()
            if 'LISTEN' not in up:
                continue
            parts = line.split()
            if len(parts) >= 5 and parts[-1].isdigit() and parts[-1] != me:
                local = parts[1] if len(parts) > 1 else ''
                if local.endswith(':' + str(port)):
                    pids.add(parts[-1])
        for pid in pids:
            subprocess.run(['taskkill', '/F', '/PID', pid], capture_output=True, timeout=6)
        if pids:
            time.sleep(0.8)   # 给端口一点释放时间
    except Exception:
        pass

def _port_free(host, port):
    """端口能不能绑（用来判断是否被别的程序占着）。"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('127.0.0.1' if host in ('0.0.0.0', '::') else host, port))
        return True
    except OSError:
        return False
    finally:
        try: s.close()
        except Exception: pass

def _port_busy(port):
    """有没有进程在 127.0.0.1:port 上接连接。
    不能只靠「试着 bind 一下」判断：Windows 上 bind 0.0.0.0 常常能成功（地址复用），
    结果判定「空闲」，真正启动时 uvicorn 报 10048 退出，而旧实例还在响应。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        return s.connect_ex(('127.0.0.1', int(port))) == 0
    except Exception:
        return False
    finally:
        s.close()

def _pick_port(host, port):
    """端口被别的程序占了就往后找一个空的（最多试 20 个），找不到就返回原端口让 uvicorn 报错。"""
    for p in [port] + list(range(port + 1, port + 21)):
        if _port_free(host, p) and not _port_busy(p):
            return p
    return port

def _open_when_ready(port):
    """等服务真正起来能响应了，再打开应用窗口——避免窗口先开、服务还没起来导致「加载失败」。
    （13万本的库初始化要一点时间，固定延时不够稳，改成轮询。）"""
    import time, urllib.request
    url = f'http://127.0.0.1:{port}/'
    ready = False
    for _ in range(300):              # 最多等 ~60 秒，但每 0.2 秒探一次 → 服务一好立刻开窗
        try:
            with urllib.request.urlopen(url, timeout=1):
                ready = True
                break
        except Exception:
            time.sleep(0.2)
    try:
        if ready:
            print('  ✓ 服务就绪，正在打开独立应用窗口 …')
        else:
            print('  ⚠ 等待服务超时，仍尝试打开窗口（若加载失败，刷新或检查书库硬盘）')
    except Exception:
        pass
    _open_app_window(port)

def main():
    import _state
    p = argparse.ArgumentParser()
    p.add_argument('root', nargs='?', default=None)
    p.add_argument('--host', default=None)
    p.add_argument('--port', type=int, default=None)
    p.add_argument('--no-browser', action='store_true')
    args = p.parse_args()

    _state.CONFIG = CONFIG = load_config()
    root_str = str(args.root) if args.root else (CONFIG['library'].get('root') or '')
    host = args.host or CONFIG['server'].get('host', '0.0.0.0')
    port = args.port or CONFIG['server'].get('port', 8765)
    do_open = (not args.no_browser) and CONFIG['server'].get('open_browser', True)

    # 命令行传了路径就写回配置（作为新的默认库）
    if args.root:
        CONFIG['library']['root'] = root_str
        _state.CONFIG = CONFIG
        save_config(CONFIG)

    # ① 端口上已经有 MyLibrary 在跑、而且代码跟磁盘上一模一样：直接复用，秒开窗口。
    #    v4.7.5 修好「关旧实例」之后出现的问题：每点一次桌面图标都把正在用的服务关掉重启，
    #    13 万本的库要重新初始化，窗口要等半天，已开着的窗口在这期间显示「连不上服务」。
    #    只有代码真的变了（覆盖了新版本）才关旧起新。
    #    v4.8.6：按最新的要求改回「每次点快捷方式都重启进程」——旧进程里攒下的状态（没放开的数据库锁、卡住的任务）
    #    不会带到下一次。唯一的例外：旧进程里有后台任务正在跑（整理 / 去重 / 打标签可能要跑很久，重启会把它打断），
    #    这时只打开窗口，不重启。
    running = _running_info(port)
    # v4.8.19：只有旧进程和磁盘上是同一个版本时才「有任务就不重启」。覆盖了新版本、旧进程却因为有个任务挂着
    # （甚至是卡死的任务）一直不让位，界面是新的、后台是旧的——新功能全都用不了（「撤销失败：missing run_id」就是这么来的）
    from _state import APP_VERSION as _NEW_VER
    if running and str(running.get('version')) == str(_NEW_VER) and _has_running_task(port):
        print(f'  MyLibrary 有后台任务在跑（端口 {port}），不重启，直接打开窗口。')
        if do_open:
            _open_app_window(port)
        return
    # ② 旧版本（或代码改过）的实例：关掉，用最新代码启动
    _free_port(port)
    # ② 端口若仍被【别的程序】占着，自动往后找一个空端口，避免绑不上直接崩
    _picked = _pick_port(host, port)
    if _picked != port:
        print(f'  ⚠ 端口 {port} 被占用，自动改用 {_picked}')
        port = _picked
        # v4.7：端口一变，浏览器访问的 origin 就跟着变(127.0.0.1:8765 和 :8766 是两个完全独立的
        # localStorage)——置顶收藏作者、主题这些纯前端存的东西看起来就像"换个版本就丢了"。
        # 只在没被用户显式指定 --port 时才回写，避免覆盖用户手动固定的端口配置；
        # 回写后下次启动会优先试这个新端口，减少反复漂移、origin 尽量稳定。
        if args.port is None:
            try:
                CONFIG['server']['port'] = port
                save_config(CONFIG)
            except Exception:
                pass

    # 尝试打开图书馆。打不开也照常启动——进入"待配置"状态，
    # 用户可在浏览器「设置 → 图书馆」里填/改路径，即时生效，无需重启。
    from _state import init_library
    ok, msg = init_library(root_str)
    LIB = _state.LIB

    # v4.7.1：以前数据库迁移（reading_notes / reading_progress / highlights / pinned_authors 等
    # 后来追加的表和字段）只有打包成 exe 走 scripts/launcher.py 才会跑，`python main.py` /
    # 双击 .bat 这条你实际在用的路径从没执行过迁移——新表/新列可能一直没被建出来。
    # 放在 init_library 成功之后调用：这时候 books 等基础表已经由 Library() 建好，
    # migrate() 只管往上面加缺的列/加新表，是幂等操作（IF NOT EXISTS），可以放心每次启动都跑。
    if ok:
        try:
            from migrate_db import migrate
            migrate(LIB.root / 'library.db')
        except Exception as e:
            print(f'  ⚠️  数据库迁移跳过: {e}')

    from mylib_html import HTML
    _state._HTML_CACHE = HTML

    lip = get_local_ip()
    print(f'\n  MyLibrary v3 已启动')
    print(f'  ─────────────────────────────────')
    if ok:
        print(f'  图书馆:    {LIB.root}')
    else:
        print(f'  图书馆:    ⚠ 未就绪（{msg}）')
        print(f'             打开下面的地址 → 右上角「设置 → 图书馆」填写书库路径即可')
    print(f'  本机:      http://127.0.0.1:{port}/')
    if host in ('0.0.0.0','::'):
        print(f'  局域网: http://{lip}:{port}/')
    ak = CONFIG['ai'].get('api_key')
    print(f'  AI 助手:   {"就绪" if ak else "未配置 → 设置"}')
    print(f'  设置页:    http://127.0.0.1:{port}/settings')
    print(f'  API 文档:  http://127.0.0.1:{port}/docs')
    print(f'  按 Ctrl+C 关闭\n')

    if do_open:
        threading.Thread(target=_open_when_ready, args=(port,), daemon=True).start()

    # 心跳自动退出的真正实现在 mylib/server/routes/settings.py（那份在 import routes 时就注册，
    # 任何启动方式——python main.py / launcher.py exe——都会生效，所以这里不再重复定义
    # /api/heartbeat，避免同一路径被注册两次。v4.7 修复内容见那个文件：90 秒宽限太短，
    # 手机锁屏/后台节流会把前端心跳整体停掉，导致进程被误杀，已经拉长到 20 分钟并加了
    # 主动关闭信号 /api/heartbeat/bye 做到"真关就秒退、只是切后台不误杀"。

    # pythonw.exe（无黑窗）下 sys.stdout / sys.stderr 可能是 None，uvicorn 初始化日志时会调用
    # sys.stdout.isatty() 直接崩溃（'NoneType' has no attribute 'isatty'）——表现就是"快捷方式点不开"。
    # 这里再兜底一次（即便启动脚本是旧版、没接流也不怕）：给它们接上一个带 isatty() 的真实流。
    import sys as _sys, os as _os
    for _nm in ('stdout', 'stderr'):
        _s = getattr(_sys, _nm, None)
        if _s is None or not hasattr(_s, 'isatty'):
            try:
                setattr(_sys, _nm, open(_os.devnull, 'w', encoding='utf-8'))
            except Exception:
                import io as _io
                setattr(_sys, _nm, _io.StringIO())

    try:
        uvicorn.run(app, host=host, port=port, log_level='warning')
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if _state.LIB: _state.LIB.close()
        except Exception:
            pass
        print('\n再见')

if __name__ == '__main__':
    main()
