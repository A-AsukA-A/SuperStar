# -*- coding: utf-8 -*-
"""学习通课程独立作业（mooc2/work/list -> dowork / view）解析与暂存/提交支持。

核心特点：
1. 严格区分「暂存草稿（pyFlag=1）」与「正式提交（pyFlag=""）」，默认仅暂存草稿。
2. 正确处理随机选项乱序（randomOptions）：选项页面显示字母（A/B/C/D）与真实提交值
   （span[data]）分开保存；查题库和问 AI 时按真实 submit_value 排序，保证跨账号命中同一题库，
   并在前端核查视图中反向映射回页面显示字母与选项内容。
3. 支持实时读取学习通已暂存草稿（input#answer{qid} / textarea）与只读 view 页面（已完成/已截止）。
"""

from __future__ import annotations

import html as _html
import re
import urllib.parse
from typing import Any, Optional

import requests
from bs4 import BeautifulSoup

from api.decode import FontDecoder, _extract_choices, _extract_title
from api.logger import logger
from api.question_bank import normalize_answer

DEFAULT_CHAOXING_ORIGIN = "https://mooc1.chaoxing.com"

ALLOWED_CHAOXING_HOSTS = {
    "mooc1.chaoxing.com",
    "mooc2-ans.chaoxing.com",
    "mooc1-1.chaoxing.com",
    "mooc1-2.chaoxing.com",
    "mooc1-api.chaoxing.com",
    "mooc1.xuexitong.com",
    "mooc2-ans.xuexitong.com",
    "mooc1-1.xuexitong.com",
    "mooc1-2.xuexitong.com",
    "mooc1-api.xuexitong.com",
}

_ALLOWED_HOST_RE = re.compile(
    r"^mooc\d*(?:-\d+|-ans|-api)?\.(?:chaoxing|xuexitong)\.com$",
    re.I,
)

QTYPE_CODE_MAP = {
    "0": "single",
    "1": "multiple",
    "2": "completion",
    "3": "judgement",
    "4": "shortanswer",
}

QTYPE_NAME_FALLBACK = {
    "单选题": "single",
    "多选题": "multiple",
    "填空题": "completion",
    "判断题": "judgement",
    "简答题": "shortanswer",
}

OBJECTIVE_TYPES = {"single", "multiple", "judgement"}


def is_allowed_chaoxing_host(host: str) -> bool:
    """校验主机名是否属于受信任的学习通作业域名（兼容 chaoxing.com 与 xuexitong.com 节点）。"""
    clean_host = str(host or "").strip().lower()
    if not clean_host:
        return False
    return clean_host in ALLOWED_CHAOXING_HOSTS or bool(_ALLOWED_HOST_RE.fullmatch(clean_host))


def normalize_chaoxing_origin(host_or_url: str) -> str:
    """将域名或 URL 规范化为受信任的学习通 Origin（如 https://mooc1.xuexitong.com）。"""
    raw = str(host_or_url or "").strip().rstrip("/")
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"https://{raw}"
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("非法的学习通域名协议")
    host = (parsed.hostname or "").lower()
    if not is_allowed_chaoxing_host(host):
        raise ValueError(f"不允许访问非学习通域名: {host}")
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{host}{port}"


def origin_of_chaoxing_url(url: str, fallback: str = DEFAULT_CHAOXING_ORIGIN) -> str:
    """从 URL 中安全提取受信任的学习通 Origin，无法解析或不在白名单时回退到默认域名。"""
    raw = str(url or "").strip()
    if not raw:
        return fallback
    try:
        return normalize_chaoxing_origin(raw) or fallback
    except ValueError:
        return fallback


def validate_chaoxing_url(url: str) -> str:
    """校验 URL 必须是受信任的 learning/chaoxing/xuexitong 域名，防止 SSRF。"""
    clean = str(url or "").strip()
    if not clean:
        raise ValueError("缺少作业页面地址")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("非法的作业地址协议")
    host = (parsed.hostname or "").lower()
    if not is_allowed_chaoxing_host(host):
        raise ValueError(f"不允许访问非学习通域名: {host}")
    return clean


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _strip_html_tags(text: str) -> str:
    return _clean_text(re.sub(r"<[^>]+>", " ", str(text or "")))


