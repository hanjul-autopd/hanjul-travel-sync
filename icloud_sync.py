"""iCloud 캘린더 ↔ 한줄 이동시간 엔진(Apps Script) 연결기.

GitHub Actions에서 주기적으로 실행된다.
1) iCloud CalDAV에서 앞으로 90일(+지난 4시간) 일정을 읽는다.
2) 엔진(Apps Script 웹 앱)에 일정 목록을 보내고, iCloud 일정 중 이동시간을 저장할 목록을 받는다.
3) 각 일정의 Apple '이동시간'(X-APPLE-TRAVEL-DURATION) 칸만 If-Match로 저장하고 다시 읽어 확인한다.
4) 결과를 엔진에 돌려준다.

공개 저장소이므로 로그에는 일정 제목·장소·주소를 절대 출력하지 않는다(개수와 결과 코드만).
"""
import datetime as dt
import json
import os
import re
import sys
import time
from urllib.parse import urljoin
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events
import requests

KST = ZoneInfo("Asia/Seoul")
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav"}
PAST_HOURS = 4
HORIZON_DAYS = 90
ENGINE_TIMEOUT = 150  # 평소 응답은 수십 초 안. 멈춘 연결을 오래 붙잡지 않고 다시 시도한다
ENGINE_TRIES = 2

USER = os.environ.get("ICLOUD_USER", "").strip()
PASSWORD = os.environ.get("ICLOUD_APP_PASSWORD", "").strip()
ENGINE_URL = os.environ.get("ENGINE_URL", "").strip()
ENGINE_TOKEN = os.environ.get("ENGINE_TOKEN", "").strip()
MODE = os.environ.get("RUN_MODE", "sync").strip() or "sync"  # sync | read

S = requests.Session()
S.headers["User-Agent"] = "hanjul-travel-sync/1.0"


def log(msg):
    print(time.strftime("%H:%M:%S") + " " + msg, flush=True)


# ---------------- 엔진(Apps Script) ----------------
def engine(op, **payload):
    payload.update({"token": ENGINE_TOKEN, "op": op})
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    r, why = None, ""
    for attempt in range(1, ENGINE_TRIES + 1):  # 같은 요청을 다시 보내도 중복 저장되지 않는다(엔진이 결과 기록으로 판단)
        try:
            r = requests.post(ENGINE_URL, data=body, headers={"Content-Type": "application/json"},
                              timeout=(15, ENGINE_TIMEOUT))
        except requests.RequestException as ex:  # 예외 문구에는 주소가 들어가므로 종류만 남긴다
            r, why = None, type(ex).__name__
        else:
            if r.status_code < 500 and r.status_code != 429:
                break
            why = "HTTP_%d" % r.status_code
        log("엔진 응답 없음 %d/%d (%s)" % (attempt, ENGINE_TRIES, why))
        if attempt < ENGINE_TRIES:
            time.sleep(5)
    if r is None:
        raise SystemExit("ENGINE_NO_RESPONSE_" + why)
    if r.status_code != 200:
        raise SystemExit("ENGINE_HTTP_%d" % r.status_code)
    try:
        out = r.json()
    except ValueError:
        raise SystemExit("ENGINE_NOT_JSON")
    if not out.get("ok"):
        raise SystemExit("ENGINE_" + str(out.get("why", "error")).upper())
    return out


def fail(code):
    log("실패 " + code)
    try:
        engine("error", code=code)
    except BaseException:
        pass
    sys.exit(1)


# ---------------- iCloud CalDAV ----------------
def dav(method, url, body=None, depth=None, headers=None):
    h = dict(headers or {})
    if depth is not None:
        h["Depth"] = depth
    if body is not None:
        h.setdefault("Content-Type", "application/xml; charset=utf-8")
    for _ in range(5):  # 호스트가 바뀌는 리다이렉트에서도 인증을 유지
        r = S.request(method, url, data=body.encode("utf-8") if isinstance(body, str) else body,
                      headers=h, auth=(USER, PASSWORD), allow_redirects=False, timeout=60)
        if r.status_code in (301, 302, 307, 308) and r.headers.get("Location"):
            url = urljoin(url, r.headers["Location"])
            continue
        if r.status_code == 401:
            fail("ICLOUD_AUTH_401")
        return r, url
    fail("ICLOUD_REDIRECT_LOOP")


