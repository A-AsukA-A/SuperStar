# -*- coding: utf-8 -*-
"""课程独立作业管理器（按已保存账号会话拉取作业、实时查看暂存草稿、调度轻量排队子进程）。"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

import psutil

from api.base import _build_isolated_session, fetch_courses_with_cookies
from api.homework import (
    fetch_and_parse_homework,
    fetch_course_homeworks,
    save_or_submit_homework,
    validate_chaoxing_url,
)
from api.question_bank import QuestionBankDAO
from api.work_review import apply_review, parse_review_html
from web.api_store import api_store
from web.instance_manager import InstanceManager, _inject_html_base
from web.session_store import session_store

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOMEWORK_DIR = os.path.join(ROOT_DIR, "data", "homework")


def _atomic_write_json(path: str, data: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="hwm_", suffix=".tmp", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
            fp.flush()
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _read_json(path: str) -> dict[str, Any] | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


class HomeworkManager:
    """管理按账号会话组织的独立作业查看、草稿核查与异步排队执行。"""

    def __init__(self, base_dir: str = HOMEWORK_DIR) -> None:
        self.base_dir = base_dir
        self._lock = threading.RLock()
        self._procs: dict[str, subprocess.Popen] = {}
        os.makedirs(self.base_dir, exist_ok=True)

    def _sess_hw_dir(self, session_id: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", session_id or ""):
            raise ValueError("非法的会话 ID")
        path = os.path.join(self.base_dir, session_id)
        os.makedirs(path, exist_ok=True)
        return path

    def _drafts_dir(self, session_id: str) -> str:
        path = os.path.join(self._sess_hw_dir(session_id), "drafts")
        os.makedirs(path, exist_ok=True)
        return path

    def _require_cookies(self, session_id: str) -> tuple[dict[str, Any], dict[str, str], str]:
        meta = session_store.get_session_meta(session_id)
        if not meta:
            raise KeyError("未找到该账号会话")
        cookies = session_store.get_session_cookies(session_id)
        if not cookies:
            raise ValueError("该账号暂无有效 Cookie，请重新扫码登录")
        cookies_path = os.path.join(session_store.sessions_dir, session_id, "cookies.txt")
        return meta, cookies, cookies_path

    def list_session_courses(self, session_id: str) -> dict[str, Any]:
        meta, cookies, _ = self._require_cookies(session_id)
        courses = fetch_courses_with_cookies(cookies)
        items = [
            {
                "course_id": str(c.get("courseId") or ""),
                "clazz_id": str(c.get("clazzId") or ""),
                "cpi": str(c.get("cpi") or ""),
                "title": str(c.get("title") or ""),
                "teacher": str(c.get("teacher") or ""),
            }
            for c in courses
            if c.get("courseId")
        ]
        return {"session": meta, "items": items}

    def list_course_homeworks(
        self,
        session_id: str,
        course_id: str,
        clazz_id: str,
        cpi: str,
    ) -> dict[str, Any]:
        cid = str(course_id or "").strip()
        clazz = str(clazz_id or "").strip()
        cpi_s = str(cpi or "").strip()
        if not (re.fullmatch(r"\d{1,30}", cid) and re.fullmatch(r"\d{1,30}", clazz) and re.fullmatch(r"\d{1,30}", cpi_s)):
            raise ValueError("缺少或包含非法的课程参数")

        _, cookies, _ = self._require_cookies(session_id)
        session = _build_isolated_session(cookies)
        works = fetch_course_homeworks(session, cid, clazz, cpi_s)

        drafts_dir = self._drafts_dir(session_id)
        for w in works:
            wid = str(w.get("work_id") or "")
            local_draft = _read_json(os.path.join(drafts_dir, f"{cid}_{wid}.json"))
            if local_draft:
                w["local_draft"] = {
                    "answered_count": int(local_draft.get("answered_count") or 0),
                    "total_questions": int(local_draft.get("total_questions") or 0),
                    "saved_at": local_draft.get("saved_at"),
                    "mode": local_draft.get("mode", "draft"),
                    "submitted": bool(local_draft.get("submitted")),
                    "total_score": str(local_draft.get("total_score") or ""),
                    "full_score": str(local_draft.get("full_score") or ""),
                    "correct_count": int(local_draft.get("correct_count") or 0),
                    "wrong_count": int(local_draft.get("wrong_count") or 0),
                }
            else:
                w["local_draft"] = None
        return {"course_id": cid, "items": works}

    def get_homework_draft_detail(
        self,
        session_id: str,
        course_id: str,
        work_id: str,
        task_url: str,
    ) -> dict[str, Any]:
        """纯只读拉取学习通实时暂存草稿（或已完成查看页），并融合本地答题来源日志。"""
        clean_url = validate_chaoxing_url(task_url)
        _, cookies, _ = self._require_cookies(session_id)
        session = _build_isolated_session(cookies)
        parsed, _ = fetch_and_parse_homework(session, clean_url)

        cid = str(course_id or "").strip()
        wid = str(work_id or "").strip()
        local_draft = (
            _read_json(os.path.join(self._drafts_dir(session_id), f"{cid}_{wid}.json"))
            if cid and wid
            else None
        )
        local_qmeta = (local_draft or {}).get("questions_meta") or {}

        questions_view: list[dict[str, Any]] = []
        for q in parsed.get("questions") or []:
            qid = str(q.get("id") or "")
            lm = local_qmeta.get(qid) or {}
            src_label = str(lm.get("source_label") or "")
            if not src_label:
                src_label = "学习通已有草稿" if q.get("is_answered") else "未作答"
            questions_view.append(
                {
                    "id": qid,
                    "index": q.get("index"),
                    "type": q.get("type"),
                    "type_name": q.get("type_name"),
                    "title": q.get("title"),
                    "plain_title": q.get("plain_title"),
                    "options": q.get("options") or [],
                    "saved_submit_value": q.get("saved_submit_value", ""),
                    "saved_display_answer": q.get("saved_display_answer", ""),
                    "correct_answer": q.get("correct_answer", ""),
                    "question_score": q.get("question_score", ""),
                    "is_correct": q.get("is_correct"),
                    "is_answered": bool(q.get("is_answered")),
                    "source_label": src_label,
                }
            )

        return {
            "page_kind": parsed.get("page_kind", "unsupported"),
            "title": parsed.get("title") or (local_draft or {}).get("title") or "",
            "final_url": parsed.get("final_url", clean_url),
            "random_options": bool(parsed.get("random_options")),
            "total_score": parsed.get("total_score", "") or str((local_draft or {}).get("total_score") or ""),
            "full_score": parsed.get("full_score", "") or str((local_draft or {}).get("full_score") or ""),
            "correct_count": int(parsed.get("correct_count") or 0),
            "wrong_count": int(parsed.get("wrong_count") or 0),
            "total_questions": int(parsed.get("total_questions") or len(questions_view)),
            "answered_count": int(parsed.get("answered_count") or 0),
            "unanswered_count": int(parsed.get("unanswered_count") or 0),
            "saved_at": (local_draft or {}).get("saved_at"),
            "local_mode": (local_draft or {}).get("mode"),
            "questions": questions_view,
        }

    def submit_homework_draft(
        self,
        session_id: str,
        course_id: str,
        work_id: str,
        task_url: str,
        *,
        confirm_submit: bool = False,
        course_title: str = "",
    ) -> dict[str, Any]:
        """将学习通上已暂存的草稿正式提交，并立即拉取批阅结果返回总分与逐题得分（含防检测节流）。"""
        if not confirm_submit:
            raise ValueError("正式提交需要显式二次确认（confirm_submit=true）")
        clean_url = validate_chaoxing_url(task_url)
        _, cookies, _ = self._require_cookies(session_id)

        with self._lock:
            queue_path = os.path.join(self._sess_hw_dir(session_id), "queue.json")
            if self._is_running(session_id, _read_json(queue_path)):
                raise ValueError("当前账号有作业队列正在运行，请等待完成或先停止后再手动提交")

        session = _build_isolated_session(cookies)
        parsed, _ = fetch_and_parse_homework(session, clean_url)
        if parsed.get("page_kind") != "dowork":
            raise ValueError("该作业当前不可提交（可能已完成或已截止）")
        if int(parsed.get("answered_count") or 0) <= 0:
            raise ValueError("学习通草稿中暂无已填答案，请先执行暂存答题")

        # 读取学习通页面当前真实暂存的全部答案（保证提交的 100% 是用户核对过的内容）
        answers_by_qid: dict[str, Any] = {}
        for q in parsed.get("questions") or []:
            qid = q["id"]
            if q["type"] == "completion" and q.get("blank_count", 0) > 0:
                answers_by_qid[qid] = list(q.get("blank_values") or [])
            else:
                answers_by_qid[qid] = str(q.get("saved_submit_value") or "")

        # 防检测：模拟打开草稿核对后的自然停顿（3.5~7.5 秒），避免打开页面后 0 秒瞬交
        time.sleep(random.uniform(3.5, 7.5))

        res = save_or_submit_homework(session, parsed, answers_by_qid, submit=True, version=2)
        if not res.get("ok"):
            return {
                "ok": False,
                "error": res.get("msg") or "提交失败",
                "captcha_required": bool(res.get("captcha_required")),
            }

        # 等待学习通自动批阅完成，拉取分数与逐题对错并反哺自建题库
        time.sleep(1.5)
        view_parsed, view_html = fetch_and_parse_homework(session, clean_url)
        total_score = str(view_parsed.get("total_score") or "")
        full_score = str(view_parsed.get("full_score") or "")
        correct_count = int(view_parsed.get("correct_count") or 0)
        wrong_count = int(view_parsed.get("wrong_count") or 0)

        cid = str(course_id or "").strip()
        wid = str(work_id or "").strip()
        review_stats = {"verified": 0, "corrected": 0, "wrong": 0, "unknown": 0}
        try:
            review = parse_review_html(view_html)
            bank = QuestionBankDAO()
            rev_qs = [
                {
                    "id": q["id"],
                    "title": q["title"],
                    "options": q.get("canonical_options") or "",
                    "type": q["type"],
                    "answerField": {f"answer{q['id']}": str(q.get("saved_submit_value") or "")},
                }
                for q in parsed.get("questions") or []
            ]
            review_stats = apply_review(bank, cid, str(course_title or ""), rev_qs, review)
        except Exception:
            pass

        draft_path = os.path.join(self._drafts_dir(session_id), f"{cid}_{wid}.json") if cid and wid else ""
        local_draft = _read_json(draft_path) or {} if draft_path else {}
        now_ts = int(time.time())
        if draft_path:
            local_draft.update(
                {
                    "course_id": cid,
                    "course_title": str(course_title or local_draft.get("course_title") or ""),
                    "work_id": wid,
                    "title": view_parsed.get("title") or parsed.get("title") or local_draft.get("title") or "",
                    "mode": "submit",
                    "submitted": True,
                    "ok": True,
                    "msg": res.get("msg", "提交成功"),
                    "total_questions": int(view_parsed.get("total_questions") or parsed.get("total_questions") or 0),
                    "answered_count": int(parsed.get("answered_count") or 0),
                    "total_score": total_score,
                    "full_score": full_score,
                    "correct_count": correct_count,
                    "wrong_count": wrong_count,
                    "review_stats": review_stats,
                    "submitted_at": now_ts,
                    "saved_at": local_draft.get("saved_at") or now_ts,
                }
            )
            _atomic_write_json(draft_path, local_draft)

        local_qmeta = local_draft.get("questions_meta") or {}
        questions_view: list[dict[str, Any]] = []
        for q in view_parsed.get("questions") or []:
            qid = str(q.get("id") or "")
            lm = local_qmeta.get(qid) or {}
            src_label = str(lm.get("source_label") or ("已提交" if q.get("is_answered") else "未作答"))
            questions_view.append(
                {
                    "id": qid,
                    "index": q.get("index"),
                    "type": q.get("type"),
                    "type_name": q.get("type_name"),
                    "title": q.get("title"),
                    "plain_title": q.get("plain_title"),
                    "options": q.get("options") or [],
                    "saved_submit_value": q.get("saved_submit_value", ""),
                    "saved_display_answer": q.get("saved_display_answer", ""),
                    "correct_answer": q.get("correct_answer", ""),
                    "question_score": q.get("question_score", ""),
                    "is_correct": q.get("is_correct"),
                    "is_answered": bool(q.get("is_answered")),
                    "source_label": src_label,
                }
            )

        detail = {
            "page_kind": view_parsed.get("page_kind", "view"),
            "title": view_parsed.get("title") or parsed.get("title") or "",
            "final_url": view_parsed.get("final_url", clean_url),
            "random_options": False,
            "total_score": total_score,
            "full_score": full_score,
            "correct_count": correct_count,
            "wrong_count": wrong_count,
            "total_questions": int(view_parsed.get("total_questions") or len(questions_view)),
            "answered_count": int(view_parsed.get("answered_count") or parsed.get("answered_count") or 0),
            "unanswered_count": int(view_parsed.get("unanswered_count") or 0),
            "saved_at": now_ts,
            "local_mode": "submit",
            "questions": questions_view,
        }
        return {
            "ok": True,
            "msg": res.get("msg", "提交成功"),
            "stuStatus": res.get("stuStatus"),
            "total_score": total_score,
            "full_score": full_score,
            "correct_count": correct_count,
            "wrong_count": wrong_count,
            "review_stats": review_stats,
            "detail": detail,
        }

    def proxy_homework_html(self, session_id: str, task_url: str) -> tuple[str, str]:
        """免登录只读代理预览学习通作业原页（禁用误提交，仅供核查）。"""
        clean_url = validate_chaoxing_url(task_url)
        _, cookies, _ = self._require_cookies(session_id)
        session = _build_isolated_session(cookies)
        resp = session.get(clean_url, timeout=15)
        final_url = str(getattr(resp, "url", "") or clean_url)
        if "passport2.chaoxing.com" in final_url.lower() or "<title>用户登录" in resp.text:
            expired = (
                "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'>"
                "<body style='font-family:sans-serif;padding:32px;color:#d93025;'>"
                "<h3>该账号 Cookie 已过期</h3><p>请回到 SuperStar 面板重新扫码登录。</p></body></html>"
            )
            return expired, final_url
        html = _inject_html_base(
            resp.text,
            final_url,
            banner_text="已通过保存的会话免登录加载学习通作业原页（只读核查视图，提交请回到学习通 App / 官网操作）",
        )
        return html, final_url

    # ---------------- 异步排队执行 ----------------

    def _is_running(self, session_id: str, queue_data: dict[str, Any] | None) -> bool:
        proc = self._procs.get(session_id)
        if proc is not None:
            if proc.poll() is None:
                return True
            self._procs.pop(session_id, None)
            return False

        pid = (queue_data or {}).get("pid")
        if pid:
            try:
                p = psutil.Process(int(pid))
                if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                    cmdline = " ".join(p.cmdline())
                    if "homework_worker.py" in cmdline and session_id in cmdline:
                        return True
            except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
                pass
        return False

    def get_queue(self, session_id: str) -> dict[str, Any]:
        if not session_store.get_session_meta(session_id):
            raise KeyError("未找到该账号会话")
        queue_path = os.path.join(self._sess_hw_dir(session_id), "queue.json")
        data = _read_json(queue_path)
        if not data:
            return {
                "status": "idle",
                "mode": "draft",
                "total": 0,
                "done_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "current_index": 0,
                "items": [],
            }
        running = self._is_running(session_id, data)
        if not running and data.get("status") in ("starting", "running"):
            data["status"] = "stopped"
            for it in data.get("items") or []:
                if it.get("status") in ("pending", "running"):
                    it["status"] = "stopped"
                    it["message"] = "任务已停止"
            data["updated_at"] = int(time.time())
            _atomic_write_json(queue_path, data)
        return data

    def start_queue(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _, _, cookies_path = self._require_cookies(session_id)
        raw_items = payload.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("请至少勾选 1 份未提交作业")
        if len(raw_items) > 50:
            raise ValueError("单次排队最多支持 50 份作业")

        mode = str(payload.get("mode") or "draft").strip().lower()
        if mode not in ("draft", "submit"):
            raise ValueError("无效的执行模式，仅支持 draft（暂存草稿）或 submit（直接提交）")
        if mode == "submit" and not payload.get("confirm_submit"):
            raise ValueError("直接提交模式需要显式二次确认（confirm_submit=true）")

        api_profile_id = str(payload.get("api_profile_id") or "").strip()
        api_profile = api_store.get_profile(api_profile_id, masked=False) if api_profile_id else None
        if api_profile is None:
            all_profiles = api_store.list_profiles(masked=False)
            api_profile = next((p for p in all_profiles if p.get("is_default")), all_profiles[0] if all_profiles else None)
        if api_profile is None:
            raise ValueError("请先在「AI API」页面添加至少一个 AI 答题配置")

        normalized: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        course_ids: list[str] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            cid = str(raw.get("course_id") or "").strip()
            wid = str(raw.get("work_id") or "").strip()
            task_url = validate_chaoxing_url(str(raw.get("task_url") or ""))
            if not (re.fullmatch(r"\d{1,30}", cid) and wid):
                raise ValueError("作业队列包含非法的课程 ID 或作业 ID")
            key = (cid, wid)
            if key in seen:
                continue
            seen.add(key)
            if cid not in course_ids:
                course_ids.append(cid)
            normalized.append(
                {
                    "course_id": cid,
                    "course_title": str(raw.get("course_title") or cid),
                    "work_id": wid,
                    "title": str(raw.get("title") or f"作业 {wid}"),
                    "task_url": task_url,
                    "status": "pending",
                    "message": "等待排队",
                    "answered_count": 0,
                    "total_questions": 0,
                    "submitted": False,
                    "started_at": None,
                    "finished_at": None,
                }
            )

        if not normalized:
            raise ValueError("没有可执行的有效作业")

        no_cache = bool(payload.get("no_cache", False))
        hw_dir = self._sess_hw_dir(session_id)
        drafts_dir = self._drafts_dir(session_id)

        with self._lock:
            queue_path = os.path.join(hw_dir, "queue.json")
            existing = _read_json(queue_path)
            if self._is_running(session_id, existing):
                raise ValueError("当前账号已有作业队列正在执行，请等待完成或先停止")

            cfg_path = os.path.join(hw_dir, "homework_config.ini")
            cfg_content = InstanceManager._build_instance_config(course_ids, 2.0, 1, "continue", api_profile)
            with open(cfg_path, "w", encoding="utf8") as fp:
                fp.write(cfg_content)

            now = int(time.time())
            queue_data: dict[str, Any] = {
                "status": "starting",
                "mode": mode,
                "api_profile_id": api_profile.get("id"),
                "api_profile_name": api_profile.get("name", "AI"),
                "no_cache": no_cache,
                "total": len(normalized),
                "done_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "current_index": 0,
                "items": normalized,
                "pid": None,
                "created_at": now,
                "updated_at": now,
            }
            _atomic_write_json(queue_path, queue_data)

            cmd = [
                sys.executable,
                os.path.join(ROOT_DIR, "homework_worker.py"),
                "--queue-file",
                queue_path,
                "--cookies-path",
                cookies_path,
                "--config-path",
                cfg_path,
                "--drafts-dir",
                drafts_dir,
            ]
            if no_cache:
                cmd.append("--no-cache")

            env = {
                **os.environ,
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "CHAOXING_BANK_PATH": os.path.join(ROOT_DIR, "data", "question_bank.sqlite3"),
                "PYTHONPATH": ROOT_DIR + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
            }
            log_fp = open(os.path.join(hw_dir, "homework.log"), "a", encoding="utf8")
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=hw_dir,
                    stdout=log_fp,
                    stderr=subprocess.STDOUT,
                    env=env,
                )
            finally:
                log_fp.close()

            self._procs[session_id] = proc
            queue_data["pid"] = proc.pid
            _atomic_write_json(queue_path, queue_data)
            return queue_data

    def stop_queue(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            if not session_store.get_session_meta(session_id):
                raise KeyError("未找到该账号会话")
            queue_path = os.path.join(self._sess_hw_dir(session_id), "queue.json")
            data = _read_json(queue_path)
            pid = (data or {}).get("pid")
            proc = self._procs.pop(session_id, None)
            target_pid = (proc.pid if proc is not None and proc.poll() is None else None) or pid
            if target_pid:
                try:
                    p = psutil.Process(int(target_pid))
                    children = p.children(recursive=True)
                    for ch in children:
                        ch.terminate()
                    p.terminate()
                    _, alive = psutil.wait_procs([p, *children], timeout=3)
                    for a in alive:
                        a.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
                    pass

            if data:
                if data.get("status") in ("starting", "running"):
                    data["status"] = "stopped"
                for it in data.get("items") or []:
                    if it.get("status") in ("pending", "running"):
                        it["status"] = "stopped"
                        it["message"] = "已手动停止"
                data["updated_at"] = int(time.time())
                _atomic_write_json(queue_path, data)
                return data
            return self.get_queue(session_id)

    def clear_queue(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            if not session_store.get_session_meta(session_id):
                raise KeyError("未找到该账号会话")
            queue_path = os.path.join(self._sess_hw_dir(session_id), "queue.json")
            existing = _read_json(queue_path)
            if self._is_running(session_id, existing):
                raise ValueError("作业队列正在运行，请先停止后再清空")
            if os.path.exists(queue_path):
                try:
                    os.remove(queue_path)
                except OSError:
                    pass
            return self.get_queue(session_id)


homework_manager = HomeworkManager()