def is_login_redirect(resp: requests.Response) -> bool:
    final_url = str(getattr(resp, "url", "") or "").lower()
    return (
        "passport2.chaoxing.com" in final_url
        or "passport2.xuexitong.com" in final_url
        or "<title>用户登录" in (getattr(resp, "text", "") or "")
    )


_is_login_redirect = is_login_redirect


def fetch_course_work_enc(
    session: requests.Session,
    course_id: str,
    clazz_id: str,
    cpi: str,
    *,
    host: str = "",
) -> tuple[str, str]:
    """进入课程外层壳页提取 workEnc 与 Referer URL（支持自适应机构/学习通域名）。"""
    entry_origin = normalize_chaoxing_origin(host) if host else DEFAULT_CHAOXING_ORIGIN
    resp = session.get(
        f"{entry_origin}/visit/stucoursemiddle",
        params={
            "courseid": str(course_id),
            "clazzid": str(clazz_id),
            "cpi": str(cpi),
            "ismooc2": "1",
            "v": "2",
        },
        timeout=15,
    )
    if _is_login_redirect(resp):
        raise ValueError("当前账号 Cookie 已过期，请重新扫码登录")
    if resp.status_code != 200:
        raise ValueError(f"进入课程页失败（HTTP {resp.status_code}）")

    soup = BeautifulSoup(resp.text, "lxml")
    inp = soup.find("input", id="workEnc") or soup.find("input", attrs={"name": "workEnc"})
    work_enc = str(inp.get("value") or "").strip() if inp else ""
    if not work_enc:
        m = re.search(r'workEnc["\']?\s*(?:value=|:|=)\s*["\']?([0-9a-fA-F]{16,64})', resp.text)
        if m:
            work_enc = m.group(1)
    if not work_enc:
        raise ValueError("未能从课程页获取作业列表校验参数（workEnc）")
    return work_enc, str(getattr(resp, "url", "") or "")


def parse_homework_list_html(html_text: str, base_url: str) -> list[dict[str, Any]]:
    """解析 mooc2/work/list HTML，返回课程独立作业列表。"""
    soup = BeautifulSoup(html_text or "", "lxml")
    lis = soup.select("div.bottomList ul li") or soup.select("ul li[data]")
    items: list[dict[str, Any]] = []
    for li in lis:
        raw_data = str(li.attrs.get("data") or "").strip()
        task_url = urllib.parse.urljoin(base_url, _html.unescape(raw_data)) if raw_data else ""

        title_el = (
            li.select_one("p.overHidden2")
            or li.select_one("div.right-content p")
            or li.select_one("p")
        )
        title = _clean_text(title_el.get_text(" ", strip=True)) if title_el else ""

        status_el = li.select_one("p.status") or li.select_one("span.status")
        status_text = _clean_text(status_el.get_text(" ", strip=True)) if status_el else ""

        time_el = li.select_one("div.time") or li.select_one("span.time") or li.select_one("p.time")
        remaining_time = _clean_text(time_el.get_text(" ", strip=True)) if time_el else ""

        full_text = _clean_text(li.get_text(" ", strip=True))
        if not title:
            title = full_text[:80]
        if not status_text:
            for kw in ("未交", "未提交", "待批阅", "已完成", "未开始", "已过期", "已截止", "重做"):
                if kw in full_text:
                    status_text = kw
                    break
        if not remaining_time:
            tm = re.search(r"(剩余[^\s]+)", full_text)
            if tm:
                remaining_time = tm.group(1)

        parsed_u = urllib.parse.urlparse(task_url)
        qs = urllib.parse.parse_qs(parsed_u.query)
        work_id = (qs.get("workId") or qs.get("workid") or [""])[0]
        answer_id = (qs.get("answerId") or qs.get("answerid") or ["0"])[0]
        host = (parsed_u.hostname or "").lower()
        is_standard = bool(task_url and is_allowed_chaoxing_host(host) and "/work/" in parsed_u.path)

        if any(k in status_text for k in ("未交", "未提交", "重做")):
            status_code = "unsubmitted"
        elif "待批阅" in status_text:
            status_code = "grading"
        elif "已完成" in status_text:
            status_code = "completed"
        elif "未开始" in status_text:
            status_code = "not_started"
        elif any(k in status_text for k in ("过期", "截止")):
            status_code = "expired"
        else:
            status_code = "other"

        if not work_id:
            active_id = (qs.get("activeId") or [""])[0]
            work_id = f"act_{active_id}" if active_id else f"idx_{len(items)}"

        items.append(
            {
                "work_id": str(work_id),
                "answer_id": str(answer_id),
                "title": title,
                "status_text": status_text or "未知",
                "status_code": status_code,
                "remaining_time": remaining_time,
                "task_url": task_url,
                "is_standard_work": is_standard,
                "can_attempt": is_standard and status_code == "unsubmitted",
            }
        )
    return items


