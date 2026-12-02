import os
import ssl
import sys

import requests
from requests.adapters import HTTPAdapter
from datetime import datetime

PROXIES = None
WEBPROXY_HOST = "webproxy.dhu.edu.cn"
LOG_PATH = os.path.join(
    os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__)),
    "log.txt")


class NetworkDown(Exception):
    """连不上选课系统：不可达、超时，或被跳转到 webproxy。"""


def init_proxy(enabled: bool, host: str, port: int):
    global PROXIES
    if enabled:
        PROXIES = {'http': f'http://{host}:{port}', 'https': f'http://{host}:{port}'}
    else:
        PROXIES = None


def _check_response(resp) -> None:
    urls = [getattr(resp, "url", "")] + [
        getattr(r, "url", "") for r in getattr(resp, "history", []) or []]
    if any(WEBPROXY_HOST in (u or "") for u in urls):
        raise NetworkDown("被跳转到 webproxy.dhu.edu.cn（可能未连校园网/VPN）")
    if resp.status_code in (502, 503, 504):
        raise NetworkDown(f"选课系统返回 HTTP {resp.status_code}")


def _http_post(url: str, headers: dict | None = None, data=None, session=None):
    """POST 并做连通性检查；网络异常统一转成 NetworkDown。"""
    sender = (session or requests).post
    try:
        resp = sender(url, headers=headers, data=data, proxies=PROXIES, verify=False)
    except requests.RequestException as exc:
        raise NetworkDown(f"{type(exc).__name__}: {exc}") from exc
    _check_response(resp)
    return resp


def _log(url: str, raw: str):
    with open(LOG_PATH, 'a', encoding='utf-8') as f:
        f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {url}\n{raw}\n\n")


def _make_ssl_session() -> requests.Session:
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.options |= 0x4

    class _Adapter(HTTPAdapter):
        def init_poolmanager(self, *args, **kwargs):
            kwargs['ssl_context'] = ctx
            return super().init_poolmanager(*args, **kwargs)

    s = requests.Session()
    s.mount('https://', _Adapter())
    return s


def acc_payload(course_code: str) -> str:
    """initACC 的 DataTables 表单串（查某门课本学期所有教学班）。"""
    return (
        "sEcho=1&iColumns=10&sColumns=&iDisplayStart=0&iDisplayLength=-1"
        "&mDataProp_0=cttId&mDataProp_1=classNo&mDataProp_2=maxCnt&mDataProp_3=applyCnt"
        "&mDataProp_4=enrollCnt&mDataProp_5=priorMajors&mDataProp_6=techName"
        "&mDataProp_7=cttId&mDataProp_8=cttId&mDataProp_9=cttId"
        "&iSortCol_0=0&sSortDir_0=asc&iSortingCols=1"
        "&bSortable_0=false&bSortable_1=false&bSortable_2=false&bSortable_3=false"
        "&bSortable_4=false&bSortable_5=false&bSortable_6=false&bSortable_7=false"
        f"&bSortable_8=false&bSortable_9=false&courseCode={course_code}"
    )


def query(data: str, headers: dict) -> list[dict]:
    url = 'https://jwgl.dhu.edu.cn/dhu/selectcourse/initACC'
    resp = _http_post(url, headers, data, session=_make_ssl_session())
    _log(url, resp.text)
    return [{"cttId": str(item["cttId"]), "excessCnt": item["maxCnt"] - item["enrollCnt"]}
            for item in resp.json()["aaData"]]


def fetch_course_detail(course_code: str, headers: dict) -> dict:
    """按课程代码现场抓取本学期开课明细（课程名 / 学分 / 全部教学班与时间）。"""
    url = 'https://jwgl.dhu.edu.cn/dhu/selectcourse/initACC'
    return _post(url, headers, acc_payload(course_code))


def public_query(data: str, headers: dict) -> str:
    url = 'https://jwgl.dhu.edu.cn/dhu/PublicQuery/getCourseTimeTableInfo'
    resp = _http_post(url, headers, data, session=_make_ssl_session())
    _log(url, resp.text)
    return resp.text


def submit(data: str, headers: dict) -> dict:
    return _post('https://jwgl.dhu.edu.cn/dhu/selectcourse/scSubmit', headers, data)


def delete(data: str, headers: dict) -> dict:
    return _post('https://jwgl.dhu.edu.cn/dhu/selectcourse/cancelSC', headers, data)


def _post(url: str, headers: dict, data: str) -> dict:
    resp = _http_post(url, headers, data)
    _log(url, resp.text)
    return resp.json()


def _post_form(url: str, headers: dict, data: dict) -> dict:
    """POST 表单（字典）。必须丢弃硬编码的 Content-Length，交给 requests 重算。"""
    h = {k: v for k, v in headers.items() if k.lower() != "content-length"}
    resp = _http_post(url, h, data)
    _log(url, resp.text)
    return resp.json()


def fetch_ts_courses(stud_no: str, semester: str, headers: dict) -> dict:
    """本学期选课对照表（推荐选读课程与学分的数据源）。"""
    return _post_form(
        'https://jwgl.dhu.edu.cn/dhu/selectcourse/initTSCourses',
        headers,
        {'studNo': stud_no, 'scSemester': semester, 'type': 'selectCourse'},
    )


def fetch_honor_courses(stud_no: str, semester: str, headers: dict) -> dict:
    """荣誉课程列表。"""
    return _post_form(
        'https://jwgl.dhu.edu.cn/dhu/selectcourse/initHonorCourses',
        headers,
        {'studNo': stud_no, 'scSemester': semester},
    )


def fetch_course_classes(course_code: str, term_id: int, headers: dict) -> dict:
    """某门课本学期的开课情况（所有教学班与上课时间）。

    返回 {"content": "<table>...</table>", "success": true}；
    课程本学期不开课时 content 为空字符串。
    """
    return _post_form(
        'https://jwgl.dhu.edu.cn/dhu/PublicQuery/getCourseTimeTableInfo',
        headers,
        {'kcbh': course_code, 'termId': term_id},
    )


def fetch_selected_courses(headers: dict) -> dict:
    """当前已选课程（「查看自己选课情况」页的数据源）。

    返回 result.enrollCourses，每门含 courseCode / courseName / credit /
    catetory / classNo / teachName / classTime1~4 / classRoom1~4 /
    useWeek1~4 / conflict，以及 result.credits = [已选学分, 待筛选学分]。
    """
    return _post_form(
        'https://jwgl.dhu.edu.cn/dhu/selectcourse/initSelCourses',
        headers,
        {},
    )
