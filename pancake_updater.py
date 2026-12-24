#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kéo SỐ ĐIỆN THOẠI MỚI trong ngày từ Pancake (pages.fm) cho 2 nguồn:
  - FB  (page quảng cáo)  -> ghi vào cột "SDT" khối SP trong "Báo Cáo Ads"
  - Zalo (nguồn tự nhiên) -> trả về để báo cáo Telegram (mục "nguồn số tự nhiên")

"SĐT mới trong ngày" = số điện thoại LẦN ĐẦU xuất hiện trong ngày (đã trừ các SĐT
đã thấy ở ngày trước). Để nhớ SĐT đã thấy, lưu HASH (không lưu số thật) trong state.json.

API: https://pages.fm/api/public_api/v1/pages/{page_id}/conversations
     ?page_access_token=...&since=<unix>&until=<unix>&page_number=<n>
Mỗi hội thoại có has_phone + recent_phone_numbers[].phone_number.
LƯU Ý: since/until của v1 lọc theo NGÀY TẠO hội thoại -> khách cũ nhắn lại (hội thoại tạo
từ trước) KHÔNG hiện. Pancake (giao diện) đếm theo hội thoại CÓ HOẠT ĐỘNG trong kỳ -> lấy thêm
danh sách v2 (mới cập nhật trước, lùi bằng last_conversation_id) để đếm đủ như Pancake.

4 dòng SĐT trong báo cáo (15/10/2026, mỗi kênh đếm 1 SĐT 1 lần trong kỳ):
  (1) SĐT mới lần đầu  = SĐT page FB trong kỳ, CHƯA từng thấy trước kỳ (từ BACKFILL_SINCE)
  (2) SĐT khách cũ     = SĐT page FB trong kỳ, ĐÃ thấy trước kỳ (khách cũ nhắn lại)
  (3) SĐT Zalo         = mọi SĐT kênh Zalo trong kỳ (mới + cũ), tách riêng
  (4) Tổng FB + Zalo   = (1) + (2) + (3)  -> khớp số SĐT Pancake cùng kỳ (2 kênh cộng lại)