def fetch_course_homeworks(
    session: requests.Session,
    course_id: str,
    clazz_id: str,
    cpi: str,
    *,
    host: str = "",
) -> list[dict[str, Any]]:
    """拉取指定课程下的独立作业列表（纯只读 GET，自动适配 chaoxing.com / xuexitong.com 作业域名）。"""
    work_enc, referer = fetch_course_work_enc(session, course_id, clazz_id, cpi, host=host)
    list_origin = normalize_chaoxing_origin(host) if host else origin_of_chaoxing_url(referer)
    list_url = f"{list_origin}/mooc2/work/list"
    resp = session.get(
        list_url,
        params={
            "courseId": str(course_id),
            "classId": str(clazz_id),
            "cpi": str(cpi),
            "ut": "s",
            "enc": work_enc,
        },
        headers={"Referer": referer} if referer else None,
        timeout=15,
    )
    if _is_login_redirect(resp):
        raise ValueError("当前账号 Cookie 已过期，请重新扫码登录")
    if resp.status_code != 200:
        raise ValueError(f"拉取课程作业列表失败（HTTP {resp.status_code}）")
    return parse_homework_list_html(resp.text, str(getattr(resp, "url", "") or list_url))


def _map_submit_to_display(
    q_type: str,
    submit_value: str,
    options: list[dict[str, str]],
) -> str:
    """将表单里的原始答案值（如乱序 data="C" 或 "true"）转成页面显示文案（如 "A" 或 "正确"）。"""
    raw = str(submit_value or "").strip()
    if not raw:
        return ""
    if q_type == "judgement":
        low = raw.lower()
        if low == "true":
            return "正确"
        if low == "false":
            return "错误"
        return normalize_answer(raw, "judgement")
    if q_type == "single":
        for opt in options:
            if opt["submit_value"].upper() == raw.upper():
                return opt["display_letter"]
        return raw.upper()
    if q_type == "multiple":
        sub_chars = [ch.upper() for ch in re.sub(r"[\s,，、;；]+", "", raw)]
        sub_set = set(sub_chars)
        display_letters = [
            opt["display_letter"]
            for opt in options
            if opt["submit_value"].upper() in sub_set
        ]
        if display_letters:
            return "".join(display_letters)
        return "".join(sorted(sub_set))
    return raw


def _extract_stem_from_qli(q_div, font_decoder) -> tuple[str, str]:
    """提取题干（返回 ai_title 含 <img> 供多模态识别，以及 plain_title 纯文本供 UI 展示）。"""
    h3 = q_div.find("h3", class_="mark_name") or q_div.find("h3")
    if not h3:
        return "", ""
    # 有些题目（例如写作题）把正文放在 h3 后的同级 <p> 中
    raw_ai = _extract_title(h3, font_decoder)
    if len(_strip_html_tags(raw_ai)) <= 12:
        extra_ps = [
            _extract_title(p, font_decoder)
            for p in q_div.find_all("p", recursive=False)
        ]
        extra_joined = " ".join(x for x in extra_ps if x.strip())
        if extra_joined:
            raw_ai = f"{raw_ai} {extra_joined}".strip()
    # 去掉题号前缀如 "1. (单选题, 1.5分)" 用于展示和清洗，保留原信息
    plain = _clean_text(re.sub(r"<img[^>]*>", "[图片]", raw_ai))
    return raw_ai.strip(), plain