def propfind(url, props, depth="0"):
    body = ('<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" '
            'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>' + props + "</d:prop></d:propfind>")
    r, url = dav("PROPFIND", url, body, depth)
    if r.status_code != 207:
        fail("ICLOUD_PROPFIND_%d" % r.status_code)
    return ET.fromstring(r.content), url


def calendars():
    root, base = propfind("https://caldav.icloud.com/", "<d:current-user-principal/>")
    href = root.find(".//d:current-user-principal/d:href", NS)
    if href is None:
        fail("ICLOUD_NO_PRINCIPAL")
    principal = urljoin(base, href.text.strip())
    root, base = propfind(principal, "<c:calendar-home-set/>")
    href = root.find(".//c:calendar-home-set/d:href", NS)
    if href is None:
        fail("ICLOUD_NO_HOME")
    home = urljoin(base, href.text.strip())
    root, base = propfind(home, "<d:resourcetype/><d:displayname/><c:supported-calendar-component-set/>", "1")
    out = []
    for resp in root.findall("d:response", NS):
        if resp.find(".//d:resourcetype/c:calendar", NS) is None:
            continue
        comps = [c.get("name") for c in resp.findall(".//c:supported-calendar-component-set/c:comp", NS)]
        if comps and "VEVENT" not in comps:
            continue  # 미리 알림(VTODO) 목록 제외
        out.append(urljoin(base, resp.find("d:href", NS).text.strip()))
    return out


def utc_stamp(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def report(cal_url, start, end):
    body = ('<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="DAV:" '
            'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/><c:calendar-data/></d:prop>'
            '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            '<c:time-range start="%s" end="%s"/></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>'
            % (utc_stamp(start), utc_stamp(end)))
    r, base = dav("REPORT", cal_url, body, "1")
    if r.status_code != 207:
        fail("ICLOUD_REPORT_%d" % r.status_code)
    root = ET.fromstring(r.content)
    for resp in root.findall("d:response", NS):
        data = resp.find(".//c:calendar-data", NS)
        if data is None or not (data.text or "").strip():
            continue
        yield urljoin(base, resp.find("d:href", NS).text.strip()), data.text


def to_dt(v):
    """icalendar 값 → (aware datetime, 종일 여부)"""
    if isinstance(v, dt.datetime):
        return (v if v.tzinfo else v.replace(tzinfo=KST)), False
    return dt.datetime(v.year, v.month, v.day, tzinfo=KST), True


def collect():
    now = dt.datetime.now(KST)
    start, end = now - dt.timedelta(hours=PAST_HOURS), now + dt.timedelta(days=HORIZON_DAYS)
    events, cal_count = [], 0
    for cal_url in calendars():
        cal_count += 1
        for href, data in report(cal_url, start, end):
            try:
                cal = icalendar.Calendar.from_ical(data)
            except Exception:
                continue
            vevents = [c for c in cal.walk("VEVENT")]
            recurring = any(c.get("RRULE") or c.get("RECURRENCE-ID") for c in vevents)
            try:
                occs = recurring_ical_events.of(cal).between(start, end)
            except Exception:
                continue
            for o in occs:
                s, all_day = to_dt(o.decoded("DTSTART"))
                if o.get("DTEND") is not None:
                    e, _ = to_dt(o.decoded("DTEND"))
                elif o.get("DURATION") is not None:
                    e = s + o.decoded("DURATION")
                else:
                    e = s + (dt.timedelta(days=1) if all_day else dt.timedelta(0))
                events.append({
                    "uid": str(o.get("UID", "")), "href": href,
                    "start": int(s.timestamp() * 1000), "end": int(e.timestamp() * 1000),
                    "title": str(o.get("SUMMARY", "")), "location": str(o.get("LOCATION", "")).strip(),
                    "desc": str(o.get("DESCRIPTION", ""))[:300], "allDay": all_day, "recurring": recurring,
                    "guests": len(o.get("ATTENDEE", []) if isinstance(o.get("ATTENDEE"), list) else ([1] if o.get("ATTENDEE") else [])),
                    "cancelled": str(o.get("STATUS", "")).upper() == "CANCELLED",
                })
    return cal_count, events


# ---------------- 이동시간 칸 저장 (Apps Script writeTravel_과 같은 규칙) ----------------
def logical(ics):
    eol = "\r\n" if "\r\n" in ics else "\n"
    out = []
    for line in ics.split(eol):
        if line[:1] in (" ", "\t") and out:
            out[-1] += eol + line
        else:
            out.append(line)
    return eol, out


def unf(s):
    return re.sub(r"\r?\n[ \t]", "", s)


def pname(s):
    m = re.match(r"^([A-Z0-9-]+)[;:]", s)
    return m.group(1) if m else ""


def blocks_of(lines):
    out, s = [], -1
    for i, l in enumerate(lines):
        if l == "BEGIN:VEVENT":
            s = i
        elif l == "END:VEVENT" and s >= 0:
            out.append((s, i))
            s = -1
    return out


def bprop(lines, b, name):
    for i in range(b[0] + 1, b[1]):
        if pname(lines[i]) == name:
            return unf(lines[i])
    return ""


def bprops(lines, b, name):
    return [unf(lines[i]) for i in range(b[0] + 1, b[1]) if pname(lines[i]) == name]


TIME_RE = re.compile(r"^[A-Z-]+((?:;[^:]*)?):(\d{8}T\d{6})(Z?)$")


def ics_ms(line):
    m = TIME_RE.match(line or "")
    if not m:
        return None
    naive = dt.datetime.strptime(m.group(2), "%Y%m%dT%H%M%S")
    if m.group(3):
        return int(naive.replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    tzm = re.search(r"TZID=([^;:]+)", m.group(1))
    try:
        tz = ZoneInfo(tzm.group(1).strip('"')) if tzm else KST
    except Exception:
        return None
    return int(naive.replace(tzinfo=tz).timestamp() * 1000)


def ics_like(ref, ms, name):
    m = TIME_RE.match(ref)
    t = dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc)
    if m.group(3):
        v = t.strftime("%Y%m%dT%H%M%S") + "Z"
    else:
        tzm = re.search(r"TZID=([^;:]+)", m.group(1))
        tz = ZoneInfo(tzm.group(1).strip('"')) if tzm else KST
        v = t.astimezone(tz).strftime("%Y%m%dT%H%M%S")
    return name + m.group(1) + ":" + v


def minutes_of(line):
    v = (line.split(":", 1)[1] if ":" in line else "").strip()
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?$", v)
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0) if m and v != "PT" else None


