# -*- coding: utf-8 -*-
import random
import secrets
import re
import threading
import time
from difflib import SequenceMatcher
from enum import Enum, IntEnum
from hashlib import md5
from typing import Optional, Literal

import requests
from loguru import logger
from requests import RequestException
from tenacity import retry, stop_after_attempt, wait_fixed, retry_if_exception
from tqdm import tqdm

from api.answer import Tiku, cut
from api.cipher import AESCipher
from api.config import GlobalConst as gc
from api.exceptions import BrowserStudyStopped
from api.scheduler import TaskCancelled, wait_or_cancel
from api.cookies import SessionManager, use_cookies
from api.decode import (
    decode_course_list,
    decode_course_point,
    decode_course_card,
    decode_course_folder,
    decode_questions_info,
)


def get_timestamp():
    return str(int(time.time() * 1000))


class Account:
    username = None
    password = None
    last_login = None
    isSuccess = None

    def __init__(self, _username, _password):
        self.username = _username
        self.password = _password


class RateLimiter:
    def __init__(self, call_interval):
        self.last_call = time.time()
        self.lock = threading.Lock()
        self.call_interval = call_interval

    def limit_rate(self, random_time=False, random_min=0.0, random_max=1.0):
        with self.lock:
            now = time.time()
            base_wait = max(self.last_call + self.call_interval - now, 0)
            extra_wait = random.uniform(random_min, random_max) if random_time else 0
            call_wait = base_wait + extra_wait
            self.last_call = now + call_wait

        wait_or_cancel(call_wait)


class StudyResult(Enum):
    SUCCESS = 0
    FORBIDDEN = 1  # 403
    ERROR = 2
    TIMEOUT = 3

    def is_success(self):
        return self == StudyResult.SUCCESS

    def is_failure(self):
        return self != StudyResult.SUCCESS


class SignType(IntEnum):
    NORMAL = 0
    GESTURE = 3
    LOCATION = 4


class ActivityStatus(IntEnum):
    ACTIVE = 1
    INACTIVE = 2


class ActivityType(IntEnum):
    SIGNIN = 2


def multi_cut(answer: str, origin_html_content="", logger=logger):
    """
    将多选题答案字符串按特定字符进行切割, 并返回切割后的答案列表
    """
    # 若答案明确使用 | 分隔（如本地考试题库多选选项原文），优先按 | 切分，防止选项内含逗号被错切
    if isinstance(answer, str) and "|" in answer:
        parts = [p.strip() for p in answer.split("|") if p.strip()]
        if len(parts) >= 2:
            return parts
    res = cut(answer)
    if res is None:
        logger.warning(
            f"未能从网页中提取题目信息, 以下为相关信息：\n\t{answer}\n\n{origin_html_content}\n"
        )
        logger.warning("未能正确提取题目选项信息! 请反馈并提供以上信息")
        return None
    else:
        return res


def clean_res(res):
    cleaned_res = []
    if isinstance(res, str):
        res = [res]
    for c in res:
        # 仅在字符串长度大于1时才尝试去除开头的字母编号，防止误删单个字母答案
        cleaned = re.sub(r'^[A-Za-z]\s*[.、:：)?）]?\s*|[.,!?;:，。！？；：]', '', c) if len(c) > 1 else c
        cleaned_res.append(cleaned.strip())
    return cleaned_res


def normalize_text(text: str) -> str:
    if not isinstance(text, str):
        text = str(text)
    # 统一常见异体字符，降低“风/⻛”类差异导致的匹配失败。
    char_map = str.maketrans({
        '⻛': '风',
        '⻔': '门',
        '⻋': '车',
        '⻢': '马',
        '⻘': '青',
        '⻆': '角',
        '⻣': '骨',
        '⻉': '贝',
        '⻝': '食',
        '⻓': '长',
        '⻅': '见',
        '⻚': '页',
        '⻜': '飞',
        '⻥': '鱼',
        '⻦': '鸟',
    })
    normalized = text.translate(char_map)
    normalized = re.sub(r'^[A-Za-z]\s*[.、:：)?）]?\s*', '', normalized)
    normalized = re.sub(r'\s+', '', normalized)
    normalized = re.sub(r'[，。！？；：,.!?;:()（）\[\]【】"“”‘’\-_/\\|]', '', normalized)
    return normalized.lower()


def get_option_text(option: str) -> str:
    return re.sub(r'^[A-Za-z]\s*[.、:：)?）]?\s*', '', option).strip()


def best_option_by_similarity(target: str, options: list, threshold: float = 0.8) -> str:
    if not target or not options:
        return ""
    target_norm = normalize_text(target)
    if not target_norm:
        return ""

    best_letter = ""
    best_score = 0.0
    for option in options:
        option_text = get_option_text(option)
        option_norm = normalize_text(option_text)
        if not option_norm:
            continue
        score = SequenceMatcher(None, target_norm, option_norm).ratio()
        if score > best_score:
            best_score = score
            best_letter = option[:1]

    if best_score >= threshold:
        logger.info(f"相似度兜底匹配成功: {best_letter} (score={best_score:.2f}, threshold={threshold:.2f})")
        return best_letter
    return ""


def is_subsequence(a, o):
    iter_o = iter(o.lower())
    return all(c in iter_o for c in a.lower())


def random_answer(options: str, q_type: str) -> str:
    answer = ""
    if not options:
        return answer

    if q_type == "multiple":
        logger.debug(f"当前选项列表[cut前] -> {options}")
        _op_list = multi_cut(options)
        logger.debug(f"当前选项列表[cut后] -> {_op_list}")

        if not _op_list:
            logger.error(
                "选项为空, 未能正确提取题目选项信息! 请反馈并提供以上信息"
            )
            return answer

        available_options = len(_op_list)
        select_count = 0

        # 根据可用选项数量调整可能选择的选项数
        if available_options <= 1:
            select_count = available_options
        else:
            max_possible = min(4, available_options)
            min_possible = min(2, available_options)

            weights_map = {
                2: [1.0],
                3: [0.3, 0.7],
                4: [0.1, 0.5, 0.4],
                5: [0.1, 0.4, 0.3, 0.2],
            }

            weights = weights_map.get(max_possible, [0.3, 0.4, 0.3])
            possible_counts = list(range(min_possible, max_possible + 1))

            weights = weights[:len(possible_counts)]

            weights_sum = sum(weights)
            if weights_sum > 0:
                weights = [w / weights_sum for w in weights]

            select_count = random.choices(possible_counts, weights=weights, k=1)[0]

        selected_options = random.sample(_op_list, select_count) if select_count > 0 else []

        for option in selected_options:
            answer += option[:1]  # 取首字为答案，例如A或B

        answer = "".join(sorted(answer))
    elif q_type == "single":
        answer = random.choice(options.split("\n"))[:1]  # 取首字为答案, 例如A或B
    # 判断题处理
    elif q_type == "judgement":
        answer = "true" if random.choice([True, False]) else "false"
    logger.info(f"随机选择 -> {answer}")
    return answer


def _parse_work_record_list(html_text: str) -> list[tuple[int, float]]:
    """
    解析章节检测作答记录列表页面（/work/record-list）。

    Args:
        html_text: record-list 页面 HTML

    Returns:
        作答记录列表，元素为 (作答序号times, 成绩score)，例如 [(0, 80.0), (1, 100.0)]
    """
    records = []
    times_list = re.findall(r'viewNum">第(\d+)次', html_text)
    scores = re.findall(r'viewScore">([\d.]+)分', html_text)
    if len(times_list) != len(scores):
        # 次数/成绩数量不齐时 zip 会错位, 成绩按 0 处理(放弃分数捷径, 仅做逐题比对)
        logger.warning(f"作答记录次数/成绩数量不匹配({len(times_list)}/{len(scores)}), 成绩按0处理")
        scores = ['0'] * len(times_list)
    for t, s in zip(times_list, scores):
        try:
            records.append((int(t), float(s)))
        except ValueError:
            continue
    return records


def _parse_work_record_detail(html_text: str) -> list[dict]:
    """
    解析章节检测单次作答详情页面（/work/record-detail 及 selectWorkQuestionYiPiYue）。

    Args:
        html_text: record-detail / 已批阅作业页面 HTML

    Returns:
        每题信息列表：{id, title, type_label, my_answer, correct_answer, parse_ok}
    """
    font_decoder = None
    if 'cxSecretStyle' in html_text:
        try:
            from api.font_decoder import FontDecoder
            font_decoder = FontDecoder(html_text)
        except Exception:
            font_decoder = None

    questions = []
    for qm in re.finditer(r'<div class="TiMu[^"]*singleQuesId" data="(\d+)"[^>]*>(.*?)(?=<div class="TiMu|$)', html_text, re.S):
        qid = qm.group(1)
        qb = qm.group(2)

        # 题型 + 题目
        tm = re.search(r'newZy_TItle">(.*?)</span>(.*?)</div>', qb, re.S)
        if tm:
            type_label = re.sub(r'<[^>]+>', '', tm.group(1)).strip()
            title = re.sub(r'<[^>]+>', '', tm.group(2))
        else:
            type_label = ""
            title = ""
        if font_decoder is not None and title:
            try:
                title = font_decoder.decode(title)
            except Exception:
                pass
        title = re.sub(r'\s+', ' ', title).strip()

        # 我的答案/正确答案: 多模式匹配, 兼容属性顺序变化与额外 class 的页面变体
        ans_patterns = [
            r'{label}[:：]</span>\s*<div class="fl answerCon">\s*(.*?)\s*</div>',
            r'{label}[:：]\s*</span>\s*<div[^>]*class="[^"]*answerCon[^"]*"[^>]*>\s*(.*?)\s*</div>',
            r'{label}[:：]\s*</span>\s*<span[^>]*>\s*(.*?)\s*</span>',
        ]

        def _extract_answer(label):
            for pat in ans_patterns:
                m = re.search(pat.format(label=label), qb, re.S)
                if m:
                    return re.sub(r'<[^>]+>', '', m.group(1)).strip()
            return None

        my_raw = _extract_answer('我的答案')
        correct_raw = _extract_answer('正确答案')

        # 已批阅页若不展示“正确答案”栏，但系统明确标绿勾 marking_dui，则“我的答案”即为官方确认的正确答案
        if correct_raw is None and my_raw and 'marking_dui' in qb:
            correct_raw = my_raw

        questions.append({
            "id": qid,
            "title": title,
            "type_label": type_label,
            "my_answer": my_raw or '',
            "correct_answer": correct_raw or '',
            "parse_ok": my_raw is not None and correct_raw is not None,
        })
    return questions