def parse_homework_page(html_text: str, final_url: str) -> dict[str, Any]:
    """解析独立作业页面：自动识别可作答（dowork）、只读查看（view）或不支持页面。"""
    soup = BeautifulSoup(html_text or "", "lxml")
    font_decoder = None
    if soup.find("style", id="cxSecretStyle"):
        try:
            font_decoder = FontDecoder(html_text)
        except Exception as exc:
            logger.warning(f"作业页字体解密初始化失败: {exc}")

    page_title = ""
    h2 = soup.select_one("h2.mark_title") or soup.select_one(".mark_title") or soup.find("title")
    if h2:
        page_title = _clean_text(h2.get_text(" ", strip=True))

    form = soup.find("form", id="submitForm") or soup.find("form")
    is_dowork = bool(form and form.get("action") and "addStudentWork" in str(form.get("action")))

    if not is_dowork:
        return _parse_homework_view(soup, final_url, page_title, font_decoder)

    # 提取非答案隐藏字段
    form_fields: dict[str, str] = {}
    for inp in form.find_all("input"):
        name = str(inp.get("name") or "").strip()
        if not name:
            continue
        if name.startswith(("answer", "answertype", "tiankongsize", "answerEditor")):
            continue
        form_fields[name] = str(inp.get("value") or "")

    # 解析所有题目
    q_divs = soup.select("div.questionLi") or soup.select("div.singleQuesId")
    questions: list[dict[str, Any]] = []
    qids_order: list[str] = []

    for idx, q_div in enumerate(q_divs, 1):
        qid = str(q_div.attrs.get("data") or "").strip()
        if not qid:
            m_id = re.search(r"(\d{5,})", str(q_div.attrs.get("id") or ""))
            qid = m_id.group(1) if m_id else ""
        if not qid:
            continue
        qids_order.append(qid)

        type_inp = q_div.find("input", attrs={"name": f"answertype{qid}"})
        type_code = str(type_inp.get("value") or "").strip() if type_inp else ""
        type_name = str(q_div.attrs.get("typename") or "").strip()
        q_type = QTYPE_CODE_MAP.get(type_code) or QTYPE_NAME_FALLBACK.get(type_name) or "unsupported"

        ai_title, plain_title = _extract_stem_from_qli(q_div, font_decoder)

        # 提取选项（保留屏幕顺序 + 真实提交值 data）
        options: list[dict[str, str]] = []
        if q_type in ("single", "multiple", "judgement"):
            opt_rows = q_div.select("div.stem_answer div.answerBg")
            for opt_idx, row in enumerate(opt_rows):
                span = row.find("span", attrs={"data": True})
                disp = _clean_text(span.get_text(" ", strip=True)) if span else chr(65 + opt_idx)
                sub_val = str(span.get("data") or disp).strip() if span else disp
                p_div = row.find("div", class_="answer_p")
                opt_text = _extract_choices(p_div, font_decoder) if p_div else _extract_choices(row, font_decoder)
                opt_plain = _clean_text(re.sub(r"<img[^>]*>", "[图片]", opt_text))
                options.append(
                    {
                        "display_letter": disp,
                        "submit_value": sub_val,
                        "text": opt_text,
                        "plain_text": opt_plain,
                    }
                )

        # 按真实 submit_value 排序构造 canonical_options_str（屏蔽选项乱序，统一题库哈希与 AI 字母）
        canonical_options_str = ""
        if q_type in ("single", "multiple") and options:
            canon_lines = [
                f"{opt['submit_value'].upper()}. {opt['text']}"
                for opt in sorted(options, key=lambda o: o["submit_value"].upper())
            ]
            canonical_options_str = "\n".join(canon_lines)

        # 读取当前在学习通上已经暂存的答案
        current_answer = ""
        blank_count = 0
        blank_values: list[str] = []
        if q_type == "completion":
            tk_inp = q_div.find("input", attrs={"name": f"tiankongsize{qid}"})
            try:
                blank_count = int(tk_inp.get("value") or 0) if tk_inp else 0
            except ValueError:
                blank_count = 0
            for b_idx in range(1, max(blank_count, 0) + 1):
                ta = q_div.find("textarea", attrs={"name": f"answerEditor{qid}{b_idx}"}) or q_div.find(
                    "input", attrs={"name": f"answerEditor{qid}{b_idx}"}
                )
                val = _strip_html_tags(ta.get_text() if ta and ta.name == "textarea" else (ta.get("value") if ta else ""))
                blank_values.append(val)
            if any(blank_values):
                current_answer = " | ".join(blank_values)
        else:
            ans_el = q_div.find(["input", "textarea"], attrs={"name": f"answer{qid}"})
            if ans_el is not None:
                if ans_el.name == "textarea":
                    current_answer = _strip_html_tags(ans_el.get_text())
                else:
                    current_answer = str(ans_el.get("value") or "").strip()

        display_saved = _map_submit_to_display(q_type, current_answer, options)
        questions.append(
            {
                "id": qid,
                "index": idx,
                "type_code": type_code,
                "type": q_type,
                "type_name": type_name or q_type,
                "title": ai_title,
                "plain_title": plain_title,
                "options": options,
                "canonical_options": canonical_options_str,
                "blank_count": blank_count,
                "blank_values": blank_values,
                "saved_submit_value": current_answer,
                "saved_display_answer": display_saved,
                "is_answered": bool(current_answer.strip()),
            }
        )

    answered_count = sum(1 for q in questions if q["is_answered"])
    return {
        "page_kind": "dowork",
        "title": page_title,
        "final_url": final_url,
        "form_action": str(form.get("action") or ""),
        "form_method": str(form.get("method") or "post").lower(),
        "form_fields": form_fields,
        "question_ids": qids_order,
        "random_options": str(form_fields.get("randomOptions") or "").lower() == "true",
        "total_questions": len(questions),
        "answered_count": answered_count,
        "unanswered_count": len(questions) - answered_count,
        "questions": questions,
    }