def dur_of(mins):
    return "PT" + ("%dH" % (mins // 60) if mins >= 60 else "") + ("%dM" % (mins % 60) if mins % 60 else ("" if mins >= 60 else "0M"))


IGNORED = re.compile(r"^(DTSTAMP|LAST-MODIFIED|SEQUENCE|CREATED|X-APPLE-TRAVEL-DURATION)[;:]")


def block_text(lines, b):
    return "\n".join(sorted(l for l in (unf(x) for x in lines[b[0]:b[1] + 1]) if not IGNORED.match(l)))


def find_occ(lines, blocks, occ, recurring):
    if not recurring:
        if len(blocks) != 1 or bprop(lines, blocks[0], "RRULE"):
            return {"why": "NOT_SINGLE_EVENT"}
        return {"idx": 0}
    master = -1
    for i, b in enumerate(blocks):
        rid = bprop(lines, b, "RECURRENCE-ID")
        if not rid and bprop(lines, b, "RRULE"):
            master = i
        if rid and ics_ms(bprop(lines, b, "DTSTART")) == occ:
            return {"idx": i, "master": master}
    if master < 0:
        return {"why": "NO_MASTER"}
    for b in blocks:
        if ics_ms(bprop(lines, b, "RECURRENCE-ID")) == occ:
            return {"why": "OCCURRENCE_MOVED"}
    return {"idx": -1, "new": True, "master": master}


def get(href):
    r, _ = dav("GET", href)
    return r


def write_travel(w):
    href, occ, recurring, minutes, mine = w["href"], w["start"], w["recurring"], w["minutes"], w.get("mine")
    g = get(href)
    if g.status_code != 200:
        return {"ok": False, "why": "GET_%d" % g.status_code}
    etag = g.headers.get("ETag")
    if not etag:
        return {"ok": False, "why": "NO_ETAG"}
    body = g.content.decode("utf-8")
    eol, lines = logical(body)
    blocks = blocks_of(lines)
    f = find_occ(lines, blocks, occ, recurring)
    if f.get("why"):
        return {"ok": False, "why": f["why"]}
    src = blocks[f["master"]] if f.get("new") else blocks[f["idx"]]
    if bprops(lines, src, "ATTENDEE") or bprop(lines, src, "ORGANIZER"):
        return {"ok": False, "why": "GUESTS"}  # iCloud는 참석자 있는 일정을 고치면 초대 메일이 갈 수 있어 제외
    current = minutes_of(bprop(lines, src, "X-APPLE-TRAVEL-DURATION"))
    if current is not None and current != mine:
        return {"ok": False, "why": "MANUAL_VALUE_KEPT", "current": current}
    if current == minutes and not f.get("new"):
        return {"ok": True, "unchanged": True}
    travel = "X-APPLE-TRAVEL-DURATION;VALUE=DURATION:" + dur_of(minutes)
    if not f.get("new"):
        s, e = blocks[f["idx"]]
        new_block = [l for l in lines[s:e] if not (pname(l) == "X-APPLE-TRAVEL-DURATION")] + [travel, lines[e]]
        out = lines[:s] + new_block + lines[e + 1:]
    else:
        s, e = src
        ds, de = bprop(lines, src, "DTSTART"), bprop(lines, src, "DTEND")
        ms0, me0 = ics_ms(ds), (ics_ms(de) if de else None)
        if ms0 is None or (de and me0 is None):
            return {"ok": False, "why": "TIME_FORMAT"}
        nb = []
        for k in range(s, e + 1):
            n = pname(lines[k])
            if s < k < e and n in ("RRULE", "RDATE", "EXDATE", "EXRULE", "X-APPLE-TRAVEL-DURATION"):
                continue
            if s < k < e and n == "DTSTART":
                nb += [ics_like(ds, occ, "DTSTART"), ics_like(ds, occ, "RECURRENCE-ID")]
                continue
            if s < k < e and n == "DTEND":
                nb.append(ics_like(de, occ + (me0 - ms0), "DTEND"))
                continue
            if k == e:
                nb.append(travel)
            nb.append(lines[k])
        last = blocks[-1][1]
        out = lines[:last + 1] + nb + lines[last + 1:]
    p, _ = dav("PUT", href, eol.join(out).encode("utf-8"),
               headers={"If-Match": etag, "Content-Type": "text/calendar; charset=utf-8"})
    if p.status_code == 412:
        return {"ok": False, "why": "VERSION_CHANGED_SKIPPED"}
    if p.status_code not in (200, 201, 204):
        return {"ok": False, "why": "PUT_%d" % p.status_code}
    a = get(href)
    if a.status_code != 200:
        return {"ok": False, "why": "READBACK_GET_%d" % a.status_code}
    _, al = logical(a.content.decode("utf-8"))
    ab = blocks_of(al)
    af = find_occ(al, ab, occ, recurring)
    if af.get("why") or af.get("new"):
        return {"ok": False, "why": "READBACK_NO_OCCURRENCE"}
    tgt = ab[af["idx"]]
    if minutes_of(bprop(al, tgt, "X-APPLE-TRAVEL-DURATION")) != minutes:
        return {"ok": False, "why": "READBACK_TRAVEL"}
    mis = [p for p in ("SUMMARY", "LOCATION", "DESCRIPTION") if bprop(al, tgt, p) != bprop(lines, src, p)]
    if ics_ms(bprop(al, tgt, "DTSTART")) != occ:
        mis.append("DTSTART")
    if not f.get("new") and block_text(al, tgt) != block_text(lines, src):
        mis.append("TARGET_OTHER_FIELDS")
    before = sorted(block_text(lines, b) for i, b in enumerate(blocks) if f.get("new") or i != f["idx"])
    after = sorted(block_text(al, b) for i, b in enumerate(ab) if i != af["idx"])
    if before != after:
        mis.append("OTHER_EVENTS")
    if mis:
        return {"ok": False, "why": "READBACK_MISMATCH_" + ",".join(mis)}
    return {"ok": True, "created": bool(f.get("new"))}


VTZ = ("BEGIN:VTIMEZONE\r\nTZID:Asia/Seoul\r\nBEGIN:STANDARD\r\nDTSTART:19700101T000000\r\n"
       "TZOFFSETFROM:+0900\r\nTZOFFSETTO:+0900\r\nTZNAME:KST\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\n")


def selftest():
    """임시 iCloud 일정(2027-03-01 03:00, 단일 1건 + 매주 3회 1건)을 만들어 저장 규칙을 실제 서버에서 확인하고 지운다."""
    import uuid
    cal = calendars()[0]
    ok = True
    for kind in ("single", "recurring"):
        uid = "hanjul-selftest-" + uuid.uuid4().hex
        href = cal.rstrip("/") + "/" + uid + ".ics"
        rr = "RRULE:FREQ=WEEKLY;COUNT=3\r\n" if kind == "recurring" else ""
        ics = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//hanjul//selftest//KO\r\n" + VTZ +
               "BEGIN:VEVENT\r\nUID:" + uid + "\r\nDTSTAMP:" + utc_stamp(dt.datetime.now(KST)) +
               "\r\nDTSTART;TZID=Asia/Seoul:20270301T030000\r\nDTEND;TZID=Asia/Seoul:20270301T031000\r\n" + rr +
               "SUMMARY:[자동화 테스트] iCloud 저장 임시\r\nLOCATION:테스트 장소\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
        c, _ = dav("PUT", href, ics.encode("utf-8"), headers={"If-None-Match": "*", "Content-Type": "text/calendar; charset=utf-8"})
        log("[%s] 임시 일정 생성 %d" % (kind, c.status_code))
        if c.status_code not in (200, 201, 204):
            ok = False
            continue
        try:
            day = 8 if kind == "recurring" else 1
            occ = int(dt.datetime(2027, 3, day, 3, 0, tzinfo=KST).timestamp() * 1000)
            w = {"href": href, "start": occ, "recurring": kind == "recurring", "minutes": 15, "mine": None}
            r1 = write_travel(w)
            r2 = write_travel(dict(w, mine=15))
            r3 = write_travel(dict(w, minutes=20, mine=15))
            r4 = write_travel(dict(w, minutes=25, mine=None))
            log("[%s] 15분 저장 %s / 같은 값 재저장 %s / 20분 변경 %s / 수동값 보호 %s" % (kind, r1, r2, r3, r4))
            g = get(href)
            cal_obj = icalendar.Calendar.from_ical(g.content)
            occs = recurring_ical_events.of(cal_obj).between(dt.datetime(2027, 2, 28, tzinfo=KST), dt.datetime(2027, 3, 31, tzinfo=KST))
            shown = [(o.decoded("DTSTART").strftime("%m/%d %H:%M"), str(o.get("X-APPLE-TRAVEL-DURATION") or "-")) for o in occs]
            log("[%s] 서버 재조회 회차별 이동시간 %s" % (kind, shown))
            expect = [("03/01 03:00", "PT20M")] if kind == "single" else [("03/01 03:00", "-"), ("03/08 03:00", "PT20M"), ("03/15 03:00", "-")]
            good = r1.get("ok") and r2.get("unchanged") and r3.get("ok") and r4.get("why") == "MANUAL_VALUE_KEPT" and shown == expect
            log("[%s] 판정 %s" % (kind, "통과" if good else "실패"))
            ok = ok and bool(good)
        finally:
            d, _ = dav("DELETE", href)
            log("[%s] 임시 일정 삭제 %d" % (kind, d.status_code))
    if not ok:
        sys.exit(1)


def main():
    missing = [k for k, v in (("ICLOUD_USER", USER), ("ICLOUD_APP_PASSWORD", PASSWORD),
                              ("ENGINE_URL", ENGINE_URL), ("ENGINE_TOKEN", ENGINE_TOKEN)) if not v]
    if missing:
        log("설정 없음: " + ",".join(missing))
        sys.exit(1)
    if MODE == "selftest":
        selftest()
        return
    t0 = time.time()
    cal_count, events = collect()
    log("iCloud 캘린더 %d개, 일정 %d건 읽음 (%.1fs)" % (cal_count, len(events), time.time() - t0))
    res = engine("sync", events=events, mode=MODE, run=os.environ.get("GITHUB_RUN_ID", "local"))
    writes = res.get("writes", []) if MODE == "sync" else []
    log("엔진 응답: 저장할 iCloud 일정 %d건" % len(writes))
    results, codes = [], {}
    for w in writes:
        try:
            out = write_travel(w)
        except SystemExit:
            raise
        except Exception as ex:  # 한 건 실패가 나머지를 막지 않게
            out = {"ok": False, "why": "EXCEPTION_" + type(ex).__name__}
        code = "ok" if out.get("ok") else out.get("why")
        codes[code] = codes.get(code, 0) + 1
        results.append(dict(out, key=w["key"], fp=w["fp"], uid=w["uid"], start=w["start"], minutes=w["minutes"]))
    if results:
        engine("result", results=results)
    log("저장 결과 " + json.dumps(codes, ensure_ascii=False) + " (총 %.1fs)" % (time.time() - t0))


if __name__ == "__main__":
    main()
