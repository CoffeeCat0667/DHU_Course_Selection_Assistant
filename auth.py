import os
import shutil
import sys
import tempfile

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.edge.options import Options
from selenium.webdriver.edge.service import Service as EdgeService
from selenium.webdriver.common.by import By
from selenium.webdriver.support.wait import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else \
    os.path.dirname(os.path.abspath(__file__))
DRIVER_LOG = os.path.join(APP_DIR, "edgedriver.log")

# 无头模式：登录时不再弹出 Edge 窗口。若学校 CAS 拒绝无头访问，把它改成 False 即可。
HEADLESS = True


def _startup_error(exc: Exception) -> bool:
    """判断是不是 Edge/驱动没起来（无头环境常见），而不是页面元素超时。"""
    text = str(exc).lower()
    keys = ("failed to start", "symbols not available", "session not created",
            "devtoolsactiveport", "unable to find msedge", "cannot find msedge",
            "unable to find binary", "browser crashed")
    return any(key in text for key in keys)


def _make_options(headless: bool, profile_dir: str) -> Options:
    opt = Options()
    for arg in ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu',
                '--blink-settings=imagesEnabled=false',
                '--disable-plugins', '--disable-extensions',
                '--no-first-run', '--no-default-browser-check',
                '--disable-crash-reporter', '--disable-breakpad']:
        opt.add_argument(arg)
    opt.add_argument('--user-data-dir=' + profile_dir)
    if headless:
        opt.add_argument('--headless=new')
        opt.add_argument('--window-size=1920,1080')
        opt.add_argument('--log-level=3')
    else:
        opt.add_argument('--start-maximized')
    return opt


def _new_driver(headless: bool, profile_dir: str, log_handle):
    svc = EdgeService()
    svc.service_args = ['--connect-timeout=3000', '--read-timeout=3000']
    svc.log_output = log_handle
    return webdriver.Edge(options=_make_options(headless, profile_dir), service=svc)


def login(username: str, password: str, headless: bool | None = None) -> tuple[dict, dict, dict]:
    if headless is None:
        headless = HEADLESS

    # 先无头；如果浏览器根本起不来，再用有头模式兜底一次（驱动日志写在 exe 同目录）
    modes = [True, False] if headless else [False]
    last_exc = None
    for use_headless in modes:
        profile_dir = tempfile.mkdtemp(prefix='dhu-edge-')
        log_handle = open(DRIVER_LOG, 'a', encoding='utf-8', errors='replace')
        driver = None
        try:
            driver = _new_driver(use_headless, profile_dir, log_handle)
            driver.set_page_load_timeout(100000)

            driver.get('https://cas.dhu.edu.cn/identity/login?app=ehall')
            # CAS 是 SPA，登录表单要 10~15 秒才渲染出来；无头模式下更慢，超时给足。
            wait = WebDriverWait(driver, 40)
            wait.until(EC.presence_of_element_located((By.XPATH, "/html/body/div[1]/div[2]/div[1]/div[2]/div[2]/div/div/div[4]/button")))
            driver.find_element(By.XPATH, '/html/body/div[1]/div[2]/div[1]/div[2]/div[2]/div/div/div[2]/div[1]/div/div[1]/div[2]/input').send_keys(username)
            driver.find_element(By.XPATH, '/html/body/div[1]/div[2]/div[1]/div[2]/div[2]/div/div/div[2]/div[2]/div/div[1]/div[2]/input').send_keys(password)
            driver.find_element(By.XPATH, '/html/body/div[1]/div[2]/div[1]/div[2]/div[2]/div/div/div[4]/button').click()
            wait.until(EC.presence_of_element_located((By.XPATH, "/html/body/div[1]/div[1]/div/div[1]/div[2]/img")))

            driver.get('https://jwgl.dhu.edu.cn/dhu/casLogin')
            wait.until(EC.presence_of_element_located((By.XPATH, "/html/body/div/div[1]/div/div[1]/span[3]/i")))

            cookies = {c['name']: c['value'] for c in driver.get_cookies()}
        except WebDriverException as exc:
            last_exc = exc
            if use_headless and _startup_error(exc):
                continue
            raise
        finally:
            # 无论成功失败都必须关掉驱动，否则无头模式下会静默残留 Edge 进程
            try:
                if driver is not None:
                    driver.quit()
            except Exception:
                pass
            log_handle.close()
            shutil.rmtree(profile_dir, ignore_errors=True)

        jsessionid = cookies.get('JSESSIONID', '')
        vjuid = cookies.get('cookie_vjuid_portal_login', '')
        newjwgl = cookies.get('newjwgl', '')
        cookie_str = f"JSESSIONID={jsessionid}; zhilinDataTheme=default; cookie_vjuid_portal_login={vjuid}; newjwgl={newjwgl}"

        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0"
        base = {
            "Host": "jwgl.dhu.edu.cn",
            "Connection": "keep-alive",
            "sec-ch-ua-platform": '"Windows"',
            "X-Requested-With": "XMLHttpRequest",
            "User-Agent": ua,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "sec-ch-ua": '"Microsoft Edge";v="143", "Chromium";v="143", "Not A(Brand";v="24"',
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "sec-ch-ua-mobile": "?0",
            "Origin": "https://jwgl.dhu.edu.cn",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "zh-CN,zh;q=0.9,ar;q=0.8",
            "Cookie": cookie_str,
        }

        submit_h = {**base, "Content-Length": "31", "Referer": "https://jwgl.dhu.edu.cn/dhu/selectcourse/toSH"}
        query_h = {**base, "Content-Length": "503", "Referer": "https://jwgl.dhu.edu.cn/dhu/selectcourse/toSH"}
        public_h = {**base, "Content-Length": "21", "Referer": "https://jwgl.dhu.edu.cn/dhu/PublicQuery/toPage"}

        return submit_h, query_h, public_h

    raise last_exc if last_exc is not None else RuntimeError("Edge 启动失败")