def _parse_homework_view(
    soup: BeautifulSoup,
    final_url: str,
    page_title: str,
    font_decoder,
) -> dict[str, Any]:
    """解析只读查看页（/mooc2/work/view，已完成或已截止作业，提取总分、满分与每题批阅结果）。"""
    q_divs = soup.select("div.questionLi") or soup.select("div.singleQuesId")
    questions: list[dict[str, Any]] = []
    score_el = (
        soup.select_one(".resultNum")
        or soup.select_one("span.scoreNum")
        or soup.select_one(".score")
    )
    total_score = _clean_text(score_el.get_text(" ", strip=True)) if score_el else ""
    info_el = soup.select_one(".infoHead")
    info_text = _clean_text(info_el.get_text(" ", strip=True)) if info_el else ""
    full_m = re.search(r"满分\s*[：:]\s*(\d+(?:\.\d+)?)", info_text)
    full_score = full_m.group(1) if full_m else ""

    for idx, q_div in enumerate(q_divs, 1):
        qid = str(q_div.attrs.get("data") or "").strip() or str(idx)
        ai_title, plain_title = _extract_stem_from_qli(q_div, font_decoder)
        type_match = re.search(r"[（(]\s*(单选题|多选题|判断题|填空题|简答题|写作题)", plain_title)
        type_name = type_match.group(1) if type_match else "题目"
        q_type = QTYPE_NAME_FALLBACK.get(type_name, "unsupported")

        options: list[dict[str, str]] = []
        for opt_idx, li in enumerate(q_div.select("ul.mark_letter li")):
            raw_opt = _extract_choices(li, font_decoder)
            m_let = re.match(r"^([A-Ha-h])\s*[.、:：]\s*(.*)$", raw_opt)
            disp = m_let.group(1).upper() if m_let else chr(65 + opt_idx)
            body = m_let.group(2) if m_let else raw_opt
            options.append(
                {
                    "display_letter": disp,
                    "submit_value": disp,
                    "text": body,
                    "plain_text": _clean_text(re.sub(r"<img[^>]*>", "[图片]", body)),
                }
            )

        # 提取我的答案 / 正确答案 / 单题得分 / 对错
        my_ans = ""
        correct_ans = ""
        question_score = ""
        is_correct: Optional[bool] = None
        mark_box = q_div.select_one("div.mark_answer")
        if mark_box:
            q_score_el = mark_box.select_one(".mark_score") or mark_box.select_one(".totalScore")
            if q_score_el:
                question_score = _clean_text(q_score_el.get_text(" ", strip=True))
            my_el = mark_box.select_one(".stuAnswerContent") or mark_box.select_one(".myAnswerContent")
            if my_el:
                my_ans = _clean_text(my_el.get_text(" ", strip=True)).strip(" ;；")
            ca_el = mark_box.select_one(".rightAnswerContent") or mark_box.select_one(".correctAnswer")
            if ca_el:
                correct_ans = _clean_text(ca_el.get_text(" ", strip=True)).strip(" ;；")
            box_txt = mark_box.get_text("\n")
            if font_decoder:
                try:
                    box_txt = font_decoder.decode(box_txt)
                except Exception:
                    pass
            if not my_ans:
                mm = re.search(
                    r"我的答案[ \t]*[：:][ \t]*\n?[ \t]*(.+?)(?=\n|正确答案|参考答案|答案解析|得分|$)",
                    box_txt,
                )
                if mm:
                    my_ans = _clean_text(mm.group(1)).strip(" ;；")
            if not correct_ans:
                cm = re.search(
                    r"(?:正确答案|参考答案)[ \t]*[：:][ \t]*\n?[ \t]*(.+?)(?=\n|答案解析|得分|$)",
                    box_txt,
                )
                if cm:
                    correct_ans = _clean_text(cm.group(1)).strip(" ;；")
            classes = {c for tag in mark_box.find_all(True) for c in (tag.get("class") or [])}
            if classes & {"marking_cuo", "cuo", "marking_bandui", "bandui"}:
                is_correct = False
            elif classes & {"marking_dui", "dui"}:
                is_correct = True
            elif question_score:
                sm = re.search(r"(\d+(?:\.\d+)?)", question_score)
                fm = re.search(r"[（(][^）)]*?(\d+(?:\.\d+)?)\s*分[)）]", plain_title)
                if sm and fm and "待批阅" not in box_txt:
                    try:
                        sc, fl = float(sm.group(1)), float(fm.group(1))
                        if fl > 0:
                            is_correct = sc >= fl
                    except ValueError:
                        pass

        questions.append(
            {
                "id": qid,
                "index": idx,
                "type_code": "",
                "type": q_type,
                "type_name": type_name,
                "title": ai_title,
                "plain_title": plain_title,
                "options": options,
                "canonical_options": "",
                "blank_count": 0,
                "blank_values": [],
                "saved_submit_value": my_ans,
                "saved_display_answer": my_ans,
                "correct_answer": correct_ans,
                "question_score": question_score,
                "is_correct": is_correct,
                "is_answered": bool(my_ans),
            }
        )

    answered_count = sum(1 for q in questions if q["is_answered"])
    correct_count = sum(1 for q in questions if q["is_correct"] is True)
    wrong_count = sum(1 for q in questions if q["is_correct"] is False)
    return {
        "page_kind": "view" if questions else "unsupported",
        "title": page_title,
        "final_url": final_url,
        "total_score": total_score,
        "full_score": full_score,
        "correct_count": correct_count,
        "wrong_count": wrong_count,
        "total_questions": len(questions),
        "answered_count": answered_count,
        "unanswered_count": len(questions) - answered_count,
        "questions": questions,
    }


