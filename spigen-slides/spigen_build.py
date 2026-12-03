"""
spigen_build.py — Spigen Slides v5.4

표지: 테마별 템플릿 복사 후 텍스트 교체 (클로징 없음)
중간 콘텐츠 슬라이드: createSlide로 직접 생성
헤더/색/간격 토큰: spigen_tokens 참조
"""
import os, re, subprocess, json, uuid, shutil, struct, tempfile, time, zipfile
from datetime import datetime
from xml.sax.saxutils import quoteattr
import spigen_tokens as _T


# ─────────────────────────────────────────────────────────────────
# V5.8: PID 캐시 헬퍼 — 같은 빌드 이름에 누적 수정 (in-place 업데이트)
# ─────────────────────────────────────────────────────────────────

def _pid_cache_path(name):
    return f"/tmp/spigen_pid_{name}.json"


def load_pid(name, theme):
    """저장된 PRESENTATION_ID 로드 (없으면 None).
    name: 빌드 식별자 (예: 'foldable_qr')
    theme: 'dark' | 'light' | 'kpi'
    """
    path = _pid_cache_path(name)
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            data = json.load(f)
        return data.get(theme)
    except (json.JSONDecodeError, OSError):
        return None


def save_pid(name, theme, pid):
    """PID 저장. 같은 name+theme에 다음 빌드부터 in-place 모드 동작."""
    path = _pid_cache_path(name)
    data = {}
    if os.path.exists(path):
        try:
            with open(path) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            data = {}
    data[theme] = pid
    with open(path, "w") as f:
        json.dump(data, f)


def clear_pid(name, theme=None):
    """PID 캐시 삭제 — 다음 빌드 시 새 파일 생성.
    theme=None 이면 모든 테마 삭제.
    """
    path = _pid_cache_path(name)
    if not os.path.exists(path):
        return
    if theme is None:
        os.remove(path)
        return
    try:
        with open(path) as f:
            data = json.load(f)
        data.pop(theme, None)
        with open(path, "w") as f:
            json.dump(data, f)
    except (json.JSONDecodeError, OSError):
        pass

# ─────────────────────────────────────────────────────────────────
# Google Workspace 호출 — 구글 공식 CLI(gwscli) 하나로만 부른다
# (2027-02-01부터 AI 에이전트는 공식 CLI·MCP로만 Workspace에 접근)
# ─────────────────────────────────────────────────────────────────

_GWSCLI_SETUP_HINT = (
    "구글 정책 변경(2027-02-01부터 AI는 공식 CLI로만 접근)으로 gwscli 1회 설정이 필요합니다 — "
    "spigen-slides SKILL.md의 'Step 0. 첫 실행 — gwscli 설정'을 따르세요.")
# 이 글자가 오류에 있으면 설치·로그인·API 켜기로 풀리는 문제다
_GWSCLI_SETUP_SIGNS = ("auth login", "has not been used", "mcp.googleapis.com")


class GwscliSetupError(RuntimeError):
    """gwscli가 없거나 로그인·API 설정이 안 된 상태 — 첫 실행 설정으로 해결한다."""


def _gwscli_exe():
    """gwscli 실행 파일 경로. PATH → 설치 스크립트 기본 위치(맥·리눅스 / 윈도우) 순으로 찾는다."""
    found = shutil.which("gwscli")
    if found:
        return found
    cands = [os.path.join(os.path.expanduser("~"), ".local", "bin", "gwscli")]
    if os.environ.get("USERPROFILE"):
        cands.append(os.path.join(os.environ["USERPROFILE"], "bin", "gwscli.exe"))
    for c in cands:
        if os.path.isfile(c):
            return c
    raise GwscliSetupError("gwscli를 찾을 수 없습니다. " + _GWSCLI_SETUP_HINT)


def _gwscli(args, read=False):
    """gwscli 호출 → 응답 JSON(dict). read=True면 읽기 명령의 `.content`를 꺼내 준다.

    stdin은 막고(확인 질문에 멈추지 않게) 인자는 리스트로 넘긴다(셸을 거치지 않음).
    실패 시 stderr JSON의 content[0].text(없으면 원문)로 RuntimeError,
    로그인·API 꺼짐이면 첫 실행 안내를 담은 GwscliSetupError.
    """
    r = subprocess.run([_gwscli_exe(), *args], stdin=subprocess.DEVNULL,
                       capture_output=True, encoding="utf-8", errors="replace")
    what = "gwscli " + " ".join(args[:2])
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "").strip()
        try:
            msg = json.loads(msg)["content"][0]["text"]
        except (ValueError, KeyError, IndexError, TypeError):
            pass
        if any(s in msg for s in _GWSCLI_SETUP_SIGNS):
            raise GwscliSetupError(f"{what}: {msg[:500]}\n{_GWSCLI_SETUP_HINT}")
        raise RuntimeError(f"{what} 실패: {msg[:500]}")
    out = (r.stdout or "").strip()
    try:
        data = json.loads(out) if out else {}
    except ValueError:
        raise RuntimeError(f"{what} 응답을 읽을 수 없음: {out[:200]}")
    return (data.get("content") or {}) if read else data


# batchUpdate 한 번에 보낼 묶음 크기 — 요청 개수와 인자 길이 둘 다로 자른다.
# gwscli는 요청을 명령줄 인자로만 받는데, 윈도우 명령줄은 32,767자까지라 여유를 둔다.
_CHUNK_MAX_REQS = 50
_CHUNK_MAX_CHARS = 24000


def _arg_len(s):
    """명령줄에 실릴 때의 길이 — 윈도우가 따옴표를 이스케이프해 늘어나는 만큼까지 센다."""
    return len(subprocess.list2cmdline([s]))


def _chunk_reqs(reqs, encode):
    """reqs를 개수(50)·직렬화 길이(24,000자) 기준으로 나눈 묶음 리스트."""
    chunks, cur, cur_len = [], [], 2
    for r in reqs:
        n = _arg_len(encode(r)) + 2
        if cur and (len(cur) >= _CHUNK_MAX_REQS or cur_len + n > _CHUNK_MAX_CHARS):
            chunks.append(cur)
            cur, cur_len = [], 2
        cur.append(r)
        cur_len += n
    if cur:
        chunks.append(cur)
    return chunks


# ─────────────────────────────────────────────────────────────────
# 로컬 파일(촬영한 스크린샷·영상) 넣기 — 덱 옆 촬영 파일 폴더에 올려 장표에 삽입
# ─────────────────────────────────────────────────────────────────

# 로컬 파일 업로드 MIME (gwscli create_file은 contentMimeType이 필수)
_MIME_BY_EXT = {
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
}
_PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_FOLDER_MIME = "application/vnd.google-apps.folder"
# image(path=) 자리표시 — flush 때 변환 덱의 contentUrl로 바꿔 보낸다
_LOCAL_IMG_PREFIX = "spigen-local-image:"
# video(path=) 자리표시 — flush 때 촬영 파일 폴더에 올린 Drive 파일 id로 바꿔 보낸다
_LOCAL_VID_PREFIX = "spigen-local-video:"
_IMG_URL_MAX_AGE = 300   # 초. contentUrl은 8~13분 뒤 만료 관측 → 5분 넘으면 다시 읽는다


def _image_kind(path):
    """'png' | 'jpeg' | None (파일 앞부분 서명으로 판단)."""
    with open(path, "rb") as f:
        head = f.read(8)
    if head == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:2] == b"\xff\xd8":
        return "jpeg"
    return None


def _image_size(path):
    """PNG·JPEG 픽셀 크기 (w, h). 모르면 None."""
    import struct
    with open(path, "rb") as f:
        head = f.read(26)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
        if head[:2] == b"\xff\xd8":
            f.seek(2)
            while True:
                b = f.read(1)
                while b and b != b"\xff":
                    b = f.read(1)
                while b == b"\xff":
                    b = f.read(1)
                if not b:
                    return None
                if b[0] in (0xC0, 0xC1, 0xC2):
                    f.read(3)
                    h, w = struct.unpack(">HH", f.read(4))
                    return (w, h)
                ln = struct.unpack(">H", f.read(2))[0]
                f.seek(ln - 2, 1)
    return None


def _upload_cache_path(pid):
    return os.path.join(tempfile.gettempdir(), f"spigen_uploads_{pid}.json")


def _image_cache_key(path):
    st = os.stat(path)
    return f"img|{path}|{st.st_size}|{int(st.st_mtime)}"


# ── 로컬 이미지 → PPTX (표준 라이브러리 zipfile만 사용) ─────────────
# 구글이 PPTX를 Slides로 변환하며 이미지를 자기 저장소에 올려 주므로, 링크 공개 없이
# 그 이미지의 contentUrl로 createImage 할 수 있다. 이미지 1장 = 슬라이드 1장,
# 그림 설명(descr) = 순번 키(파일 이름은 겹칠 수 있어 키로 쓰지 않는다).
_PX_SW, _PX_SH = 12192000, 6858000   # 16:9 (EMU)
_PX_NS = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
          'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"')
_PX_HDR = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_PX_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PX_CT = "application/vnd.openxmlformats-officedocument."
_PX_EMPTY_TREE = (
    '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
    '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
    '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>')
_PX_THEME = _PX_HDR + (
    '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="T"><a:themeElements>'
    '<a:clrScheme name="T"><a:dk1><a:srgbClr val="000000"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
    '<a:dk2><a:srgbClr val="1F1F1F"/></a:dk2><a:lt2><a:srgbClr val="EEEEEE"/></a:lt2>'
    + "".join(f'<a:accent{i}><a:srgbClr val="4472C4"/></a:accent{i}>' for i in range(1, 7)) +
    '<a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink></a:clrScheme>'
    '<a:fontScheme name="T"><a:majorFont><a:latin typeface="Arial"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Arial"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont></a:fontScheme>'
    '<a:fmtScheme name="T"><a:fillStyleLst>' + '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>' * 3 +
    '</a:fillStyleLst><a:lnStyleLst>' + '<a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>' * 3 +
    '</a:lnStyleLst><a:effectStyleLst>' + '<a:effectStyle><a:effectLst/></a:effectStyle>' * 3 +
    '</a:effectStyleLst><a:bgFillStyleLst>' + '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>' * 3 +
    '</a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>')
_PX_MASTER = _PX_HDR + (
    f'<p:sldMaster {_PX_NS}><p:cSld><p:spTree>{_PX_EMPTY_TREE}</p:spTree></p:cSld>'
    '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" '
    'accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
    '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst></p:sldMaster>')
_PX_LAYOUT = _PX_HDR + (
    f'<p:sldLayout {_PX_NS} type="blank" preserve="1"><p:cSld name="Blank"><p:spTree>{_PX_EMPTY_TREE}</p:spTree></p:cSld>'
    '<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>')


def _px_rels(items):
    body = "".join(f'<Relationship Id="{i}" Type="{_PX_REL}/{t}" Target="{tg}"/>' for i, t, tg in items)
    return _PX_HDR + ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      f'{body}</Relationships>')


def _px_slide(key, w, h):
    s = min(_PX_SW / w, _PX_SH / h)
    cx, cy = int(w * s), int(h * s)
    x, y = (_PX_SW - cx) // 2, (_PX_SH - cy) // 2
    return _PX_HDR + (
        f'<p:sld {_PX_NS}><p:cSld><p:spTree>{_PX_EMPTY_TREE}'
        f'<p:pic><p:nvPicPr><p:cNvPr id="2" name={quoteattr(key)} descr={quoteattr(key)}/>'
        '<p:cNvPicPr><a:picLocks noChangeAspect="1"/></p:cNvPicPr><p:nvPr/></p:nvPicPr>'
        '<p:blipFill><a:blip r:embed="rId2"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>'
        f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>'
        '</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>')


def _build_image_pptx(out, items):
    """items: [(순번 키, 로컬 PNG·JPEG 경로)] → out 경로에 PPTX 저장."""
    n = len(items)
    ct = ['<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
          '<Default Extension="xml" ContentType="application/xml"/>',
          '<Default Extension="png" ContentType="image/png"/>',
          '<Default Extension="jpeg" ContentType="image/jpeg"/>',
          f'<Override PartName="/ppt/presentation.xml" ContentType="{_PX_CT}presentationml.presentation.main+xml"/>',
          f'<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="{_PX_CT}presentationml.slideMaster+xml"/>',
          f'<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="{_PX_CT}presentationml.slideLayout+xml"/>',
          f'<Override PartName="/ppt/theme/theme1.xml" ContentType="{_PX_CT}theme+xml"/>']
    ct += [f'<Override PartName="/ppt/slides/slide{i}.xml" ContentType="{_PX_CT}presentationml.slide+xml"/>'
           for i in range(1, n + 1)]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _PX_HDR + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   + "".join(ct) + "</Types>")
        z.writestr("_rels/.rels", _px_rels([("rId1", "officeDocument", "ppt/presentation.xml")]))
        sld_ids = "".join(f'<p:sldId id="{256 + i}" r:id="rId{i + 2}"/>' for i in range(n))
        z.writestr("ppt/presentation.xml", _PX_HDR + (
            f'<p:presentation {_PX_NS}><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
            f'<p:sldIdLst>{sld_ids}</p:sldIdLst><p:sldSz cx="{_PX_SW}" cy="{_PX_SH}"/>'
            '<p:notesSz cx="6858000" cy="9144000"/></p:presentation>'))
        z.writestr("ppt/_rels/presentation.xml.rels", _px_rels(
            [("rId1", "slideMaster", "slideMasters/slideMaster1.xml")]
            + [(f"rId{i + 2}", "slide", f"slides/slide{i + 1}.xml") for i in range(n)]
            + [(f"rId{n + 2}", "theme", "theme/theme1.xml")]))
        z.writestr("ppt/slideMasters/slideMaster1.xml", _PX_MASTER)
        z.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", _px_rels(
            [("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"), ("rId2", "theme", "../theme/theme1.xml")]))
        z.writestr("ppt/slideLayouts/slideLayout1.xml", _PX_LAYOUT)
        z.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels",
                   _px_rels([("rId1", "slideMaster", "../slideMasters/slideMaster1.xml")]))
        z.writestr("ppt/theme/theme1.xml", _PX_THEME)
        for i, (key, p) in enumerate(items, 1):
            size = _image_size(p)
            ext = _image_kind(p)
            if not size or not ext:
                raise ValueError(f"PNG·JPEG 크기를 읽을 수 없음: {p}")
            z.write(p, f"ppt/media/image{i}.{ext}", compress_type=zipfile.ZIP_STORED)
            z.writestr(f"ppt/slides/slide{i}.xml", _px_slide(key, *size))
            z.writestr(f"ppt/slides/_rels/slide{i}.xml.rels", _px_rels(
                [("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"),
                 ("rId2", "image", f"../media/image{i}.{ext}")]))


# ── 라이트 표지 템플릿 (KPI 기준) ────────────────────────────────
LIGHT_TEMPLATE_ID  = "1BBG9PR6ZBsEABbJLhbUUfRMkgGYQtNMOWAmLQgPhr70"
LIGHT_COVER_TITLE_OID = "g3db629c31e0_0_75"   # V6.0.2: light template cover OID 갱신
LIGHT_COVER_META_OID  = "g3db629c31e0_0_76"
LIGHT_COVER_DATE_OID  = "g3db629c31e0_0_77"
LIGHT_GUIDE_SLIDES    = [
    "test_rule",
    "test_flow",
    "test_arch",
    "test_map",
    "guide_kpi_status_light",
    "guide_kpi_key_tasks_light",
]

# ── 다크 템플릿 ────────────────────────────────────────────────
DARK_TEMPLATE_ID      = "1HJbTWXPCr38gXDQuarglSLrkheDQXAojlrYUKcfVgAc"
DARK_COVER_TITLE_OID  = "g3db53c0022e_0_2"   # V5.9: 사용자가 cover 정리, 새 OID
DARK_COVER_TEAM_OID   = "g3db53c0022e_0_3"   # 부서 | 담당자
DARK_COVER_META_OID   = "g3db53c0022e_0_4"   # 날짜
DARK_GUIDE_SLIDES     = [
    "ref_toc", "g3dab74f0851_0_70", "g3e667bf10ea_0_0",
    "SLIDES_API1345277958_51", "SLIDES_API1345277958_78",
    "SLIDES_API1345277958_156", "g3e667bf10ea_0_97",
    "dsgv31_10_flow", "SLIDES_API1345277958_241",
    "gal_8e928ff12b09", "g3dab74f0851_0_37",
    "SLIDES_API1345277958_269", "SLIDES_API1345277958_296",
    "gal_572682a9c20e", "gal_bf0db096e52a",
    "guide_last_selection_v2", "g3e667bf10ea_0_135",
    "g3e667bf10ea_0_24",
]

