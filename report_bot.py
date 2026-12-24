#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bot báo cáo hàng ngày — Nông sản Tuấn Tú.
Đọc Google Sheet (public, qua gviz CSV) -> dựng báo cáo -> gửi Telegram.

Nguồn dữ liệu:
  - Công việc:  tab "Theo dõi công việc" trong file TASKS_SHEET_ID (Phòng Marketing)
  - Ads (SP + TD): tab "Báo Cáo Ads" trong file ADS_SHEET_ID  (1 sheet, nhiều block)

4 mục báo cáo:
  1. Công việc nhân viên trong ngày            (Daily Report)
  2. Hiệu suất Ads SẢN PHẨM trong ngày         (Báo Cáo Ads, block A:H)
  3. Hiệu suất Ads TUYỂN DỤNG trong ngày       (Báo Cáo Ads, block U:AB)
  4. Hiệu suất Ads SẢN PHẨM tháng hiện tại     (Báo Cáo Ads, block K:S)
"""

import os
import csv
import io
import sys
import json
import hashlib
import hmac
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta, date

# File Ads (SP + TD) — giữ nguyên sheet cũ
ADS_SHEET_ID = os.environ.get(
    "ADS_SHEET_ID", os.environ.get("SHEET_ID", "1zkiqyJCV88gszPncZgNFhNQRDP6fvhAWaZ5Sgb479_I")
)
# File Công việc — Phòng Marketing (file mới)
TASKS_SHEET_ID = os.environ.get(
    "TASKS_SHEET_ID", "1WWfrgDp2Q_6UofDBB7nQpO78kTmR3lO3FvueKy6JEM0"
)
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "")
META_TOKEN = os.environ.get("META_TOKEN", "")   # có token -> tự kéo ads ghi Sheet

SHEET_TASKS = "Theo dõi công việc"
SHEET_RECURRING = "Công việc định kỳ"
SHEET_ADS = "Báo Cáo Ads"
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

# Cột tab "Công việc định kỳ"
REC_FIELD_ALIASES = {
    "name":   ["Việc định kỳ", "Công việc định kỳ"],
    "nguoi":  ["Người phụ trách", "Người"],
    "freq":   ["Tần suất"],
    "tu":     ["Từ ngày"],
    "den":    ["Đến ngày (deadline)", "Đến ngày"],
    "missed": ["Các ngày đã lỡ (tháng này)", "Các ngày đã lỡ"],
    "nmiss":  ["Số lần lỡ (tháng này)", "Số lần lỡ"],
    "note":   ["Ghi chú / Mô tả", "Ghi chú"],
}

# Tên cột chấp nhận cho từng trường công việc (khớp không phân biệt hoa thường).
TASK_FIELD_ALIASES = {
    "ngay":     ["NGÀY", "Ngày (cập nhật / bị lỡ)", "Ngày cập nhật", "Ngày"],
    "dv":       ["ĐẦU VIỆC", "Hạng mục / Công việc", "Hạng mục", "Công việc"],
    "mt":       ["MỤC TIÊU SL", "Mục tiêu"],
    "td":       ["THỰC ĐẠT SL", "Đã đạt"],
    "unit":     ["ĐƠN VỊ", "Đơn vị"],
    "tiendo":   ["% TIẾN ĐỘ", "% Hoàn thành"],
    "kpi":      ["% ĐẠT KPI"],
    "tt":       ["TRẠNG THÁI", "Trạng thái"],
    "deadline": ["DEADLINE", "Deadline"],
    "nguoi":    ["Người phụ trách", "NGƯỜI PHỤ TRÁCH", "Người"],
    "donedate": ["Ngày hoàn thành thực tế", "NGÀY HOÀN THÀNH"],
}

# Cột sheet "Báo Cáo Ads" được DÒ THEO TÊN HEADER lúc chạy (xem _ads_cols) —
# vì layout hay bị chèn/dịch cột.

VN_TZ = timezone(timedelta(hours=7))


# ---------------------------------------------------------------- helpers
def now_vn():
    return datetime.now(VN_TZ)


def fetch_grid(sheet_name, sheet_id):
    """Đọc toàn bộ 1 tab thành list[list[str]] (đã pad đều cột)."""
    url = (
        f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq"
        f"?tqx=out:csv&sheet={urllib.parse.quote(sheet_name)}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read().decode("utf-8")
    rows = [[c.strip() for c in row] for row in csv.reader(io.StringIO(data))]
    width = max((len(r) for r in rows), default=0)
    return [r + [""] * (width - len(r)) for r in rows]


def col(row, idx):
    return row[idx] if 0 <= idx < len(row) else ""   # idx<0 (không tìm thấy cột) -> "" thay vì lấy nhầm cột cuối


def to_int(s):
    """'699.671 đ' -> 699671 ; '12,00' -> 12 ; '' -> 0"""
    digits = "".join(ch for ch in str(s or "") if ch.isdigit())
    return int(digits) if digits else 0


def vnd(n):
    return f"{n:,.0f} đ".replace(",", ".")


def pct(part, whole):
    return f"{(part / whole * 100):.1f}%" if whole else "—"


def per(total, count):
    return vnd(total // count) if count else "—"


def norm_date(s):
    """Chuẩn hoá ngày về 'dd/mm'. Chấp nhận '12/6', '01/06/2026'."""
    parts = (s or "").strip().split("/")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"{int(parts[0]):02d}/{int(parts[1]):02d}"
    return (s or "").strip()


def parse_date(s, default_year):
    """'dd/mm/yyyy' hoặc 'dd/mm' -> datetime.date (thiếu năm dùng default_year)."""
    parts = (s or "").strip().split("/")
    if len(parts) < 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    y = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else default_year
    try:
        return date(y, int(parts[1]), int(parts[0]))
    except ValueError:
        return None


def _is_done(st):
    s = (st or "").lower()
    return "hoàn thành" in s or "tạm dừng" in s


def _task_header_row(grid):
    """Tìm dòng header (chứa 'trạng thái' + 'deadline'); mặc định dòng 0.
    (Sheet mới có dòng tiêu đề phía trên; gviz đôi khi gộp nên tự dò cho chắc.)"""
    for i, row in enumerate(grid[:6]):
        low = [(h or "").strip().lower() for h in row]
        if any("trạng thái" in h for h in low) and any("deadline" in h for h in low):
            return i
    return 0


def _task_cols(grid):
    """Trả về (map trường->chỉ số cột, chỉ số dòng header). Khớp tên cột linh hoạt
    (không phân biệt hoa thường) để dùng được cho cả sheet cũ lẫn sheet Marketing mới."""
    hdr = _task_header_row(grid)
    norm = [(h or "").strip().lower() for h in (grid[hdr] if hdr < len(grid) else [])]

    def find(aliases):
        al = [a.strip().lower() for a in aliases]
        for i, h in enumerate(norm):
            if h in al:
                return i
        return -1

    c = {k: find(v) for k, v in TASK_FIELD_ALIASES.items()}
    return c, hdr


def _row_complete(r, c):
    """Việc coi như XONG nếu: TRẠNG THÁI Hoàn thành/Tạm dừng, hoặc thực đạt >= mục tiêu,
    hoặc % tiến độ >= 100 (lọc việc lặp ngày bị bỏ trống ô trạng thái)."""
    if _is_done(col(r, c["tt"])):
        return True
    mt, td = to_int(col(r, c["mt"])), to_int(col(r, c["td"]))
    if mt and td >= mt:
        return True
    return to_int(col(r, c["tiendo"])) >= 100


def _task_key(r, c):
    return f"{norm_date(col(r, c['ngay']))}|{col(r, c['dv']).strip()}"


def _fmt_task(r, c, show_deadline=False):
    st = col(r, c["tt"])
    icon = {"hoàn thành": "✅", "đang làm": "🟡", "trễ": "🔴",
            "chưa bắt đầu": "⚪", "tạm dừng": "⏸"}
    ic = "✅" if _row_complete(r, c) else next((v for k, v in icon.items() if k in st.lower()), "▫️")
    sl = ""
    if col(r, c["mt"]) or col(r, c["td"]):
        sl = f" — {col(r, c['td']) or 0}/{col(r, c['mt']) or 0} {col(r, c['unit'])}".rstrip()
    meta = []
    who = col(r, c.get("nguoi", -1))
    if who:
        meta.append(who)
    meta.append(f"TĐ {col(r, c['tiendo']) or '—'}")
    if c.get("kpi", -1) >= 0 and col(r, c["kpi"]):
        meta.append(f"KPI {col(r, c['kpi'])}")
    if show_deadline and col(r, c["deadline"]):
        meta.append(f"hạn {norm_date(col(r, c['deadline']))}")
    return f"{ic} <b>{col(r, c['dv'])}</b>{sl}  <i>({' · '.join(meta)})</i>"


# ---------------------------------------------------------------- 1. công việc
def section_tasks(day, grid=None):
    """Trả về (body_text, số_việc) cho ngày `day`. Tách 4 nhóm:
    ✅ Hoàn thành hôm nay (việc nhập hôm nay đã xong), 🟡 Đang làm hôm nay,
    🔄 Đang làm tiếp (việc cũ chưa xong còn hạn), 🔴 Quá hạn chưa xong."""
    if grid is None:
        grid = fetch_grid(SHEET_TASKS, TASKS_SHEET_ID)
    if not grid:
        return ("• Không đọc được sheet.", 0)
    c, hdr = _task_cols(grid)
    target_ddmm = f"{day.day:02d}/{day.month:02d}"
    target_date = day if isinstance(day, date) and not isinstance(day, datetime) else day.date()

    today_done, today_ongoing, ongoing, overdue = [], [], [], []
    for r in grid[hdr + 1:]:
        ng = norm_date(col(r, c["ngay"]))
        if not ng:
            continue
        done = _row_complete(r, c)
        if ng == target_ddmm:                  # việc nhập đúng hôm nay
            (today_done if done else today_ongoing).append(r)
            continue
        if done:                               # ngày khác & đã xong -> bỏ
            continue
        dl = parse_date(col(r, c["deadline"]), target_date.year)
        (ongoing if (dl is None or dl >= target_date) else overdue).append(r)

    done_lines = [_fmt_task(r, c) for r in today_done]
    total = len(done_lines) + len(today_ongoing) + len(ongoing) + len(overdue)
    if total == 0:
        return ("• Chưa có dữ liệu nhập.", 0)

    parts = []
    if done_lines:
        parts.append("✅ <b>Hoàn thành trong ngày</b>\n" + "\n".join(done_lines))
    if today_ongoing:
        parts.append("🟡 <b>Đang làm trong ngày</b>\n" +
                     "\n".join(_fmt_task(r, c) for r in today_ongoing))
    if ongoing:
        parts.append("🔄 <b>Đang làm tiếp (từ trước)</b>\n" +
                     "\n".join(_fmt_task(r, c, show_deadline=True) for r in ongoing))
    if overdue:
        parts.append("🔴 <b>Quá hạn chưa xong</b>\n" +
                     "\n".join(_fmt_task(r, c, show_deadline=True) for r in overdue))
    summary = (
        f"📊 Tổng <b>{total}</b> việc — ✅ {len(done_lines)} hoàn thành · "
        f"🟡 {len(today_ongoing) + len(ongoing)} đang làm · 🔴 {len(overdue)} quá hạn"
    )
    return ("\n\n".join(parts) + "\n\n" + summary, total)


def section_recurring(day, rec_grid=None):
    """Việc ĐỊNH KỲ áp dụng cho ngày `day` (tab 'Công việc định kỳ'). Trả về (body, count).
    Theo mô hình sheet 'chỉ ghi khi lỡ': ngày nằm trong 'Các ngày đã lỡ' -> 🔴 LỠ, còn lại -> ✅."""
    if rec_grid is None:
        rec_grid = fetch_grid(SHEET_RECURRING, TASKS_SHEET_ID)
    if not rec_grid:
        return ("", 0)
    hdr = 0
    for i, row in enumerate(rec_grid[:6]):
        low = [(h or "").strip().lower() for h in row]
        if any("việc định kỳ" in h for h in low) and any("tần suất" in h for h in low):
            hdr = i
            break
    norm = [(h or "").strip().lower() for h in (rec_grid[hdr] if hdr < len(rec_grid) else [])]

    def find(aliases):
        al = [a.strip().lower() for a in aliases]
        for i, h in enumerate(norm):
            if h in al:
                return i
        return -1

    c = {k: find(v) for k, v in REC_FIELD_ALIASES.items()}
    d = day if isinstance(day, date) and not isinstance(day, datetime) else day.date()
    cands = {f"{d.day:02d}/{d.month:02d}", f"{d.day}/{d.month}",
             f"{d.day:02d}/{d.month:02d}/{d.year}", f"{d.day}/{d.month}/{d.year}"}
    lines = []
    for r in rec_grid[hdr + 1:]:
        name = col(r, c["name"]).strip()
        if not name:
            continue
        tu, den = parse_date(col(r, c["tu"]), d.year), parse_date(col(r, c["den"]), d.year)
        if (tu and d < tu) or (den and d > den):
            continue                       # ngoài khoảng áp dụng
        freq = col(r, c["freq"]).strip()
        who = col(r, c["nguoi"]).strip()
        meta = " · ".join(x for x in [who, freq] if x)
        if "ngày" in freq.lower():          # việc HÀNG NGÀY -> có trạng thái làm/lỡ theo ngày
            missed = any(t in col(r, c["missed"]) for t in cands)
            ic = "🔴" if missed else "✅"
            extra = " · 🔴 LỠ" if missed else ""
        else:                               # tuần/tháng -> chỉ nhắc + số lần lỡ trong tháng
            ic = "🔁"
            n = to_int(col(r, c["nmiss"]))
            extra = f" · lỡ {n} lần/tháng" if n else ""
        lines.append(f"{ic} <b>{name}</b> — <i>{meta}</i>{extra}")
    if not lines:
        return ("", 0)
    return ("🔁 <b>VIỆC ĐỊNH KỲ HÀNG NGÀY</b>\n" + "\n".join(lines), len(lines))


def _detect_newly_done(grid, state, now):
    """Phát hiện việc KÉO DÀI vừa chuyển sang hoàn thành (so với lần chạy trước) để
    báo 1 lần dưới nhóm ✅. Cập nhật state['ongoing_seen'] và state['done_reported']."""
    if not grid:
        return []
    c, hdr = _task_cols(grid)
    today_ddmm = f"{now.day:02d}/{now.month:02d}"
    seen = state.get("ongoing_seen", {})          # việc bot đã thấy 'đang làm'
    done_rep = state.setdefault("done_reported", {})
    cur_ongoing, announce = {}, []
    for r in grid[hdr + 1:]:
        ng = norm_date(col(r, c["ngay"]))
        if not ng:
            continue
        key = _task_key(r, c)
        if _row_complete(r, c):
            if key not in done_rep and (key in seen or ng == today_ddmm):
                done_rep[key] = today_ddmm        # đánh dấu đã xử lý
                if key in seen and ng != today_ddmm:
                    announce.append(r)            # việc cũ đang làm -> vừa xong
        else:
            cur_ongoing[key] = 1
    state["ongoing_seen"] = cur_ongoing
    return announce


# ---------------------------------------------------------------- 2 & 3 & 4 & 5 (ads)
def _ads_cols(grid):
    """Dò cột "Báo Cáo Ads" theo TÊN HEADER (chống chèn/dịch cột)."""
    hdr = 0
    for i, r in enumerate(grid[:8]):
        if any((x or "").strip() == "Chi tiêu ngày" for x in r):
            hdr = i
            break
    h = grid[hdr]

    def idx(name):
        for i, x in enumerate(h):
            if (x or "").strip() == name:
                return i
        return -1

    ngay = [i for i, x in enumerate(h) if (x or "").strip() in ("Ngày", "Ngày ")]
    sdt = [i for i, x in enumerate(h) if (x or "").strip() == "SDT"]
    slkh = [i for i, x in enumerate(h) if (x or "").strip() == "SLKH"]
    m_chi = idx("Tổng chi")
    c = {
        "hdr": hdr,
        "sp_ngay": min(ngay) if ngay else 2, "sp_chi": idx("Chi tiêu ngày"),
        "sp_sdt": (min(sdt) if sdt else -1), "sp_dthu": idx("Doanh thu"),
        "sp_zalo": idx("SĐT Zalo"),
        "m_thang": (m_chi - 1 if m_chi > 0 else 10), "m_chi": m_chi,
        "m_dthu": idx("Tổng doanh thu"),
        "m_sdt": next((i for i in sdt if i > m_chi), -1),
        "m_slkh": next((i for i in slkh if i > m_chi), -1),
        "m_tyle": idx("Tỉ lệ chốt"), "m_cpdthu": idx("$/Dthu"),
        "td_ngay": max(ngay) if ngay else 25, "td_chi": idx("Chi Tiêu"),
        "td_lead": idx("Lead"), "td_cv": idx("CV"),
        # TD theo tháng: bảng riêng phía dưới, dò từ chính dòng header của nó
        "tdm_thang": m_chi - 1 if m_chi > 0 else 10, "tdm_chi": m_chi,
        "tdm_cv": 14, "tdm_cpcv": 15,
    }
    for r in grid:
        nm = {(x or "").strip(): i for i, x in enumerate(r)}
        if "Tổng chi" in nm and "CV" in nm and "$/CV" in nm:
            c["tdm_thang"] = nm.get("Tháng", c["tdm_thang"])
            c["tdm_chi"] = nm["Tổng chi"]
            c["tdm_cv"] = nm["CV"]
            c["tdm_cpcv"] = nm["$/CV"]
            break
    return c


def find_daily(grid, col_ngay, today_ddmm):
    """Trả về dòng đầu tiên có Ngày == hôm nay trong block ads."""
    for r in grid[2:]:
        if norm_date(col(r, col_ngay)) == today_ddmm:
            return r
    return None


# Ô chi tiêu TRỐNG = Meta lỗi nên ads_updater không ghi (ngày không chạy ads thì ô là 0)
NO_SPEND = "• Chi tiêu: ⚠️ <b>chưa lấy được số từ Meta</b>, lượt sau sẽ thử lại"


def section_ads_sp_day(grid, ac, today_ddmm):
    r = find_daily(grid, ac["sp_ngay"], today_ddmm)
    out = ["<b>2️⃣ ADS SẢN PHẨM — TRONG NGÀY</b>"]
    if r is None:
        out.append("• Chưa có dữ liệu nhập cho hôm nay.")
        return "\n".join(out)
    chi, sdt, dthu = to_int(col(r, ac["sp_chi"])), to_int(col(r, ac["sp_sdt"])), to_int(col(r, ac["sp_dthu"]))
    ok = bool(col(r, ac["sp_chi"]).strip())
    out.append(f"• Chi tiêu: <b>{vnd(chi)}</b>" if ok else NO_SPEND)
    out.append(f"• Doanh thu: <b>{vnd(dthu)}</b>")
    out.append(f"• Chi tiêu/Doanh thu: <b>{pct(chi, dthu) if ok else '—'}</b>")
    out.append(f"• SĐT: <b>{sdt}</b>")
    out.append(f"• Chi tiêu/SĐT: <b>{per(chi, sdt) if ok else '—'}</b>")
    return "\n".join(out)


def section_ads_td_day(grid, ac, today_ddmm):
    r = find_daily(grid, ac["td_ngay"], today_ddmm)
    out = ["<b>3️⃣ ADS TUYỂN DỤNG — TRONG NGÀY</b>"]
    if r is None:
        out.append("• Chưa có dữ liệu nhập cho hôm nay.")
        return "\n".join(out)
    chi, lead, cv = to_int(col(r, ac["td_chi"])), to_int(col(r, ac["td_lead"])), to_int(col(r, ac["td_cv"]))
    ok = bool(col(r, ac["td_chi"]).strip())
    has_lead = ok or bool(col(r, ac["td_lead"]).strip())
    out.append(f"• Chi tiêu: <b>{vnd(chi)}</b>" if ok else NO_SPEND)
    out.append(f"• Lead (tin nhắn): <b>{lead if has_lead else 'chưa lấy được'}</b>")
    out.append(f"• Chi phí/Lead: <b>{per(chi, lead) if ok else '—'}</b>")
    out.append(f"• CV: <b>{cv}</b>")
    out.append(f"• Chi phí/CV: <b>{per(chi, cv) if ok else '—'}</b>")
    return "\n".join(out)


def _month_row(grid, thang_col, chi_col, month):
    for r in grid:
        if col(r, thang_col).strip() == str(month) and col(r, chi_col).strip():
            return r
    return None


def section_ads_sp_month(grid, ac, month):
    """Bảng SP theo tháng."""
    out = [f"<b>4️⃣ ADS SẢN PHẨM — THÁNG {month}</b>"]
    target = _month_row(grid, ac["m_thang"], ac["m_chi"], month)
    if target is None:
        out.append("• Chưa có dữ liệu tháng này.")
        return "\n".join(out)
    chi = to_int(col(target, ac["m_chi"]))
    dthu = to_int(col(target, ac["m_dthu"]))
    slkh = to_int(col(target, ac["m_slkh"]))
    tyle = col(target, ac["m_tyle"]) or pct(slkh, to_int(col(target, ac["m_sdt"])))
    cpdthu = col(target, ac["m_cpdthu"]) or pct(chi, dthu)
    out.append(f"• Chi tiêu: <b>{vnd(chi)}</b>")
    out.append(f"• Doanh thu: <b>{vnd(dthu)}</b>")
    out.append(f"• Chi phí/Doanh thu: <b>{cpdthu}</b>")
    out.append(f"• Số khách chốt: <b>{slkh}</b>")
    out.append(f"• Giá trị/khách chốt: <b>{per(dthu, slkh)}</b>")
    out.append(f"• Tỷ lệ chốt: <b>{tyle}</b>")
    return "\n".join(out)


def section_ads_td_month(grid, ac, month):
    """Bảng TD theo tháng (bảng riêng phía dưới)."""
    out = [f"<b>5️⃣ ADS TUYỂN DỤNG — THÁNG {month}</b>"]
    # bảng TD nằm dưới bảng SP -> lấy dòng tháng khớp mà KHÔNG phải bảng SP
    rows = [r for r in grid
            if col(r, ac["tdm_thang"]).strip() == str(month) and col(r, ac["tdm_chi"]).strip()]
    target = rows[-1] if rows else None      # bảng TD ở dưới -> lấy dòng cuối
    if target is None or len(rows) < 2:
        out.append("• Chưa có dữ liệu tháng này.")
        return "\n".join(out)
    chi = to_int(col(target, ac["tdm_chi"]))
    cv = to_int(col(target, ac["tdm_cv"]))
    cpcv = col(target, ac["tdm_cpcv"]) or per(chi, cv)
    out.append(f"• Chi tiêu: <b>{vnd(chi)}</b>")
    out.append(f"• CV nhận: <b>{cv}</b>")
    out.append(f"• Chi phí/CV: <b>{cpcv}</b>")
    return "\n".join(out)


# ---------------------------------------------------------------- send
def send_telegram(text):
    if not BOT_TOKEN or not CHAT_ID:
        print("[!] Thiếu BOT_TOKEN / CHAT_ID — in ra màn hình thay vì gửi:\n")
        print(text)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=payload), timeout=60) as r:
        print("Telegram:", r.status)


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


WORK_LOOKBACK = 4   # số ngày quét lùi để gửi bù các ngày bị bỏ sót


def _send_work_day(day, grid, rec_grid, state, is_today, remind_today):
    """Xử lý 1 ngày trong vùng quét (việc theo dõi + việc định kỳ)."""
    ddmm = f"{day.day:02d}/{day.month:02d}"
    key = f"{day.year}-{ddmm}"
    entry = state.get(key, {})
    seen = key in state               # bot đã từng theo dõi ngày này chưa
    tbody, tcount = section_tasks(day, grid)
    rbody, rcount = section_recurring(day, rec_grid)
    body = "\n\n".join(b for b, n in [(tbody, tcount), (rbody, rcount)] if n > 0)
    count = tcount + rcount

    if count == 0:
        # Chỉ nhắc cho đúng HÔM NAY buổi tối; không nhắc ngày cũ.
        if is_today and remind_today and not entry.get("reminded"):
            send_telegram(
                f"⚠️ <b>NHẮC NHẬP BÁO CÁO CÔNG VIỆC</b>\n"
                f"🗓 Ngày {day.strftime('%d/%m/%Y')} chưa có đầu việc nào trong "
                f"sheet <i>Daily Report</i>.\nNhân viên vui lòng cập nhật."
            )
            entry["reminded"] = True
            state[key] = entry
        return

    h = hashlib.md5(body.encode("utf-8")).hexdigest()
    if entry.get("hash") == h:
        return                        # đã gửi đúng nội dung này rồi
    # Ngày CŨ mà bot chưa từng theo dõi -> bỏ qua, tránh dump lịch sử khi mới deploy.
    if not is_today and not seen:
        return
    # Ngày CŨ đã từng gửi báo cáo -> không re-gửi bản cập nhật (thay đổi đã có ở 🎉 / báo cáo hôm nay).
    if not is_today and "hash" in entry:
        return

    if "hash" in entry:
        tag = " (🔄 CẬP NHẬT)"         # đã gửi trước đó, giờ NV sửa
    elif not is_today:
        tag = " (⏰ GỬI BÙ)"           # ngày cũ từng bị bỏ sót, giờ mới có dữ liệu
    else:
        tag = ""                      # báo cáo bình thường trong ngày
    header = (
        f"🧑‍💻 <b>BÁO CÁO CÔNG VIỆC{tag} — NÔNG SẢN TUẤN TÚ</b>\n"
        f"🗓 {day.strftime('%d/%m/%Y')}\n{'─' * 22}"
    )
    send_telegram(header + "\n\n" + body)
    entry["hash"] = h
    state[key] = entry


def process_work(anchor, remind_today):
    """`anchor` = ngày cần báo cáo (NGÀY HÔM TRƯỚC). Quét lùi WORK_LOOKBACK ngày từ anchor:
    ngày bị bỏ sót (đã nhắc) rồi NV nhập sau -> GỬI BÙ đúng ngày đó; ngày cũ chưa từng theo dõi -> bỏ qua.
    remind_today=True -> nếu ngày anchor trống thì nhắc 1 lần."""
    grid = fetch_grid(SHEET_TASKS, TASKS_SHEET_ID)
    rec_grid = fetch_grid(SHEET_RECURRING, TASKS_SHEET_ID)   # tab việc định kỳ (1 lần)
    state = load_state()
    newly_done = _detect_newly_done(grid, state, anchor)  # việc kéo dài vừa hoàn thành
    if newly_done:                                     # báo riêng 1 lần, không đụng dedup ngày
        c, _ = _task_cols(grid)
        lines = "\n".join(_fmt_task(r, c, show_deadline=True) for r in newly_done)
        send_telegram(
            f"🎉 <b>VIỆC VỪA HOÀN THÀNH</b> (việc kéo dài nhiều ngày)\n{'─' * 22}\n{lines}"
        )
    for offset in range(WORK_LOOKBACK, -1, -1):       # cũ -> mới
        day = anchor - timedelta(days=offset)
        is_anchor = (offset == 0)
        # nếu ngày anchor vừa có việc kéo dài hoàn thành thì không nhắc 'trống' nữa
        rt = remind_today and not (is_anchor and newly_done)
        _send_work_day(day, grid, rec_grid, state, is_anchor, rt)
    save_state(state)


def _work_body(day, grid, rec_grid):
    """(body, count) phần CÔNG VIỆC (đầu việc + việc định kỳ) cho 1 ngày."""
    tbody, tcount = section_tasks(day, grid)
    rbody, rcount = section_recurring(day, rec_grid)
    parts = [b for b, n in [(tbody, tcount), (rbody, rcount)] if n > 0]
    return ("\n\n".join(parts), tcount + rcount)


def _ads_body(target):
    """Chuỗi 4 mục CHI PHÍ ADS (SP/TD ngày + SP/TD tháng) cho 1 ngày."""
    ads = fetch_grid(SHEET_ADS, ADS_SHEET_ID)
    return _ads_text(ads, _ads_cols(ads), target)


def _ads_text(ads, ac, target):
    ddmm = f"{target.day:02d}/{target.month:02d}"
    return "\n\n".join([
        section_ads_sp_day(ads, ac, ddmm),
        section_ads_td_day(ads, ac, ddmm),
        section_ads_sp_month(ads, ac, target.month),
        section_ads_td_month(ads, ac, target.month),
    ])


def process_ads(target):
    """Báo cáo ADS lẻ (mode 'ads') cho ngày `target` — chống gửi trùng."""
    ddmm = f"{target.day:02d}/{target.month:02d}"
    body = _ads_body(target)
    state = load_state()
    key = f"ads-{target.year}-{ddmm}"
    entry = state.get(key, {})
    h = hashlib.md5(body.encode("utf-8")).hexdigest()
    if entry.get("hash") == h:
        print(f"[{key}] Nội dung không đổi -> bỏ qua")
        return
    tag = " (🔄 CẬP NHẬT)" if "hash" in entry else ""
    header = (
        f"📊 <b>BÁO CÁO ADS{tag} — NÔNG SẢN TUẤN TÚ</b>\n"
        f"🗓 Số liệu ngày {target.strftime('%d/%m/%Y')}\n{'─' * 22}"
    )
    send_telegram(header + "\n\n" + body)
    entry["hash"] = h
    state[key] = entry
    save_state(state)


RESEND_PCT = 5   # sếp chốt 24/12/2026: chi tiêu lệch từ 5% so với tin ĐÃ GỬI mới gửi lại


def _secret_hash(text):
    """Băm có khoá: state.json nằm trong repo PUBLIC, băm thường thì đoán ngược được số ngắn (SĐT, lead...)."""
    return hmac.new(BOT_TOKEN.encode(), text.encode("utf-8"), hashlib.sha256).hexdigest()[:12]


def _ads_split(ads, ac, target):
    """Tách ads thành (chi tiêu, phần còn lại): Meta chốt chi tiêu hôm trước trễ nên số nhích mỗi lượt.
    chi tiêu = {mục: số tiền}; phần còn lại = 4 mục dựng với chi tiêu = 0 (chỉ còn doanh thu, SĐT, lead, CV...)."""
    ddmm = f"{target.day:02d}/{target.month:02d}"
    g = [list(r) for r in ads]
    spend = {}

    def take(name, row, chi_col, *derived):
        if row is None or not 0 <= chi_col < len(row):
            return
        spend[name] = to_int(row[chi_col])
        if row[chi_col].strip():           # ô trống (Meta lỗi) giữ trống -> lấy lại được số thì gửi cập nhật
            row[chi_col] = "0"
        for i in derived:                  # ô $/Dthu, $/CV trong Sheet cũng chạy theo chi tiêu
            if 0 <= i < len(row):
                row[i] = ""

    m = str(target.month)
    td_rows = [r for r in g if col(r, ac["tdm_thang"]).strip() == m and col(r, ac["tdm_chi"]).strip()]
    take("sp_thang", _month_row(g, ac["m_thang"], ac["m_chi"], target.month), ac["m_chi"], ac["m_cpdthu"])
    if len(td_rows) >= 2:                  # giống section_ads_td_month: bảng TD là dòng tháng cuối
        take("td_thang", td_rows[-1], ac["tdm_chi"], ac["tdm_cpcv"])
    take("sp_ngay", find_daily(g, ac["sp_ngay"], ddmm), ac["sp_chi"])
    take("td_ngay", find_daily(g, ac["td_ngay"], ddmm), ac["td_chi"])
    return spend, _ads_text(g, ac, target)


def _mask_spend(spend, key):
    """Che số tiền trước khi lưu state (repo PUBLIC): nhân hệ số bí mật riêng từng ngày + từng mục.
    Vẫn so được % lệch vì hệ số giữ nguyên giữa các lượt."""
    return {k: round(v * (1 + int(_secret_hash(f"{key}|{k}")[:8], 16) / 1e6), 2) for k, v in spend.items()}


def _changes(old, new):
    """Tên các phần đổi ĐÁNG KỂ so với tin đã gửi ([] = không gửi lại).
    🎉 việc vừa xong chỉ có ở 1 lượt nên lượt sau mất khối này không tính là đổi."""
    out = [k for k in sorted(set(old["khoi"]) | set(new["khoi"])) if old["khoi"].get(k) != new["khoi"].get(k)]
    for k in sorted(set(old["chi"]) | set(new["chi"])):
        a, b = old["chi"].get(k, 0), new["chi"].get(k, 0)
        if a != b and (not a or abs(b - a) / a * 100 >= RESEND_PCT):
            out.append(f"chi_{k}")
    return out


def process_daily(anchor, remind_today=True):
    """TIN GỘP: công việc + việc định kỳ + 🎉 việc vừa xong + chi phí ads —
    tất cả số liệu NGÀY HÔM TRƯỚC, chỉ MỘT tin Telegram.
    Vẫn GỬI BÙ (tin riêng) cho ngày cũ bị bỏ sót rồi nhân viên nhập muộn."""
    grid = fetch_grid(SHEET_TASKS, TASKS_SHEET_ID)
    rec_grid = fetch_grid(SHEET_RECURRING, TASKS_SHEET_ID)
    state = load_state()

    # việc kéo dài vừa chuyển sang hoàn thành -> chèn vào tin gộp của ngày anchor
    newly_done = _detect_newly_done(grid, state, anchor)

    # Pancake: ghi SĐT mới (FB) vào cột SDT của SP + đếm SĐT Zalo (nguồn tự nhiên).
    pk = _run_pancake_updater(anchor, state)

    # GỬI BÙ các ngày CŨ bị bỏ sót (chỉ công việc, tin riêng — hiếm khi xảy ra)
    for offset in range(WORK_LOOKBACK, 0, -1):
        day = anchor - timedelta(days=offset)
        _send_work_day(day, grid, rec_grid, state, is_today=False, remind_today=False)

    # ---- TIN GỘP cho ngày anchor
    ddmm = f"{anchor.day:02d}/{anchor.month:02d}"
    work_body, wcount = _work_body(anchor, grid, rec_grid)
    blocks = []
    if work_body:
        blocks.append(("viec", "🧑‍💻 <b>CÔNG VIỆC</b>\n" + work_body))
    elif remind_today:
        blocks.append(("viec", "🧑‍💻 <b>CÔNG VIỆC</b>\n⚠️ Chưa có nhân viên nhập công việc."))
    if newly_done:
        c, _ = _task_cols(grid)
        blocks.append(("vua_xong",
            "🎉 <b>VIỆC VỪA HOÀN THÀNH</b> (kéo dài nhiều ngày)\n" +
            "\n".join(_fmt_task(r, c, show_deadline=True) for r in newly_done)
        ))
    ads = fetch_grid(SHEET_ADS, ADS_SHEET_ID)
    ac = _ads_cols(ads)
    blocks.append(("ads", "📊 <b>CHI PHÍ ADS</b>\n" + _ads_text(ads, ac, anchor)))
    if pk is not None:
        import pancake_updater
        blocks.append(("pancake", "📞 <b>SĐT PANCAKE (FB + Zalo)</b>\n" + "\n".join(pancake_updater.lines(pk))))
    elif os.environ.get("PANCAKE_FB_TOKEN") or os.environ.get("PANCAKE_ZALO_TOKEN"):
        blocks.append(("pancake", PANCAKE_FAIL))
    body = "\n\n".join(t for _, t in blocks)

    key = f"daily-{anchor.year}-{ddmm}"
    spend, ads_rest = _ads_split(ads, ac, anchor)
    parts = {n: t for n, t in blocks if n not in ("ads", "vua_xong")}
    parts.update((f"ads{i}", t) for i, t in enumerate(ads_rest.split("\n\n"), 2))
    sig = {"khoi": {n: _secret_hash(t) for n, t in parts.items()}, "chi": _mask_spend(spend, key)}
    entry = state.get(key, {})
    h = hashlib.md5(body.encode("utf-8")).hexdigest()
    if entry.get("hash") == h:
        print(f"[{key}] không đổi -> bỏ qua")
    elif "sig" in entry and not newly_done and not _changes(entry["sig"], sig):
        # giữ nguyên sig của tin ĐÃ GỬI -> nhích dần nhiều lượt vẫn cộng dồn tới ngưỡng
        print(f"[{key}] không đổi đáng kể (chi tiêu lệch dưới {RESEND_PCT}%) -> bỏ qua")
    else:
        if "sig" in entry:                 # chỉ in tên phần đổi, không in nội dung (nhật ký PUBLIC)
            doi = _changes(entry["sig"], sig) + (["vua_xong"] if newly_done else [])
            print(f"[{key}] phần đổi: {', '.join(doi)}")
        tag = " (🔄 CẬP NHẬT)" if "hash" in entry else ""
        header = (
            f"📋 <b>BÁO CÁO HÀNG NGÀY{tag} — NÔNG SẢN TUẤN TÚ</b>\n"
            f"🗓 Số liệu ngày {anchor.strftime('%d/%m/%Y')}\n{'─' * 22}"
        )
        send_telegram(header + "\n\n" + body)
        entry["hash"] = h
        entry["sig"] = sig
        entry.pop("khoi", None)
        state[key] = entry
    save_state(state)


def _run_ads_updater(target):
    """Tự kéo chi tiêu + tin nhắn từ Meta rồi ghi vào Sheet (nếu có META_TOKEN)."""
    if not META_TOKEN:
        return
    try:
        import ads_updater
        ads_updater.run(target=target)
    except Exception as e:
        print("[ads_updater] bỏ qua (lỗi):", e, file=sys.stderr)


# Lỗi ngoài dự kiến (từng nguồn lỗi đã được pancake_updater.lines nói rõ) — vẫn phải báo, không im lặng
PANCAKE_FAIL = "📞 <b>SĐT PANCAKE (FB + Zalo)</b>\n⚠️ Chưa lấy được số từ Pancake, cần kiểm tra lại bot."


def _run_pancake_updater(target, state):
    """Kéo SĐT mới từ Pancake (FB -> cột SDT của SP; Zalo -> nguồn tự nhiên).
    1 nguồn lỗi -> vẫn trả số nguồn kia + pk['err']. None nếu chưa cấu hình token / lỗi ngoài dự kiến."""
    if not (os.environ.get("PANCAKE_FB_TOKEN") or os.environ.get("PANCAKE_ZALO_TOKEN")):
        return None
    try:
        import pancake_updater
        return pancake_updater.run(target, state)
    except Exception as e:
        print("[pancake] bỏ qua (lỗi):", e, file=sys.stderr)
        return None


def _dayset(start, end):
    """Tập chuỗi 'dd/mm' trong khoảng [start, end]."""
    s, d = set(), start
    while d <= end:
        s.add(f"{d.day:02d}/{d.month:02d}")
        d += timedelta(days=1)
    return s


def section_period_ads(grid, ac, dayset):
    """Tổng hợp ADS (SP + TD + SĐT + Zalo) cộng dồn các ngày trong `dayset`."""
    sp_chi = sp_sdt = sp_zalo = sp_dthu = 0
    td_chi = td_lead = td_cv = 0
    for r in grid[2:]:
        if norm_date(col(r, ac["sp_ngay"])) in dayset:
            sp_chi += to_int(col(r, ac["sp_chi"]))
            sp_sdt += to_int(col(r, ac["sp_sdt"]))
            if ac.get("sp_zalo", -1) >= 0:
                sp_zalo += to_int(col(r, ac["sp_zalo"]))
            sp_dthu += to_int(col(r, ac["sp_dthu"]))
        if norm_date(col(r, ac["td_ngay"])) in dayset:
            td_chi += to_int(col(r, ac["td_chi"]))
            td_lead += to_int(col(r, ac["td_lead"]))
            td_cv += to_int(col(r, ac["td_cv"]))
    sp = [
        "🛒 <b>SẢN PHẨM</b>",
        f"• Chi tiêu: <b>{vnd(sp_chi)}</b>",
        f"• SĐT (ads): <b>{sp_sdt}</b> · Chi phí/SĐT: <b>{per(sp_chi, sp_sdt)}</b>",
        f"• SĐT Zalo (tự nhiên): <b>{sp_zalo}</b>",
        f"• Doanh thu: <b>{vnd(sp_dthu)}</b>",
    ]
    td = [
        "🧑‍💼 <b>TUYỂN DỤNG</b>",
        f"• Chi tiêu: <b>{vnd(td_chi)}</b>",
        f"• Lead (tin nhắn): <b>{td_lead}</b> · Chi phí/Lead: <b>{per(td_chi, td_lead)}</b>",
        f"• CV: <b>{td_cv}</b> · Chi phí/CV: <b>{per(td_chi, td_cv)}</b>",
    ]
    return "\n".join(sp) + "\n\n" + "\n".join(td)


def section_period_pancake(start, end):
    """4 dòng SĐT cả kỳ đọc thẳng Pancake (mỗi SĐT tính 1 lần/kỳ — cộng từng ngày sẽ đếm trùng)."""
    if not (os.environ.get("PANCAKE_FB_TOKEN") or os.environ.get("PANCAKE_ZALO_TOKEN")):
        return ""
    try:
        import pancake_updater
        pk = pancake_updater.period(start, end)
        return "📞 <b>SĐT PANCAKE (FB + Zalo) cả kỳ</b>\n" + "\n".join(pancake_updater.lines(pk))
    except Exception as e:
        print("[pancake] kỳ bỏ qua (lỗi):", e, file=sys.stderr)
        return PANCAKE_FAIL


def _send_period(state_key, header, dayset, start=None, end=None):
    ads = fetch_grid(SHEET_ADS, ADS_SHEET_ID)
    ac = _ads_cols(ads)
    body = header + "\n\n" + section_period_ads(ads, ac, dayset)
    pk = section_period_pancake(start, end) if start else ""
    if pk:
        body += "\n\n" + pk
    state = load_state()
    entry = state.get(state_key, {})
    h = hashlib.md5(body.encode("utf-8")).hexdigest()
    if entry.get("hash") == h:
        print(f"[{state_key}] không đổi -> bỏ qua")
        return
    send_telegram(body)
    entry["hash"] = h
    state[state_key] = entry
    save_state(state)


def process_weekly(now=None):
    """Báo cáo TUẦN TRƯỚC (T2–CN). Chạy đầu tuần này."""
    today = (now or now_vn()).date()
    monday = today - timedelta(days=today.weekday())     # T2 tuần này
    start = monday - timedelta(days=7)                    # T2 tuần trước
    end = monday - timedelta(days=1)                      # CN tuần trước
    iso = start.isocalendar()
    header = (
        f"📅 <b>BÁO CÁO TUẦN — NÔNG SẢN TUẤN TÚ</b>\n"
        f"🗓 Tuần {start.strftime('%d/%m')} – {end.strftime('%d/%m/%Y')}\n{'─' * 22}"
    )
    _send_period(f"weekly-{iso[0]}-W{iso[1]:02d}", header, _dayset(start, end), start, end)


def process_monthly(now=None):
    """Báo cáo THÁNG TRƯỚC. Chạy ngày 1 tháng này."""
    first = (now or now_vn()).date().replace(day=1)
    end = first - timedelta(days=1)                       # ngày cuối tháng trước
    start = end.replace(day=1)                            # ngày 1 tháng trước
    header = (
        f"📆 <b>BÁO CÁO THÁNG {end.month}/{end.year} — NÔNG SẢN TUẤN TÚ</b>\n"
        f"🗓 {start.strftime('%d/%m')} – {end.strftime('%d/%m/%Y')}\n{'─' * 22}"
    )
    _send_period(f"monthly-{end.year}-{end.month:02d}", header, _dayset(start, end), start, end)


def main():
    # TẤT CẢ báo cáo đều là số liệu NGÀY HÔM TRƯỚC, gửi buổi sáng.
    mode = sys.argv[1] if len(sys.argv) > 1 else "daily"
    yesterday = now_vn() - timedelta(days=1)
    if mode == "daily":                # 1 TIN GỘP: công việc + ads
        _run_ads_updater(yesterday)    # kéo ads về Sheet trước khi báo
        process_daily(yesterday, remind_today=True)
    elif mode == "work":               # chạy lẻ phần công việc
        process_work(yesterday, remind_today=True)
    elif mode == "ads":                # chạy lẻ phần ads
        _run_ads_updater(yesterday)
        process_ads(yesterday)
    elif mode == "weekly":             # tổng hợp tuần trước (chạy đầu tuần)
        process_weekly()
    elif mode == "monthly":            # tổng hợp tháng trước (chạy đầu tháng)
        process_monthly()
    else:
        sys.exit(f"Mode không hợp lệ: {mode} (daily / work / ads / weekly / monthly)")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("LỖI:", e, file=sys.stderr)
        sys.exit(1)