def fetch_and_parse_homework(session: requests.Session, task_url: str) -> tuple[dict[str, Any], str]:
    """只读 GET 作业页面并解析全部题目及当前已暂存/已提交答案。"""
    clean_url = validate_chaoxing_url(task_url)
    resp = session.get(clean_url, timeout=15)
    if _is_login_redirect(resp):
        raise ValueError("当前账号 Cookie 已过期，请重新扫码登录")
    if resp.status_code != 200:
        raise ValueError(f"打开作业页面失败（HTTP {resp.status_code}）")
    final_url = str(getattr(resp, "url", "") or clean_url)
    parsed = parse_homework_page(resp.text, final_url)
    return parsed, resp.text


def build_homework_submit_payload(
    parsed: dict[str, Any],
    answers_by_qid: dict[str, Any],
    *,
    submit: bool = False,
    version: int = 1,
) -> tuple[str, dict[str, str]]:
    """构造新版独立作业（addStudentWorkNewWeb）的保存草稿 / 正式提交请求。"""
    if parsed.get("page_kind") != "dowork":
        raise ValueError("该作业页面不可作答（可能已截止或已提交）")

    py_flag = "" if submit else "1"
    ver = max(1, int(version or 1))
    action_url = validate_chaoxing_url(urllib.parse.urljoin(parsed["final_url"], parsed["form_action"]))
    sep = "&" if "?" in action_url else "?"
    query_parts = []
    if not submit:
        query_parts.append("pyFlag=1")
    query_parts.extend(["ua=pc", "formType=post", "saveStatus=1", f"version={ver}"])
    ajax_url = f"{action_url}{sep}{'&'.join(query_parts)}"

    data: dict[str, str] = dict(parsed.get("form_fields") or {})
    qids = parsed.get("question_ids") or [q["id"] for q in parsed.get("questions") or []]
    data["answerwqbid"] = ",".join(qids) + ("," if qids else "")
    data["pyFlag"] = py_flag

    for q in parsed.get("questions") or []:
        qid = q["id"]
        q_type = q["type"]
        if q.get("type_code") != "":
            data[f"answertype{qid}"] = str(q["type_code"])

        if q_type == "completion" and q.get("blank_count", 0) > 0:
            blank_count = int(q["blank_count"])
            data[f"tiankongsize{qid}"] = str(blank_count)
            provided = answers_by_qid.get(qid)
            if isinstance(provided, list):
                vals = [str(x or "") for x in provided]
            elif isinstance(provided, str) and provided.strip():
                parts = [p.strip() for p in re.split(r"\n|#|\|", provided) if p.strip()]
                vals = parts if len(parts) == blank_count else [provided.strip()]
            else:
                vals = list(q.get("blank_values") or [])
            for b_idx in range(1, blank_count + 1):
                val = vals[b_idx - 1] if b_idx - 1 < len(vals) else ""
                data[f"answerEditor{qid}{b_idx}"] = val
        else:
            if qid in answers_by_qid and answers_by_qid[qid] is not None:
                data[f"answer{qid}"] = str(answers_by_qid[qid])
            else:
                # 保留原有暂存答案，避免覆盖学生手写内容
                data[f"answer{qid}"] = str(q.get("saved_submit_value") or "")

    return ajax_url, data