KPI_TEMPLATE_ID     = LIGHT_TEMPLATE_ID
KPI_COVER_TITLE_OID = "g3d96284c9ce_0_1"
KPI_COVER_META_OID  = "g3d96284c9ce_0_2"
KPI_COVER_DATE_OID  = "g3d96284c9ce_0_3"
KPI_TEST_SLIDES     = ["test_rule", "test_flow", "test_arch", "test_map"]
KPI_STATUS_EYEBROW  = "guide_kpi_status_light_eyebrow"
KPI_STATUS_TITLE    = "guide_kpi_status_light_title"
KPI_STATUS_TOP_TBL  = "guide_kpi_status_light_kpi_top_tbl"
KPI_STATUS_DTL_TBL  = "guide_kpi_status_light_kpi_detail_tbl"
KPI_TASKS_EYEBROW   = "guide_kpi_key_tasks_light_eyebrow"
KPI_TASKS_TITLE     = "guide_kpi_key_tasks_light_title"
KPI_TASKS_TBL       = "guide_kpi_key_tasks_light_kpi_task_tbl"


# ── 콘텐츠 슬라이드 헤더 좌표 (pt) ────────────────────────────────
# 2026-12-03 A안 확정 — 장식 막대 없이 타이포·색 위계만으로 제목 강조.
#   제목 글상자: x=40, y=28 h=34, 25pt bold. eyebrow가 있으면 우측 겹침 방지 위해 w=520, 없으면 w=640.
#   eyebrow: 오른쪽 끝(680)에 오른쪽 정렬, y=32 h=10, 8pt regular dim(회색).
HDR_TITLE_X, HDR_TITLE_W = 40, 640
HDR_TITLE_W_WITH_EYEBROW = 520
HDR_TEXT_INSET = 7.2            # Google Slides 글상자 기본 좌우 안쪽 여백
HDR_TITLE_ROW = (28, 34)        # (y, h) — eyebrow가 있을 때
HDR_TITLE_ONLY = (28, 34)       # (y, h) — eyebrow가 없을 때
HDR_TITLE_SIZE = 25
HDR_EYEBROW_W = 320
HDR_EYEBROW = (HDR_TITLE_X + HDR_TITLE_W - HDR_EYEBROW_W, 32, HDR_EYEBROW_W, 10)
# 내용 시작 y (b.content_top) — 제목이 있는 장은 콘텐츠 영역 시작(100),
# 제목이 없는 장(주제가 이어지는 장)은 eyebrow(y=32~42) 바로 아래(46)부터. 아래 끝은 어느 쪽이든 373.
HDR_CONTENT_TOP = 100
HDR_CONTENT_TOP_NO_TITLE = 46
_EYEBROW_FALLBACK_MAX_Y = 46    # 표시 없는 옛 덱(V2.5 전)에서 위치로 아이브로우를 찾는 y 상한


def _uid():
    return "ob_" + uuid.uuid4().hex[:12]


# ─────────────────────────────────────────────────────────────────
# V2.5: 지정한 장만 교체·삽입 — 덱 자체가 기록이 된다
#   장 키 → slide objectId "sk_<키>-<8자리>". PC가 바뀌거나 임시 폴더가 비어도
#           덱만 있으면 같은 장을 다시 찾는다(사용자가 장을 옮겨도 id는 그대로).
#   아이브로우 글상자 → objectId "eyebrow_<12자리>". 부분 교체 때 새 장 바로 앞 장의
#           주제를 덱에서 읽는 표시. 글을 Slides에서 고쳐도 id는 남고, 읽을 때는 지금 글을 쓴다.
# ─────────────────────────────────────────────────────────────────
SLIDE_KEY_PREFIX = "sk_"
EYEBROW_OID_PREFIX = "eyebrow_"
_SLIDE_KEY_RE = re.compile(r"[A-Za-z0-9_]{1,38}")   # objectId 50자 한도 안에 들어가는 키
_EYEBROW_MAX_PT = 10    # 표시 없는 장에서 아이브로우로 볼 글 크기 상한 (빌더 아이브로우 8pt, 제목 22pt)
_DECK_FIELDS = ("slides(objectId,pageElements(objectId,size,transform,"
                "shape(text(textElements(textRun(content,style(fontSize)))))))")


class SlidePatchError(RuntimeError):
    """부분 교체 멈춤 — 덱이 코드와 어긋나 어느 장을 바꿀지 확실하지 않다. 아무것도 보내지 않았다."""


def _check_slide_key(key):
    if not isinstance(key, str) or not _SLIDE_KEY_RE.fullmatch(key) or key == "cover":
        raise ValueError(f"장 key {key!r}: 영문·숫자·_ 1~38자로 짓는다('cover'는 표지 몫)")


def _slide_oid(key):
    return f"{SLIDE_KEY_PREFIX}{key}-{uuid.uuid4().hex[:8]}"


def _key_of_slide(oid):
    """slide objectId → 장 키 (빌더가 key=로 그린 장이 아니면 None)."""
    if oid.startswith(SLIDE_KEY_PREFIX) and "-" in oid:
        key = oid[len(SLIDE_KEY_PREFIX):oid.rindex("-")]
        if _SLIDE_KEY_RE.fullmatch(key):
            return key
    return None


def _to_pt(dim):
    """API 치수 {magnitude, unit} → pt."""
    if not dim:
        return 0.0
    v = dim.get("magnitude", 0) or 0
    return v if dim.get("unit") == "PT" else v / 12700


def _el_box(el):
    """페이지 요소의 (x, y, w, h) pt — 크기는 size × scale (Slides가 크기를 scale로 바꿔 저장한다)."""
    tf = el.get("transform") or {}
    k = 1 if tf.get("unit") == "PT" else 1 / 12700
    sz = el.get("size") or {}
    return ((tf.get("translateX") or 0) * k, (tf.get("translateY") or 0) * k,
            _to_pt(sz.get("width")) * tf.get("scaleX", 1), _to_pt(sz.get("height")) * tf.get("scaleY", 1))


def _el_text(el):
    """도형의 (글 전체, 첫 글자 묶음의 크기 pt 또는 None)."""
    runs = ((((el.get("shape") or {}).get("text") or {}).get("textElements")) or [])
    text, size = "", None
    for t in runs:
        tr = t.get("textRun") or {}
        text += tr.get("content", "")
        if size is None and tr.get("content", "").strip():
            size = ((tr.get("style") or {}).get("fontSize") or {}).get("magnitude")
    return text, size


def _page_eyebrow(page):
    """덱에서 읽은 장의 아이브로우 → (글, 찾은 방법).

    방법 — "표시": 빌더가 남긴 eyebrow_ 글상자 (지금 들어 있는 글을 쓴다)
           "위치": 표시가 없는 장(V2.5 전 덱, Slides에서 복제한 장) — 제목 줄(y=46) 위에 놓인
                   10pt 이하 한 줄 글. 예전 빌더(왼쪽 위)·지금 빌더(오른쪽 위) 아이브로우 모두 여기에 든다.
           "없음": 둘 다 없음 (사람이 손으로 넣은 장 등) — 전체 빌드의 '아이브로우 없는 장'과 같게 친다.
    """
    els = page.get("pageElements") or []
    for el in els:
        if str(el.get("objectId", "")).startswith(EYEBROW_OID_PREFIX):
            return _el_text(el)[0].strip(), "표시"
    cands = []
    for el in els:
        if "shape" not in el:
            continue
        text, size = _el_text(el)
        text = text.strip()
        if not text or "\n" in text or "\x0b" in text or not size or size > _EYEBROW_MAX_PT:
            continue
        x, y, w, h = _el_box(el)
        if y + h / 2 < _EYEBROW_FALLBACK_MAX_Y:
            cands.append((y, -x, text))
    if cands:
        return min(cands)[2], "위치"
    return "", "없음"


def _page_label(page):
    """사람이 알아볼 장 이름 — 가장 큰 글의 첫 줄(30자)."""
    best = (0, "")
    for el in page.get("pageElements") or []:
        text, size = _el_text(el)
        line = text.strip().split("\n")[0].strip()
        if line and (size or 0) > best[0]:
            best = (size or 0, line[:30])
    return best[1]


def _read_deck(pid):
    """덱 장 목록 [{index, id, key, eyebrow, eyebrow_src, label}] (부분 교체·확인용, 읽기만 한다)."""
    data = _gwscli(["slides", "read_presentation", "--presentationId", pid, "--fields", _DECK_FIELDS], read=True)
    out = []
    for i, p in enumerate(data.get("slides", [])):
        eb, src = _page_eyebrow(p) if i else ("", "표지")
        out.append({"index": i + 1, "id": p["objectId"], "key": _key_of_slide(p["objectId"]),
                    "eyebrow": eb, "eyebrow_src": src, "label": _page_label(p), "_page": p})
    return out


def deck_slides(pid):
    """덱의 장 목록을 사람이 읽게 출력하고 돌려준다 — 몇 번째 장·slide id·장 key·아이브로우(찾은 방법)·제목.
    V2.5 전에 만든 덱을 부분 교체할 때 slide_ids={키: id} 표를 만드는 데 쓴다."""
    rows = _read_deck(pid)
    for r in rows:
        print(f"{r['index']:>3}  {r['id']:<28} key={r['key'] or '-':<14} "
              f"eyebrow={r['eyebrow'] or '-'}({r['eyebrow_src']})  {r['label']}")
    return [{k: v for k, v in r.items() if k != "_page"} for r in rows]


def _today_cover_date():
    return datetime.now().strftime("%Y.%m.%d")


# V6.0: Spigen Design System 컬러 토큰 직접 동기화
# 출처: Spigen Dark Design System / Spigen Light Design System (colors_and_type.css)
# 알파(rgba) 토큰은 BG 위 합성 솔리드값으로 변환 (Google Slides는 RGB only).
COLORS = {
    "dark": {
        # 기본
        "bg":            {"red": 0, "green": 0, "blue": 0},               # #000000 (V6.3: 표지와 통일)
        "fg":            {"red": 0.961, "green": 0.961, "blue": 0.961},   # #F5F5F5
        "dim":           {"red": 0.675, "green": 0.675, "blue": 0.675},   # #ACACAC
        "fg_faint":      {"red": 0.412, "green": 0.412, "blue": 0.412},   # #696969
        # 강조
        "accent":        {"red": 1.000, "green": 0.420, "blue": 0.102},   # #FF6B1A
        "accent_bg":     {"red": 0.227, "green": 0.145, "blue": 0.102},   # 14% accent on bg (#3A2519)
        "accent_line":   {"red": 0.596, "green": 0.278, "blue": 0.102},   # 55% (#984712)
        "accent_soft":   {"red": 0.137, "green": 0.114, "blue": 0.102},   # 4% (#231D1A)
        # 표면·라인
        "surface":       {"red": 0.055, "green": 0.055, "blue": 0.055},   # #0E0E0E (V4 내지 기준)
        "surface_hi":    {"red": 0.094, "green": 0.094, "blue": 0.094},   # #181818
        "surface_2":     {"red": 0.094, "green": 0.094, "blue": 0.094},   # #181818
        "border":        {"red": 0.196, "green": 0.196, "blue": 0.196},   # #323232
        "border_hi":     {"red": 0.282, "green": 0.282, "blue": 0.282},   # 20% 합성 (#484848)
        # 시맨틱
        "good":          {"red": 0.204, "green": 0.659, "blue": 0.325},   # #34A853
        "warn":          {"red": 0.961, "green": 0.690, "blue": 0.255},   # #F5B041 (대기/보정/NEXT)
        "bad":           {"red": 1.000, "green": 0.478, "blue": 0.478},   # #FF7A7A
        # 시맨틱 틴트 배경 (14% on #000 합성 — badge/하이라이트 전용)
        "good_bg":       {"red": 0.029, "green": 0.092, "blue": 0.046},
        "warn_bg":       {"red": 0.135, "green": 0.097, "blue": 0.036},
        "bad_bg":        {"red": 0.140, "green": 0.067, "blue": 0.067},
    },
    "light": {
        # 기본
        "bg":            {"red": 1.000, "green": 1.000, "blue": 1.000},   # #FFFFFF (순백, V6.0.1 사용자 요청)
        "fg":            {"red": 0.184, "green": 0.184, "blue": 0.180},   # 88% 검정 합성 (#2F2F2E)
        "dim":           {"red": 0.412, "green": 0.408, "blue": 0.400},   # 62% (#696867)
        "fg_faint":      {"red": 0.588, "green": 0.584, "blue": 0.569},   # 42% (#969591)
        # 강조 (★ light는 더 어두운 오렌지)
        "accent":        {"red": 0.937, "green": 0.373, "blue": 0.055},   # #EF5F0E
        "accent_strong": {"red": 0.816, "green": 0.306, "blue": 0.027},   # #D04E07
        "accent_bg":     {"red": 0.957, "green": 0.898, "blue": 0.847},   # 9% accent on bg (#F4E5D8)
        "accent_line":   {"red": 0.949, "green": 0.706, "blue": 0.561},   # 42% (#F2B48F)
        "accent_soft":   {"red": 0.957, "green": 0.929, "blue": 0.890},   # 4% (#F4EDE3)
        # 표면·라인
        "surface":       {"red": 0.984, "green": 0.980, "blue": 0.965},   # #FBFAF6
        "surface_hi":    {"red": 0.925, "green": 0.918, "blue": 0.890},   # #ECEAE3
        "surface_2":     {"red": 0.898, "green": 0.886, "blue": 0.851},   # #E5E2D9
        "border":        {"red": 0.894, "green": 0.886, "blue": 0.867},   # 7% 합성 (#E4E2DD)
        "border_hi":     {"red": 0.843, "green": 0.835, "blue": 0.816},   # 13% 합성 (#D7D5D0)
        # 시맨틱
        "good":          {"red": 0.122, "green": 0.651, "blue": 0.290},   # #1FA64A
        "warn":          {"red": 0.718, "green": 0.475, "blue": 0.122},   # #B7791F (흰 배경 대비용 amber)
        "bad":           {"red": 0.773, "green": 0.188, "blue": 0.188},   # #C53030
        # 시맨틱 틴트 배경 (10% on #FFF 합성 — badge/하이라이트 전용)
        "good_bg":       {"red": 0.912, "green": 0.965, "blue": 0.929},
        "warn_bg":       {"red": 0.972, "green": 0.948, "blue": 0.912},
        "bad_bg":        {"red": 0.977, "green": 0.919, "blue": 0.919},
    },
}


def _pt(v):
    return {"magnitude": v, "unit": "PT"}


def _emu(pt):
    return int(pt * 12700)


def _transform(x, y):
    return {
        "scaleX": 1, "scaleY": 1,
        "translateX": _emu(x), "translateY": _emu(y),
        "unit": "EMU",
    }


def _size(w, h):
    return {
        "width":  {"magnitude": _emu(w), "unit": "EMU"},
        "height": {"magnitude": _emu(h), "unit": "EMU"},
    }


def _rgb(c):
    return {"rgbColor": c}


# ── 오버플로우 방지 헬퍼 ──────────────────────────────────────────
_BODY_H = 310   # slide() 본문 박스 높이 pt
_COL_H  = 274   # two_col() 컬럼 본문 높이 pt
_LINE_H = {10: 14, 11: 15, 12: 17, 13: 18, 14: 20, 16: 23}


def _line_count(text: str) -> int:
    return max(len(text.splitlines()), 1)


def _fits(h_avail: int, lines: int, size: int) -> bool:
    return lines * _LINE_H.get(size, int(size * 1.4)) <= h_avail


def _safe_size(h_avail: int, lines: int, start: int = 14) -> int:
    """박스에 들어오는 최대 font_size 반환. 최소 10pt."""
    for s in (start, 13, 12, 11, 10):
        if _fits(h_avail, lines, s):
            return s
    return 10


