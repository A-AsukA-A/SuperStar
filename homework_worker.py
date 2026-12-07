# -*- coding: utf-8 -*-
"""独立轻量课程作业排队答题子进程（默认仅保存草稿 pyFlag=1，跑完即退出释放内存）。"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import random
import re
import signal
import tempfile
import threading
import time
from difflib import SequenceMatcher
from typing import Any

from api.answer import Tiku
from api.base import _build_isolated_session
from api.cookies import use_cookies
from api.homework import (
    OBJECTIVE_TYPES,
    fetch_and_parse_homework,
    save_or_submit_homework,
)
from api.logger import logger
from api.work_review import apply_review, parse_review_html


def _atomic_write_json(path: str, data: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="hw_", suffix=".tmp", dir=parent or ".")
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


def _load_tiku_section(config_path: str) -> dict[str, str]:
    parser = configparser.ConfigParser(interpolation=None)
    if config_path and os.path.exists(config_path):
        parser.read(config_path, encoding="utf8")
    if parser.has_section("tiku"):
        return dict(parser.items("tiku"))
    return {}


def _norm_match(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text or "")).lower()


def _match_option_answer(res: str, q: dict[str, Any], tiku: Tiku) -> str:
    """将题库/AI 返回的答案映射到独立作业表单的真实 submit_value（兼容随机乱序选项）。"""
    q_type = str(q.get("type") or "")
    raw = str(res or "").strip()
    if not raw:
        return ""

    if q_type == "judgement":
        return "true" if tiku.judgement_select(raw) else "false"

    options = q.get("options") or []
    valid_subs = {str(o.get("submit_value") or "").upper() for o in options if o.get("submit_value")}

    if q_type == "single":
        compact = re.sub(r"[\s.、:：)）]+", "", raw).upper()
        if len(compact) == 1 and compact in valid_subs:
            return compact
        m = re.match(r"^([A-Ha-h])(?:\s*[.、:：)）]|\s|$)", raw)
        if m and m.group(1).upper() in valid_subs:
            return m.group(1).upper()
        # 文本相似度兜底匹配
        target_norm = _norm_match(raw)
        best_sub, best_score = "", 0.0
        for opt in options:
            opt_norm = _norm_match(opt.get("plain_text") or opt.get("text") or "")
            if not opt_norm:
                continue
            if target_norm and (target_norm == opt_norm or target_norm in opt_norm or opt_norm in target_norm):
                return str(opt["submit_value"]).upper()
            score = SequenceMatcher(None, target_norm, opt_norm).ratio()
            if score > best_score:
                best_score = score
                best_sub = str(opt["submit_value"]).upper()
        return best_sub if best_score >= 0.72 else ""

    if q_type == "multiple":
        compact = re.sub(r"[\s,，、;；|/]+", "", raw).upper()
        if re.fullmatch(r"[A-Ha-h]{1,8}", compact):
            picked = sorted({ch for ch in compact if ch in valid_subs})
            if picked:
                return "".join(picked)
        parts = [p.strip() for p in re.split(r"[\n#;,，、；|]+", raw) if p.strip()]
        picked_set: set[str] = set()
        for part in parts:
            m = re.match(r"^([A-Ha-h])(?:\s*[.、:：)）]|\s|$)", part)
            if m and m.group(1).upper() in valid_subs:
                picked_set.add(m.group(1).upper())
                continue
            pn = _norm_match(part)
            best_sub, best_score = "", 0.0
            for opt in options:
                on = _norm_match(opt.get("plain_text") or opt.get("text") or "")
                if not on:
                    continue
                if pn and (pn == on or pn in on or on in pn):
                    best_sub, best_score = str(opt["submit_value"]).upper(), 1.0
                    break
                score = SequenceMatcher(None, pn, on).ratio()
                if score > best_score:
                    best_score = score
                    best_sub = str(opt["submit_value"]).upper()
            if best_sub and best_score >= 0.75:
                picked_set.add(best_sub)
        return "".join(sorted(picked_set))

    if q_type in ("completion", "shortanswer"):
        return raw
    return ""


def _source_label(raw_src: str) -> str:
    return {
        "bank:verified": "题库·已验证",
        "bank:manual": "题库·人工",
        "bank:AI": "题库·AI",
        "ai": "AI 现答",
        "existing": "保留原草稿",
        "unsupported": "暂不支持题型",
        "unanswered": "未作答",
    }.get(raw_src, raw_src or "未知")


def run_homework_queue(
    queue_file: str,
    cookies_path: str,
    config_path: str,
    drafts_dir: str,
    no_cache: bool = False,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    with open(queue_file, "r", encoding="utf8") as fp:
        queue_data: dict[str, Any] = json.load(fp)

    os.environ["CHAOXING_COOKIES_PATH"] = cookies_path
    os.environ["CHAOXING_CONFIG_PATH"] = config_path

    if stop_event is None:
        stop_event = threading.Event()

    cookies = use_cookies(cookies_path)
    if not cookies:
        queue_data["status"] = "failed"
        queue_data["error"] = "缺少有效 Cookie"
        queue_data["updated_at"] = int(time.time())
        _atomic_write_json(queue_file, queue_data)
        return queue_data

    session = _build_isolated_session(cookies)

    tiku_config = _load_tiku_section(config_path)
    tiku = Tiku()
    tiku.config_set(tiku_config)
    tiku = tiku.get_tiku_from_config()
    tiku.init_tiku()
    if no_cache or queue_data.get("no_cache"):
        tiku.USE_CACHE = False
        logger.warning("作业队列已启用 --no-cache：本次忽略缓存并重新请求 AI 答题")

    try:
        query_delay = float(tiku_config.get("delay", 0) or 0)
    except (TypeError, ValueError):
        query_delay = 0.0

    # 默认严格仅保存草稿（pyFlag=1），只有显式 mode=="submit" 且确认时才允许提交
    requested_mode = "submit" if str(queue_data.get("mode") or "draft").lower() == "submit" else "draft"
    os.makedirs(drafts_dir, exist_ok=True)

    items: list[dict[str, Any]] = queue_data.get("items") or []
    queue_data["status"] = "running"
    queue_data["total"] = len(items)
    queue_data["updated_at"] = int(time.time())
    _atomic_write_json(queue_file, queue_data)

    for idx, item in enumerate(items):
        if stop_event.is_set():
            break
        if item.get("status") in ("done", "skipped"):
            continue

        item["status"] = "running"
        item["message"] = "正在拉取作业题目..."
        item["started_at"] = int(time.time())
        queue_data["current_index"] = idx
        queue_data["updated_at"] = int(time.time())
        _atomic_write_json(queue_file, queue_data)

        cid = str(item.get("course_id") or "")
        ctitle = str(item.get("course_title") or "")
        work_id = str(item.get("work_id") or "")
        task_url = str(item.get("task_url") or "")

        try:
            parsed, _ = fetch_and_parse_homework(session, task_url)
            if parsed.get("page_kind") != "dowork":
                item["status"] = "skipped"
                item["message"] = (
                    "该作业已截止或已提交（仅只读查看）"
                    if parsed.get("page_kind") == "view"
                    else "该任务不是标准作业页面，已跳过"
                )
                continue

            questions = parsed.get("questions") or []
            total_q = len(questions)
            if total_q == 0:
                item["status"] = "skipped"
                item["message"] = "未解析到有效题目"
                continue

            answers_by_qid: dict[str, Any] = {}
            meta_by_qid: dict[str, dict[str, Any]] = {}
            answered_count = 0
            has_subjective = False
            has_unsupported = False
            last_flush = 0.0
            save_version = 1
            next_checkpoint = random.randint(12, 18)

            for q_idx, q in enumerate(questions, 1):
                if stop_event.is_set():
                    break
                qid = q["id"]
                q_type = q["type"]

                now = time.time()
                if q_idx == 1 or (now - last_flush) >= 1.2:
                    item["message"] = f"答题中：第 {q_idx}/{total_q} 题（防检测拟人节流）"
                    queue_data["updated_at"] = int(now)
                    _atomic_write_json(queue_file, queue_data)
                    last_flush = now

                if q_type not in ("single", "multiple", "judgement", "completion", "shortanswer"):
                    has_unsupported = True
                    existing = str(q.get("saved_submit_value") or "").strip()
                    if existing:
                        answers_by_qid[qid] = existing
                        answered_count += 1
                        meta_by_qid[qid] = {"source": "existing", "source_label": _source_label("existing")}
                    else:
                        meta_by_qid[qid] = {"source": "unsupported", "source_label": _source_label("unsupported")}
                    continue

                if q_type not in OBJECTIVE_TYPES:
                    has_subjective = True

                if query_delay > 0 and q_idx > 1:
                    if stop_event.wait(query_delay):
                        break

                q_info = {
                    "id": qid,
                    "title": q["title"],
                    "options": q.get("canonical_options") or "",
                    "type": q_type,
                }
                q_t0 = time.monotonic()
                raw_ans = tiku.query(q_info, course_id=cid, course_title=ctitle)
                elapsed = time.monotonic() - q_t0
                src = getattr(tiku, "last_query_source", "") or "ai"
                mapped = _match_option_answer(raw_ans, q, tiku) if raw_ans else ""

                if mapped:
                    answers_by_qid[qid] = mapped
                    answered_count += 1
                    meta_by_qid[qid] = {
                        "source": src,
                        "source_label": _source_label(src),
                        "submit_value": mapped,
                    }
                else:
                    # 绝不填入随机垃圾答案；若学习通已有草稿则保留原草稿
                    existing = str(q.get("saved_submit_value") or "").strip()
                    if existing:
                        answers_by_qid[qid] = existing
                        answered_count += 1
                        meta_by_qid[qid] = {"source": "existing", "source_label": _source_label("existing")}
                    else:
                        meta_by_qid[qid] = {"source": "unanswered", "source_label": _source_label("unanswered")}

                # 防检测：命中本地题库瞬间返回时补充拟人阅读停顿，避免整份作业秒级完成
                if elapsed < 1.2 and q_idx < total_q:
                    if stop_event.wait(random.uniform(1.2, 2.6)):
                        break

                # 防检测：分段渐进暂存草稿（每 12~18 题存一次，模拟真实做题习惯并递增 version）
                if q_idx >= next_checkpoint and q_idx < total_q and answers_by_qid:
                    try:
                        cp_res = save_or_submit_homework(
                            session, parsed, answers_by_qid, submit=False, version=save_version
                        )
                        if cp_res.get("ok"):
                            save_version += 1
                            item["message"] = f"已分段暂存 {answered_count}/{total_q} 题，继续作答..."
                            queue_data["updated_at"] = int(time.time())
                            _atomic_write_json(queue_file, queue_data)
                    except Exception as cp_exc:
                        logger.debug(f"作业分段暂存异常（忽略继续）: {cp_exc}")
                    next_checkpoint = q_idx + random.randint(12, 18)

            if stop_event.is_set():
                # 停止前把已答出的部分也安全暂存草稿，不浪费 AI 调用
                if answers_by_qid:
                    try:
                        save_or_submit_homework(
                            session, parsed, answers_by_qid, submit=False, version=save_version
                        )
                    except Exception:
                        pass
                item["status"] = "stopped"
                item["message"] = f"已手动停止（已答 {answered_count}/{total_q} 题，已尽量暂存）"
                continue

            cover_rate = (answered_count / total_q) if total_q else 0.0
            min_cover = float(getattr(tiku, "COVER_RATE", 0.9) or 0.9)
            effective_submit = False
            downgrade_reason = ""
            if requested_mode == "submit":
                if has_unsupported or has_subjective:
                    downgrade_reason = "含主观题或暂不支持题型，已自动降级为暂存草稿"
                elif cover_rate < min_cover:
                    downgrade_reason = f"作答覆盖率 {cover_rate * 100:.0f}% 低于 {min_cover * 100:.0f}%，已自动降级为暂存草稿"
                else:
                    effective_submit = True

            if effective_submit:
                # 正式提交前拟人检查停顿，避免最后一题答完毫秒级交卷
                item["message"] = "防检测检查停顿中，即将提交..."
                queue_data["updated_at"] = int(time.time())
                _atomic_write_json(queue_file, queue_data)
                if stop_event.wait(random.uniform(4.0, 8.0)):
                    item["status"] = "stopped"
                    item["message"] = "提交前已手动停止（草稿已保留）"
                    continue

            item["message"] = "正在提交作业..." if effective_submit else f"正在保存草稿（{answered_count}/{total_q} 题）..."
            queue_data["updated_at"] = int(time.time())
            _atomic_write_json(queue_file, queue_data)

            res = save_or_submit_homework(
                session, parsed, answers_by_qid, submit=effective_submit, version=save_version
            )
            now_ts = int(time.time())

            total_score = ""
            full_score = ""
            correct_count = 0
            wrong_count = 0
            if res.get("ok") and effective_submit:
                try:
                    time.sleep(1.5)
                    rev_parsed, rev_html = fetch_and_parse_homework(session, task_url)
                    total_score = str(rev_parsed.get("total_score") or "")
                    full_score = str(rev_parsed.get("full_score") or "")
                    correct_count = int(rev_parsed.get("correct_count") or 0)
                    wrong_count = int(rev_parsed.get("wrong_count") or 0)
                    review = parse_review_html(rev_html)
                    rev_qs = [
                        {
                            "id": q["id"],
                            "title": q["title"],
                            "options": q.get("canonical_options") or "",
                            "type": q["type"],
                            "answerField": {f"answer{q['id']}": str(answers_by_qid.get(q["id"]) or "")},
                        }
                        for q in questions
                    ]
                    apply_review(tiku._get_bank(), cid, ctitle, rev_qs, review)
                except Exception as exc:
                    logger.debug(f"独立作业提交后批阅回写跳过: {exc}")

            # 持久化每题答题来源与暂存/成绩摘要，供「查看暂存答题」实时融合展示
            draft_file = os.path.join(drafts_dir, f"{cid}_{work_id}.json")
            _atomic_write_json(
                draft_file,
                {
                    "course_id": cid,
                    "course_title": ctitle,
                    "work_id": work_id,
                    "title": item.get("title") or parsed.get("title") or "",
                    "mode": "submit" if effective_submit else "draft",
                    "submitted": bool(res.get("submitted")),
                    "ok": bool(res.get("ok")),
                    "msg": res.get("msg", ""),
                    "total_questions": total_q,
                    "answered_count": answered_count,
                    "total_score": total_score,
                    "full_score": full_score,
                    "correct_count": correct_count,
                    "wrong_count": wrong_count,
                    "saved_at": now_ts,
                    "questions_meta": meta_by_qid,
                },
            )

            if res.get("ok"):
                if effective_submit:
                    score_txt = (
                        f"得分 {total_score}" + (f" / {full_score} 分" if full_score and "/" not in total_score else "")
                        if total_score
                        else "待批阅/暂未出分"
                    )
                    item["status"] = "done"
                    item["message"] = f"已正式提交（{answered_count}/{total_q} 题 · {score_txt}）"
                    item["total_score"] = total_score
                    item["full_score"] = full_score
                else:
                    extra = f"（{downgrade_reason}）" if downgrade_reason else ""
                    item["status"] = "done"
                    item["message"] = f"已暂存草稿 {answered_count}/{total_q} 题，未提交{extra}"
                item["answered_count"] = answered_count
                item["total_questions"] = total_q
                item["submitted"] = bool(res.get("submitted"))
            else:
                item["status"] = "failed"
                item["message"] = f"{'提交' if effective_submit else '暂存'}失败：{res.get('msg', '未知错误')}"
        except Exception as exc:
            logger.error(f"作业队列处理 {work_id} 异常: {exc}")
            item["status"] = "failed"
            item["message"] = f"执行异常：{exc}"
        finally:
            item["finished_at"] = int(time.time())
            queue_data["done_count"] = sum(1 for x in items if x.get("status") == "done")
            queue_data["skipped_count"] = sum(1 for x in items if x.get("status") == "skipped")
            queue_data["failed_count"] = sum(1 for x in items if x.get("status") == "failed")
            queue_data["updated_at"] = int(time.time())
            _atomic_write_json(queue_file, queue_data)

        # 防检测：多份作业之间随机冷却 12~24 秒，避免连续高频操作
        if idx + 1 < len(items) and not stop_event.is_set():
            cooldown = random.uniform(12.0, 24.0)
            items[idx + 1]["message"] = f"防检测作业间冷却中（约 {int(cooldown)} 秒）..."
            queue_data["updated_at"] = int(time.time())
            _atomic_write_json(queue_file, queue_data)
            stop_event.wait(cooldown)

    if stop_event.is_set():
        for item in items:
            if item.get("status") in ("pending", "running"):
                item["status"] = "stopped"
                item["message"] = "已手动停止"
        queue_data["status"] = "stopped"
    else:
        queue_data["status"] = "completed"
    queue_data["updated_at"] = int(time.time())
    _atomic_write_json(queue_file, queue_data)
    return queue_data


def main() -> None:
    parser = argparse.ArgumentParser(description="SuperStar 课程独立作业排队答题执行器")
    parser.add_argument("--queue-file", required=True)
    parser.add_argument("--cookies-path", required=True)
    parser.add_argument("--config-path", required=True)
    parser.add_argument("--drafts-dir", required=True)
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()

    stop_event = threading.Event()

    def _on_signal(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    run_homework_queue(
        queue_file=args.queue_file,
        cookies_path=args.cookies_path,
        config_path=args.config_path,
        drafts_dir=args.drafts_dir,
        no_cache=bool(args.no_cache),
        stop_event=stop_event,
    )


if __name__ == "__main__":
    main()