_JUDGE_TRUE_SET = {'TRUE', 'T', '1', '对', '正确', '√', '是', 'YES', 'Y'}
_JUDGE_FALSE_SET = {'FALSE', 'F', '0', '错', '错误', '×', 'X', '否', 'NO', 'N', '不对', '不正确'}


def normalize_answer_text(ans) -> str:
    """作答详情答案归一化: 消除 对/错与true/false、全半角标点等格式差异.

    归一化是确定性的, 两侧同格式必然相等; 跨格式差异(如字母 vs 选项全文)
    交由调用方的满分分数兜底处理.
    """
    s = re.sub(r'\s+', '', str(ans or '')).upper()
    if s in _JUDGE_TRUE_SET:
        return 'TRUE'
    if s in _JUDGE_FALSE_SET:
        return 'FALSE'
    if re.fullmatch(r'[A-Z0-9]+', s):
        return s
    s = re.sub(r'^[A-Z][.、:：)?）]', '', s)
    s = re.sub(r'[，。、！？；：,.!?;:()（）\[\]【】"“”‘’\-_/\\|]', '', s)
    return s


def _require_ok(response, operation):
    if response.status_code != 200:
        raise RequestException(f"{operation}失败 (HTTP {response.status_code})")


class Chaoxing:
    def __init__(self, account: Account = None, tiku: Tiku = None, **kwargs):
        self.account = account
        self.cipher = AESCipher()
        self.tiku = tiku
        self.kwargs = kwargs
        self.rollback_times = 0
        self.rate_limiter = RateLimiter(0.5)  # 其他接口速率限制比较松
        self.video_log_limiter = RateLimiter(2)  # 上报进度极其容易卡验证码，限制2s一次
        self._special_read_done: set[tuple[str, str, str]] = set()
        self._special_read_lock = threading.Lock()
        self._ocr_lock = threading.Lock()
        self._course_enc_cache: dict[tuple[str, str], str] = {}

    def login(self, login_with_cookies=False):
        SessionManager.replace({})
        if login_with_cookies:
            cookies = use_cookies()
            if cookies:
                SessionManager.replace(cookies)
                if self._validate_cookie_session():
                    logger.info("登录成功")
                    return {"status": True, "msg": "登录成功"}
                SessionManager.replace({})
            if not self.account or not self.account.username or not self.account.password:
                return {"status": False, "msg": "未找到有效的 Cookie，请重新登录。"}
            logger.warning("文件登录失效，尝试使用本次提供的账号。")

        _url = "https://passport2.chaoxing.com/fanyalogin"
        _data = {
            "fid": "-1",
            "uname": self.cipher.encrypt(self.account.username),
            "password": self.cipher.encrypt(self.account.password),
            "refer": "https%3A%2F%2Fi.chaoxing.com",
            "t": True,
            "forbidotherlogin": 0,
            "validate": "",
            "doubleFactorLogin": 0,
            "independentId": 0,
        }
        try:
            with SessionManager.new_ephemeral_session() as session:
                resp = session.post(_url, headers=SessionManager.get_active_headers(), data=_data, timeout=20)
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, dict) or payload.get("status") not in (True, 1):
                    return {"status": False, "msg": "登录失败，请检查账号、密码或验证状态。"}
                if not session.cookies:
                    return {"status": False, "msg": "未收到有效的登录状态，请重新登录。"}
                SessionManager.replace(session.cookies)
        except (RequestException, ValueError) as exc:
            logger.warning("登录请求失败 ({})", type(exc).__name__)
            return {"status": False, "msg": "登录服务未正常响应，请检查网络或稍后重试。"}
        logger.info("登录成功")
        return {"status": True, "msg": "登录成功"}

    @staticmethod
    def get_name() -> str:
        _session = SessionManager.get_session()
        try:
            resp = _session.get("https://passport2.chaoxing.com/mooc/accountManage", timeout=10)
            if resp.status_code == 200:
                match = re.search(r'id="messageName"\s+value="([^"]*)"', resp.text)
                if match:
                    return match.group(1).strip()
        except Exception as e:
            logger.debug(f"获取用户名失败: {e}")
        return ""

    @staticmethod
    def _get_cookie_safe(cookies, name: str, default=None):
        """安全读取 Cookie，避免多子域同名 Cookie 触发 RequestsCookieJar CookieConflictError。"""
        try:
            return cookies.get(name, default)
        except Exception:
            best = None
            for c in cookies:
                if getattr(c, "name", None) != name:
                    continue
                val = getattr(c, "value", None)
                if val is None:
                    continue
                if getattr(c, "domain", "") == ".chaoxing.com":
                    return val
                if best is None:
                    best = val
            return best if best is not None else default

    def _validate_cookie_session(self) -> bool:
        session = SessionManager.get_session()
        if not self._get_cookie_safe(session.cookies, "_uid"):
            return False

        try:
            with SessionManager.new_ephemeral_session() as test_session:
                test_session.cookies.update(session.cookies)
                resp = test_session.post(
                    "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata",
                    data={"courseType": 1, "courseFolderId": 0, "query": "", "superstarClass": 0},
                    timeout=8,
                )
        except RequestException as exc:
            logger.debug("Cookie 校验请求失败 ({})", type(exc).__name__)
            return False

        if resp.status_code != 200:
            return False

        if "passport2.chaoxing.com" in resp.text or "login" in resp.text.lower():
            return False

        return True

    def get_fid(self):
        _session = SessionManager.get_session()
        return self._get_cookie_safe(_session.cookies, "fid", 1024)

    def get_uid(self):
        s = SessionManager.get_session()
        val = self._get_cookie_safe(s.cookies, "_uid")
        if val is not None:
            return val
        val = self._get_cookie_safe(s.cookies, "UID")
        if val is not None:
            return val
        raise ValueError("Cannot get uid !")

    def get_course_list(self):
        _session = SessionManager.get_session()
        _url = "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata"
        _data = {"courseType": 1, "courseFolderId": 0, "query": "", "superstarClass": 0}
        logger.trace("正在读取所有的课程列表...")

        # 接口突然抽风, 增加headers
        # 有可能只是referer的问题
        _headers = {
            "Referer": "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction?moocDomain=https://mooc1-1.chaoxing.com/mooc-ans",
        }
        try:
            _resp = _session.post(_url, headers=_headers, data=_data)
            _require_ok(_resp, "读取课程列表")
            logger.info("课程列表读取完毕...")
            course_list = decode_course_list(_resp.text)

            _interaction_url = "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction"
            _interaction_resp = _session.get(_interaction_url)
            _require_ok(_interaction_resp, "读取课程目录")
            course_folder = decode_course_folder(_interaction_resp.text)
            for folder in course_folder:
                _data = {
                    "courseType": 1,
                    "courseFolderId": folder["id"],
                    "query": "",
                    "superstarClass": 0,
                }
                _resp = _session.post(_url, data=_data)
                _require_ok(_resp, "读取文件夹课程")
                course_list += decode_course_list(_resp.text)
            return course_list
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            logger.warning("mooc2-ans 课程列表网络不可达 ({})，自动降级至 mooc1 容灾接口", type(exc).__name__)
            _fallback_url = "https://mooc1.chaoxing.com/mooc-ans/visit/courselistdata"
            _resp = _session.post(_fallback_url, data=_data)
            _require_ok(_resp, "读取课程列表(mooc1容灾)")
            logger.info("课程列表读取完毕(mooc1容灾)...")
            return decode_course_list(_resp.text)

    def get_platform_job_progress(self, courses: list[dict]) -> dict:
        """读取平台首页卡片使用的真实任务点进度（stu-job-info）。

        返回 {clazzId(str): {jobCount, jobFinishCount, jobRate, ...}}。
        这是课程卡片「任务点进度 x/y」的唯一权威口径，
        与 studentcourse 页面的章节 has_finished 统计不是一回事。
        """
        _session = SessionManager.get_session()
        _url = "https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/stu-job-info"
        _params = {
            "clazzPersonStr": ",".join(
                f"{c['clazzId']}_{c['cpi']}" for c in courses
            )
        }
        _headers = {
            "Referer": "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction",
        }
        _resp = _session.get(_url, params=_params, headers=_headers)
        _resp.raise_for_status()
        _data = _resp.json()
        return {str(x["clazzId"]): x for x in _data.get("jobArray", [])}

    def get_activity_list(self, course: dict) -> list[dict]:
        s = SessionManager.get_session()
        url = "https://mobilelearn.chaoxing.com/v2/apis/active/student/activelist"
        params = {
            "fid": self.get_fid(),
            "courseId": course["courseId"],
            "classId": course["clazzId"],
            "showNotStartedActive": 0,
            "_": get_timestamp()
        }
        resp = s.get(url, params=params, allow_redirects=False)
        if resp.status_code != 200:
            logger.error("Failed to get activity list, return code: " + str(resp.status_code))
            return []

        data = resp.json()
        if data["result"] != 1:
            logger.error("Unknown status: {} {}", data["result"], data["errorMsg"])
            return []

        return data["data"]["activeList"]

    def pre_sign(self, course: dict, activity_id):
        s = SessionManager.get_session()
        params = {
            "general": 1,
            "sys": 1,
            "ls": 1,
            "appType": 15,
            "tid": '',
            "ut": 's',
            "uid": self.get_uid(),
            "activePrimaryId": activity_id,
            "courseId": course["courseId"],
            "classId": course["clazzId"],
        }
        resp = s.get('https://mobilelearn.chaoxing.com/newsign/preSign', params=params)
        resp_txt = resp.text
        if resp.status_code != 200:
            logger.error("Failed to get sign in, return code: " + str(resp.status_code))

        return resp_txt

    def sign_in_normal(self, course: dict, activity_id, name="", obj_id="aaa", lat=-1, lon=-1, type_=SignType.NORMAL):
        s = SessionManager.get_session()
        params = {
            "activeId": activity_id,
            "uid": self.get_uid(),
            "fid": self.get_fid(),
            "courseId": course["courseId"],
            "classId": course["clazzId"],
            "clientip": "",
            "objectId": obj_id,
            "name": name,
            "useragent": "",
            "latitude": lat,
            "longitude": lon,
            "appType": "15",
        }

        resp = s.get("https://mobilelearn.chaoxing.com/pptSign/stuSignajax", params=params)

        resp_txt = resp.text
        if resp.status_code != 200:
            logger.error("Failed to get sign in, return code: " + str(resp.status_code))

        if type_ != SignType.LOCATION:
            return resp_txt

        pattern = r"[^0-9\.]*(.+)米[^0-9\.]*"
        msg = re.match(pattern, resp_txt)
        logger.warning(f"距离签到位置 {msg}m")
        # TOD0: Implement triangulation for location signs
        return resp_txt

    def get_course_point(self, _courseid, _clazzid, _cpi):
        _session = SessionManager.get_session()
        _url = f"https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/studentcourse?courseid={_courseid}&clazzid={_clazzid}&cpi={_cpi}&ut=s"
        logger.trace("开始读取课程所有章节...")
        try:
            _resp = _session.get(_url)
            _require_ok(_resp, "读取课程章节")
            logger.info("课程章节读取成功...")
            res = decode_course_point(_resp.text)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            logger.warning("mooc2-ans 章节目录网络不可达 ({})，自动降级至 mooc1 studentstudycourselist", type(exc).__name__)
            _fb_url = (
                f"https://mooc1.chaoxing.com/mooc-ans/mycourse/studentstudycourselist"
                f"?courseId={_courseid}&clazzid={_clazzid}&cpi={_cpi}&mooc2=1"
            )
            _resp = _session.get(_fb_url)
            _require_ok(_resp, "读取课程章节(mooc1容灾)")
            logger.info("课程章节读取成功(mooc1容灾)...")
            res = decode_course_point(_resp.text)
        course_enc = str(res.get("enc") or "").strip() if isinstance(res, dict) else ""
        if course_enc:
            cache = getattr(self, "_course_enc_cache", None)
            if isinstance(cache, dict):
                cache[(str(_courseid), str(_clazzid))] = course_enc
        return res

    def get_job_list(self, course: dict, point: dict) -> tuple[list[dict], dict]:
        _session = SessionManager.get_session()
        self.rate_limiter.limit_rate()
        # 进入章节前先模拟真实页面访问，补齐 setlog 学习计数与首次 monitor 心跳（失败不阻断读取任务点）
        prefetched_study_html = None
        try:
            prefetched_study_html = self._access_chapter_for_count(course, point)
            if prefetched_study_html:
                self._extract_and_send_setlog(prefetched_study_html)
                self._send_monitor_heartbeat(course, point)
        except Exception as exc:
            logger.debug("前置章节访问打点跳过: {}", type(exc).__name__)
        job_list = []
        job_info = {}
        cards_params = {
            "clazzid": course["clazzId"],
            "courseid": course["courseId"],
            "knowledgeid": point["id"],
            "ut": "s",
            "cpi": course["cpi"],
            "v": "2025-0424-1038-3",
            "mooc2": 1
        }

        # 读取章节卡片；连续多页不含 mArg 且无任务点时提前终止，避免机械盲扫 num=0..6
        empty_streak = 0
        for _possible_num in "0123456":

            logger.trace("开始读取章节所有任务点...")

            cards_params.update({"num": _possible_num})
            _resp = _session.get("https://mooc1.chaoxing.com/mooc-ans/knowledge/cards", params=cards_params)
            _require_ok(_resp, "读取章节卡片")

            _job_list, _job_info = decode_course_card(_resp.text)
            if _job_info.get("notOpen", False):
                # 直接返回, 节省一次请求
                logger.info("该章节未开放")
                return [], _job_info

            card_id = str(_job_info.get("cardid") or "")
            for item in _job_list:
                if isinstance(item, dict):
                    item.setdefault("_card_num", int(_possible_num))
                    item.setdefault("_card_id", card_id)
            job_list += _job_list
            job_info.update(_job_info)
            if not _job_list and "mArg" not in (_resp.text or ""):
                empty_streak += 1
                if int(_possible_num) >= 2 and empty_streak >= 2:
                    break
            else:
                empty_streak = 0

        if not job_list and not prefetched_study_html and self.study_emptypage(course, point).is_failure():
            raise RequestException("空页面任务失败")

        logger.info("章节任务点读取成功...")

        return job_list, job_info

    def get_enc(self, clazzId, jobid, objectId, playingTime, duration, userid):
        return md5(
            f"[{clazzId}][{userid}][{jobid}][{objectId}][{playingTime * 1000}][d_yHJ!$pdA~5][{duration * 1000}][0_{duration}]"
            .encode()).hexdigest()

    def video_progress_log(
            self,
            _session,
            _course,
            _job,
            _job_info,
            _dtoken,
            _duration,
            _playingTime,
            _type: str = "Video",
            _isdrag: int = 3,
            headers: Optional[dict] = None,
    ) -> tuple[bool, int]:

        if headers is None:
            logger.warning("null headers")
            headers = gc.VIDEO_HEADERS

        self.video_log_limiter.limit_rate(random_time=True, random_max=2)

        if "courseId" in _job["otherinfo"]:
            logger.error(_job["otherinfo"])
            raise RuntimeError("this is not possible")

        enc = self.get_enc(_course["clazzId"], _job["jobid"], _job["objectid"], _playingTime, _duration, self.get_uid())
        params = {
            "clazzId": _course["clazzId"],
            "playingTime": _playingTime,
            "duration": _duration,
            "clipTime": f"0_{_duration}",
            "objectId": _job["objectid"],
            "otherInfo": _job["otherinfo"],
            "courseId": _course["courseId"],
            "jobid": _job["jobid"],
            "userid": self.get_uid(),
            "isdrag": _isdrag,
            "view": "pc",
            "enc": enc,
            "dtype": _type
        }

        _url = (
            f"https://mooc1.chaoxing.com/mooc-ans/multimedia/log/a/"
            f"{_course['cpi']}/"
            f"{_dtoken}"
        )

        face_capture_enc = _job["videoFaceCaptureEnc"]
        att_duration = _job["attDuration"]
        att_duration_enc = _job["attDurationEnc"]

        if face_capture_enc:
            params["videoFaceCaptureEnc"] = face_capture_enc
        if att_duration:
            params["attDuration"] = att_duration
        if att_duration_enc:
            params["attDurationEnc"] = att_duration_enc

        def perform_request(rt_val):
            params.update({"rt": rt_val, "_t": get_timestamp()})
            res = _session.get(_url, params=params, headers=headers)
            body_text = res.text or ""
            need_captcha = (
                res.status_code == 403
                or '验证码' in body_text
                or 'processVerify' in body_text
            )
            if need_captcha:
                logger.warning("检测到验证码拦截，正在尝试自动通过验证码...")
                try:
                    from api.captcha import CxCaptcha, ocr_init
                    cookies_str = "; ".join([f"{k}={v}" for k, v in _session.cookies.items()])
                    ua = (
                        headers.get("User-Agent")
                        or _session.headers.get("User-Agent")
                        or SessionManager.get_active_headers().get("User-Agent")
                    )
                    ocr_lock = getattr(self, "_ocr_lock", None)
                    if ocr_lock is not None:
                        with ocr_lock:
                            ocr_inst = getattr(self, '_ocr', None)
                            if ocr_inst is None:
                                ocr_inst = ocr_init()
                                self._ocr = ocr_inst if ocr_inst is not None else False
                    else:
                        ocr_inst = getattr(self, '_ocr', None)
                        if ocr_inst is None:
                            ocr_inst = ocr_init()
                            self._ocr = ocr_inst if ocr_inst is not None else False
                    if ocr_inst is False:
                        ocr_inst = None
                    with CxCaptcha(user_agent=ua, cookies=cookies_str, ocr=ocr_inst) as captcha_solver:
                        solved = False
                        for attempt in range(3):
                            logger.info(f"第 {attempt + 1} 次尝试通关验证码...")
                            if captcha_solver.try_pass():
                                logger.success("验证码通关成功！")
                                solved = True
                                break
                            else:
                                logger.warning("验证码验证失败，正在重试...")
                                wait_or_cancel(2)
                        if solved:
                            merged_cookies = requests.cookies.RequestsCookieJar()
                            merged_cookies.update(_session.cookies)
                            merged_cookies.update(captcha_solver.s.cookies)
                            SessionManager.replace(merged_cookies)
                            _session.cookies.update(captcha_solver.s.cookies)
                            res = _session.get(_url, params=params, headers=headers)
                        else:
                            logger.error("多次验证码通关失败，可能需要手动干预。")
                except Exception as e:
                    logger.error(f"验证码通关逻辑异常: {e}")
            return res

        rt = _job['rt']
        if not rt:
            rt_search = re.search(r"-rt_([1d])", _job['otherinfo'])
            if rt_search:
                rt_char = rt_search.group(1)
                rt = "0.9" if rt_char == "d" else "1"
                logger.trace(f"Got rt from otherinfo: {rt}")

        def _extract_passed(response_obj) -> tuple[bool, int]:
            try:
                payload = response_obj.json()
            except ValueError:
                logger.warning("进度接口返回非 JSON 响应（可能触发风控页或登录失效）")
                return False, 502
            if not isinstance(payload, dict) or "isPassed" not in payload:
                logger.warning("进度接口 JSON 缺少 isPassed 字段")
                return False, 502
            return bool(payload["isPassed"]), 200

        if rt:
            logger.trace(f"Got rt: {rt}")
            _job['rt'] = rt
            resp = perform_request(rt)
        else:
            logger.warning("Failed to get rt")
            for rt in [0.9, 1]:
                resp = perform_request(rt)
                if resp.status_code == 200:
                    return _extract_passed(resp)
                elif resp.status_code == 403:
                    logger.warning("出现403报错, 正常尝试切换rt")
                else:
                    logger.warning("任务请求异常，状态码 {}", resp.status_code)
                    break

        if resp.status_code == 200:
            return _extract_passed(resp)

        elif resp.status_code == 403:
            # 若出现两个rt参数都返回403的情况, 则跳过当前任务
            logger.error("出现403报错, 尝试修复无效, 正在跳过当前任务点...")
            return False, 403

        logger.error(f"未知错误: {resp.status_code}")
        return False, resp.status_code

    def _refresh_video_status(self, session: requests.Session, job: dict, _type: Literal["Video", "Audio"]) \
            -> Optional[dict]:
        self.rate_limiter.limit_rate(random_time=True, random_max=0.2)
        headers = gc.VIDEO_HEADERS if _type == "Video" else gc.AUDIO_HEADERS
        info_url = (
            f"https://mooc1.chaoxing.com/ananas/status/{job['objectid']}?"
            f"k={self.get_fid()}&flag=normal"
        )
        try:
            resp = session.get(info_url, timeout=8, headers=headers)
        except RequestException as exc:
            logger.debug("刷新视频状态失败: {}", exc)
            return None

        if resp.status_code != 200:
            logger.debug("刷新视频状态返回码异常: {}", resp.status_code)
            return None

        try:
            data = resp.json()
        except ValueError as exc:
            logger.debug("解析视频状态响应失败: {}", exc)
            return None

        if data.get("status") == "success":
            return data

        return None

    def _recover_after_forbidden(self, job: dict, _type: Literal["Video", "Audio"]):
        session = SessionManager.get_session()
        refreshed = self._refresh_video_status(session, job, _type)
        if refreshed:
            return refreshed

        if SessionManager.relogin_if_needed(self):
            return self._refresh_video_status(session, job, _type)

        return None

    @staticmethod
    def _close_pbar_safe(pbar_ref):
        if pbar_ref is not None:
            try:
                pbar_ref.leave = False
                pbar_ref.close()
            except Exception as e:
                logger.trace(f"关闭进度条失败: {e}")
        return None

    def study_video(self, _course, _job, _job_info, _speed: float = 1.0,
                    _type: Literal["Video", "Audio"] = "Video") -> StudyResult:
        _session = SessionManager.get_session()

        headers = gc.VIDEO_HEADERS if _type == "Video" else gc.AUDIO_HEADERS
        _info_url = f"https://mooc1.chaoxing.com/ananas/status/{_job['objectid']}?k={self.get_fid()}&flag=normal"
        try:
            _info_resp = _session.get(_info_url, headers=headers)
            status_code = getattr(_info_resp, "status_code", 200)
            if isinstance(status_code, int) and status_code != 200:
                logger.error("获取视频状态失败: HTTP {}", status_code)
                return StudyResult.ERROR
            _video_info = _info_resp.json()
        except (RequestException, ValueError) as exc:
            logger.error("获取或解析视频状态失败: {}", type(exc).__name__)
            return StudyResult.ERROR

        if not isinstance(_video_info, dict) or _video_info.get("status") != "success":
            logger.error(f"Unknown status: {_video_info.get('status') if isinstance(_video_info, dict) else type(_video_info).__name__}")
            return StudyResult.ERROR

        _dtoken = _video_info["dtoken"]

        _crc = _video_info["crc"]
        _key = _video_info["key"]

        # Time in the real world: last_iter, gc.THRESHOLD
        # Time in the video (can be scaled with the speed factor): duration, play_time, last_log_time, wait_time

        duration = int(_video_info["duration"])
        play_time = int(_job["playTime"]) // 1000

        # 严格服从学校下发的禁倍速标记（schooldoublespeed == 0）
        school_ds = _job_info.get("schooldoublespeed")
        if school_ds is not None and str(school_ds).strip() == "0" and float(_speed) > 1.0:
            logger.warning("学校禁止倍速播放 (schooldoublespeed=0)，自动锁定为 1.0 倍速: {}", _job.get("name"))
            _speed = 1.0

        # 按需人脸唤醒策略：
        # 1. 平时全走纯命令行协议；
        # 2. 仅开启起播人脸（startCapture / chapterCapture 且无播中随机抓拍）时，临时唤起浏览器让用户手动过脸后立即关闭并切回命令行；
        # 3. 开启播中随机抓拍（playingCapture / silentFaceCapture）或显式指定 video_mode=browser 时，由浏览器播完该小节防清零。
        video_mode = str(self.kwargs.get("video_mode", "protocol") or "protocol").strip().lower()
        need_playing_face = any(
            str(_job_info.get(flag, "")).strip() == "1"
            for flag in ("playingCapture", "silentFaceCapture")
        )
        need_start_face = any(
            str(_job_info.get(flag, "")).strip() == "1"
            for flag in ("startCapture", "chapterCapture")
        )
        course_enc = ""
        cache = getattr(self, "_course_enc_cache", None)
        if isinstance(cache, dict):
            course_enc = str(
                cache.get((str(_course.get("courseId") or ""), str(_course.get("clazzId") or ""))) or ""
            )
        browser_ch = str(self.kwargs.get("browser_channel", "msedge") or "msedge")
        face_auto = bool(self.kwargs.get("face_auto_capture", False))
        browser_headless = bool(self.kwargs.get("browser_headless", True))
        if video_mode == "browser_silent":
            browser_headless = True

        if _type == "Video" and (video_mode in ("browser", "browser_silent") or (video_mode == "auto" and need_playing_face)):
            ok = False
            browser_exc: Optional[Exception] = None
            browser_state = {}
            try:
                from api.browser_video import study_video_in_browser
                logger.info(
                    "使用{}播放本小节 (video_mode={}, playing_face={}): {}",
                    "静默后台浏览器" if browser_headless else "前台浏览器",
                    video_mode, need_playing_face, _job.get("name"),
                )
                ok = study_video_in_browser(
                    self,
                    _session,
                    _course,
                    _job,
                    _job_info,
                    course_enc=course_enc,
                    browser_channel=browser_ch,
                    headless=browser_headless,
                    face_auto_capture=face_auto,
                    estimated_duration=duration,
                    auto_switch_headful_on_face=(video_mode != "browser_silent"),
                    out_state=browser_state,
                )
            except TaskCancelled:
                raise
            except Exception as exc:
                browser_exc = exc
            if ok:
                return StudyResult.SUCCESS
            if video_mode in ("browser", "browser_silent"):
                if browser_exc is not None:
                    raise BrowserStudyStopped(f"浏览器操作异常（{type(browser_exc).__name__}），已停止本轮任务") from browser_exc
                raise BrowserStudyStopped("浏览器未确认任务完成，已停止本轮任务")
            stop_reason = str(browser_state.get("reason") or "")
            if stop_reason == "face_timeout":
                raise BrowserStudyStopped("浏览器人脸识别等待超时，已停止本轮任务，请人工核对")
            if stop_reason == "page_error":
                raise BrowserStudyStopped("浏览器学习页校验异常或无权限，已停止本轮任务")
            # video_mode=auto 下仅在纯播放卡滞/未确认/超时异常时，刷新元数据后切回命令行协议无缝接续
            logger.warning(
                "静默浏览器未确认完成（{}），自动切回命令行协议从当前进度接续完成: {}",
                type(browser_exc).__name__ if browser_exc else (stop_reason or "超时或卡滞"),
                _job.get("name"),
            )
            refreshed_fb = self._refresh_video_status(_session, _job, _type)
            if refreshed_fb and refreshed_fb.get("dtoken"):
                _dtoken = refreshed_fb["dtoken"]
                if refreshed_fb.get("duration") is not None:
                    duration = int(refreshed_fb["duration"])
                if refreshed_fb.get("crc"):
                    _crc = refreshed_fb["crc"]
                if refreshed_fb.get("key"):
                    _key = refreshed_fb["key"]
                rpt_raw = refreshed_fb.get("playTime")
                if rpt_raw is not None:
                    try:
                        rpt = int(rpt_raw)
                        if rpt > duration and rpt // 1000 <= duration:
                            rpt = rpt // 1000
                        if 0 <= rpt <= duration:
                            play_time = max(play_time, rpt)
                    except (TypeError, ValueError):
                        pass

        if _type == "Video" and video_mode == "auto" and need_start_face and not need_playing_face:
            handoff_state = {}
            try:
                from api.browser_video import verify_start_face_and_handoff
                handoff_res = verify_start_face_and_handoff(
                    self,
                    _session,
                    _course,
                    _job,
                    _job_info,
                    course_enc=course_enc,
                    browser_channel=browser_ch,
                    headless=browser_headless,
                    face_auto_capture=face_auto,
                    out_state=handoff_state,
                )
            except TaskCancelled:
                raise
            except Exception as exc:
                raise BrowserStudyStopped(f"起播人脸验证异常（{type(exc).__name__}），已停止本轮任务") from exc
            if handoff_res == "finished":
                return StudyResult.SUCCESS
            if handoff_res != "handoff":
                raise BrowserStudyStopped("起播人脸验证未通过或页面异常，已停止本轮任务，请人工核对")
            # 过完人脸已关浏览器，刷新视频元数据并衔接浏览器已播放进度，防止倒退重播
            refreshed_after_face = self._refresh_video_status(_session, _job, _type)
            if refreshed_after_face and refreshed_after_face.get("dtoken"):
                _dtoken = refreshed_after_face["dtoken"]
                if refreshed_after_face.get("duration") is not None:
                    duration = int(refreshed_after_face["duration"])
                if refreshed_after_face.get("crc"):
                    _crc = refreshed_after_face["crc"]
                if refreshed_after_face.get("key"):
                    _key = refreshed_after_face["key"]
                rpt_raw = refreshed_after_face.get("playTime")
                if rpt_raw is not None:
                    try:
                        rpt = int(rpt_raw)
                        if rpt > duration and rpt // 1000 <= duration:
                            rpt = rpt // 1000
                        if 0 <= rpt <= duration:
                            play_time = max(play_time, rpt)
                    except (TypeError, ValueError):
                        pass
            try:
                browser_pos = int(float(handoff_state.get("current_time") or 0))
                if browser_pos > play_time:
                    play_time = min(duration, browser_pos)
            except (TypeError, ValueError):
                pass

        last_log_time = play_time
        last_iter = time.monotonic()
        last_monitor_at = last_iter
        # 按剩余原时长留足运行时间，额外允许五分钟处理网络延迟。
        deadline = last_iter + max(0, duration - play_time) + 300
        final_checks = 0
        try:
            report_base = max(30, int(_job_info.get("reportTimeInterval") or 60))
        except (TypeError, ValueError):
            report_base = 60
        wait_time = max(15, int(report_base + random.uniform(-2, 3)))
        final_wait_sec = 15
        last_final_log_at = -1e9
        started_logged = False

        logger.info(f"开始任务: {_job['name']}, 总时长: {duration}s, 已进行: {play_time}s, 倍速: {_speed}")

        # 视频弹题: 默认只拉取元数据，播放到弹题时间点再作答（避免第 0 秒未播先答）
        quiz_solver = None
        try:
            from api.video_quiz import VideoQuizSolver
            quiz_solver = VideoQuizSolver(self, _session, _course, _job)
            quiz_solver.prepare(solve_immediately=False)
        except Exception as exc:
            logger.warning("视频弹题初始化失败: {}", exc)
            quiz_solver = None

        forbidden_retry = 0
        max_forbidden_retry = 2

        # 仅在显式开启 fast_skip_probe 且学校未禁止拖拽时，才执行旧版第 0 秒秒过试探
        allow_fast_probe = (
            bool(self.kwargs.get("fast_skip_probe", False))
            and str(_job_info.get("ignoreVideoCtrl", "")).strip() != "0"
        )
        if allow_fast_probe:
            passed, state = self.video_progress_log(_session, _course, _job, _job_info, _dtoken, duration, duration,
                                                    _type, headers=headers, _isdrag=4)
            if passed:
                logger.info("任务瞬间完成: {}", _job['name'])
                return StudyResult.SUCCESS
        else:
            passed = False

        pbar = None
        try:
            while not passed:
                wait_or_cancel()
                now_check = time.monotonic()
                if now_check >= deadline or final_checks >= 20:
                    logger.error("等待任务确认超时，未确认完成")
                    return StudyResult.TIMEOUT

                # 遵循真实 H5 播放器心跳序列：起播 isdrag=0 -> 按 reportTimeInterval 发 isdrag=3 -> 结尾 isdrag=4
                should_report = False
                isdrag_val = 3
                is_final = play_time >= duration
                if not started_logged:
                    should_report = True
                    isdrag_val = 4 if is_final else 0
                elif is_final and (now_check - last_final_log_at >= final_wait_sec or final_checks == 0):
                    should_report = True
                    isdrag_val = 4
                elif (not is_final) and (play_time - last_log_time >= wait_time):
                    should_report = True
                    isdrag_val = 3

                if should_report:
                    if is_final:
                        final_checks += 1
                        last_final_log_at = now_check
                    passed, state = self.video_progress_log(
                        _session, _course, _job, _job_info, _dtoken, duration,
                        int(play_time), _type, headers=headers, _isdrag=isdrag_val,
                    )
                    started_logged = True

                    if state == 403:
                        if forbidden_retry >= max_forbidden_retry:
                            logger.warning("403重试失败, 跳过当前任务")
                            return StudyResult.FORBIDDEN
                        forbidden_retry += 1
                        logger.warning(
                            "出现403报错, 正在尝试刷新会话状态 (第{}次)",
                            forbidden_retry,
                        )
                        wait_or_cancel(random.uniform(2, 4))
                        refreshed_meta = self._recover_after_forbidden(_job, _type)
                        if refreshed_meta and refreshed_meta.get("dtoken") and refreshed_meta.get(
                                "duration") is not None:
                            _dtoken = refreshed_meta["dtoken"]
                            duration = int(refreshed_meta["duration"])
                            refreshed_play_time = refreshed_meta.get("playTime")
                            if refreshed_play_time is not None:
                                try:
                                    rpt = int(refreshed_play_time)
                                    # 兼容毫秒返回值，避免超出 duration
                                    if rpt > duration and rpt // 1000 <= duration:
                                        rpt = rpt // 1000
                                    if 0 <= rpt <= duration:
                                        play_time = rpt
                                except (TypeError, ValueError):
                                    pass
                            started_logged = False
                            pbar = self._close_pbar_safe(pbar)
                            continue
                        else:
                            logger.error("会话恢复失败，刷新后的元数据缺少必要字段 (dtoken, duration)")
                            return StudyResult.ERROR

                    elif not passed and state != 200:
                        return StudyResult.ERROR

                    wait_time = max(15, int(report_base + random.uniform(-2, 3)))
                    last_log_time = play_time
                    logger.trace("Progress logged (isdrag={})", isdrag_val)

                # Uploading the progress takes time, we assume that the video is still playing in the background, this manually calculates the time elapsed
                now = time.monotonic()
                dt = (now - last_iter) * _speed
                last_iter = now
                play_time = min(duration, play_time + dt)

                # 播放期间每 27~34 秒随机抖动发送 monitor 真人监控心跳
                next_monitor_gap = getattr(self, "_next_monitor_gap", 30.0)
                if _job_info.get("knowledgeid") and (now - last_monitor_at >= next_monitor_gap):
                    last_monitor_at = now
                    self._next_monitor_gap = random.uniform(27.0, 34.0)
                    try:
                        self._send_monitor_heartbeat(_course, {"id": _job_info["knowledgeid"]})
                    except Exception:
                        pass

                if quiz_solver is not None:
                    try:
                        quiz_solver.check_due(play_time)
                    except Exception as exc:
                        logger.debug("视频弹题复核失败: {}", exc)

                if pbar is None:
                    raw_name = str(_job.get("name") or "")
                    short_name = (raw_name[:22] + "…") if len(raw_name) > 23 else raw_name
                    desc = f"[CLI {_speed:.1f}x] {short_name}"
                    pbar = tqdm(
                        total=duration,
                        initial=int(play_time),
                        desc=desc,
                        unit_scale=True,
                        dynamic_ncols=True,
                        bar_format='{l_bar}{bar}| {percentage:5.1f}% {n_fmt}/{total_fmt}',
                        leave=False,
                    )
                pbar.n = int(play_time)
                pbar.refresh()

                wait_or_cancel(gc.THRESHOLD)
        finally:
            pbar = self._close_pbar_safe(pbar)

        logger.info("任务完成: {}", _job['name'])
        return StudyResult.SUCCESS

    def study_document(self, _course, _job) -> StudyResult:
        """
        Study a document in Chaoxing platform.

        This method makes a GET request to fetch document information for a given course and job.

        Args:
            _course (dict): Dictionary containing course information with keys:
                - courseId: ID of the course
                - clazzId: ID of the class
            _job (dict): Dictionary containing job information with keys:
                - jobid: ID of the job
                - otherinfo: String containing node information
                - jtoken: Authentication token for the job

        Returns:
            requests.Response: Response object from the GET request

        Note:
            This method requires the following helper functions:
            - init_session(): To initialize a new session
            - get_timestamp(): To get current timestamp
            - re module for regular expression matching
        """
        _session = SessionManager.get_session()
        node_matches = re.findall(r'nodeId_(.*?)-', str(_job.get('otherinfo') or ''))
        if not node_matches:
            logger.error("文档任务缺少 nodeId 参数，无法提交: {}", _job.get("jobid"))
            return StudyResult.ERROR
        try:
            doc_delay = float(self.kwargs.get("doc_read_delay", 0.0) or 0.0)
        except (TypeError, ValueError):
            doc_delay = 0.0
        if doc_delay > 0:
            stay = random.uniform(doc_delay * 0.7, doc_delay * 1.3)
            logger.info("文档任务拟人停留 {:.1f} 秒后完成", stay)
            wait_or_cancel(stay)
        _url = f"https://mooc1.chaoxing.com/ananas/job/document?jobid={_job['jobid']}&knowledgeid={node_matches[0]}&courseid={_course['courseId']}&clazzid={_course['clazzId']}&jtoken={_job['jtoken']}&_dc={get_timestamp()}"
        _resp = _session.get(_url)
        if _resp.status_code != 200:
            return StudyResult.ERROR
        else:
            return StudyResult.SUCCESS

    def study_work(self, _course, _job, _job_info) -> StudyResult:
        if not self.tiku or self.tiku.DISABLE:
            logger.warning(
                "题库未配置或已禁用，无法作答章节作业；"
                "该任务点未提交，不能计为完成，返回失败"
            )
            return StudyResult.ERROR
        # 每道章节检测独立计数，防止单章重做后跨章永久绕过 cover_rate 检查
        self.rollback_times = 0

        _session = SessionManager.get_session()
        _url = "https://mooc1.chaoxing.com/mooc-ans/api/work"

        def is_not_permission_error(exception):
            return isinstance(exception, Exception) and not isinstance(exception, PermissionError)

        @retry(
            stop=stop_after_attempt(3),
            wait=wait_fixed(1),
            sleep=wait_or_cancel,
            retry=retry_if_exception(is_not_permission_error),
            reraise=True
        )
        def fetch_response_with_retry():
            _resp = _session.get(
                _url,
                params={
                    "api": "1",
                    "workId": _job["jobid"].replace("work-", ""),
                    "jobid": _job["jobid"],
                    "originJobId": _job["jobid"],
                    "needRedirect": "true",
                    "skipHeader": "true",
                    "knowledgeid": str(_job_info["knowledgeid"]),
                    "ktoken": _job_info["ktoken"],
                    "cpi": _job_info["cpi"],
                    "ut": "s",
                    "clazzId": _course["clazzId"],
                    "type": "",
                    "enc": _job["enc"],
                    "mooc2": "1",
                    "courseid": _course["courseId"],
                }
            )

            # 未创建完成该测验则不进行答题，目前遇到的情况是未创建完成等同于没题目
            if '教师未创建完成该测验' in _resp.text:
                raise PermissionError("教师未创建完成该测验")

            # 作业已批阅/已完成时，超星会重定向到只读的已批阅页面（selectWorkQuestionYiPiYue）。
            # 该页面没有可作答的表单，不能当作普通题目解析，否则会误报"无效响应"并反复重试。
            resp_url = getattr(_resp, 'url', '') or ''
            if 'selectWorkQuestionYiPiYue' in resp_url or '查看已批阅作业' in _resp.text:
                raise PermissionError("章节检测已批阅，无需重复作答")

            questions = decode_questions_info(_resp.text)

            if _resp.status_code == 200 and questions.get("questions"):
                return _resp, questions

            logger.warning(
                f"无效响应 (Code: {getattr(_resp, 'status_code', 'Unknown')}), 重试中...")
            raise RuntimeError(f"请求返回无效数据 (Code: {_resp.status_code})")

        # 章节检测最大重做次数（答错后收集错误反馈并重新提交，直到全对）
        # work_redo_enabled=false 时为单轮模式: 提交+检查+报告成绩, 不自动重做(适用于只允许作答一次的课程)
        if bool(self.kwargs.get("work_redo_enabled", False)):
            try:
                max_retries = max(1, int(self.kwargs.get("work_max_retries", 3)))
            except (TypeError, ValueError):
                max_retries = 3
        else:
            max_retries = 0
        query_delay = self.kwargs.get("query_delay", 0)
        feedback_history = None
        last_submitted_score = None

        for attempt in range(max_retries + 1):
            if attempt > 0:
                logger.warning(
                    f"章节检测重做第 {attempt}/{max_retries} 轮，携带上一轮错误反馈重新作答")
                wait_or_cancel(2)

            # 1. 获取题目
            final_resp = {}
            questions = {}
            try:
                final_resp, questions = fetch_response_with_retry()
            except PermissionError as e:
                logger.info(f"跳过章节检测: {e}")
                return StudyResult.SUCCESS
            except Exception as e:
                if attempt > 0:
                    logger.error(f"重做轮无法获取题目(上一轮提交成绩 {last_submitted_score} 分), "
                                 f"该课程可能仅允许作答一次: {e}")
                else:
                    logger.error(f"获取章节检测题目失败, 达到最大重试次数: {e}")
                return StudyResult.ERROR

            _ORIGIN_HTML_CONTENT = final_resp.text  # 用于配合输出网页源码, 帮助修复#391错误

            # 2. 设置上一轮错误反馈（供AI重新作答时参考）
            if feedback_history and hasattr(self.tiku, 'set_work_feedback'):
                try:
                    self.tiku.set_work_feedback(feedback_history)
                    logger.debug("已将上一轮错误反馈设置到题库")
                except Exception as e:
                    logger.warning(f"设置题库错误反馈失败: {e}")

            # 3. 搜题（记录作答起始时间，避免 0 秒秒交）
            work_start_ts = time.monotonic()
            total_questions = len(questions["questions"])
            found_answers = 0
            answers = self.tiku.query_all(questions["questions"], query_delay=query_delay)

            if not isinstance(answers, list):
                logger.error("题库 query_all 返回的数据格式异常，期望列表。将采用随机答案答题")
                answers = [None] * total_questions
            elif len(answers) != total_questions:
                logger.error(
                    f"题库返回的答案数量（{len(answers)}）与题目数量（{total_questions}）不匹配，正在补齐或截断以防错位！")
                answers = list(answers) + [None] * (total_questions - len(answers))
                answers = answers[:total_questions]

            for q, res in zip(questions["questions"], answers):
                logger.debug(f"当前题目信息 -> {q}")
                answer = ""
                if not res:
                    # 随机答题
                    answer = random_answer(q["options"], q["type"])
                    q[f'answerSource{q["id"]}'] = "random"
                else:
                    # 根据响应结果选择答案
                    if q["type"] == "multiple":
                        # 多选处理
                        options_list = multi_cut(q["options"], _ORIGIN_HTML_CONTENT)
                        res_list = multi_cut(res, _ORIGIN_HTML_CONTENT)
                        if res_list is not None and options_list is not None:
                            for _a in clean_res(res_list):
                                matched = False
                                for o in options_list:
                                    if (
                                            is_subsequence(_a, o)  # 去掉各种符号和前面ABCD的答案应当是选项的子序列
                                    ):
                                        answer += o[:1]
                                        matched = True
                                        break  # 找到匹配项后立即停止，防止重复添加
                                if not matched:
                                    best_letter = best_option_by_similarity(_a, options_list, threshold=0.8)
                                    if best_letter:
                                        answer += best_letter
                            # 对答案进行排序, 否则会提交失败
                            answer = "".join(sorted(set(answer)))
                        # else 如果分割失败那么就直接到下面去随机选
                    elif q["type"] == "single":
                        # 单选也进行切割，主要是防止返回的答案有异常字符
                        options_list = multi_cut(q["options"], _ORIGIN_HTML_CONTENT)
                        if options_list is not None:
                            t_res = clean_res(res)
                            for o in options_list:
                                if is_subsequence(t_res[0], o):
                                    answer = o[:1]
                                    break
                            if not answer and t_res:
                                answer = best_option_by_similarity(t_res[0], options_list, threshold=0.8)
                    elif q["type"] == "judgement":
                        answer = "true" if self.tiku.judgement_select(res) else "false"
                    elif q["type"] == "completion":
                        if isinstance(res, list):
                            answer = "".join(res)
                        elif isinstance(res, str):
                            answer = res
                    else:
                        # 其他类型直接使用答案 （目前仅知有简答题，待补充处理）
                        answer = res

                    if not answer:  # 检查 answer 是否为空
                        logger.warning(f"找到答案但答案未能匹配 -> {res}\t随机选择答案")
                        answer = random_answer(q["options"], q["type"])  # 如果为空，则随机选择答案
                        q[f'answerSource{q["id"]}'] = "random"
                    else:
                        logger.info(f"成功获取到答案：{answer}")
                        q[f'answerSource{q["id"]}'] = "cover"
                        found_answers += 1
                # 填充答案
                q["answerField"][f'answer{q["id"]}'] = answer
                logger.info(f'{q["title"]} 填写答案为 {answer}')
            cover_rate = (found_answers / total_questions) * 100
            logger.info(f"章节检测题库覆盖率： {cover_rate:.0f}%")
            submit_low_cover = bool(getattr(self.tiku, "SUBMIT_LOW_COVER", False))
            low_cover = cover_rate < self.tiku.COVER_RATE * 100
            if self.tiku.get_submit_params() == "1":
                questions["pyFlag"] = "1"
            elif (not low_cover) or self.rollback_times >= 1 or submit_low_cover:
                if low_cover and submit_low_cover and self.rollback_times < 1:
                    logger.info(
                        f"章节检测题库覆盖率低于{self.tiku.COVER_RATE * 100:.0f}%（{cover_rate:.0f}%），"
                        "已开启 submit_low_cover，未命中题随机作答后仍提交"
                    )
                questions["pyFlag"] = ""
            else:
                questions["pyFlag"] = "1"
                logger.info(f"章节检测题库覆盖率低于{self.tiku.COVER_RATE * 100:.0f}%，不予提交")
            # 组建提交表单
            if questions["pyFlag"] == "1":
                for q in questions["questions"]:
                    questions.update(
                        {
                            f'answer{q["id"]}':
                                q["answerField"][f'answer{q["id"]}'] if q[f'answerSource{q["id"]}'] == "cover" else '',
                            f'answertype{q["id"]}': q["answerField"][f'answertype{q["id"]}'],
                        }
                    )
            else:
                for q in questions["questions"]:
                    questions.update(
                        {
                            f'answer{q["id"]}': q["answerField"][f'answer{q["id"]}'],
                            f'answertype{q["id"]}': q["answerField"][f'answertype{q["id"]}'],
                        }
                    )

            del questions["questions"]

            # 拟人作答驻留时间：避免从拉取试卷到提交仅隔百毫秒
            try:
                per_q_delay = float(self.kwargs.get("work_delay_per_question", 0.0) or 0.0)
            except (TypeError, ValueError):
                per_q_delay = 0.0
            if per_q_delay > 0 and total_questions > 0:
                target_wait = min(
                    180.0,
                    max(12.0, total_questions * random.uniform(per_q_delay * 0.75, per_q_delay * 1.25)),
                )
                elapsed_work = time.monotonic() - work_start_ts
                remain_wait = target_wait - elapsed_work
                if remain_wait > 0:
                    logger.info(f"章节测验拟人停留 {remain_wait:.1f} 秒后提交（{total_questions} 题）")
                    wait_or_cancel(remain_wait)

            # 4. 提交（继承当前账号虚拟终端档案请求头，避免同会话 UA/sec-ch-ua 版本分裂）
            work_headers = SessionManager.get_active_headers()
            work_headers.update({
                "Host": "mooc1.chaoxing.com",
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Origin": "https://mooc1.chaoxing.com",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
            })
            res = _session.post(
                "https://mooc1.chaoxing.com/mooc-ans/work/addStudentWorkNew",
                data=questions,
                headers=work_headers,
            )
            if res.status_code == 200:
                try:
                    res_json = res.json()
                except ValueError:
                    logger.error("章节检测提交返回非 JSON 响应")
                    return StudyResult.ERROR
                if res_json.get("status"):
                    logger.info(f'{"提交" if questions["pyFlag"] == "" else "保存"}答题成功 -> {res_json.get("msg", "")}')
                else:
                    logger.error(f'{"提交" if questions["pyFlag"] == "" else "保存"}答题失败 -> {res_json.get("msg", "")}')
                    return StudyResult.ERROR
            else:
                logger.error(f'{"提交" if questions["pyFlag"] == "" else "保存"}答题失败 -> {res.text}')
                return StudyResult.ERROR

            # 5. 若只是保存未提交，无法判断成绩，保持原有行为
            if questions["pyFlag"] == "1":
                return StudyResult.SUCCESS

            # 6. 提交后检查成绩：若未全部正确，则收集错误反馈并重新作答提交
            result_info = self._check_work_result(_session, _course, _job, _job_info, questions)
            if result_info is None:
                # 无法获取成绩详情（如接口异常），按原行为返回成功，避免误判失败
                return StudyResult.SUCCESS

            score = float(result_info.get("score", 0.0) or 0.0)
            unknown = int(result_info.get("unknown", 0) or 0)
            if result_info.get("all_correct", False):
                logger.info(f"章节检测全部正确（成绩 {score} 分），通过！")
                return StudyResult.SUCCESS
            if score >= 99.95:
                # 逐题比对存在格式差异或解析失配, 但满分成绩说明实际全对, 以分数为准
                if unknown > 0:
                    logger.warning(f"成绩 {score} 分达到满分, 以分数为准通过"
                                   f"（{unknown} 题答案字段未能解析, 建议人工复核）")
                else:
                    logger.info(f"逐题比对存在格式差异, 但成绩 {score} 分达到满分, 以分数为准, 通过！")
                return StudyResult.SUCCESS
            if unknown > 0:
                # 解析失配且未达满分: 判定不可信, 不触发重做, 保留已提交成绩
                logger.warning(f"{unknown} 题答案字段解析失败且成绩 {score} 分未达满分, 跳过重做判定")
                return StudyResult.SUCCESS

            # 7. 未全对：收集错误反馈，进入下一轮重做
            feedback_history = result_info.get("feedback", [])
            wrong_count = len(feedback_history)
            if attempt >= max_retries:
                # 已是最后一轮(含单轮模式), 保留已提交成绩, 不再触发无意义的重做
                logger.warning(f"章节检测有 {wrong_count}/{total_questions} 题回答错误（成绩 {score} 分），"
                               f"已保留本次成绩, 请人工检查处理")
                return StudyResult.SUCCESS
            logger.warning(
                f"章节检测有 {wrong_count}/{total_questions} 题回答错误（成绩 {score} 分），"
                f"已将错误反馈给AI，准备重新作答提交 (第 {attempt + 1}/{max_retries + 1} 轮)"
            )
            self.rollback_times += 1
            last_submitted_score = score

        # 达到最大重试次数仍未全对
        logger.error(f"章节检测重试 {max_retries + 1} 次仍未全部正确，请人工检查处理")
        return StudyResult.ERROR

    def _check_work_result(self, _session, _course, _job, _job_info, questions) -> Optional[dict]:
        """
        章节检测提交后，查询最新一次作答的成绩与对错详情，供判断是否需要重做。

        Args:
            _session: 当前会话
            _course: 课程信息
            _job: 任务点信息
            questions: 提交时使用的表单数据（含 workId / workAnswerId 等）

        Returns:
            {"all_correct": bool, "feedback": list[str], "score": float, "times": int}
            或 None（无法获取成绩详情时返回 None）
        """
        work_id = str(
            questions.get("workId", "")
            or questions.get("workRelationId", "")
            or _job["jobid"].replace("work-", "")
        )
        work_answer_id = str(questions.get("workAnswerId", "") or "")
        course_id = str(_course.get("courseId", ""))
        class_id = str(_course.get("clazzId", ""))
        cpi = str(_course.get("cpi", "") or questions.get("cpi", ""))

        # 1. 获取作答记录列表（提交后服务端异步生成记录，需稍作等待并多次重试）
        records = None
        for attempt in range(5):
            try:
                resp = _session.get(
                    "https://mooc1.chaoxing.com/mooc-ans/work/record-list",
                    params={
                        "courseId": course_id,
                        "classId": class_id,
                        "workId": work_id,
                        "workAnswerId": work_answer_id,
                        "cpi": cpi,
                        "api": "1",
                        "mooc2": "1",
                        "ut": "s",
                    },
                    timeout=20,
                )
                records = _parse_work_record_list(resp.text)
                if records:
                    break
            except Exception as e:
                logger.warning(f"获取章节检测作答记录失败 (第{attempt + 1}次): {e}")
            if attempt < 4:
                wait_or_cancel(1.5)

        if not records:
            # 兜底：重新访问题目页判断是否已通过（详情页=已提交有成绩；可编辑页=未通过可重做）
            logger.warning("无法获取章节检测作答记录，尝试通过题目页状态判断")
            try:
                resp = _session.get(
                    "https://mooc1.chaoxing.com/mooc-ans/api/work",
                    params={
                        "api": "1",
                        "workId": _job["jobid"].replace("work-", ""),
                        "jobid": _job["jobid"],
                        "originJobId": _job["jobid"],
                        "needRedirect": "true",
                        "skipHeader": "true",
                        "knowledgeid": str(_job_info.get("knowledgeid", "") or _job.get("knowledgeid", "")),
                        "ktoken": str(_job_info.get("ktoken", "") or _job.get("ktoken", "")),
                        "cpi": str(_job_info.get("cpi", "") or _job.get("cpi", "") or cpi),
                        "ut": "s",
                        "clazzId": class_id,
                        "type": "",
                        "enc": str(_job.get("enc", "")),
                        "mooc2": "1",
                        "courseid": course_id,
                    },
                    timeout=20,
                )
                html = resp.text
                if 'answerwqbid' in html:
                    # 可编辑页面：说明未全部正确，可重新作答（该判定为页面状态推断, 未核对实际成绩）
                    logger.warning("题目页仍可编辑, 推断章节检测未全部正确(未核对成绩)")
                    return {
                        "all_correct": False,
                        "feedback": [],
                        "score": 0.0,
                        "times": 0,
                    }
                elif '正确答案' in html and '我的答案' in html:
                    # 已提交详情页：解析成绩与对错并自动沉淀正确答案入本地主库
                    detail = _parse_work_record_detail(html)
                    if detail:
                        self._harvest_work_detail_to_bank(detail)
                        feedback = []
                        all_correct = True
                        unknown = 0
                        for q in detail:
                            if not q.get("parse_ok", True):
                                unknown += 1
                                all_correct = False
                                continue
                            my_ans = (q.get("my_answer") or "").strip()
                            correct_ans = (q.get("correct_answer") or "").strip()
                            if normalize_answer_text(my_ans) != normalize_answer_text(correct_ans):
                                all_correct = False
                                feedback.append(
                                    f"- 题目：{q.get('title', '')}\n"
                                    f"  题型：{q.get('type_label', '')}\n"
                                    f"  你的上次答案：{my_ans or '(空)'}\n"
                                    f"  正确答案：{correct_ans or '(空)'}"
                                )
                        m = re.search(r'本次成绩<i>([\d.]+)</i>分', html)
                        score = float(m.group(1)) if m else 0.0
                        return {
                            "all_correct": all_correct,
                            "feedback": feedback,
                            "score": score,
                            "times": 0,
                            "unknown": unknown,
                        }
                return None
            except Exception as e:
                logger.warning(f"兜底判断章节检测状态失败: {e}")
                return None

        latest_times = max(r[0] for r in records)
        latest_score = dict(records).get(latest_times, 0.0)

        # 2. 获取最新一次作答详情（含每道题对错与正确答案）
        try:
            resp = _session.get(
                "https://mooc1.chaoxing.com/mooc-ans/work/record-detail",
                params={
                    "courseId": course_id,
                    "classId": class_id,
                    "workId": work_id,
                    "workAnswerId": work_answer_id,
                    "times": str(latest_times),
                    "cpi": cpi,
                    "ut": "s",
                    "isdisplaytable": "0",
                    "firstHeader": "2",
                    "isWork": "false",
                    "workSystem": "0",
                    "api": "1",
                    "archive": "false",
                    "mooc2": "1",
                },
                timeout=20,
            )
            detail = _parse_work_record_detail(resp.text)
        except Exception as e:
            logger.warning(f"获取章节检测作答详情失败: {e}")
            return None

        if not detail:
            logger.warning("章节检测作答详情解析为空，跳过成绩检查")
            return None

        self._harvest_work_detail_to_bank(detail)

        # 3. 逐题判断对错，收集错误反馈（解析失配的题跳过并计数, 避免误判全错）
        feedback = []
        all_correct = True
        unknown = 0
        for q in detail:
            if not q.get("parse_ok", True):
                unknown += 1
                all_correct = False
                continue
            my_ans = (q.get("my_answer") or "").strip()
            correct_ans = (q.get("correct_answer") or "").strip()
            if normalize_answer_text(my_ans) != normalize_answer_text(correct_ans):
                all_correct = False
                feedback.append(
                    f"- 题目：{q.get('title', '')}\n"
                    f"  题型：{q.get('type_label', '')}\n"
                    f"  你的上次答案：{my_ans or '(空)'}\n"
                    f"  正确答案：{correct_ans or '(空)'}"
                )

        logger.debug(f"章节检测成绩: {latest_score} 分, 全部正确: {all_correct}, 错题数: {len(feedback)}, 未解析题数: {unknown}")
        return {
            "all_correct": all_correct,
            "feedback": feedback,
            "score": latest_score,
            "times": latest_times,
            "unknown": unknown,
        }

    def _harvest_work_detail_to_bank(self, detail: list[dict]) -> None:
        """章节测验查错后将解析出的正确答案自动沉淀写入本地统一主库。"""
        if not detail or not self.kwargs.get("auto_harvest_bank", False):
            return
        try:
            from api.bank_store import BankStore, resolve_bank_dir
            import os
            bank_dir = str(self.kwargs.get("bank_dir") or "").strip()
            if not bank_dir and getattr(self, "tiku", None) is not None:
                bank_dir = str(getattr(self.tiku, "bank_dir", "") or "").strip()
            resolved = resolve_bank_dir(bank_dir, prefer_existing_only=False)
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            BankStore(resolved, project_root=root).harvest_work_detail(detail)
        except Exception as exc:
            logger.debug("章节测验自动沉淀题库跳过: {}", exc)

    def _run_special_read_once(self, _session, _course, _job, _job_info) -> bool:
        from datetime import date
        import json, os
        key = (
            str(_course.get("courseId", "")),
            str(_course.get("clazzId", "")),
            str(_job.get("djobid") or _job.get("jobid") or _job.get("id") or ""),
        )
        done_set = getattr(self, "_special_read_done", None)
        lock = getattr(self, "_special_read_lock", None)
        if done_set is not None and lock is not None:
            with lock:
                if key in done_set:
                    logger.info(
                        f"专题阅读《{_job.get('title', '')}》本次运行已记录过阅读时长（次日回填），跳过重复刷"
                    )
                    return True
        # 若启用了跨重启自然日去重，检查今日是否已打点过该专题阅读
        persist_file = str(self.kwargs.get("special_read_state_file") or "").strip()
        today = date.today().isoformat()
        flat_key = "|".join(key)
        if persist_file and os.path.isfile(persist_file):
            try:
                with open(persist_file, "r", encoding="utf-8") as fp:
                    saved = json.load(fp)
                if isinstance(saved, dict) and flat_key in (saved.get(today) or []):
                    logger.info(
                        f"专题阅读《{_job.get('title', '')}》今日 ({today}) 已记录过阅读时长（次日回填），跳过重复刷"
                    )
                    if done_set is not None and lock is not None:
                        with lock:
                            done_set.add(key)
                    return True
            except Exception:
                pass

        from api.special_read import open_special_read
        wait_sec = self.kwargs.get("special_read_seconds")
        ch = self.kwargs.get("browser_channel")
        ok = open_special_read(_session, _course, _job, _job_info, wait_seconds=wait_sec, browser_channel=ch)
        if ok and done_set is not None and lock is not None:
            with lock:
                done_set.add(key)
        if ok and persist_file:
            try:
                from api.bank_store import _atomic_write_json, _interprocess_lock
                with _interprocess_lock(persist_file):
                    saved = {}
                    if os.path.isfile(persist_file):
                        with open(persist_file, "r", encoding="utf-8") as fp:
                            saved = json.load(fp)
                    if not isinstance(saved, dict):
                        saved = {}
                    today_list = list(saved.get(today) or [])
                    if flat_key not in today_list:
                        today_list.append(flat_key)
                    # 仅保留今日记录，自动清理历史天
                    _atomic_write_json(persist_file, {today: today_list})
            except Exception:
                pass
        return ok

    def study_read(self, _course, _job, _job_info) -> StudyResult:
        """
        阅读任务学习。
        普通阅读：调用 /ananas/job/readv2 完成任务点。
        专题阅读（readjobv2，无顶层 jobid）：旧接口无效，改走阅读门户
        记录当天阅读时长；平台按次日回填完成状态，详见 api/special_read.py。
        """
        _session = SessionManager.get_session()
        if _job.get("special"):
            logger.info(f"识别为专题阅读任务: {_job.get('title', '')}，改走阅读门户记录阅读时长")
            try:
                if self._run_special_read_once(_session, _course, _job, _job_info):
                    logger.info("专题阅读已记录当天阅读时长（平台次日更新完成状态）")
                    return StudyResult.SUCCESS
            except Exception as exc:
                logger.warning(f"专题阅读处理失败: {exc}")
            logger.error("专题阅读任务未能在自动阅读页留下记录，请按上方提示手动打开阅读页并停留")
            return StudyResult.ERROR
        try:
            read_delay = float(self.kwargs.get("doc_read_delay", 0.0) or 0.0)
        except (TypeError, ValueError):
            read_delay = 0.0
        if read_delay > 0:
            stay = random.uniform(read_delay * 0.7, read_delay * 1.3)
            logger.info("普通阅读任务拟人停留 {:.1f} 秒后提交", stay)
            wait_or_cancel(stay)
        _resp = _session.get(
            url="https://mooc1.chaoxing.com/ananas/job/readv2",
            params={
                "jobid": _job["jobid"],
                "knowledgeid": _job_info["knowledgeid"],
                "jtoken": _job["jtoken"],
                "courseid": _course["courseId"],
                "clazzid": _course["clazzId"],
            },
        )
        if _resp.status_code != 200:
            logger.error(f"阅读任务学习失败 -> [{_resp.status_code}]")
            return StudyResult.ERROR
        try:
            _resp_json = _resp.json()
        except Exception:
            logger.error("阅读任务学习失败 -> 响应不是 JSON")
            return StudyResult.ERROR
        _msg = str(_resp_json.get("msg", ""))
        if _resp_json.get("status") or "已完成" in _msg or "已经完成" in _msg:
            logger.info(f"阅读任务学习 -> {_msg}")
            return StudyResult.SUCCESS
        # 兼容 read 卡片标记遗漏的情况：旧接口报参数无效时按专题阅读再尝试一次
        if "无效" in _msg or "illegal" in _msg.lower():
            logger.warning(f"阅读任务学习 -> {_msg}，按专题阅读(readjobv2)重试")
            try:
                if self._run_special_read_once(_session, _course, _job, _job_info):
                    logger.info("专题阅读已记录当天阅读时长（平台次日更新完成状态）")
                    return StudyResult.SUCCESS
            except Exception as exc:
                logger.warning(f"专题阅读处理失败: {exc}")
            logger.error("专题阅读任务未能自动记录，请检查阅读页或手动打开阅读页停留")
            return StudyResult.ERROR
        logger.error(f"阅读任务学习失败 -> {_msg}")
        return StudyResult.ERROR

    def _send_monitor_heartbeat(self, course, point):
        """
        发送章节监控心跳包到 detect.chaoxing.com。

        模拟真实浏览器的 JSONP 打点请求，佐证访问行为的真人属性。

        Args:
            course: 课程信息字典
            point: 当前章节信息字典
        """
        version = get_timestamp()
        callback = f"jsonp{secrets.randbelow(10**21 - 10**20) + 10**20}"
        params = {
            "version": version,
            "refer": "http://i.mooc.chaoxing.com",
            "from": "",
            "fid": self.get_fid(),
            "jsoncallback": callback,
            "t": get_timestamp(),
        }
        course_enc = ""
        cache = getattr(self, "_course_enc_cache", None)
        if isinstance(cache, dict):
            course_enc = str(
                cache.get((str(course.get("courseId") or ""), str(course.get("clazzId") or ""))) or ""
            )
        enc_part = f"&enc={course_enc}" if course_enc else ""
        referer_url = (
            f"https://mooc1.chaoxing.com/mycourse/studentstudy?"
            f"chapterId={point['id']}&courseId={course['courseId']}"
            f"&clazzid={course['clazzId']}&cpi={course['cpi']}{enc_part}&mooc2=1"
        )
        try:
            session = SessionManager.get_session()
            resp = session.get(
                "https://detect.chaoxing.com/api/monitor",
                params=params,
                headers={"Referer": referer_url},
                timeout=5,
            )
            logger.trace(f"Monitor heartbeat sent -> {resp.status_code}")
        except Exception as e:
            logger.trace(f"Monitor heartbeat failed (non-critical): {e}")

    def study_emptypage(self, _course, point):
        _session = SessionManager.get_session()
        # &cpi=0&verificationcode=&mooc2=1&microTopicId=0&editorPreview=0
        _resp = _session.get(
            url="https://mooc1.chaoxing.com/mooc-ans/mycourse/studentstudyAjax",
            params={
                "courseId": _course["courseId"],
                "clazzid": _course["clazzId"],
                "chapterId": point["id"],
                "cpi": _course["cpi"],
                "verificationcode": "",
                "mooc2": 1,
                "microTopicId": 0,
                "editorPreview": 0,
            },
            timeout=8,
        )
        if _resp.status_code != 200:
            logger.error(f"空页面任务失败 -> [{_resp.status_code}]{point['title']}")
            return StudyResult.ERROR
        else:
            logger.info(f"空页面任务完成 -> {point['title']}")
            return StudyResult.SUCCESS

    def _access_chapter_for_count(self, _course, point):
        _session = SessionManager.get_session()
        # &cpi=0&verificationcode=&mooc2=1&microTopicId=0&editorPreview=0
        _resp = _session.get(
            url="https://mooc1.chaoxing.com/mooc-ans/mycourse/studentstudyAjax",
            params={
                "courseId": _course["courseId"],
                "clazzid": _course["clazzId"],
                "chapterId": point["id"],
                "cpi": _course["cpi"],
                "verificationcode": "",
                "mooc2": 1,
                "microTopicId": 0,
                "editorPreview": 0,
            },
            timeout=8,
        )
        if _resp.status_code != 200:
            logger.error(f"章节访问失败 -> [{_resp.status_code}]{point['title']}")
            return None
        else:
            logger.info(f"章节访问成功 -> {point['title']}")
            return _resp.text

    def _extract_and_send_setlog(self, html_text):
        """
        从 studentstudyAjax 返回的 HTML 中提取 setlog URL 并执行。

        该 URL 包含服务端生成的 encode 参数，是记录章节学习次数的关键 API。

        Args:
            html_text: studentstudyAjax 返回的 HTML 内容
        """
        match = re.search(
            r'<script[^>]+src="(https://fystat-ans\.chaoxing\.com/log/setlog[^"]+)"',
            html_text
        )
        if not match:
            logger.trace("未在响应中找到 setlog URL")
            return

        setlog_url = match.group(1)
        try:
            session = SessionManager.get_session()
            resp = session.get(setlog_url, timeout=5)
            logger.trace(f"Setlog sent -> {resp.status_code}")
        except Exception as e:
            logger.trace(f"Setlog failed (non-critical): {e}")

    def increase_chapter_learning_count(self, course, points, target_count):
        """
        增加课程章节学习次数。

        循环遍历课程的所有章节，每访问一个章节页面：
        1. 调 studentstudyAjax 获取页面 HTML（含服务端生成的 setlog URL）
        2. 提取并执行 setlog URL（记录学习次数）
        3. 立即发送 monitor 心跳包（模拟 fn() 首次心跳）
        4. 停留 30 秒（模拟前端 setInterval(fn, 30000) 的间隔）
        5. 再次发送 monitor 心跳包（模拟 30s 后的第二次心跳）
        6. 计数器 +1，继续下一个章节

        Args:
            course: 课程信息字典
            points: 课程所有章节列表
            target_count: 目标总次数

        Returns:
            StudyResult: 操作结果
        """
        total = 0
        consecutive_failures = 0
        max_consecutive_failures = 10
        logger.info(f"开始增加章节学习次数, 目标总次数: {target_count}, 章节数: {len(points)}")
        if not points:
            logger.warning("章节列表为空, 跳过章节学习次数增加")
            return StudyResult.SUCCESS
        while total < target_count:
            for point in points:
                if total >= target_count:
                    break
                self.rate_limiter.limit_rate(random_time=True, random_min=0, random_max=0.2)
                html_text = self._access_chapter_for_count(course, point)
                if not html_text:
                    logger.error(f"章节学习次数增加失败, 当前章节: {point['title']}")
                    consecutive_failures += 1
                    if consecutive_failures >= max_consecutive_failures:
                        logger.error(
                            f"章节学习次数增加连续失败 {consecutive_failures} 次, 终止任务"
                        )
                        return StudyResult.ERROR
                    continue

                consecutive_failures = 0

                # 第 1 步：从 HTML 中提取 setlog URL 并执行（真正的计次 API）
                self._extract_and_send_setlog(html_text)

                # 第 2 步：立即发送 monitor 心跳包（模拟 fn()）
                self._send_monitor_heartbeat(course, point)

                # 第 3 步：停留 30 秒（模拟前端 setInterval 间隔）
                wait_or_cancel(30)

                # 第 4 步：再次发送 monitor 心跳包（模拟 setInterval 触发的第二次心跳）
                self._send_monitor_heartbeat(course, point)

                total += 1
                logger.info(f"章节学习次数进度: {total}/{target_count}")
        logger.info(f"章节学习次数增加完成, 共完成: {total} 次")
        return StudyResult.SUCCESS