class SpigenBuilder:
    def __init__(self, title, theme="dark", template="standard",
                 presentation_id=None, custom_template_id=None,
                 replace=None, insert=None, slide_ids=None):
        """V6.1: cover OID 자동 매핑 + 가이드 슬라이드 자동 식별.

        다른 사용자 환경에서도 동작 — 템플릿이 변경돼도 OID 하드코딩 의존 X.

        Args:
            title:               프레젠테이션 제목
            theme:               "dark" (default V5.7) | "light"
            template:            "standard" | "kpi" (KPI는 시트 OID 의존이 커서 자동화 X)
            presentation_id:     in-place 업데이트 모드 (V5.8)
            custom_template_id:  본인 템플릿 사용 (default 템플릿 무시) — 다른 사용자 공유 시 ★
            replace / insert / slide_ids: 지정한 장만 교체·삽입 (V2.5) — 아래 '부분 교체'

        Standard 모드 자동 매핑:
            첫 슬라이드 = cover (보존, 텍스트박스 Y 정렬해 title/team/date 매핑)
            나머지 슬라이드 = 가이드 시트 (모두 자동 deleteObject)

        부분 교체 (replace·insert 중 하나라도 주면 — presentation_id 필수):
            장 그리기 코드는 전체 빌드 그대로 두고, key가 replace·insert에 든 장만 덱에 보낸다.
            나머지 장·표지는 요청에 들어가지 않아 objectId·요소(사용자가 넣은 사진·고친 글)가 그대로 남는다.
            replace:   덱에 있는 장 key들 — 같은 자리에 새 장을 그리고 옛 장 하나만 지운다.
                       "cover"를 넣으면 표지 글(cover()의 제목·부서·날짜)도 다시 쓴다.
            insert:    덱에 아직 없는 새 장 key들 — 코드에서 바로 앞에 그리는 장의 바로 뒤에 끼운다.
            slide_ids: 장 id에 key가 없는 덱(V2.5 전에 만든 덱)에서 장을 찾는 표 {key: slide objectId}
                       (deck_slides(pid)로 목록을 본다).
            주제가 이어지는 장인지는 새 장 바로 앞 장의 아이브로우를 덱에서 읽어 정한다
            (topic_start=True/False를 주면 그쪽이 우선). 덱이 코드와 어긋나면(지운 장·바뀐 순서·
            같은 key 두 장) SlidePatchError로 무엇이 다른지 알리고 아무것도 보내지 않는다.
        """
        if theme not in COLORS:
            theme = "light"
        self.c = COLORS[theme]
        self.reqs = []
        self._local_imgs = {}   # image(path=) 자리표시 → 로컬 이미지 경로
        self._local_vids = {}   # video(path=) 자리표시 → 로컬 영상 경로 (flush 때 올린다)
        self._n = 0
        self._keys = set()      # 이 빌드에서 쓴 장 key (같은 key 두 번 방지)
        self._patch = None      # 부분 교체 상태 (replace·insert를 줬을 때만)
        self._last_eyebrow = None   # 직전 콘텐츠 슬라이드의 eyebrow (None = 아직 없음)
        self.content_top = HDR_CONTENT_TOP   # 현재 장의 내용 시작 y (헤더 함수가 장마다 갱신)
        self.template = template

        if replace or insert:
            if template != "standard":
                raise ValueError("부분 교체(replace·insert)는 standard 덱에서만 쓴다")
            if not presentation_id:
                raise SlidePatchError(
                    "부분 교체(replace·insert)는 이미 있는 덱에서만 — presentation_id가 없습니다. "
                    "load_pid가 None이면 덱 URL의 /d/<id>/ 부분을 presentation_id로 넘기세요.")
            self.pid = presentation_id
            self._start_patch(replace or (), insert or (), slide_ids or {})
            return

        # KPI 모드 — V6.1.1: cover + KPI 시트 element OID 자동 매핑
        if template == "kpi":
            if presentation_id:
                self.pid = presentation_id
            else:
                tmpl_id = custom_template_id or KPI_TEMPLATE_ID
                self.pid = self._copy_template(tmpl_id, title)
            # cover (slide 0) + status (slide 1) + tasks (slide 2) element 자동 매핑.
            # 그 외 슬라이드는 자동 삭제 (KPI_TEST_SLIDES 하드코드 대체).
            self._discover_kpi_layout(self.pid)
            return

        # Standard 모드 — V6.1 자동 매핑
        if presentation_id:
            # in-place: 기존 파일의 cover OID 동적 매핑
            self.pid = presentation_id
            cover_oids, other = self._autodiscover_cover(presentation_id)
            self._cover_oids = cover_oids
            for oid in other:
                self.reqs.append({"deleteObject": {"objectId": oid}})
            return

        # 신규 빌드: 템플릿 복사 → cover OID 자동 매핑 → 가이드 자동 삭제
        if custom_template_id:
            tmpl_id = custom_template_id
        elif theme == "dark":
            tmpl_id = DARK_TEMPLATE_ID
        else:
            tmpl_id = LIGHT_TEMPLATE_ID
        self.pid = self._copy_template(tmpl_id, title)
        cover_oids, other = self._autodiscover_cover(self.pid)
        self._cover_oids = cover_oids
        for oid in other:
            self.reqs.append({"deleteObject": {"objectId": oid}})

    def _copy_template(self, tmpl_id, title):
        """템플릿 복사 → 새 PRESENTATION_ID 반환."""
        return _gwscli(["drive", "copy_file", "--fileId", tmpl_id, "--title", title])["id"]

    def _autodiscover_cover(self, presentation_id, data=None):
        """V6.1.1: cover slide 자동 분석 — size + X 좌표 기반 매핑.

        cover slide 안 텍스트박스 식별 룰:
          - 빈 텍스트박스(페이지번호 placeholder 등)는 제외
          - title  : 폰트 크기가 가장 큰 박스 (보통 36pt)
          - team   : 나머지 중 X 좌표 작은 쪽 (좌측 하단)
          - date   : 나머지 중 X 좌표 큰 쪽 (우측 하단)

        cover 외 슬라이드 OID 리스트도 반환.
        data: 이미 읽은 read_presentation 결과(부분 교체가 넘김) — 없으면 읽는다.
        Returns: (cover_oids: tuple of 3, other_slide_oids: list)
        """
        if data is None:
            data = _gwscli(["slides", "read_presentation", "--presentationId", presentation_id], read=True)
        slides = data.get("slides", [])
        if not slides:
            raise RuntimeError("템플릿에 슬라이드가 없음 — 최소 cover 1장 필요")
        cover = slides[0]
        # cover slide 안 텍스트박스 추출 (빈 placeholder 제외)
        text_boxes = []
        for elem in cover.get("pageElements", []):
            sh = elem.get("shape", {})
            if "text" not in sh:
                continue
            # 콘텐츠 + 폰트 사이즈 추출
            has_content = False
            first_size = 0
            for t in sh["text"].get("textElements", []):
                tr = t.get("textRun")
                if tr and tr.get("content", "").strip():
                    has_content = True
                    sz = tr.get("style", {}).get("fontSize", {}).get("magnitude", 0)
                    if sz and not first_size:
                        first_size = sz
            if not has_content:
                continue  # 빈 placeholder (페이지번호 등) 무시
            tx = elem.get("transform", {})
            x = tx.get("translateX", 0)
            y = tx.get("translateY", 0)
            text_boxes.append({
                "oid": elem.get("objectId", ""),
                "x": x, "y": y, "size": first_size,
            })
        if len(text_boxes) < 3:
            raise RuntimeError(
                f"cover slide의 (콘텐츠 있는) 텍스트박스가 3개 미만 "
                f"({len(text_boxes)}개). 제목·부서·날짜 3개 필요. "
                f"cover slide ID: {cover.get('objectId')}"
            )
        # title = 폰트 크기 가장 큰 것
        title_box = max(text_boxes, key=lambda t: t["size"])
        others = [t for t in text_boxes if t["oid"] != title_box["oid"]]
        # team/date = 나머지 중 X 좌측 = team, 우측 = date
        others.sort(key=lambda t: t["x"])
        team_box = others[0]
        date_box = others[1]
        cover_oids = (title_box["oid"], team_box["oid"], date_box["oid"])
        other_slide_oids = [s["objectId"] for s in slides[1:]]
        return cover_oids, other_slide_oids

    def _discover_kpi_layout(self, presentation_id):
        """V6.1.1: KPI 모드 element OID 자동 매핑.

        고정 인덱스:
          slide 0 = cover  → cover_oids 자동 매핑 (title/team/date)
          slide 1 = KPI status → eyebrow/title/top_tbl/detail_tbl 자동 매핑
          slide 2 = KPI tasks  → eyebrow/title/tbl 자동 매핑

        slide 3+ = 가이드/테스트 시트 → 자동 삭제

        매핑 룰 (텍스트 내용 기반 분석 X):
          - title  : 텍스트박스 중 폰트 크기 가장 큼 (보통 22pt)
          - eyebrow: title 아닌 텍스트박스 중 Y 가장 작음
          - tables : TABLE 타입 element를 Y 정렬, 첫 번째 = top_tbl, 두 번째 = detail_tbl
        """
        data = _gwscli(["slides", "read_presentation", "--presentationId", presentation_id], read=True)
        slides = data.get("slides", [])
        if len(slides) < 3:
            raise RuntimeError(
                f"KPI 템플릿 슬라이드 부족 ({len(slides)}개). "
                f"slide 0=cover, 1=status, 2=tasks 최소 3장 필요."
            )

        # cover (slide 0) 자동 매핑 — _autodiscover_cover와 동일 룰
        cover = slides[0]
        cover_text_boxes = []
        for elem in cover.get("pageElements", []):
            sh = elem.get("shape", {})
            if "text" not in sh:
                continue
            has_content = False
            first_size = 0
            for t in sh["text"].get("textElements", []):
                tr = t.get("textRun")
                if tr and tr.get("content", "").strip():
                    has_content = True
                    sz = tr.get("style", {}).get("fontSize", {}).get("magnitude", 0)
                    if sz and not first_size:
                        first_size = sz
            if not has_content:
                continue
            tx = elem.get("transform", {})
            cover_text_boxes.append({
                "oid": elem.get("objectId", ""),
                "x": tx.get("translateX", 0),
                "size": first_size,
            })
        if len(cover_text_boxes) < 3:
            raise RuntimeError(f"KPI cover 텍스트박스 3개 미만 ({len(cover_text_boxes)}개)")
        title_b = max(cover_text_boxes, key=lambda t: t["size"])
        others = [t for t in cover_text_boxes if t["oid"] != title_b["oid"]]
        others.sort(key=lambda t: t["x"])
        self._cover_oids = (title_b["oid"], others[0]["oid"], others[1]["oid"])

        # status slide (slide 1) element 매핑
        status_layout = self._extract_kpi_slide_layout(slides[1], slide_label="status")
        # tasks slide (slide 2) element 매핑
        tasks_layout = self._extract_kpi_slide_layout(slides[2], slide_label="tasks")

        self._kpi_oids = {
            "status_eyebrow": status_layout["eyebrow"],
            "status_title": status_layout["title"],
            "status_top_tbl": status_layout["tables"][0] if status_layout["tables"] else None,
            "status_detail_tbl": status_layout["tables"][1] if len(status_layout["tables"]) > 1 else None,
            "tasks_eyebrow": tasks_layout["eyebrow"],
            "tasks_title": tasks_layout["title"],
            "tasks_tbl": tasks_layout["tables"][0] if tasks_layout["tables"] else None,
        }

        # slide 3+ 자동 삭제 (KPI_TEST_SLIDES 하드코드 대체)
        for s in slides[3:]:
            self.reqs.append({"deleteObject": {"objectId": s["objectId"]}})

    def _extract_kpi_slide_layout(self, slide, slide_label=""):
        """KPI status/tasks slide 안 element 자동 매핑.
        Returns: {"eyebrow": oid, "title": oid, "tables": [oid, ...]}
        """
        text_boxes = []
        tables = []
        for e in slide.get("pageElements", []):
            tx = e.get("transform", {})
            y = tx.get("translateY", 0)
            tbl = e.get("table")
            sh = e.get("shape", {})
            if tbl:
                tables.append((y, e.get("objectId", "")))
                continue
            if "text" not in sh:
                continue
            sz = 0
            has_content = False
            for t in sh["text"].get("textElements", []):
                tr = t.get("textRun")
                if tr and tr.get("content", "").strip():
                    has_content = True
                    s = tr.get("style", {}).get("fontSize", {}).get("magnitude", 0)
                    if s and not sz:
                        sz = s
            if has_content:
                text_boxes.append({"oid": e.get("objectId", ""), "y": y, "size": sz})
        if len(text_boxes) < 2:
            raise RuntimeError(
                f"KPI {slide_label} slide 텍스트박스 2개 미만 ({len(text_boxes)}개)"
            )
        if not tables:
            raise RuntimeError(f"KPI {slide_label} slide TABLE 부재")
        title_b = max(text_boxes, key=lambda t: t["size"])
        eb_candidates = [t for t in text_boxes if t["oid"] != title_b["oid"]]
        eyebrow_b = min(eb_candidates, key=lambda t: t["y"])
        tables.sort()
        return {
            "eyebrow": eyebrow_b["oid"],
            "title": title_b["oid"],
            "tables": [oid for _, oid in tables],
        }

    def _next(self, key=None):
        """콘텐츠 슬라이드용 (oid, idx) 반환 후 카운터 증가.

        모든 콘텐츠 슬라이드가 여기를 지나므로, eyebrow 없는 슬라이드가 끼면
        직전 eyebrow 기록을 비운다 (_make_slide_with_header가 자기 eyebrow로 다시 채움).
        key: 장 key (V2.5) — slide objectId에 들어가 나중에 이 장만 교체할 수 있다.
        부분 교체 중이면 이 장을 덱에 보낼지와 들어갈 자리를 _patch_slide가 정한다.
        """
        if key is None:
            oid = _uid()
        else:
            _check_slide_key(key)
            if key in self._keys:
                raise ValueError(f"장 key {key!r}를 두 장에 썼습니다 — 장마다 다른 key를 준다")
            self._keys.add(key)
            oid = _slide_oid(key)
        idx = 1 + self._n   # 커버(0) 뒤에 순서대로 삽입
        self._n += 1
        self._last_eyebrow = ""
        self.content_top = HDR_CONTENT_TOP
        if self._patch is not None:
            idx = self._patch_slide(oid, key)
        return oid, idx

    # ── 부분 교체 (V2.5) ────────────────────────────────────────────
    # 그리기 코드는 전체 빌드와 똑같이 돈다. 장마다 _next에서
    #   · 대상 장(replace·insert) → 요청을 진짜 목록(P["real"])에 쌓고, 덱에서 들어갈 자리와 앞 장 아이브로우를 정한다
    #   · 나머지 장 → 요청을 버리는 목록에 쌓는다(그리기만 하고 보내지 않음, 업로드도 없음)
    # 자리 계산은 보낼 순서 그대로 흉내 낸 장 순서(P["seq"])로 한다 — 새 장을 옛 장 자리에 끼우고,
    # 옛 장은 새 장이 다 그려진 뒤 맨 끝에 지운다.

    def _start_patch(self, replace, insert, slide_ids):
        replace, insert = list(dict.fromkeys(replace)), list(dict.fromkeys(insert))
        for k in [k for k in replace if k != "cover"] + insert:
            _check_slide_key(k)
        deck = _read_deck(self.pid)
        ids = [d["id"] for d in deck]
        found = {}                       # key → 덱의 slide id 목록
        for d in deck:
            if d["key"]:
                found.setdefault(d["key"], []).append(d["id"])
        problems = []
        for k, sid in slide_ids.items():
            _check_slide_key(k)
            if sid not in ids:
                problems.append(f"slide_ids['{k}'] = {sid}: 덱에 이 id의 장이 없습니다.")
            found[k] = [sid]
        for k in replace:
            if k == "cover":
                continue
            if k in insert:
                problems.append(f"'{k}': replace와 insert에 둘 다 있습니다 — 덱에 있으면 replace, 없으면 insert.")
            elif k not in found:
                problems.append(
                    f"replace '{k}': 덱에 이 key의 장이 없습니다 — Slides에서 지웠거나 복제·붙여넣기로 장 id가 바뀐 장입니다. "
                    f"새로 넣을 장이면 insert=['{k}'], V2.5 전에 만든 덱이면 slide_ids={{'{k}': '<slide id>'}} "
                    f"(deck_slides(pid)로 목록 확인).")
        for k in insert:
            if k == "cover":
                problems.append("insert에 'cover'는 넣을 수 없습니다 — 표지 글은 replace=['cover'].")
            elif k in found:
                problems.append(f"insert '{k}': 덱에 이미 이 key의 장이 있습니다({found[k][0]}) — 고치려면 replace=['{k}'].")
        for k in [k for k in replace + insert if k in found and len(found[k]) > 1]:
            problems.append(f"'{k}': 덱에 이 key의 장이 {len(found[k])}장 있습니다({', '.join(found[k])}) — "
                            "어느 장인지 정할 수 없습니다. 덱에서 하나만 남기세요.")
        if problems:
            raise SlidePatchError("[부분 교체 멈춤] 아무것도 보내지 않았습니다.\n  - " + "\n  - ".join(problems)
                                  + "\n" + self._deck_listing(deck))
        if "cover" in replace:
            data = {"slides": [deck[0]["_page"]]}
            self._cover_oids, _ = self._autodiscover_cover(self.pid, data=data)
        self._patch = {
            "replace": set(replace) - {"cover"}, "cover": "cover" in replace, "insert": set(insert),
            "deck": deck, "ids": ids, "found": {k: v[0] for k, v in found.items()},
            "eyebrow": {d["id"]: (d["eyebrow"], d["eyebrow_src"]) for d in deck},
            "seq": list(ids),      # 보낼 순서대로 흉내 낸 덱의 장 순서
            "drop": [],            # 새 장을 다 그린 뒤 지울 옛 장
            "new": {},             # 이번에 그린 장 → 그 장의 아이브로우
            "cur": {},             # key → 지금 덱에서의 id (이번에 그린 장이면 새 id)
            "code": [],            # 코드가 그린 순서 [(key, oid)]
            "plan": [],            # 보낼 장 설명
            "real": [],            # 덱에 보낼 요청
            "prev_eyebrow": "",
        }
        self.reqs = self._patch["real"]
        print(f"[부분 교체] 덱 {len(deck)}장 읽음 — 교체 {replace or '-'} / 삽입 {insert or '-'}")

    @staticmethod
    def _deck_listing(deck):
        lines = ["  덱 장 목록 (몇 번째 · slide id · key · 아이브로우 · 제목):"]
        for d in deck:
            lines.append(f"    {d['index']:>2}. {d['id']}  key={d['key'] or '-'}  "
                         f"{d['eyebrow'] or '-'}({d['eyebrow_src']})  {d['label']}")
        return "\n".join(lines)

    def _patch_slide(self, oid, key):
        """부분 교체 중 장 하나 — 보낼 장이면 덱 안 자리(insertionIndex)를 돌려주고, 아니면 요청을 버리게 한다."""
        P = self._patch
        P["code"].append((key, oid))
        if key is None or (key not in P["replace"] and key not in P["insert"]):
            self.reqs = []            # 이 장은 그리기만 하고 버린다
            P["prev_eyebrow"] = ""
            return 0
        self.reqs = P["real"]
        seq, drop = P["seq"], P["drop"]
        if key in P["replace"]:
            old = P["found"][key]
            pos = seq.index(old)
            drop.append(old)
            how = "교체"
        else:
            if len(P["code"]) == 1:
                anchor, after = seq[0], "표지"
            else:
                pkey = P["code"][-2][0]
                if pkey is None:
                    raise SlidePatchError(
                        f"[부분 교체 멈춤] insert '{key}': 코드에서 바로 앞에 그리는 장에 key가 없어 덱에서 끼울 자리를 "
                        "찾을 수 없습니다 — 그 장에 key=를 주세요(V2.5 전 덱이면 slide_ids에 그 장 id도). 아무것도 보내지 않았습니다.")
                anchor, after = P["cur"].get(pkey) or P["found"].get(pkey), pkey
                if anchor not in seq:
                    raise SlidePatchError(
                        f"[부분 교체 멈춤] insert '{key}': 바로 앞 장 '{pkey}'이 덱에 없습니다 — 그 장도 insert에 넣거나 "
                        "덱을 확인하세요. 아무것도 보내지 않았습니다.\n" + self._deck_listing(P["deck"]))
            pos = seq.index(anchor) + 1
            how = f"삽입('{after}' 뒤)"
        seq.insert(pos, oid)
        P["cur"][key] = oid
        j = pos - 1
        while j > 0 and seq[j] in drop:     # 앞 장이 곧 지울 옛 장이면 그 앞 장
            j -= 1
        prev = seq[j]
        if j == 0:
            prev_eb, src = "", "표지"
        elif prev in P["new"]:
            prev_eb, src = P["new"][prev], "이번에 그린 장"
        else:
            prev_eb, src = P["eyebrow"][prev]
        P["prev_eyebrow"] = prev_eb
        P["new"][oid] = ""
        P["plan"].append({"key": key, "oid": oid, "old": P["found"].get(key) if how == "교체" else None,
                          "how": how, "prev": prev_eb, "prev_src": src, "head": "아이브로우 없는 장"})
        return pos

    def _patch_note_header(self, oid, eyebrow_key, first, continuing, draw_title, forced):
        """보낼 장의 머리 판단을 기록 (계획 출력·다음 장의 앞 장 아이브로우)."""
        P = self._patch
        if oid not in P["new"]:
            return
        P["new"][oid] = eyebrow_key
        if continuing:
            head = "이어지는 장 — 제목 없음"
        elif draw_title and first:
            head = "주제 첫 장 — 제목+아이브로우"
        elif draw_title:
            head = "제목만(아이브로우 없음)"
        else:
            head = "제목 없음"
        if forced is not None:
            head += f" (topic_start={forced} 지정)"
        P["plan"][-1]["head"] = head

    def _flush_patch(self, dry_run):
        P = self._patch
        self.reqs = P["real"]
        drawn = [k for k, _ in P["code"] if k]
        problems = []
        for k in sorted(P["replace"] | P["insert"]):
            if k not in drawn:
                problems.append(f"'{k}': 코드에 key='{k}'로 그리는 장이 없습니다.")
        missing = [k for k in drawn if k not in P["insert"] and k not in P["found"]]
        if missing:
            problems.append(
                f"코드에는 있는데 덱에 없는 장: {', '.join(missing)} — Slides에서 지운 장이면 코드에서 빼고, "
                f"새로 넣을 장이면 insert에 넣어 다시 실행하세요. V2.5 전에 만든 덱이면 이 장들의 id도 "
                f"slide_ids에 넣거나 key를 빼세요.")
        in_deck = [k for k in drawn if k in P["found"]]
        deck_order = sorted(in_deck, key=lambda k: P["ids"].index(P["found"][k]))
        if deck_order != in_deck:
            problems.append(
                "장 순서가 코드와 다릅니다 — 코드: " + " → ".join(in_deck) + " / 덱: " + " → ".join(deck_order)
                + ". Slides에서 순서를 바꾼 것이면 코드의 장 순서를 덱에 맞춘 뒤 다시 실행하세요.")
        if problems:
            raise SlidePatchError("[부분 교체 멈춤] 아무것도 보내지 않았습니다.\n  - " + "\n  - ".join(problems)
                                  + "\n" + self._deck_listing(P["deck"]))
        extra = sorted(k for k in P["found"] if k not in drawn)
        if extra:
            print(f"[부분 교체] 덱에는 있고 코드에는 없는 key 장(그대로 둠): {', '.join(extra)}")

        drop = set(P["drop"])
        final = [o for o in P["seq"] if o not in drop]
        if P["cover"]:
            print("[부분 교체] 표지: 글 다시 쓰기 (같은 장)")
        for p in P["plan"]:
            where = f"{final.index(p['oid']) + 1}번째 장"
            ids = f"{p['old']} → {p['oid']}" if p["old"] else p["oid"]
            print(f"[부분 교체] {p['key']}: {where} {p['how']} ({ids}) · 앞 장 아이브로우 "
                  f"'{p['prev'] or '-'}'({p['prev_src']}) → {p['head']}")
        deletes = [{"deleteObject": {"objectId": o}} for o in P["drop"]]
        n_warn = self._validate()
        if dry_run:
            print(f"[dry-run] 요청 {len(self.reqs) + len(deletes)}개, 좌표 경고 {n_warn}개 — 보내지 않음")
            return True
        if not self.reqs and not deletes:
            print("[부분 교체] 보낼 장이 없습니다.")
            return True
        if not self._send_reqs():
            print("[부분 교체] 새 장을 다 그리지 못해 옛 장은 지우지 않았습니다 — 덱에 덜 그려진 새 장이 남았는지 확인하세요: "
                  + ", ".join(p["oid"] for p in P["plan"]))
            return False
        if deletes:
            self.reqs = deletes
            if not self._send_reqs():
                print("[부분 교체] 새 장은 들어갔지만 옛 장 지우기가 실패했습니다: " + ", ".join(P["drop"]))
                return False
        after = [s["objectId"] for s in _gwscli(
            ["slides", "read_presentation", "--presentationId", self.pid, "--fields", "slides.objectId"],
            read=True).get("slides", [])]
        if after != final:
            print("[부분 교체] 보낸 뒤 장 순서가 예상과 다릅니다 — 덱을 열어 확인하세요.\n"
                  f"  예상: {final}\n  실제: {after}")
            return False
        print(f"[부분 교체] 완료 — {len(P['plan'])}장 보냄, 나머지 {len(final) - len(P['plan'])}장은 그대로")
        return True

    # ── 기본 프리미티브 ────────────────────────────────────────────

    def _slide(self, oid, idx):
        self.reqs.append({
            "createSlide": {
                "objectId": oid,
                "insertionIndex": idx,
                "slideLayoutReference": {"predefinedLayout": "BLANK"},
            }
        })

    def _bg(self, oid):
        self.reqs.append({
            "updatePageProperties": {
                "objectId": oid,
                "pageProperties": {
                    "pageBackgroundFill": {
                        "solidFill": {"color": _rgb(self.c["bg"])}
                    }
                },
                "fields": "pageBackgroundFill",
            }
        })

    def _shape(self, page_oid, shape_oid, x, y, w, h, valign="MIDDLE"):
        """텍스트박스 생성 + 세로 정렬 자동 적용.
        valign: TOP / MIDDLE / BOTTOM. 기본값 MIDDLE — 모든 텍스트 세로 중앙.
        """
        self.reqs.append({
            "createShape": {
                "objectId": shape_oid,
                "shapeType": "TEXT_BOX",
                "elementProperties": {
                    "pageObjectId": page_oid,
                    "size": _size(w, h),
                    "transform": _transform(x, y),
                },
            }
        })
        if valign:
            self.reqs.append({
                "updateShapeProperties": {
                    "objectId": shape_oid,
                    "shapeProperties": {"contentAlignment": valign},
                    "fields": "contentAlignment",
                }
            })

    def _text(self, oid, text):
        self.reqs.append({
            "insertText": {"objectId": oid, "insertionIndex": 0, "text": text}
        })

    def _text_md(self, oid, text):
        """**굵게** 마크업 인식해서 텍스트 삽입 + bold 범위 반환.

        예: '관리 **복잡** 발생' → 'bold_ranges' 에는 (3, 5) 반환.
        호출자는 _style() 후 _apply_bold_ranges(oid, ranges) 호출.
        """
        import re
        parts = re.split(r"(\*\*[^*]+\*\*)", text)
        full_text = ""
        bold_ranges = []
        for part in parts:
            if part.startswith("**") and part.endswith("**") and len(part) > 4:
                inner = part[2:-2]
                start = len(full_text)
                full_text += inner
                bold_ranges.append((start, len(full_text)))
            else:
                full_text += part
        if full_text:
            self._text(oid, full_text)
        return bold_ranges

    def _apply_bold_ranges(self, oid, ranges):
        """_text_md 후 호출 — 지정 범위만 bold 적용."""
        for start, end in ranges:
            self.reqs.append({
                "updateTextStyle": {
                    "objectId": oid,
                    "style": {"bold": True},
                    "textRange": {"type": "FIXED_RANGE",
                                  "startIndex": start, "endIndex": end},
                    "fields": "bold",
                }
            })

    def _style(self, oid, size, bold=False, color=None, italic=False, align="START", font_family="Noto Sans KR"):
        if color is None:
            color = self.c["fg"]
        # V6.3: 9pt 본문(non-bold)에 line spacing 1.5 (150%) 자동 적용
        para_style = {"alignment": align}
        para_fields = "alignment"
        if size == 9 and not bold:
            para_style["lineSpacing"] = 150
            para_fields += ",lineSpacing"
        self.reqs += [
            {
                "updateTextStyle": {
                    "objectId": oid,
                    "style": {
                        "fontSize": _pt(size),
                        "bold": bold,
                        "italic": italic,
                        "foregroundColor": {"opaqueColor": _rgb(color)},
                        "fontFamily": font_family,
                    },
                    "textRange": {"type": "ALL"},
                    "fields": "fontSize,bold,italic,foregroundColor,fontFamily",
                }
            },
            {
                "updateParagraphStyle": {
                    "objectId": oid,
                    "style": para_style,
                    "textRange": {"type": "ALL"},
                    "fields": para_fields,
                }
            },
        ]

    def _hline(self, page_oid, x, y, w, weight=2, color=None):
        if color is None:
            color = self.c["accent"]
        oid = _uid()
        self.reqs.append({
            "createLine": {
                "objectId": oid,
                "lineCategory": "STRAIGHT",
                "elementProperties": {
                    "pageObjectId": page_oid,
                    "size": {"width": {"magnitude": _emu(w), "unit": "EMU"},
                             "height": {"magnitude": 0, "unit": "EMU"}},
                    "transform": _transform(x, y),
                },
            }
        })
        self.reqs.append({
            "updateLineProperties": {
                "objectId": oid,
                "lineProperties": {
                    "lineFill": {"solidFill": {"color": _rgb(color)}},
                    "weight": _pt(weight),
                },
                "fields": "lineFill,weight",
            }
        })

    def _vline(self, page_oid, x, y, h, weight=4, color=None):
        if color is None:
            color = self.c["accent"]
        oid = _uid()
        self.reqs.append({
            "createLine": {
                "objectId": oid,
                "lineCategory": "STRAIGHT",
                "elementProperties": {
                    "pageObjectId": page_oid,
                    "size": {"width": {"magnitude": 0, "unit": "EMU"},
                             "height": {"magnitude": _emu(h), "unit": "EMU"}},
                    "transform": _transform(x, y),
                },
            }
        })
        self.reqs.append({
            "updateLineProperties": {
                "objectId": oid,
                "lineProperties": {
                    "lineFill": {"solidFill": {"color": _rgb(color)}},
                    "weight": _pt(weight),
                },
                "fields": "lineFill,weight",
            }
        })

    # ── 슬라이드 타입 ──────────────────────────────────────────────

    def _replace_text(self, oid, text):
        """shape 텍스트 전체 교체 (deleteText + insertText)."""
        self.reqs += [
            {"deleteText": {"objectId": oid, "textRange": {"type": "ALL"}}},
            {"insertText": {"objectId": oid, "insertionIndex": 0, "text": text}},
        ]

    def _tbl_cell(self, tbl_oid, row, col, text):
        """테이블 셀 텍스트 교체. 빈/None 값은 skip — merged 이차 셀 deleteText 오류 방지."""
        if text is None:
            return
        text = str(text).strip()
        if not text:
            return
        self.reqs += [
            {"deleteText": {
                "objectId": tbl_oid,
                "cellLocation": {"rowIndex": row, "columnIndex": col},
                "textRange": {"type": "ALL"},
            }},
            {"insertText": {
                "objectId": tbl_oid,
                "cellLocation": {"rowIndex": row, "columnIndex": col},
                "insertionIndex": 0,
                "text": text,
            }},
        ]

    def cover(self, title, subtitle="", dept="디자인부문ㅣ패키지디자인팀",
              name="한원진 담당", date=None):
        """표지: 템플릿 커버 슬라이드의 텍스트를 교체.

        V5.9: title + subtitle 합계 2줄 이내 강제.
              합계 3줄 이상이면 subtitle 자동 제거, title도 2줄 초과면 트림.
        부분 교체 중에는 replace에 "cover"가 있을 때만 표지 글을 다시 쓴다(없으면 표지는 그대로).
        """
        if self._patch is not None:
            if not self._patch["cover"]:
                return
            self.reqs = self._patch["real"]
        # V5.9 가드: title + subtitle 합계 2줄 이내
        title_lines = title.count("\n") + 1
        sub_lines = (subtitle.count("\n") + 1) if subtitle else 0
        total = title_lines + sub_lines
        if total > 2:
            print(f"[WARN] cover title+subtitle 합계 {total}줄 → 2줄 한도 초과, subtitle 자동 제거")
            subtitle = ""
            # title 자체가 2줄 초과면 마저 트림
            if title_lines > 2:
                parts = title.split("\n")
                print(f"[WARN] cover title {title_lines}줄 → 2줄로 트림")
                title = "\n".join(parts[:2])
        title_oid, meta_oid, date_oid = self._cover_oids
        title_text = f"{title}\n{subtitle}" if subtitle else title
        meta_text  = f"{dept}\n{name}"
        date_text = date if date is not None else _today_cover_date()
        # V5.9: 표지 표준 폰트 사이즈 (light template 기준 — dark는 가이드 덱이라 14.5)
        # 일반 표지 표준: title 36 / meta 12 / date 12 (양 테마 통일)
        title_size = 36
        meta_size = 12
        entries = [
            (title_oid, title_text, title_size, True),
            (meta_oid,  meta_text,  meta_size,  False),
            (date_oid,  date_text,  meta_size,  False),
        ]
        for oid, text, size, bold in entries:
            self.reqs += [
                {"deleteText": {"objectId": oid, "textRange": {"type": "ALL"}}},
                {"insertText": {"objectId": oid, "insertionIndex": 0, "text": text}},
                {"updateTextStyle": {
                    "objectId": oid,
                    "style": {
                        "fontSize": _pt(size),
                        "bold": bold,
                        "fontFamily": "Noto Sans KR",
                        "foregroundColor": {"opaqueColor": _rgb(self.c["fg"])},
                    },
                    "textRange": {"type": "ALL"},
                    "fields": "fontSize,bold,fontFamily,foregroundColor",
                }},
            ]

    def slide(self, heading, body, body_size=14):
        """본문: 헤더 + 오렌지 가로선 + 텍스트박스"""
        oid, idx = self._next()
        self._slide(oid, idx)
        self._bg(oid)

        h = _uid()
        self._shape(oid, h, 40, 20, 640, 38)
        self._text(h, heading)
        self._style(h, 22, bold=True)


        b = _uid()
        self._shape(oid, b, 40, 72, 640, 310)
        self._text(b, body)
        self._style(b, body_size)

    def two_col(self, heading, left_title, left_body, right_title, right_body):
        """2단 슬라이드: 헤더 + 왼쪽/오른쪽 패널"""
        oid, idx = self._next()
        self._slide(oid, idx)
        self._bg(oid)

        h = _uid()
        self._shape(oid, h, 40, 20, 640, 38)
        self._text(h, heading)
        self._style(h, 22, bold=True)


        lt = _uid()
        self._shape(oid, lt, 40, 76, 310, 28)
        self._text(lt, left_title)
        self._style(lt, 15, bold=True, color=self.c["accent"])

        lb = _uid()
        self._shape(oid, lb, 40, 108, 310, 274)
        self._text(lb, left_body)
        self._style(lb, 13)

        self._vline(oid, 365, 76, 300, weight=1, color=self.c["dim"])

        rt = _uid()
        self._shape(oid, rt, 375, 76, 310, 28)
        self._text(rt, right_title)
        self._style(rt, 15, bold=True, color=self.c["accent"])

        rb = _uid()
        self._shape(oid, rb, 375, 108, 310, 274)
        self._text(rb, right_body)
        self._style(rb, 13)

    def auto_slide(self, role, heading,
                   body=None,
                   left_title=None, left_body=None,
                   right_title=None, right_body=None,
                   steps=None, items=None,
                   question=None,
                   yes_label=None, yes_body=None,
                   no_label=None, no_body=None):
        """역할 기반 자동 컴포넌트 선택 + 오버플로우 방지.

        role: "설명" | "결정유도" | "비교" | "순서" | "체크" | "분기"
        내용이 박스를 초과하면 font_size를 자동 축소 (최소 10pt).
        내용은 절대 자르지 않는다.
        """
        if role in ("설명", "결정유도"):
            lines = _line_count(body or "")
            size = _safe_size(_BODY_H, lines, start=14)
            self.slide(heading, body or "", body_size=size)

        elif role == "비교":
            self.two_col(
                heading,
                left_title or "", left_body or "",
                right_title or "", right_body or "",
            )

        elif role == "순서":
            self.flow(heading, steps or [])

        elif role == "체크":
            self.checklist(heading, items or [])

        elif role == "분기":
            self.decision(
                heading,
                question or "",
                yes_label or "", yes_body or "",
                no_label or "", no_body or "",
            )

        else:
            lines = _line_count(body or "")
            size = _safe_size(_BODY_H, lines, start=14)
            self.slide(heading, body or "", body_size=size)

    def flow(self, heading, steps):
        """흐름 슬라이드: 헤더 + 번호 단계 목록. steps = [(label, desc), ...]"""
        oid, idx = self._next()
        self._slide(oid, idx)
        self._bg(oid)

        h = _uid()
        self._shape(oid, h, 40, 20, 640, 38)
        self._text(h, heading)
        self._style(h, 22, bold=True)


        step_h = max(16, min(60, 290 // max(len(steps), 1)))
        for i, (label, desc) in enumerate(steps):
            y = 72 + i * (step_h + 6)
            num = _uid()
            self._shape(oid, num, 40, y, 32, step_h)
            self._text(num, str(i + 1))
            self._style(num, 16, bold=True, color=self.c["accent"], align="CENTER")

            self._vline(oid, 80, y + 4, step_h - 8, weight=1, color=self.c["dim"])

            body = _uid()
            self._shape(oid, body, 90, y, 590, step_h)
            self._text(body, f"{label}\n{desc}" if desc else label)
            self._style(body, 13)

    def decision(self, heading, question, yes_label, yes_body, no_label, no_body):
        """분기 슬라이드: 헤더 + 질문 박스 + YES/NO 패널"""
        oid, idx = self._next()
        self._slide(oid, idx)
        self._bg(oid)

        h = _uid()
        self._shape(oid, h, 40, 20, 640, 38)
        self._text(h, heading)
        self._style(h, 22, bold=True)


        q = _uid()
        self._shape(oid, q, 160, 72, 400, 44)
        self._text(q, question)
        self._style(q, 15, bold=True, align="CENTER")
        self._hline(oid, 160, 118, 400, weight=1, color=self.c["dim"])

        yl = _uid()
        self._shape(oid, yl, 40, 130, 300, 28)
        self._text(yl, f"✓  {yes_label}")
        self._style(yl, 14, bold=True, color=self.c["accent"])

        yb = _uid()
        self._shape(oid, yb, 40, 162, 300, 210)
        self._text(yb, yes_body)
        self._style(yb, 13)

        self._vline(oid, 355, 130, 230, weight=1, color=self.c["dim"])

        nl = _uid()
        self._shape(oid, nl, 365, 130, 315, 28)
        self._text(nl, f"✗  {no_label}")
        self._style(nl, 14, bold=True, color=self.c["dim"])

        nb = _uid()
        self._shape(oid, nb, 365, 162, 315, 210)
        self._text(nb, no_body)
        self._style(nb, 13)

    def checklist(self, heading, items, eyebrow="", topic_start=None, key=None):
        """체크리스트 슬라이드: 헤더 + 항목 목록.

        V5.9: 헤더 생성을 _make_slide_with_header로 통일 — 좌표 일관성 자동 보장.

        Args:
            heading: 25pt 슬라이드 타이틀
            items: [(label, done), ...]
            eyebrow: 오른쪽 위 8pt dim 메타 (선택)
            topic_start: 주제 첫 장 여부 — None 자동(직전 장과 eyebrow 비교) / True·False 강제
        """
        oid = self._make_slide_with_header(heading=heading, eyebrow=eyebrow,
                                           topic_start=topic_start, key=key)

        # V5.7: 콘텐츠 시작 y=100, 끝 y=373 (위·아래 32pt 빈 여백 대칭)
        content_y_start = 100
        content_y_end = 373  # 405 - 32 (eyebrow 시작과 대칭)
        n = max(len(items), 1)
        gap = 4
        # 마지막 항목 끝 y = start + (n-1)*(item_h+gap) + item_h <= end
        # → item_h <= (end - start - (n-1)*gap) / n
        max_item_h = (content_y_end - content_y_start - (n - 1) * gap) // n
        item_h = max(16, min(52, max_item_h))
        for i, (label, done) in enumerate(items):
            y = content_y_start + i * (item_h + 4)
            mark = _uid()
            self._shape(oid, mark, 40, y, 32, item_h)
            self._text(mark, "●" if done else "○")
            color = self.c["accent"] if done else self.c["dim"]
            # V5.8: 다른 페이지 본문 폰트 위계와 일관 (16→12)
            self._style(mark, 12, color=color, align="CENTER")

            txt = _uid()
            self._shape(oid, txt, 82, y, 598, item_h)
            self._text(txt, label)
            # V5.8: card title 위계(10.5)와 일관 (13→10.5)
            self._style(txt, 10.5, color=self.c["dim"] if done else self.c["fg"])

    def numbered_steps(self, heading, items, eyebrow="", topic_start=None, key=None):
        """순서 안내 슬라이드 — 01-NN 숫자 라벨 + 항목 텍스트.

        의도: "이 순서대로 따라해라". checklist(점검)와 의도 분리.

        헬퍼 선택 가이드:
            - "방법", "순서", "단계", "절차", "흐름" 표현 → 이 헬퍼 (numbered_steps)
            - "체크리스트", "점검", "확인 항목" 표현 → checklist
            - 사용자가 마크가 아닌 진행 순서를 보고 싶다면 이 헬퍼

        V6.2: x=48 (자유 빌딩 블록 마진과 정렬, 헤더와 좌측 통일).

        Args:
            heading: 25pt 슬라이드 타이틀
            items: [label, ...] 또는 [(label, done), ...]
                done은 호환 위해 받지만 무시 (모두 활성 라벨)
            eyebrow: 오른쪽 위 8pt dim 메타 (선택)
            topic_start: 주제 첫 장 여부 — None 자동(직전 장과 eyebrow 비교) / True·False 강제
        """
        oid = self._make_slide_with_header(heading=heading, eyebrow=eyebrow,
                                           topic_start=topic_start, key=key)
        content_y_start = 100
        content_y_end = 373
        n = max(len(items), 1)
        gap = 4
        max_item_h = (content_y_end - content_y_start - (n - 1) * gap) // n
        item_h = max(16, min(52, max_item_h))
        for i, item in enumerate(items):
            label = item[0] if isinstance(item, tuple) else item
            y = content_y_start + i * (item_h + 4)
            mark = _uid()
            self._shape(oid, mark, 48, y, 32, item_h)
            self._text(mark, f"{i+1:02d}")
            self._style(mark, 10.5, bold=True, color=self.c["accent"], align="CENTER")

            txt = _uid()
            self._shape(oid, txt, 88, y, 584, item_h)
            self._text(txt, label)
            self._style(txt, 10.5, color=self.c["fg"])

    def kpi_status(self, title="1. KPI 진행 현황", eyebrow="2025년도",
                   top_rows=None, detail_rows=None):
        """KPI 현황 슬라이드: 템플릿 슬라이드 텍스트 교체. template='kpi' 전용.
        top_rows: [[목표, kpi, 가중치, h1목표, h1실적, h1달성률, 연간목표, 연간실적, 연간달성률], ...]  (최대 3행)
        detail_rows: [[kpi, 정의, 측정산식, 증빙], ...]  (최대 3행)
        """
        if self.template != "kpi":
            raise ValueError("kpi_status()는 template='kpi'에서만 사용 가능합니다.")
        # V6.1.1: __init__에서 자동 매핑된 self._kpi_oids 사용
        self._replace_text(self._kpi_oids["status_eyebrow"], eyebrow)
        self._replace_text(self._kpi_oids["status_title"], title)
        for ri, row in enumerate((top_rows or [])[:3]):
            for ci, val in enumerate(row[:9]):
                if ri == 1 and ci == 0:
                    continue  # [2,0] rs=2 merge가 row3 col0을 cover — 쓰기 불가
                self._tbl_cell(self._kpi_oids["status_top_tbl"], ri + 2, ci, val)
        for ri, row in enumerate((detail_rows or [])[:3]):
            for ci, val in enumerate(row[:4]):
                self._tbl_cell(self._kpi_oids["status_detail_tbl"], ri + 1, ci, val)

    def kpi_tasks(self, title="2. 핵심과제", eyebrow="2025", rows=None):
        """주요 과제 슬라이드: 템플릿 슬라이드 텍스트 교체. template='kpi' 전용.
        rows: [[연관kpi, 핵심과제, 실행계획, 나의역할], ...]  (최대 3행)
        """
        if self.template != "kpi":
            raise ValueError("kpi_tasks()는 template='kpi'에서만 사용 가능합니다.")
        # V6.1.1: 자동 매핑된 self._kpi_oids 사용
        self._replace_text(self._kpi_oids["tasks_eyebrow"], eyebrow)
        self._replace_text(self._kpi_oids["tasks_title"], title)
        for ri, row in enumerate((rows or [])[:3]):
            for ci, val in enumerate(row[:4]):
                if ri == 1 and ci == 0:
                    continue  # [1,0] rowSpan=2 → row 2 col 0은 covered cell
                self._tbl_cell(self._kpi_oids["tasks_tbl"], ri + 1, ci, val)

    # ── 빌딩 블록 (자유 레이아웃) ─────────────────────────────────
    # 시트 디자인을 "참고만" 하면서 콘텐츠 구조에 맞게 자유 조합.
    # mk_* 컴포넌트의 슬롯 강제를 우회하고 싶을 때 사용.

    def _rect(self, page_oid, x, y, w, h, fill, border, weight=0.5):
        """채움+테두리가 있는 사각형 한 개 그리기."""
        oid = _uid()
        self.reqs.append({
            "createShape": {
                "objectId": oid,
                "shapeType": "RECTANGLE",
                "elementProperties": {
                    "pageObjectId": page_oid,
                    "size": _size(w, h),
                    "transform": _transform(x, y),
                },
            }
        })
        if weight <= 0:
            outline = {"propertyState": "NOT_RENDERED"}
        else:
            outline = {
                "outlineFill": {"solidFill": {"color": _rgb(border)}},
                "weight": _pt(weight),
            }
        self.reqs.append({
            "updateShapeProperties": {
                "objectId": oid,
                "shapeProperties": {
                    "shapeBackgroundFill": {"solidFill": {"color": _rgb(fill)}},
                    "outline": outline,
                },
                "fields": "shapeBackgroundFill,outline",
            }
        })
        return oid

    def _make_slide_with_header(self, heading="", eyebrow="", topic_start=None, key=None):
        """V5.9 단일 진입점 — 모든 슬라이드 생성의 공통 헤더 함수.

        모든 콘텐츠 슬라이드 메서드 (start_slide / checklist / conclusion 등)는
        이 함수를 호출해서 헤더 좌표·폰트·여백 일관성 자동 보장.

        좌표: 모듈 상단 HDR_* 상수 (2026-12-03 A안 — 장식 막대 없이 타이포·색 위계로 강조)
        - eyebrow: x=360 y=32 w=320 h=10, 8pt regular dim(회색), 오른쪽 정렬(END)
                   → 오른쪽 끝이 캔버스 우측 기준(680)과 맞음
        - title (eyebrow 있음): x=40 y=28 w=520 h=34, 25pt bold, valign=MIDDLE
        - title (eyebrow 없음): x=40 y=28 w=640 h=34, 25pt bold, valign=MIDDLE

        장의 종류 (topic_start):
            주제 첫 장   — eyebrow + 제목. 내용은 content_top=100부터.
            이어지는 장  — eyebrow만. heading을 받아도 제목을 그리지 않음.
                           내용은 content_top=46부터.
            eyebrow 없는 장 — 제목만(y=28).
            None(기본) — eyebrow가 직전 콘텐츠 장과 다르면 첫 장, 같으면 이어지는 장.
                         eyebrow가 비면 eyebrow 없는 장.
            True/False — 자동 판단보다 우선. True=첫 장, False=이어지는 장.

        self.content_top: 이 장의 내용 시작 y — 제목이 그려진 장 100, 제목이 없는 장 46.

        반환: 슬라이드 OID
        """
        prev_eyebrow = self._last_eyebrow or ""
        oid, idx = self._next(key)
        if self._patch is not None:
            prev_eyebrow = self._patch["prev_eyebrow"]   # 부분 교체: 덱에서 읽은 바로 앞 장의 아이브로우
        self._slide(oid, idx)
        self._bg(oid)
        eyebrow_key = (eyebrow or "").strip()
        if topic_start is None:
            first = bool(eyebrow_key) and eyebrow_key != prev_eyebrow
            continuing = bool(eyebrow_key) and eyebrow_key == prev_eyebrow
        else:
            first, continuing = bool(topic_start), not topic_start
        draw_title = bool(heading) and not continuing
        if self._patch is not None:
            self._patch_note_header(oid, eyebrow_key, first, continuing, draw_title, topic_start)
        if eyebrow:
            eb = EYEBROW_OID_PREFIX + uuid.uuid4().hex[:12]   # 표시: 부분 교체 때 덱에서 이 장의 주제를 읽는다
            self._shape(oid, eb, *HDR_EYEBROW)
            self._text(eb, eyebrow)
            self._style(eb, 8, bold=False, color=self.c["dim"], align="END")
        if draw_title:
            ty, th = HDR_TITLE_ROW if eyebrow else HDR_TITLE_ONLY
            tw = HDR_TITLE_W_WITH_EYEBROW if eyebrow else HDR_TITLE_W
            h = _uid()
            self._shape(oid, h, HDR_TITLE_X, ty, tw, th)
            self._text(h, heading)
            self._style(h, HDR_TITLE_SIZE, bold=True)
        self.content_top = HDR_CONTENT_TOP if draw_title else HDR_CONTENT_TOP_NO_TITLE
        self._last_eyebrow = eyebrow_key
        self._current_slide = oid
        return oid

    def start_slide(self, heading="", eyebrow="", topic_start=None, key=None):
        """자유 레이아웃 슬라이드 시작 — _make_slide_with_header 의 public 진입점.

        eyebrow: 오른쪽 위 8pt regular dim 메타 (선택). 같은 주제의 장들은 같은 문자열로.
        heading: 25pt bold 슬라이드 타이틀 (주제가 이어지는 장에서는 그리지 않음)
        topic_start: 주제 첫 장 여부.
            None = 직전 콘텐츠 장과 eyebrow가 다르면 첫 장(제목+eyebrow), 같으면 이어지는 장(eyebrow만)
                   (부분 교체 때는 덱에서 읽은 바로 앞 장과 비교)
            True·False = 강제
        key: 장 이름(영문·숫자·_) — 나중에 이 장만 교체할 때 부른다(SpigenBuilder replace·insert).

        반환: 슬라이드 OID. 이후 빌딩 블록(card/flow_step/compare_pair 등) 자유 호출.
        내용 시작 y는 self.content_top (제목 있는 장 100 / 이어지는 장 46).
        """
        return self._make_slide_with_header(heading=heading, eyebrow=eyebrow,
                                            topic_start=topic_start, key=key)

    def card(self, x, y, w, h, title="", body="", label="", primary=False,
             emphasis=None, footer_label="", footer_body=""):
        """카드 블록 — 카드 높이에 따라 자동 모드 선택.

        - h >= 80 + (label/title/body 3섹션): 시트 표준 좌표
            label_y=16, title_y=39, body_y=79
        - h < 80 또는 단일/이중 섹션: 카드 가득 채워 vertical-center 배치

        폰트:
          - label: 8pt bold
          - title: 10.5pt bold
          - body: 8pt regular

        강조 (emphasis):
          - None / "normal" : surface fill + border (일반)
          - "dim"           : accent_bg + accent border (약한 강조, 기존 primary=True)
          - "full"          : accent 풀 ORANGE 배경 + 검정 텍스트 (강한 강조)

        primary=True 는 emphasis="dim" 호환 유지.
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("card(): start_slide()를 먼저 호출하세요.")
        fg = self.c["fg"]
        # primary 호환
        if primary and emphasis is None:
            emphasis = "dim"
        if emphasis == "full":
            fill = self.c["accent"]
            border = self.c["accent"]
            border_w = 0.5
            # V6.3.3: 풀 오렌지 카드 안 텍스트 = 테마 바탕색
            #   dark → bg=#000000 (검정), light → bg=#FFFFFF (흰색)
            label_color = self.c["bg"]
            title_color = self.c["bg"]
            body_color = self.c["bg"]
        elif emphasis == "dim":
            fill = self.c["accent_bg"]
            border = self.c["accent"]
            border_w = 0.5
            label_color = self.c["accent"]
            title_color = fg
            body_color = self.c["dim"]
        else:
            fill = self.c["surface"]
            border = self.c["border"]
            border_w = 0.4
            label_color = self.c["accent"]  # V6.3: 카드 라벨(eyebrow) 항상 accent (full 제외)
            title_color = fg
            body_color = self.c["dim"]
        self._rect(sid, x, y, w, h, fill, border, border_w)
        pad_x = 18
        sections = [s for s in (label, title, body) if s]
        # 소형 경로: h < 80 → 우선순위 단일 섹션 (title > body > label)
        if h < 80:
            if title:
                to = _uid()
                self._shape(sid, to, x + pad_x, y, w - pad_x * 2, h)
                br = self._text_md(to, title)
                self._style(to, 10.5, bold=True, color=title_color)
                self._apply_bold_ranges(to, br)
            elif body:
                bo = _uid()
                self._shape(sid, bo, x + pad_x, y, w - pad_x * 2, h)
                br = self._text_md(bo, body)
                self._style(bo, 9, color=body_color)
                self._apply_bold_ranges(bo, br)
            elif label:
                lo = _uid()
                self._shape(sid, lo, x + pad_x, y, w - pad_x * 2, h)
                self._text(lo, str(label).upper())
                self._style(lo, 8, bold=True, color=label_color)
            return
        # 3섹션 미만 (h >= 80): 스택 배치 — 대형 고정 좌표 사용 안 함
        if len(sections) < 3:
            pad_v, gap = 16, 6
            if label and title and not body:
                lo = _uid()
                self._shape(sid, lo, x + pad_x, y + pad_v, w - pad_x * 2, 12)
                self._text(lo, str(label).upper())
                self._style(lo, 8, bold=True, color=label_color)
                to = _uid()
                ty = y + pad_v + 12 + gap
                self._shape(sid, to, x + pad_x, ty, w - pad_x * 2, max(16, h - (ty - y) - pad_v))
                br = self._text_md(to, title)
                self._style(to, 10.5, bold=True, color=title_color)
                self._apply_bold_ranges(to, br)
            elif title and body and not label:
                to = _uid()
                self._shape(sid, to, x + pad_x, y + pad_v, w - pad_x * 2, 20)
                br = self._text_md(to, title)
                self._style(to, 10.5, bold=True, color=title_color)
                self._apply_bold_ranges(to, br)
                bo = _uid()
                by = y + pad_v + 20 + gap
                self._shape(sid, bo, x + pad_x, by, w - pad_x * 2, max(16, h - (by - y) - pad_v))
                br = self._text_md(bo, body)
                self._style(bo, 9, color=body_color)
                self._apply_bold_ranges(bo, br)
            elif label and body and not title:
                lo = _uid()
                self._shape(sid, lo, x + pad_x, y + pad_v, w - pad_x * 2, 12)
                self._text(lo, str(label).upper())
                self._style(lo, 8, bold=True, color=label_color)
                bo = _uid()
                by = y + pad_v + 12 + gap
                self._shape(sid, bo, x + pad_x, by, w - pad_x * 2, max(16, h - (by - y) - pad_v))
                br = self._text_md(bo, body)
                self._style(bo, 9, color=body_color)
                self._apply_bold_ranges(bo, br)
            else:  # 1섹션 (h >= 80): 카드 전체 채움
                if title:
                    to = _uid()
                    self._shape(sid, to, x + pad_x, y, w - pad_x * 2, h)
                    br = self._text_md(to, title)
                    self._style(to, 10.5, bold=True, color=title_color)
                    self._apply_bold_ranges(to, br)
                elif body:
                    bo = _uid()
                    self._shape(sid, bo, x + pad_x, y, w - pad_x * 2, h)
                    br = self._text_md(bo, body)
                    self._style(bo, 9, color=body_color)
                    self._apply_bold_ranges(bo, br)
                elif label:
                    lo = _uid()
                    self._shape(sid, lo, x + pad_x, y, w - pad_x * 2, h)
                    self._text(lo, str(label).upper())
                    self._style(lo, 8, bold=True, color=label_color)
            return
        # 3섹션 대형 카드 (h >= 80, label+title+body 모두 있음): 시트 표준 고정 좌표
        # footer 사용 시 본문 영역 줄임
        has_footer = bool(footer_label or footer_body)
        footer_h = 56 if has_footer else 0
        if label:
            lo = _uid()
            self._shape(sid, lo, x + pad_x, y + 16, w - pad_x * 2, 12)
            self._text(lo, str(label).upper())
            self._style(lo, 8, bold=True, color=label_color)
        if title:
            to = _uid()
            self._shape(sid, to, x + pad_x, y + 39, w - pad_x * 2, 28)
            br = self._text_md(to, title)
            self._style(to, 10.5, bold=True, color=title_color)
            self._apply_bold_ranges(to, br)
        if body:
            bo = _uid()
            body_y = y + 79 if (label or title) else y + 16
            body_h = max(16, h - (body_y - y) - 14 - footer_h)
            self._shape(sid, bo, x + pad_x, body_y, w - pad_x * 2, body_h)
            br = self._text_md(bo, body)
            self._style(bo, 9, color=body_color)
            self._apply_bold_ranges(bo, br)
        # footer 섹션 (divider + label + body)
        if has_footer:
            footer_y = y + h - footer_h - 8
            # divider
            self._hline(sid, x + pad_x, footer_y, w - pad_x * 2,
                        weight=0.5, color=self.c["dim"])
            if footer_label:
                flo = _uid()
                self._shape(sid, flo, x + pad_x, footer_y + 6,
                            w - pad_x * 2, 12)
                self._text(flo, str(footer_label).upper())
                self._style(flo, 8, bold=True, color=label_color)
            if footer_body:
                fbo = _uid()
                self._shape(sid, fbo, x + pad_x, footer_y + 22,
                            w - pad_x * 2, 24)
                br = self._text_md(fbo, footer_body)
                self._style(fbo, 10, bold=True, color=title_color)
                self._apply_bold_ranges(fbo, br)

    def flow_step(self, x, y, w, h, num, name, desc="", primary=False):
        """플로우 단계 1개 — mk_flow_focus 시트 표준 좌표 사용.

        시트 측정값:
          - padding_x=16, num_y=14, name_y=36, desc_y=62
          - num=10B (오렌지), name=14B, desc=10 (dim)
          - 일반: surface + border, primary: accent_bg + accent border
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("flow_step(): start_slide()를 먼저 호출하세요.")
        if primary:
            fill = self.c["accent_bg"]
            border = self.c["accent"]
            border_w = 0.5
        else:
            fill = self.c["surface"]
            border = self.c["border"]
            border_w = 0.4
        self._rect(sid, x, y, w, h, fill, border, border_w)
        pad_x = 16
        no = _uid()
        self._shape(sid, no, x + pad_x, y + 14, w - pad_x * 2, 16)
        self._text(no, str(num))
        self._style(no, 10, bold=True, color=self.c["accent"])
        ne = _uid()
        self._shape(sid, ne, x + pad_x, y + 36, w - pad_x * 2, 22)
        self._text(ne, name)
        self._style(ne, 10.5, bold=True, color=self.c["fg"])
        if desc:
            de = _uid()
            self._shape(sid, de, x + pad_x, y + 62, w - pad_x * 2, max(16, h - 76))
            self._text(de, desc)
            self._style(de, 9, color=self.c["dim"])

    def compare_pair(self, y, item, before, after, h=44):
        """비교 행 1개 — mk_compare_rows 시트 비율(140:240:240) 사용.

        좌(item) | 중(before, surface) | 우(after, accent border).
        여러 번 호출하면 세로로 쌓임 (y 좌표를 각자 지정).
        h는 28pt 이상이어야 안전.
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("compare_pair(): start_slide()를 먼저 호출하세요.")
        h = max(28, h)
        x0, total_w = 40, 640
        item_w, before_w, after_w = 140, 240, 240
        gap = (total_w - item_w - before_w - after_w) // 2  # = 10
        v_pad = min(8, max(2, (h - 16) // 2))
        text_h = max(12, h - v_pad * 2)
        # 항목 (좌)
        io = _uid()
        self._shape(sid, io, x0, y + v_pad, item_w, text_h)
        self._text(io, item)
        self._style(io, 10.5, bold=True, color=self.c["fg"])
        # before (중) — surface fill, border weight 0.4
        bx = x0 + item_w + gap
        self._rect(sid, bx, y, before_w, h, self.c["surface"], self.c["border"], 0.4)
        bo = _uid()
        self._shape(sid, bo, bx + 12, y + v_pad, before_w - 24, text_h)
        self._text(bo, before)
        self._style(bo, 9, color=self.c["dim"])
        # after (우, accent_bg + 오렌지 border 0.5)
        ax = bx + before_w + gap
        self._rect(sid, ax, y, after_w, h, self.c["accent_bg"], self.c["accent"], 0.5)
        ao = _uid()
        self._shape(sid, ao, ax + 12, y + v_pad, after_w - 24, text_h)
        self._text(ao, after)
        self._style(ao, 9, color=self.c["fg"])

    def callout(self, text, sub=""):
        """단일 슬라이드 = 강조 메시지. 큰 글씨로 한 문장 + 부연 설명."""
        oid, idx = self._next()
        self._slide(oid, idx)
        self._bg(oid)
        # 좌측 오렌지 세로 바
        self._vline(oid, 60, 130, 145, weight=4)
        # 본문
        to = _uid()
        self._shape(oid, to, 90, 140, 590, 60)
        self._text(to, text)
        self._style(to, 22, bold=True, color=self.c["fg"])
        if sub:
            so = _uid()
            self._shape(oid, so, 90, 210, 590, 50)
            self._text(so, sub)
            self._style(so, 9, color=self.c["dim"])
        self._current_slide = oid
        return oid

    def section_divider(self, number, title, label="Section"):
        """챕터 구분 슬라이드 — 큰 오렌지 숫자 + 작은 라벨 + 큰 제목.

        의도: 발표를 큰 챕터(SECTION 01 / SECTION 02 등)로 나눌 때.
        일반 헤더 슬라이드(start_slide)와 시각 위계가 다름 — 큰 숫자 앵커로 휴지 구간 제공.

        좌표·사이즈 출처: 사용자 직접 수정 슬라이드 8 실측 카피 (V6.2 검증 완료).
            - "01" 박스: pos (50.90, 102.70) 시각 150x110 valign=TOP
                Proxima Nova 100pt bold accent
            - "Section" 라벨: pos (183.23, 163.23) 시각 200x16 valign=MIDDLE
                Proxima Nova 11.5pt dim
            - 제목: pos (183.23, 180.56) 시각 300x32 valign=MIDDLE
                Noto Sans 21pt fg

        주의 — Google Slides API 동작:
            createShape의 size는 항상 default 236.22로 강제되고, 코드 송신한
            size는 transform.scaleX/scaleY로 변환되어 적용됨.
            valign MIDDLE은 시각 박스 기준 가운데 정렬 (transform.x/y가 시각 박스 좌상단).

        Args:
            number: 챕터 번호. int 또는 string.
                - int: 자동 zero-padding (1 → "01")
                - string: 그대로 (예: "01", "Ⅰ")
            title: 큰 흰색 제목 (예: "바커 진행 방법")
            label: 숫자 옆 작은 dim 라벨 (default "Section")
        """
        oid, idx = self._next()
        self._slide(oid, idx)
        self._bg(oid)

        num_str = f"{number:02d}" if isinstance(number, int) else str(number)

        # 큰 오렌지 숫자 — Proxima Nova 100pt bold, valign TOP
        # 박스 사이즈 150x110 (텍스트 실측에 맞게 축소)
        n_oid = _uid()
        self._shape(oid, n_oid, 50.90, 102.70, 150, 110, valign="TOP")
        self._text(n_oid, num_str)
        self._style(n_oid, 100, bold=True, color=self.c["accent"], align="START",
                    font_family="Proxima Nova")

        # 작은 라벨 — Proxima Nova 11.5pt, valign MIDDLE
        # 사용자 직접 수정 좌표 카피 (transform.y는 시각 박스 좌상단)
        lbl_oid = _uid()
        self._shape(oid, lbl_oid, 183.23, 163.23, 200, 16, valign="MIDDLE")
        self._text(lbl_oid, label)
        self._style(lbl_oid, 11.5, color=self.c["dim"], font_family="Proxima Nova")

        # 큰 제목 — Noto Sans 21pt, valign MIDDLE
        # 사용자 직접 수정 좌표 카피
        ttl_oid = _uid()
        self._shape(oid, ttl_oid, 183.23, 180.56, 300, 32, valign="MIDDLE")
        self._text(ttl_oid, title)
        self._style(ttl_oid, 21, color=self.c["fg"], font_family="Noto Sans")

        self._current_slide = oid
        return oid

    def conclusion(self, metric, caption="", details=None, heading="", eyebrow="",
                   topic_start=None, key=None):
        """결론 슬라이드 — mk_conclusion_detail 시트 양식 직접 재현.

        좌측: 큰 메트릭(56pt ORANGE) + 캡션(9pt dim)
        우측: 디테일 카드 4개 (라벨 + 본문 + sub-라벨)

        대부분의 덱은 결론 페이지가 필요 없다 — 명시적으로 호출할 때만 사용.

        Args:
            metric:   큰 글씨 — '96.4%' 또는 'QR 1종' 같은 핵심 메시지
            caption:  메트릭 아래 작은 한두 줄 설명 (**굵게** 마크업 가능)
            details:  [{"label": "관리", "body": "...", "sub": "선택사항"}, ...] 최대 4개
            heading:  슬라이드 타이틀 (선택)
            eyebrow:  오른쪽 위 메타 (선택)
            topic_start: 주제 첫 장 여부 — None 자동(직전 장과 eyebrow 비교) / True·False 강제
        """
        self.start_slide(heading=heading, eyebrow=eyebrow, topic_start=topic_start, key=key)
        sid = self._current_slide

        # 좌측 큰 메트릭 (56pt ORANGE bold)
        mo = _uid()
        self._shape(sid, mo, 36, 130, 290, 80)
        br = self._text_md(mo, metric)
        self._style(mo, 56, bold=True, color=self.c["accent"])
        self._apply_bold_ranges(mo, br)

        # 좌측 캡션 (V5.6 페르소나 합의: 9pt → 11pt 가독성 개선)
        if caption:
            co = _uid()
            self._shape(sid, co, 42, 215, 290, 50)
            br = self._text_md(co, caption)
            self._style(co, 11, color=self.c["dim"])
            self._apply_bold_ranges(co, br)

        # 우측 디테일 카드 4개 (시트 좌표: card 314×44, gap 8)
        # 시트 양식 좌우 2단 — 좌측 라벨, 우측 본문
        # 본문 박스 valign=MIDDLE 자동 적용으로 카드 안 세로 가운데
        for i, d in enumerate((details or [])[:4]):
            cy = 110 + i * (44 + 8)
            self._rect(sid, 370, cy, 314, 44,
                       self.c["surface"], self.c["border"], 0.4)
            # 좌측 라벨 (작은 ORANGE)
            if d.get("label"):
                lo = _uid()
                self._shape(sid, lo, 382, cy + 6, 80, 32)
                self._text(lo, str(d["label"]))
                self._style(lo, 8, bold=True, color=self.c["accent"])
            # 좌측 sub (라벨 아래 작은 dim) — 사용 시 라벨 위치 위로
            if d.get("sub"):
                so = _uid()
                self._shape(sid, so, 382, cy + 24, 80, 14)
                self._text(so, str(d["sub"]))
                self._style(so, 7, color=self.c["dim"])
            # 우측 본문 (메인 메시지) — 박스 h=32 카드 안 세로 가운데
            if d.get("body"):
                bo = _uid()
                self._shape(sid, bo, 470, cy + 6, 210, 32)
                br = self._text_md(bo, d["body"])
                self._style(bo, 9, color=self.c["fg"])
                self._apply_bold_ranges(bo, br)
        return sid

    def text(self, x, y, w, h, content, size=10.5, bold=False, color=None, align="START"):
        """자유 위치 텍스트박스 한 개. **굵게** 마크업 자동 인식.

        용도: 큰 헤더, 라벨, 자유 본문 등 카드/플로우 외 자유 배치 텍스트.
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("text(): start_slide()를 먼저 호출하세요.")
        if color is None:
            color = self.c["fg"]
        oid = _uid()
        self._shape(sid, oid, x, y, w, h)
        br = self._text_md(oid, content)
        self._style(oid, size, bold=bold, color=color, align=align)
        self._apply_bold_ranges(oid, br)
        return oid

    def divider(self, x, y, w, orange=True):
        """수평 구분선. orange=True면 오렌지 헤더선 2pt, False면 dim 0.75pt (시트 표준)."""
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("divider(): start_slide()를 먼저 호출하세요.")
        if orange:
            self._hline(sid, x, y, w, weight=2, color=self.c["accent"])
        else:
            self._hline(sid, x, y, w, weight=0.75, color=self.c["dim"])

    # ── V3 리치 블록 — 수치·차트·일정·상태·이미지 ──────────────────
    # HTML 대시보드 수준의 표현을 native(편집 가능한) Slides 요소로 재현.
    # tone: "accent" | "good" | "warn" | "bad" | "neutral"

    _TONES = {
        "accent":  ("accent", "accent_bg"),
        "good":    ("good", "good_bg"),
        "warn":    ("warn", "warn_bg"),
        "bad":     ("bad", "bad_bg"),
        "neutral": ("dim", "surface_hi"),
    }

    def _tone(self, tone):
        """tone 이름 → (전경색, 틴트 배경색)."""
        fg_key, bg_key = self._TONES.get(tone or "accent", self._TONES["accent"])
        return self.c[fg_key], self.c[bg_key]

    def _num_font(self, value):
        """숫자/영문 전용 값은 Proxima Nova, 한글 포함이면 Noto Sans KR."""
        import re
        return "Noto Sans KR" if re.search(r"[가-힣]", str(value)) else "Proxima Nova"

    def _ellipse(self, page_oid, x, y, w, h, fill, border=None, weight=0.5):
        """원형 도형 (타임라인 dot 등)."""
        oid = _uid()
        self.reqs.append({
            "createShape": {
                "objectId": oid,
                "shapeType": "ELLIPSE",
                "elementProperties": {
                    "pageObjectId": page_oid,
                    "size": _size(w, h),
                    "transform": _transform(x, y),
                },
            }
        })
        self.reqs.append({
            "updateShapeProperties": {
                "objectId": oid,
                "shapeProperties": {
                    "shapeBackgroundFill": {"solidFill": {"color": _rgb(fill)}},
                    "outline": {
                        "outlineFill": {"solidFill": {"color": _rgb(border or fill)}},
                        "weight": _pt(weight),
                    },
                },
                "fields": "shapeBackgroundFill,outline",
            }
        })
        return oid

    def stat(self, x, y, w, value, label="", delta="", tone=None,
             delta_tone="good", h=80):
        """큰 숫자 메트릭 블록 — HTML 대시보드의 stat 카드 스타일.

        구성 (위→아래): label(8pt dim 대문자) → value(36pt bold) → delta(9pt 시맨틱).

        Args:
            value:      핵심 수치 ('96.4%', '12건', 'QR 1종')
            label:      수치 위 설명 라벨 (예: 'H1 달성률')
            delta:      수치 아래 변화/부연 (예: '+4.2%p', '전월 대비 증가')
            tone:       value 색. None=기본 텍스트색(권장), 'accent'는 핵심 1개만
            delta_tone: delta 색 — 'good'(증가/정상) / 'bad'(감소/위험) / 'warn'(대기)
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("stat(): start_slide()를 먼저 호출하세요.")
        value_color = self.c["fg"] if tone is None else self._tone(tone)[0]
        vy = y
        if label:
            lo = _uid()
            self._shape(sid, lo, x, y, w, 12)
            self._text(lo, str(label).upper())
            self._style(lo, 8, bold=True, color=self.c["dim"],
                        font_family="Proxima Nova")
            vy = y + 16
        vo = _uid()
        self._shape(sid, vo, x, vy, w, 44)
        br = self._text_md(vo, str(value))
        self._style(vo, 36, bold=True, color=value_color,
                    font_family=self._num_font(value))
        self._apply_bold_ranges(vo, br)
        if delta:
            do = _uid()
            self._shape(sid, do, x, vy + 46, w, 14)
            self._text(do, str(delta))
            self._style(do, 9, bold=True, color=self._tone(delta_tone)[0])

    def stat_row(self, y, stats, x=48, w=624, h=80, dividers=True):
        """메트릭 N개 가로 배치 + 구분선 — 핵심 수치 슬라이드의 표준.

        stats: [{"value": "96.4%", "label": "달성률", "delta": "+4.2%p",
                 "tone": None, "delta_tone": "good"}, ...]  (2~4개 권장)
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("stat_row(): start_slide()를 먼저 호출하세요.")
        n = max(len(stats), 1)
        gap = 24
        col_w = (w - gap * (n - 1)) / n
        for i, s in enumerate(stats):
            cx = x + i * (col_w + gap)
            self.stat(cx, y, col_w, s.get("value", ""), s.get("label", ""),
                      s.get("delta", ""), s.get("tone"),
                      s.get("delta_tone", "good"), h=h)
            if dividers and i > 0:
                self._vline(sid, cx - gap / 2, y + 6, h - 12,
                            weight=0.5, color=self.c["border"])

    def bars(self, x, y, w, data, max_value=None, bar_h=16, gap=10,
             label_w=120, value_w=56):
        """가로 바 차트 — 항목별 수치 크기 비교. native rect라 편집 가능.

        data: [{"label": "기존", "value": 42, "display": "42건",
                "primary": False}, ...]
        primary=True 막대 1개만 accent, 나머지는 중립 회색 (오렌지 규율 자동 준수).
        display 생략 시 value 그대로 표기.
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("bars(): start_slide()를 먼저 호출하세요.")
        vals = [float(d.get("value", 0)) for d in data]
        mv = float(max_value) if max_value else (max(vals) if vals else 1.0)
        mv = mv or 1.0
        track_x = x + label_w + 10
        track_w = w - label_w - 10 - value_w - 8
        for i, d in enumerate(data):
            ry = y + i * (bar_h + gap)
            lo = _uid()
            self._shape(sid, lo, x, ry, label_w, bar_h)
            self._text(lo, str(d.get("label", "")))
            self._style(lo, 9, color=self.c["fg"])
            self._rect(sid, track_x, ry, track_w, bar_h,
                       self.c["surface_hi"], self.c["border"], 0.4)
            ratio = max(0.0, min(1.0, float(d.get("value", 0)) / mv))
            fill_w = track_w * ratio
            if d.get("primary"):
                fill_color = self._tone(d.get("tone", "accent"))[0]
            elif d.get("tone"):
                fill_color = self._tone(d["tone"])[0]
            else:
                fill_color = self.c["border_hi"]
            if fill_w >= 1:
                self._rect(sid, track_x, ry, fill_w, bar_h,
                           fill_color, fill_color, 0)
            vo = _uid()
            self._shape(sid, vo, track_x + track_w + 8, ry, value_w, bar_h)
            self._text(vo, str(d.get("display", d.get("value", ""))))
            self._style(vo, 9, bold=True, color=self.c["fg"], align="END",
                        font_family=self._num_font(d.get("display", d.get("value", ""))))

    def progress(self, x, y, w, pct, label="", tone="accent", bar_h=8):
        """진행률 바 1개 — 라벨 + % + 트랙/필. 달성률·진척도 표기 전용.

        pct: 0~100 숫자. 표기는 자동으로 '{pct}%'.
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("progress(): start_slide()를 먼저 호출하세요.")
        tone_fg, _ = self._tone(tone)
        if label:
            lo = _uid()
            self._shape(sid, lo, x, y, w - 64, 12)
            self._text(lo, str(label))
            self._style(lo, 9, color=self.c["dim"])
        po = _uid()
        self._shape(sid, po, x + w - 60, y, 60, 12)
        pct_num = float(pct)
        pct_text = f"{pct_num:g}%"
        self._text(po, pct_text)
        self._style(po, 9, bold=True, color=tone_fg, align="END",
                    font_family="Proxima Nova")
        by = y + 16
        self._rect(sid, x, by, w, bar_h,
                   self.c["surface_hi"], self.c["border"], 0.4)
        fill_w = w * max(0.0, min(1.0, pct_num / 100.0))
        if fill_w >= 1:
            self._rect(sid, x, by, fill_w, bar_h, tone_fg, tone_fg, 0)

    def timeline(self, y, milestones, x=48, w=624):
        """가로 타임라인 — 일정/마일스톤. 상태별 시맨틱 컬러 자동.

        milestones: [{"label": "디자인 확정", "date": "06.15",
                      "state": "done" | "current" | "next"}, ...]  (3~6개 권장)
        done=green, current=orange(강조 1개), next=중립.
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("timeline(): start_slide()를 먼저 호출하세요.")
        n = max(len(milestones), 1)
        line_y = y + 30
        self._hline(sid, x + 12, line_y, w - 24, weight=1,
                    color=self.c["border_hi"])
        seg = w / n
        state_color = {
            "done": self.c["good"],
            "current": self.c["accent"],
            "next": self.c["border_hi"],
        }
        for i, m in enumerate(milestones):
            cx = x + seg * i + seg / 2
            state = m.get("state", "next")
            color = state_color.get(state, self.c["border_hi"])
            d = 10 if state == "current" else 8
            self._ellipse(sid, cx - d / 2, line_y - d / 2, d, d,
                          color, self.c["bg"], 1)
            if m.get("date"):
                do = _uid()
                self._shape(sid, do, cx - seg / 2, y, seg, 12)
                self._text(do, str(m["date"]))
                self._style(do, 8, color=self.c["dim"], align="CENTER",
                            font_family="Proxima Nova")
            lo = _uid()
            self._shape(sid, lo, cx - seg / 2, line_y + 12, seg, 16)
            self._text(lo, str(m.get("label", "")))
            is_current = state == "current"
            self._style(lo, 9.5, bold=is_current,
                        color=self.c["fg"] if state in ("done", "current") else self.c["dim"],
                        align="CENTER")
            if m.get("desc"):
                so = _uid()
                self._shape(sid, so, cx - seg / 2, line_y + 30, seg, 24)
                self._text(so, str(m["desc"]))
                self._style(so, 8, color=self.c["dim"], align="CENTER")

    def badge(self, x, y, text, tone="neutral", w=None, h=16):
        """상태 배지 — 시맨틱 틴트 배경 + 컬러 텍스트.

        용도: DONE/진행중/HOLD/RISK 같은 짧은 상태 라벨.
        tone: 'good'(완료/정상) / 'warn'(대기/보정) / 'bad'(위험/중단) /
              'accent'(핵심) / 'neutral'(기본)
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("badge(): start_slide()를 먼저 호출하세요.")
        tone_fg, tone_bg = self._tone(tone)
        text = str(text)
        if w is None:
            est = sum(9.0 if ord(ch) > 0x2E80 else 5.0 for ch in text)
            w = max(36, est + 18)
        oid = _uid()
        self.reqs.append({
            "createShape": {
                "objectId": oid,
                "shapeType": "ROUND_RECTANGLE",
                "elementProperties": {
                    "pageObjectId": sid,
                    "size": _size(w, h),
                    "transform": _transform(x, y),
                },
            }
        })
        self.reqs.append({
            "updateShapeProperties": {
                "objectId": oid,
                "shapeProperties": {
                    "shapeBackgroundFill": {"solidFill": {"color": _rgb(tone_bg)}},
                    "outline": {
                        "outlineFill": {"solidFill": {"color": _rgb(tone_fg)}},
                        "weight": _pt(0.5),
                    },
                    "contentAlignment": "MIDDLE",
                },
                "fields": "shapeBackgroundFill,outline,contentAlignment",
            }
        })
        self._text(oid, text)
        self._style(oid, 7.5, bold=True, color=tone_fg, align="CENTER")
        return w

    # ── 로컬 파일 업로드 (덱 옆 "<덱 제목> — 촬영 파일" 폴더) ─────────
    # 업로드 기록은 임시 폴더의 spigen_uploads_<덱 id>.json — 같은 파일(경로·크기·수정 시각)은
    # 재빌드 때 다시 올리지 않는다. 링크 공개·권한 변경은 하지 않는다(올린 파일은 비공개 그대로).

    def _load_upload_cache(self):
        try:
            with open(_upload_cache_path(self.pid), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_upload_cache(self, cache):
        with open(_upload_cache_path(self.pid), "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)

    def _deck_meta(self, cache):
        """덱 제목·부모 폴더 id (한 번 읽어 업로드 기록에 둔다)."""
        meta = cache.get("__meta__")
        if not meta:
            m = _gwscli(["drive", "get_file_metadata", "--fileId", self.pid, "--excludeContentSnippets"])
            meta = cache["__meta__"] = {"title": m.get("title") or "덱", "parent": m.get("parentId") or ""}
        return meta

    def _media_folder(self, cache):
        """덱 옆 "<덱 제목> — 촬영 파일" 폴더 id (없으면 만든다)."""
        folder = cache.get("__folder__")
        if not folder:
            meta = self._deck_meta(cache)
            args = ["drive", "create_file", "--title", f"{meta['title']} — 촬영 파일",
                    "--contentMimeType", _FOLDER_MIME]
            if meta["parent"]:
                args += ["--parentId", meta["parent"]]
            folder = cache["__folder__"] = _gwscli(args)["id"]
            self._save_upload_cache(cache)
        return folder

    def _upload_local(self, path):
        """로컬 파일(영상 등)을 촬영 파일 폴더에 원본 형식 그대로 올리고 파일 id 반환."""
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.exists(path):
            raise FileNotFoundError(f"넣을 파일이 없습니다: {path}")
        st = os.stat(path)
        key = f"{path}|{st.st_size}|{int(st.st_mtime)}"
        cache = self._load_upload_cache()
        if key in cache:
            return cache[key]
        mime = _MIME_BY_EXT.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
        fid = _gwscli(["drive", "create_file", "--title", os.path.basename(path), "--filePath", path,
                       "--contentMimeType", mime, "--disableConversionToGoogleType",
                       "--parentId", self._media_folder(cache)])["id"]
        cache[key] = fid
        self._save_upload_cache(cache)
        return fid

    # ── 로컬 이미지: PPTX 변환 경로 (링크 공개 없음) ──────────────────
    # image(path=)는 자리표시 URL로 createImage를 쌓아 두고, flush 때
    #   ① 아직 안 올린 이미지를 순번 키로 PPTX 1개에 담아 촬영 파일 폴더에 변환 업로드
    #      ("<덱 제목> — 이미지 원본", 비공개로 남김 — 지우기는 사람 확인이 필요해 자동으로 하지 않는다)
    #   ② 변환 덱을 읽어 키별 contentUrl을 받고(하나라도 없으면 중단)
    #   ③ 읽은 직후 자리표시를 contentUrl로 바꿔 보낸다(URL은 8~13분 뒤 만료).

    def _local_video_ref(self, path):
        """로컬 영상 → createVideo에 넣을 자리표시 id. 올리기는 flush 때(dry-run·보내지 않는 장은 올리지 않음)."""
        path = os.path.abspath(os.path.expanduser(path or ""))
        if not os.path.isfile(path):
            raise FileNotFoundError(f"넣을 파일이 없습니다: {path}")
        for ph, p in self._local_vids.items():
            if p == path:
                return ph
        ph = f"{_LOCAL_VID_PREFIX}{len(self._local_vids) + 1}"
        self._local_vids[ph] = path
        return ph

    def _local_image_ref(self, path):
        """로컬 이미지 → createImage에 넣을 자리표시 URL."""
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.exists(path):
            raise FileNotFoundError(f"넣을 이미지가 없습니다: {path}")
        if not _image_kind(path):
            raise ValueError(f"image(path=): PNG·JPEG만 넣을 수 있습니다 — {path}")
        for ph, p in self._local_imgs.items():
            if p == path:
                return ph
        ph = f"{_LOCAL_IMG_PREFIX}{len(self._local_imgs) + 1}"
        self._local_imgs[ph] = path
        return ph

    def _upload_image_deck(self, paths, cache):
        """paths를 PPTX 1개로 묶어 변환 업로드 → 업로드 기록에 경로별 (변환 덱 id, 순번 키) 저장."""
        items = [(f"spigen-img-{i}", p) for i, p in enumerate(paths, 1)]
        folder = self._media_folder(cache)
        title = f"{self._deck_meta(cache)['title']} — 이미지 원본"
        with tempfile.TemporaryDirectory(prefix="spigen_img_") as tmp:
            pptx = os.path.join(tmp, "images.pptx")
            _build_image_pptx(pptx, items)
            # --disableConversionToGoogleType을 주지 않는다 → Slides로 변환돼 이미지가 구글 저장소에 올라간다
            deck = _gwscli(["drive", "create_file", "--title", title, "--filePath", pptx,
                            "--contentMimeType", _PPTX_MIME, "--parentId", folder])["id"]
        for key, p in items:
            cache[_image_cache_key(p)] = {"deck": deck, "key": key}
        self._save_upload_cache(cache)
        print(f"[이미지] {len(items)}장을 변환 덱에 올림 (비공개): https://docs.google.com/presentation/d/{deck}/edit")

    def _read_image_urls(self, paths, cache):
        """업로드 기록의 변환 덱을 읽어 ({경로: contentUrl}, [못 받은 경로]) 반환."""
        urls, missing, read = {}, [], {}
        for p in paths:
            ent = cache[_image_cache_key(p)]
            if ent["deck"] not in read:
                try:
                    data = _gwscli(["slides", "read_presentation", "--presentationId", ent["deck"],
                                    "--fields", "slides.pageElements(description,image.contentUrl)"], read=True)
                except GwscliSetupError:
                    raise
                except RuntimeError as e:
                    print(f"[이미지] 변환 덱을 읽지 못함 ({ent['deck']}): {str(e)[:200]}")
                    data = {}
                read[ent["deck"]] = {
                    el.get("description"): (el.get("image") or {}).get("contentUrl")
                    for s in data.get("slides", []) for el in s.get("pageElements", [])}
            url = read[ent["deck"]].get(ent["key"])
            if url:
                urls[p] = url
            else:
                missing.append(p)
        return urls, missing

    def _image_urls(self, paths):
        """로컬 이미지 경로 → 지금 쓸 수 있는 contentUrl. 하나라도 못 받으면 RuntimeError."""
        cache = self._load_upload_cache()
        new = [p for p in paths if _image_cache_key(p) not in cache]
        if new:
            self._upload_image_deck(new, cache)
        urls, missing = self._read_image_urls(paths, cache)
        stale = [p for p in missing if p not in new]
        if stale:
            # 예전 빌드의 변환 덱이 지워졌거나 열 수 없음 → 그 이미지만 새로 올려 한 번 더 받는다
            for p in stale:
                cache.pop(_image_cache_key(p), None)
            self._upload_image_deck(stale, cache)
            more, still = self._read_image_urls(stale, cache)
            urls.update(more)
            missing = [p for p in missing if p not in stale] + still
        if missing:
            raise RuntimeError("변환 덱에 이미지 주소(contentUrl)가 없습니다 — "
                               + ", ".join(os.path.basename(p) for p in missing))
        return urls

    def image(self, url=None, x=48, y=None, w=None, h=None, path=None):
        """이미지 삽입. url(공개 주소) 또는 path(로컬 PNG·JPEG, 촬영한 스크린샷) 중 하나.

        path: flush 때 이미지들을 PPTX 1개로 묶어 촬영 파일 폴더에 변환 업로드하고,
              변환 덱의 이미지 주소(contentUrl)로 넣는다 — 링크 공개 없음.
        w만 주고 h를 비우면 원본 비율로 h를 계산한다(path일 때).
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("image(): start_slide()를 먼저 호출하세요.")
        if y is None:
            y = self.content_top
        if path:
            if w is None or h is None:
                size = _image_size(path)
                if not size:
                    raise ValueError("image(): 크기를 알 수 없는 파일 — w, h를 모두 주세요.")
                if w is None and h is None:
                    w = 624
                if h is None:
                    h = round(w * size[1] / size[0], 1)
                else:
                    w = round(h * size[0] / size[1], 1)
            url = self._local_image_ref(path)
        if not url or w is None or h is None:
            raise ValueError("image(): url 또는 path, 그리고 w·h가 필요합니다.")
        self.reqs.append({
            "createImage": {
                "objectId": _uid(),
                "url": url,
                "elementProperties": {
                    "pageObjectId": sid,
                    "size": _size(w, h),
                    "transform": _transform(x, y),
                },
            }
        })

    def full_image(self, url=None, heading="", eyebrow="", caption="", topic_start=None, path=None, key=None):
        """이미지 중심 슬라이드 — 헤더(선택) + 콘텐츠 영역 가득 이미지.

        heading 없으면 풀블리드(720×405), 있으면 콘텐츠 영역(y=100~373)에 배치.
        caption: 이미지 아래 작은 출처/설명 (헤더 있는 경우만).
        topic_start: 주제 첫 장 여부 — None 자동(직전 장과 eyebrow 비교) / True·False 강제 (헤더 있는 경우만).
        key: 장 이름 — start_slide와 같음.
        """
        if heading or eyebrow:
            self.start_slide(heading=heading, eyebrow=eyebrow, topic_start=topic_start, key=key)
            img_h = 273 - (14 if caption else 0)
            self.image(url, 48, 100, 624, img_h, path=path)
            if caption:
                co = _uid()
                self._shape(self._current_slide, co, 48, 100 + img_h + 2, 624, 12)
                self._text(co, caption)
                self._style(co, 7.5, color=self.c["dim"])
        else:
            oid, idx = self._next(key)
            self._slide(oid, idx)
            self._bg(oid)
            self._current_slide = oid
            if path:
                url = self._local_image_ref(path)
            self.reqs.append({
                "createImage": {
                    "objectId": _uid(),
                    "url": url,
                    "elementProperties": {
                        "pageObjectId": oid,
                        "size": _size(720, 405),
                        "transform": _transform(0, 0),
                    },
                }
            })
        return self._current_slide

    def video(self, path=None, x=48, y=None, w=None, h=None, drive_id=None, autoplay=False):
        """영상 삽입 — path(로컬 mp4·webm, 촬영한 영상)를 덱 옆 촬영 파일 폴더에 올리거나 drive_id를 바로 쓴다.

        링크 공개가 필요 없다(Drive 파일 id로 넣으면 장표를 볼 수 있는 사람은 재생 가능).
        썸네일 API·PDF에서는 빨간 X로 보이는 것이 정상 — 재생은 Slides 화면에서 된다.
        w·h: 촬영 결과(result.json)의 width·height 비율로 맞춘다. 하나만 주면 16:9로 계산.
        autoplay=True: 발표 모드에서 장표가 열리면 소리 없이 자동 재생.
        """
        sid = getattr(self, "_current_slide", None)
        if sid is None:
            raise RuntimeError("video(): start_slide()를 먼저 호출하세요.")
        if y is None:
            y = self.content_top
        if w is None and h is None:
            w = 624
        if h is None:
            h = round(w * 9 / 16, 1)
        if w is None:
            w = round(h * 16 / 9, 1)
        fid = drive_id or self._local_video_ref(path)   # 로컬 영상은 flush 때 올린다
        vid = _uid()
        self.reqs.append({
            "createVideo": {
                "objectId": vid,
                "source": "DRIVE",
                "id": fid,
                "elementProperties": {
                    "pageObjectId": sid,
                    "size": _size(w, h),
                    "transform": _transform(x, y),
                },
            }
        })
        if autoplay:
            self.reqs.append({"updateVideoProperties": {
                "objectId": vid,
                "videoProperties": {"autoPlay": True, "mute": True},
                "fields": "autoPlay,mute"}})
        return vid

    # ── API 플러시 ────────────────────────────────────────────────

    def _validate(self):
        """V5.9 자동 검사 — flush 직전 reqs를 스캔해 룰 위반 검출.

        검사 항목:
          1. 콘텐츠 영역 초과 (y + h > 373, 캔버스 밖 또는 아래 32pt 여백 침범)
          2. 캔버스 우측 초과 (x + w > 720)
          3. 음수 좌표
          4. 좁은 라벨 글상자 세로 줄바꿈 위험 (좌우 기본 안쪽 여백 14.4pt 고려)

        경고만 출력 (raise 안 함) — 빌드는 진행, 사용자가 결과로 판단.
        """
        warnings = []
        tb_dims = {}
        tb_text = {}
        tb_size = {}
        for r in self.reqs:
            create = (r.get("createShape") or r.get("createLine")
                      or r.get("createImage") or r.get("createVideo"))
            if create:
                ep = create.get("elementProperties", {})
                tx = ep.get("transform", {})
                sz = ep.get("size", {})
                x = tx.get("translateX", 0) / 12700
                y = tx.get("translateY", 0) / 12700
                w = sz.get("width", {}).get("magnitude", 0) / 12700
                h = sz.get("height", {}).get("magnitude", 0) / 12700
                oid_full = create.get("objectId", "?")
                oid = oid_full[:12]
                if r.get("createShape", {}).get("shapeType") == "TEXT_BOX":
                    tb_dims[oid_full] = (w, h)
                if x < 0 or y < 0:
                    warnings.append(f"shape {oid}: 음수 좌표 (x={x:.0f}, y={y:.0f})")
                if x + w > 720:
                    warnings.append(f"shape {oid}: 캔버스 우측 초과 (x+w={x+w:.0f} > 720)")
                if y + h > 405:
                    warnings.append(f"shape {oid}: 캔버스 하단 초과 (y+h={y+h:.0f} > 405)")
                elif y + h > 373 + 0.5 and y < 373:  # 0.5 부동소수점 여유
                    warnings.append(
                        f"shape {oid}: 콘텐츠 영역 침범 (y+h={y+h:.0f} > 373, 아래 32pt 여백 위반)"
                    )
                continue
            ins = r.get("insertText")
            if ins and ins.get("objectId") in tb_dims:
                tb_text[ins["objectId"]] = ins.get("text", "")
                continue
            uts = r.get("updateTextStyle")
            if uts and uts.get("objectId") in tb_dims:
                fs = ((uts.get("style") or {}).get("fontSize") or {}).get("magnitude")
                if fs and uts.get("objectId") not in tb_size:
                    tb_size[uts["objectId"]] = fs

        inset_x = HDR_TEXT_INSET * 2
        for oid_full, (w, h) in tb_dims.items():
            txt = tb_text.get(oid_full, "").strip()
            size = tb_size.get(oid_full)
            if not txt or not size or "\n" in txt or not (2 <= len(txt) <= 6):
                continue
            if h >= size * 2.4:
                continue
            need_w = sum(size * (0.95 if ord(c) > 127 else 0.58) for c in txt)
            if w - inset_x < need_w:
                warnings.append(
                    f"shape {oid_full[:12]}: 좁은 라벨 세로 줄바꿈 위험 ({txt!r}, "
                    f"w={w:.0f}pt → 안쪽 {max(0.0, w - inset_x):.1f}pt < 필요 ~{need_w:.1f}pt, "
                    f"최소 w>={int(need_w + inset_x + 2)}pt)"
                )
        if warnings:
            print(f"[V5.9 검사] 경고 {len(warnings)}개:")
            for w in warnings[:8]:
                print(f"  ⚠ {w}")
            if len(warnings) > 8:
                print(f"  ... +{len(warnings) - 8}개")
        return len(warnings)

    def flush(self, dry_run=False):
        """쌓인 요청을 보낸다. dry_run=True면 좌표 검사·보낼 내용만 출력하고 아무것도 보내거나 올리지 않는다.
        부분 교체(replace·insert)면 덱과 코드가 맞는지 확인한 뒤 새 장 → 옛 장 지우기 순으로 보내고,
        보낸 뒤 장 순서가 예상과 같은지 다시 읽어 확인한다."""
        if self._patch is not None:
            return self._flush_patch(dry_run)
        n_warn = self._validate()
        if dry_run:
            print(f"[dry-run] 요청 {len(self.reqs)}개, 좌표 경고 {n_warn}개 — 보내지 않음")
            return True
        return self._send_reqs()

    def _send_reqs(self):
        """쌓인 요청을 묶음(개수·길이 기준)으로 보낸다.
        로컬 영상은 먼저 촬영 파일 폴더에 올리고, 로컬 이미지는 변환 덱에서 주소를 받아
        읽은 직후 자리표시를 채워 보낸다."""
        reqs, self.reqs = self.reqs, []

        def is_local(r):
            return str((r.get("createImage") or {}).get("url", "")).startswith(_LOCAL_IMG_PREFIX)

        def is_local_vid(r):
            return str((r.get("createVideo") or {}).get("id", "")).startswith(_LOCAL_VID_PREFIX)

        vid_ids = {}
        for ph in sorted({r["createVideo"]["id"] for r in reqs if is_local_vid(r)}):
            try:
                vid_ids[ph] = self._upload_local(self._local_vids[ph])
            except GwscliSetupError:
                raise
            except (RuntimeError, OSError) as e:
                print(f"[오류] 로컬 영상을 올리지 못해 이번 flush는 아무것도 보내지 않았습니다(덱은 그대로): {e}")
                return False

        paths = sorted({self._local_imgs[r["createImage"]["url"]] for r in reqs if is_local(r)})
        urls, read_at = {}, None
        if paths:
            try:
                urls, read_at = self._image_urls(paths), time.monotonic()
            except GwscliSetupError:
                raise
            except (RuntimeError, OSError, ValueError) as e:
                print(f"[오류] 로컬 이미지 주소를 받지 못해 이번 flush는 아무것도 보내지 않았습니다(덱은 그대로): {e}")
                return False

        def fill(r):
            if is_local_vid(r):
                cv = r["createVideo"]
                return {"createVideo": {**cv, "id": vid_ids[cv["id"]]}}
            if not is_local(r):
                return r
            ci = r["createImage"]
            return {"createImage": {**ci, "url": urls[self._local_imgs[ci["url"]]]}}

        def encode(x):
            return json.dumps(x, ensure_ascii=False)

        ok = True
        chunks = _chunk_reqs(reqs, lambda r: encode(fill(r)))
        for n, chunk in enumerate(chunks, 1):
            has_img = any(is_local(r) for r in chunk)
            for attempt in (1, 2):
                try:
                    if has_img and (read_at is None or time.monotonic() - read_at > _IMG_URL_MAX_AGE):
                        urls, read_at = self._image_urls(paths), time.monotonic()
                    _gwscli(["slides", "update_presentation", "--presentationId", self.pid,
                             "--requests", encode([fill(r) for r in chunk])])
                    break
                except GwscliSetupError:
                    raise
                except RuntimeError as e:
                    if has_img and attempt == 1:
                        # 이미지 주소 만료 등 — 묶음은 통째로 거부되므로 주소를 다시 읽어 한 번 더 보낸다
                        print(f"[재시도] 묶음 {n}/{len(chunks)}: 이미지 주소를 다시 읽어 한 번 더 보냅니다 — {str(e)[:200]}")
                        read_at = None
                        continue
                    print(f"[오류] 묶음 {n}/{len(chunks)}: {str(e)[:400]}")
                    ok = False
                    break
        return ok