"""
import os
import json
import base64
import hashlib
from datetime import datetime, timedelta, timezone

import requests
import gspread
from google.oauth2.service_account import Credentials

VN_TZ = timezone(timedelta(hours=7))
BASE = "https://pages.fm/api/public_api/v1/pages"
ADS_SHEET_ID = os.environ.get("ADS_SHEET_ID", "1zkiqyJCV88gszPncZgNFhNQRDP6fvhAWaZ5Sgb479_I")
SHEET_ADS = "Báo Cáo Ads"

FB_TOKEN = os.environ.get("PANCAKE_FB_TOKEN", "").strip()
ZALO_TOKEN = os.environ.get("PANCAKE_ZALO_TOKEN", "").strip()
# Nạp lịch sử SĐT trước ngày báo cáo (1 lần) để chỉ đếm SĐT THỰC SỰ mới về sau.
BACKFILL_SINCE = os.environ.get("PANCAKE_BACKFILL_SINCE", "2026-06-01")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def _page_id(tok):
    """Mã page nằm sẵn trong khoá (JWT). Dán sai / thiếu ký tự -> báo lỗi KHOÁ, không phải lỗi mạng."""
    try:
        p = tok.split(".")[1]
        d = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
        return d.get("page_id") or d["id"]
    except Exception:
        raise SourceError("token", "khoá không đúng định dạng (dán thiếu hoặc nhầm)") from None


def _norm_phone(s):
    d = "".join(ch for ch in str(s or "") if ch.isdigit())
    # bỏ +84 -> 0 để dedup nhất quán
    if d.startswith("84") and len(d) >= 11:
        d = "0" + d[2:]
    return d


def _hash(num):
    return hashlib.sha1(num.encode()).hexdigest()[:16]


def _day_bounds(day):
    s = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=VN_TZ)
    e = s + timedelta(days=1) - timedelta(seconds=1)
    return int(s.timestamp()), int(e.timestamp())


class SourceError(RuntimeError):
    """1 nguồn Pancake không đọc được. code: 'token' (khoá bị đổi / hết hiệu lực) | 'net' (không phản hồi / lỗi khác)."""
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def _check(js, ver):
    """Báo SourceError khi Pancake không trả lời / từ chối — KHÔNG coi lỗi là '0 SĐT'."""
    if js is None:
        raise SourceError("net", f"Pancake v{ver}: không phản hồi")
    if js.get("success") is False:
        msg = str(js.get("message") or "không đọc được hội thoại")
        raise SourceError("token" if "token" in msg.lower() else "net", f"Pancake v{ver}: {msg}")
    return js.get("conversations") or []


_CHUNK = 25 * 86400  # API pages.fm trả rỗng nếu khoảng since/until quá rộng (>~1 tháng) -> chia nhỏ


def _api(tok, ver, params):
    """GET danh sách hội thoại (retry chống timeout lẻ). Trả JSON hoặc None."""
    pid = _page_id(tok)
    for attempt in range(3):
        try:
            r = requests.get(f"{BASE.replace('/v1/', f'/v{ver}/')}/{pid}/conversations",
                             params={"page_access_token": tok, **params}, timeout=90)
            return r.json()
        except Exception as e:
            # lỗi mạng của requests kèm cả URL -> che khoá trước khi in (repo + nhật ký public)
            print(f"[pancake] v{ver} {params.get('page_number') or ''} lỗi (lần {attempt + 1}): "
                  f"{str(e).replace(tok, '***')}")
    return None


def _phones_of(c):
    out = set()
    if c.get("has_phone") or c.get("recent_phone_numbers"):
        for ph in (c.get("recent_phone_numbers") or []):
            num = _norm_phone(ph.get("phone_number") or ph.get("captured"))
            if len(num) >= 9:
                out.add(num)
    return out


def _collect_phones(tok, since, until):
    """Tập SĐT (đã chuẩn hoá) của hội thoại TẠO trong [since, until]. Chia cửa sổ ≤25 ngày."""
    phones = set()
    seg_start = since
    while seg_start <= until:
        seg_end = min(seg_start + _CHUNK, until)
        pn = 1
        while pn <= 400:  # chặn vô hạn
            convs = _check(_api(tok, 1, {"since": seg_start, "until": seg_end, "page_number": pn}), 1)
            if not convs:
                break
            for c in convs:
                phones |= _phones_of(c)
            pn += 1
        seg_start = seg_end + 1
    return phones


def _ts(s):
    """'2026-10-09T03:05:11.691' (UTC, có/không Z) -> unix."""
    s = str(s or "").replace("Z", "")[:19]
    try:
        return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return 0


def _collect_active_phones(tok, since, until):
    """Tập SĐT của hội thoại CÓ HOẠT ĐỘNG (cập nhật) trong [since, until] — gồm khách cũ nhắn lại.
    v2 trả hội thoại mới cập nhật trước -> lùi trang tới khi cũ hơn `since`."""
    phones, last = set(), None
    for _ in range(300):  # chặn vô hạn (60 hội thoại/trang)
        convs = _check(_api(tok, 2, {"last_conversation_id": last} if last else {}), 2)
        if not convs:
            break
        for c in convs:
            if since <= _ts(c.get("updated_at")) <= until:
                phones |= _phones_of(c)
        last = convs[-1].get("id")
        if _ts(convs[-1].get("updated_at")) < since or len(convs) < 20:
            break
    return phones


def phones_in(tok, since, until):
    """Mọi SĐT 1 kênh trong kỳ = hội thoại tạo trong kỳ ∪ hội thoại có hoạt động trong kỳ."""
    return _collect_phones(tok, since, until) | _collect_active_phones(tok, since, until)


def split_period(tok, since, until, seen_hashes=None):
    """{'new','old','all'} của 1 kênh trong [since, until]. seen_hashes = HASH SĐT đã thấy TRƯỚC kỳ;
    None -> tự tải từ BACKFILL_SINCE tới trước kỳ (dùng cho báo cáo tuần/tháng/đối chiếu)."""
    if not tok:
        return {"new": 0, "old": 0, "all": 0}
    if seen_hashes is None:
        start = int(datetime.strptime(BACKFILL_SINCE, "%Y-%m-%d").replace(tzinfo=VN_TZ).timestamp())
        seen_hashes = {_hash(n) for n in _collect_phones(tok, start, since - 1)} if since > start else set()
    ph = phones_in(tok, since, until)
    old = sum(1 for n in ph if _hash(n) in seen_hashes)
    return {"new": len(ph) - old, "old": old, "all": len(ph)}


def period(start_day, end_day):
    """4 dòng SĐT cho kỳ [start_day, end_day] (ngày VN) — đọc thẳng Pancake, không dùng state."""
    s, u = _day_bounds(start_day)[0], _day_bounds(end_day)[1]
    pk = {}
    for name, tok in _sources():
        _load_source(pk, name, tok, s, u, lambda: split_period(tok, s, u))
    return _total(pk)


def stat_phones(tok, since, until):
    """Số 'SĐT' trên màn Thống kê của Pancake (phone_number_count = SĐT khách GỬI trong kỳ). None nếu lỗi."""
    if not tok:
        return 0
    try:
        js = requests.get(f"{BASE}/{_page_id(tok)}/statistics/pages", params={
            "page_access_token": tok, "since": since, "until": until}, timeout=90).json()
        if not js.get("success", True) or not isinstance(js.get("data"), list):
            return None
        return sum(int(r.get("phone_number_count") or 0) for r in js["data"])
    except Exception as e:
        print("[pancake] thống kê lỗi:", str(e).replace(tok, "***"))
        return None


NAMES = {"fb": "Facebook", "zalo": "Zalo"}
REASONS = {"token": "khoá Pancake sai hoặc hết hiệu lực, cần dán lại khoá",
           "missing": "chưa có khoá Pancake",
           "net": "Pancake không phản hồi, lượt chạy sau sẽ thử lại"}


def _sources():
    return (("fb", FB_TOKEN), ("zalo", ZALO_TOKEN))


def _load_source(pk, name, tok, since, until, count):
    """Đếm 1 nguồn rồi ghi vào pk. Nguồn lỗi -> pk['err'][name] = mã lý do, KHÔNG ảnh hưởng nguồn kia.
    Chỉ lưu MÃ lý do (state.json + tin Telegram không được chứa nội dung lỗi gốc)."""
    try:
        if not tok:
            raise SourceError("missing", "chưa cấu hình khoá")
        r = count()
    except Exception as e:
        code = getattr(e, "code", "net") if isinstance(e, SourceError) else "net"
        pk.setdefault("err", {})[name] = code
        print(f"[pancake] nguồn {NAMES[name]} LỖI ({code}): {str(e).replace(tok, '***') if tok else e}")
        return
    pk.get("err", {}).pop(name, None)
    pk[name], pk[f"{name}_old"], pk[f"{name}_all"] = r["new"], r["old"], r["all"]
    st = stat_phones(tok, since, until)
    if st is not None:
        pk[f"stat_{name}"] = st


def _total(pk):
    """Tổng chỉ có nghĩa khi ĐỦ 2 nguồn."""
    pk.pop("total", None)
    if pk.get("err"):
        return pk
    pk.pop("err", None)
    pk["total"] = pk["fb_all"] + pk["zalo_all"]
    return pk


def lines(pk):
    """4 dòng hiển thị (HTML Telegram) + đối chiếu màn Thống kê Pancake + định nghĩa. pk = kết quả run()/period().
    Nguồn lỗi -> dòng ⚠️ nói rõ nguồn nào + ghi 'chưa lấy được', không hiện số 0 giả."""
    err = pk.get("err") or {}
    none = "<b>chưa lấy được</b>"
    out = [f"⚠️ <b>Nguồn {NAMES[n]} đang lỗi</b>: {REASONS.get(c, REASONS['net'])}." for n, c in sorted(err.items())]
    out += [
        "• (1) SĐT mới lần đầu (FB): " + (none if "fb" in err else f"<b>{pk.get('fb', 0)}</b>"),
        "• (2) SĐT khách cũ nhắn lại (FB): " + (none if "fb" in err else f"<b>{pk.get('fb_old', 0)}</b>"),
        "• (3) SĐT Zalo: " + (none if "zalo" in err else f"<b>{pk.get('zalo_all', 0)}</b> (trong đó mới {pk.get('zalo', 0)})"),
        "• (4) Tổng SĐT FB + Zalo: " + ("<b>chưa đủ nguồn để cộng</b>" if err else
                                       f"<b>{pk.get('total', 0)}</b> = hội thoại có SĐT trên Pancake"),
    ]
    if not err and "stat_fb" in pk and "stat_zalo" in pk:
        out.append(f"• Màn Thống kê Pancake: FB {pk['stat_fb']} + Zalo {pk['stat_zalo']} = "
                   f"<b>{pk['stat_fb'] + pk['stat_zalo']}</b> (chỉ SĐT khách gửi trong kỳ)")
    out.append("<i>(1) số lần đầu nhắn page FB · (2) số đã nhắn trước kỳ, nay nhắn lại · "
               "(3) mọi số kênh Zalo · (4) = 1+2+3, mỗi kênh 1 số tính 1 lần. "
               "Thống kê thấp hơn (4) vì khách cũ nhắn lại không gửi lại SĐT thì Pancake không đếm.</i>")
    return out


def _extend_baseline(state, key, tok, upto_day):
    """Đảm bảo baseline (SĐT đã thấy) phủ HẾT tới ngày `upto_day` (bao gồm).
    Baseline chỉ tiến, KHÔNG chứa SĐT của ngày báo cáo -> chạy lại cùng ngày cho kết quả y hệt."""
    day_key = key + "_day"
    bl_day = state.get(day_key)  # ISO 'YYYY-MM-DD' đã phủ tới
    upto_iso = upto_day.strftime("%Y-%m-%d")
    if bl_day and bl_day >= upto_iso:
        return  # đã phủ đủ -> không tải lại (idempotent)
    if bl_day:
        prev = datetime.strptime(bl_day, "%Y-%m-%d").replace(tzinfo=VN_TZ)
        since = _day_bounds(prev + timedelta(days=1))[0]
    else:
        since = int(datetime.strptime(BACKFILL_SINCE, "%Y-%m-%d")
                    .replace(tzinfo=VN_TZ).timestamp())
    until = _day_bounds(upto_day)[1]
    seen = set(state.get(key, []))
    before = len(seen)
    # gồm cả hội thoại cũ có hoạt động -> SĐT đã đếm "mới" hôm qua không bị đếm mới lần nữa
    # Lần nạp ĐẦU (từ BACKFILL_SINCE) chỉ lùi 7 ngày cho phần hoạt động; các lần sau lấy đủ khoảng còn thiếu
    # (vd khoá hỏng nhiều tuần rồi mới dán khoá mới).
    active_since = since if bl_day else max(since, until - 7 * 86400)
    for num in _collect_phones(tok, since, until) | _collect_active_phones(tok, active_since, until):
        seen.add(_hash(num))
    state[key] = sorted(seen)
    state[day_key] = upto_iso
    print(f"[pancake] baseline {key}: +{len(seen) - before} (tổng {len(seen)}) tới {upto_iso}")


def _count_day(state, key, tok, day):
    """{'new','old','all'} trong NGÀY day so với baseline (SĐT đã thấy trước ngày). KHÔNG sửa baseline."""
    s, u = _day_bounds(day)
    return split_period(tok, s, u, set(state.get(key, [])))


def _gclient():
    info = os.environ.get("GOOGLE_SA_JSON")
    if info:
        creds = Credentials.from_service_account_info(json.loads(info), scopes=SCOPES)
    else:
        creds = Credentials.from_service_account_file(
            os.environ.get("GSA_FILE", "gsa.json"), scopes=SCOPES)
    return gspread.authorize(creds)


def _norm_ddmm(s):
    p = (s or "").strip().split("/")
    if len(p) >= 2 and p[0].strip().isdigit() and p[1].strip().isdigit():
        return f"{int(p[0])}/{int(p[1])}"
    return (s or "").strip()


ZALO_COL = 9          # cột J (nằm giữa khối SP và khối tháng, an toàn không đụng công thức)
ZALO_HEADER = "SĐT Zalo"


def _write_row(day, fb_new, zalo_new):
    """Ghi SĐT mới FB -> cột 'SDT' (khối SP) và SĐT Zalo -> cột 'SĐT Zalo' (J), đúng dòng ngày.
    None = nguồn đang lỗi -> KHÔNG đụng ô đó (để trống / giữ nguyên, không ghi 0)."""
    gc = _gclient()
    ws = gc.open_by_key(ADS_SHEET_ID).worksheet(SHEET_ADS)
    vals = ws.get_all_values()
    hdr = 0
    for i, r in enumerate(vals[:8]):
        if any((x or "").strip() == "Chi tiêu ngày" for x in r):
            hdr = i
            break
    h = vals[hdr]
    col_ngay = next((i for i, x in enumerate(h) if (x or "").strip() in ("Ngày", "Ngày ")), 2)
    col_sdt = next((i for i, x in enumerate(h) if (x or "").strip() == "SDT"), -1)
    col_zalo = next((i for i, x in enumerate(h) if (x or "").strip() == ZALO_HEADER), -1)
    updates = []
    if col_zalo < 0:  # chưa có cột Zalo -> tạo header ở cột J
        col_zalo = ZALO_COL
        updates.append({"range": gspread.utils.rowcol_to_a1(hdr + 1, col_zalo + 1),
                        "values": [[ZALO_HEADER]]})
    ddmm = f"{day.day}/{day.month}"
    row = None
    for i, r in enumerate(vals):
        if col_ngay < len(r) and "/" in r[col_ngay] and _norm_ddmm(r[col_ngay]) == ddmm:
            row = i
            break
    if row is None:
        print(f"[pancake] chưa có dòng ngày {ddmm} -> bỏ ghi")
        return
    if col_sdt >= 0 and fb_new is not None:
        updates.append({"range": gspread.utils.rowcol_to_a1(row + 1, col_sdt + 1),
                        "values": [[fb_new]]})
    if zalo_new is not None:
        updates.append({"range": gspread.utils.rowcol_to_a1(row + 1, col_zalo + 1),
                        "values": [[zalo_new]]})
    if not updates:
        return
    ws.batch_update(updates, value_input_option="USER_ENTERED")
    print(f"[pancake] ghi dòng {row + 1} ({ddmm}): SDT(FB)={fb_new} | Zalo={zalo_new}")


def run(target, state, write=True):
    """Trả về pk (xem _load_source/lines) hoặc None nếu chưa cấu hình khoá nào.
    Mỗi nguồn chạy RIÊNG: 1 nguồn lỗi thì nguồn kia vẫn đếm, ghi sheet và lưu state bình thường."""
    if not FB_TOKEN and not ZALO_TOKEN:
        return None
    day_before = target - timedelta(days=1)
    s, u = _day_bounds(target)
    key = f"{target.year}-{target.month:02d}-{target.day:02d}"
    # Nguồn đã có số cho ngày này thì giữ nguyên: hội thoại hôm qua mà khách nhắn tiếp hôm nay sẽ "trôi" khỏi
    # ngày hôm qua -> đếm lại ở mốc 07h/08h sẽ tụt số và gửi CẬP NHẬT thừa. Chỉ đếm lại nguồn còn thiếu/lỗi.
    pk = json.loads(json.dumps(state.get("pk_daily", {}).get(key) or {}))

    def count(name, tok):
        _extend_baseline(state, f"pk_seen_{name}", tok, day_before)
        return _count_day(state, f"pk_seen_{name}", tok, target)

    for name, tok in _sources():
        if f"{name}_all" not in pk or name in pk.get("err", {}):
            _load_source(pk, name, tok, s, u, lambda: count(name, tok))
    _total(pk)
    err = pk.get("err", {})
    print(f"[pancake {target.strftime('%d/%m')}] "
          + ("FB=lỗi" if "fb" in err else f"SĐT FB mới={pk['fb']} cũ={pk['fb_old']}") + " | "
          + ("Zalo=lỗi" if "zalo" in err else f"Zalo={pk['zalo_all']} (mới {pk['zalo']})")
          + f" | tổng={pk.get('total', 'chưa đủ')}")
    if write:  # sheet giữ như cũ: cột SDT = SĐT mới FB, cột 'SĐT Zalo' = SĐT mới Zalo
        try:
            _write_row(target, None if "fb" in err else pk["fb"], None if "zalo" in err else pk["zalo"])
        except Exception as e:
            print("[pancake] lỗi ghi sheet:", e)
    state.setdefault("pk_daily", {})[key] = pk
    return pk


if __name__ == "__main__":
    import argparse
    import ssl
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="dd/mm/yyyy")
    ap.add_argument("--to", help="dd/mm/yyyy — có thì in 4 dòng SĐT cho kỳ --date..--to (đối chiếu Pancake, không ghi gì)")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--local-ssl", action="store_true", help="bỏ verify SSL khi test máy")
    a = ap.parse_args()
    if a.local_ssl:
        ssl._create_default_https_context = ssl._create_unverified_context
    tgt = (datetime.strptime(a.date, "%d/%m/%Y").replace(tzinfo=VN_TZ)
           if a.date else datetime.now(VN_TZ) - timedelta(days=1))
    if a.to and os.environ.get("DIAG"):  # đối chiếu sâu: chỉ in SỐ ĐẾM theo loại hội thoại, không in SĐT
        s, u = _day_bounds(tgt)[0], _day_bounds(datetime.strptime(a.to, "%d/%m/%Y").replace(tzinfo=VN_TZ))[1]
        for name, tok in (("FB", FB_TOKEN), ("Zalo", ZALO_TOKEN)):
            st, last = {}, None
            for _ in range(300):
                convs = ((_api(tok, 2, {"last_conversation_id": last} if last else {}) or {})
                         .get("conversations") or []) if tok else []
                for c in convs:
                    if s <= _ts(c.get("updated_at")) <= u:
                        for k in (f"type={c.get('type')}", f"tạo trong kỳ={s <= _ts(c.get('inserted_at'))}",
                                  f"gửi cuối={'page' if (c.get('last_sent_by') or {}).get('id') == c.get('page_id') else 'khách'}",
                                  f"customers={len(c.get('customers') or [])}"):
                            x = st.setdefault(k, [0, set()])
                            x[0] += 1
                            x[1] |= _phones_of(c)
                if not convs or _ts(convs[-1].get("updated_at")) < s or len(convs) < 20:
                    break
                last = convs[-1].get("id")
            print(name, {k: f"{v[0]} hội thoại / {len(v[1])} SĐT" for k, v in sorted(st.items())})
            try:
                print(name, "v1 (tạo trong kỳ):", len(_collect_phones(tok, s, u)) if tok else 0)
            except SourceError as e:
                print(name, "v1 LỖI:", e)
    if a.to:
        pk = period(tgt, datetime.strptime(a.to, "%d/%m/%Y").replace(tzinfo=VN_TZ))
        print(pk)
        print("\n".join(lines(pk)))
    else:
        # --no-write: chạy đúng luồng bản tin sáng trên BẢN SAO state.json, không ghi sheet, không lưu state
        try:
            with open(os.environ.get("STATE_FILE", "state.json"), encoding="utf-8") as f:
                st = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            st = {}
        res = run(tgt, st, write=not a.no_write)
        print(res)
        print("\n".join(lines(res)) if res else "Chưa cấu hình khoá Pancake")