def save_or_submit_homework(
    session: requests.Session,
    parsed: dict[str, Any],
    answers_by_qid: dict[str, Any],
    *,
    submit: bool = False,
    version: int = 1,
) -> dict[str, Any]:
    """执行独立作业暂存草稿（默认 submit=False）或正式提交（submit=True）。"""
    origin = origin_of_chaoxing_url(parsed.get("final_url", ""))
    common_headers = {
        "Referer": parsed["final_url"],
        "Origin": origin,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    if submit:
        # 正式提交前按官网顺序走 /work/validate 校验；遇异常或验证码立即停机不硬闯
        fields = parsed.get("form_fields") or {}
        try:
            vr = session.get(
                f"{origin}/mooc-ans/work/validate",
                params={
                    "courseId": fields.get("courseId", ""),
                    "classId": fields.get("classId", ""),
                    "cpi": fields.get("cpi", ""),
                },
                headers=common_headers,
                timeout=12,
            )
            if vr.status_code == 200:
                vj = vr.json()
                st = vj.get("status")
                if st == 1:
                    return {"ok": False, "msg": "账号状态异常，请重新登录学习通", "submitted": False}
                if st == 2:
                    return {
                        "ok": False,
                        "captcha_required": True,
                        "msg": "学习通要求人机验证，已保留全部暂存草稿，请到学习通 App/网页手动点击提交",
                        "submitted": False,
                    }
        except Exception as exc:
            logger.debug(f"作业提交前 validate 检查异常（忽略继续）: {exc}")

    ajax_url, payload = build_homework_submit_payload(
        parsed, answers_by_qid, submit=submit, version=version
    )
    resp = session.post(
        ajax_url,
        data=payload,
        headers={
            **common_headers,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        },
        timeout=20,
    )
    if resp.status_code != 200:
        return {"ok": False, "msg": f"HTTP {resp.status_code}", "submitted": False}
    try:
        rj = resp.json()
    except ValueError:
        return {"ok": False, "msg": f"返回非 JSON 响应: {resp.text[:120]}", "submitted": False}

    ok = bool(rj.get("status"))
    return {
        "ok": ok,
        "msg": str(rj.get("msg") or ("提交成功" if submit else "暂存成功") if ok else rj.get("msg") or "操作失败"),
        "stuStatus": rj.get("stuStatus"),
        "submitted": bool(ok and submit),
    }
