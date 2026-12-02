# Spigen Slides

Google Slides 자동 생성을 위한 Claude Code 스킬 (Spigen 디자인 시스템 적용).

현재 버전: **v2.4** — 구글 공식 CLI(gwscli) 전환 / 앱스크립트 촬영 / 실물 촬영 / 기획 강화 / 디자인 자유 / 출력만 고정

> Spigen Korea 패키지디자인팀 운영 저장소. 코드는 공개되어 있으나, 템플릿 복사와 슬라이드 생성은 사내 Google Workspace 계정 권한이 있어야 동작한다.

## 구성

- **spigen-slides** — 메인 제작 스킬 (Google Slides 자동 빌드)
- **spigen-slides-review** — 검수 스킬 (페르소나 검수, 자동 검증 — 사용자가 명시적으로 요청할 때만 실행)
- **craft-design-rules.md** — 범용 디자인 craft 규칙 (Anti-AI-Slop / 자간 / 색상 규율 / 80/20 소울 원칙) — 다른 디자인 스킬에서도 참조 가능

## 설치

1. 두 스킬 디렉토리를 Claude Code skills 경로에 복사
   ```bash
   cp -r spigen-slides ~/.claude/skills/
   cp -r spigen-slides-review ~/.claude/skills/
   ```

2. 범용 craft 규칙도 같은 위치에 복사
   ```bash
   cp craft-design-rules.md ~/.claude/skills/
   ```

3. 의존성: 구글 공식 Workspace CLI `gwscli` (처음 쓰는 PC는 스킬 첫 실행 때 AI가 설치·로그인을 안내 — `spigen-slides/SKILL.md` Step 0)
   - 실물 촬영(선택): Node 18 이상 + Google Chrome 또는 Microsoft Edge

4. Google Slides 템플릿 복사 권한 + 본인 템플릿 사용 시 `custom_template_id` 인자 전달

## 사용

Claude Code에서 PPT 생성 요청 시 자동 발동:

> "패키지 자동화 PPT 만들어줘"

테마는 사용자가 명시한다 (Q4):

> "다크모드로 만들어줘" / "라이트모드로 만들어줘"

생략 시 기본은 dark.

직접 빌더 호출:

```python
from spigen_build import SpigenBuilder

b = SpigenBuilder("발표 제목", theme="dark")
b.cover(title="제목\n부제")  # date 생략 → 오늘 날짜 yyyy.mm.dd 자동
b.start_slide(heading="개요", eyebrow="OVERVIEW")
b.card(x=48, y=110, w=300, h=200, label="01", title="첫 카드", body="본문")
b.section_divider(1, "방법론")
b.numbered_steps(heading="실행 방법", items=["단계 1", "단계 2"])
b.flush()
```

## 핵심 헬퍼

| 의도 | 헬퍼 | 시각 |
|---|---|---|
| 표지 | `cover()` | 템플릿 표지 텍스트 교체 (date 자동 yyyy.mm.dd) |
| 자유 헤더 | `start_slide()` | 주제 첫 장은 오렌지 막대 + 22pt 제목, 이어지는 장(같은 eyebrow 또는 `topic_start=False`)은 아이브로우만. 내용 시작 y는 `b.content_top` |
| 카드 | `card()` | label(accent 오렌지) + title + body(9pt) |
| 단계 흐름 | `flow_step()` | 번호 박스 + 단계 설명 |
| 비교 행 | `compare_pair()` | y만 지정, 가로 자동 배치 |
| 챕터 구분 | `section_divider()` | 큰 오렌지 숫자 + Section 라벨 + 제목 |
| 점검 체크 | `checklist()` | ●/○ 마크 |
| 순서 안내 | `numbered_steps()` | 01-NN 숫자 라벨 |
| 강조 메시지 | `callout()` | 한 슬라이드 한 문장 |
| 결론 | `conclusion()` | 큰 메트릭 + 캡션 + 디테일 4개 |
| 핵심 수치 (V3) | `stat_row()` | 큰 숫자 메트릭 2~4개 + delta |
| 수치 비교 (V3) | `bars()` | 가로 바 차트, primary 1개만 오렌지 |
| 진행률 (V3) | `progress()` | 라벨 + % + 트랙/필 바 |
| 일정 (V3) | `timeline()` | 마일스톤 dot + 시맨틱 상태색 |
| 상태 칩 (V3) | `badge()` | good/warn/bad 틴트 배지 |
| 이미지 (V3) | `image()` / `full_image()` | 스크린샷·제품 컷 증빙 |

자세한 가이드는 `spigen-slides/SKILL.md` 참조.
V3 리치 블록 데모: `python3 spigen-slides/examples/demo_v3_build.py dark` (gwscli 로그인 필요, 실제 Slides 생성)

## 디자인 시스템

- **다크 / 라이트** 테마 — Q4에서 명시 선택, 기본 dark
- **다크 배경 #000000** (표지와 통일)
- **카드 본문 9pt + line spacing 1.5** (코드 토큰 자동 적용)
- **카드 라벨 accent 오렌지** (default emphasis 컬러)
- **마진 48 / 12 컬럼 그리드**
- **폰트 위계**: 22 / 10.5 / 8 (FONT_HIERARCHY 강제)
- **컬러**: 오렌지 슬라이드당 2회 이내 (eyebrow 제외), dim/fg/accent 토큰만 사용
- **헤더**: 제목은 왼쪽(x=40), 아이브로우는 오른쪽 위에 오른쪽 정렬, 제목 위 왼쪽에 고정 크기 오렌지 막대(18.6×2.8pt). 제목과 막대는 주제 첫 장에만
- **80/20 소울 원칙**: 80% 토큰·컴포넌트 규칙 준수 + 20% 차별점 1가지

## 검수

검수가 필요한 경우 별도 명시:

> "검수해줘"

→ `spigen-slides-review` 스킬이 페르소나 검수 + 자동 검증 실행.

## 변경 이력

### v2.4 (2026-12-02)
- **구글 공식 CLI `gwscli`로 전환** — 2027-02-01부터 AI 에이전트는 Google Workspace를 공식 CLI·MCP로만 접근해야 해서, 커뮤니티 CLI `gws` 호출을 모두 `gwscli`로 바꿈(두 스킬의 `gws` 호출 0건)
- 처음 쓰는 PC는 스킬 첫 실행 때 AI가 `gwscli` 설치·클라이언트 등록·로그인을 안내한다(사용자는 링크 열기와 허용만). 기존 `gws`는 다른 도구가 쓸 수 있어 지우지 않는다
- 로컬 이미지는 PPTX로 묶어 Slides로 변환 업로드한 뒤 넣는다 — 링크 공개 0건(이전: 몇 초 링크 공개 후 해제). 긴 변 2046px로 저장됨
- 요청 묶음을 개수(50)와 길이(24,000자) 둘 다로 나눈다(Windows 명령줄 길이 대비)
- 리뷰 스킬의 덱 읽기·썸네일도 `gwscli`로 전환. macOS에서 검증, Windows는 미검증

### v2.3 (2026-12-02)
- **앱스크립트 촬영** — 웹앱·사이드바·대화상자처럼 다른 주소의 액자(iframe) 안에 있는 화면도 찾아 누르고 입력한다(여러 겹 포함)
- 시간 트리거로 도는 함수는 편집기를 다른 창에서 실행하고 결과 화면(시트)만 녹화한다. 화면이 안 바뀐 구간은 영상에서 자동으로 줄인다(실측: 실제 147초 → 영상 2.6초)
- 시나리오 단계 추가 — `tab`(다른 창), `waitGone`, 여러 글자 중 하나 기다리기, `within`(영역 안에서만 찾기), `Mod+s` 같은 단축키, 입력 바꿔 쓰기·덧붙이기, `idleMax`·`realtime`
- 글자로 찾을 때 사람 눈에 보이는 글자만 친다(투명 입력칸·접힌 말풍선 속 글자 제외). 맥에서 만든 한글 파일 이름(자모 분해형)도 찾는다
- 녹화 중에 멈추면 그때까지 찍힌 영상을 `<이름>_중단.mp4`로 남긴다
- 실제 업무 시트로 촬영부터 코드·시트 되돌리기까지 검증. Windows는 미검증

### v2.2 (2026-12-02)
- **실물 촬영** — 직접 봐야 믿기는 장면은 AI가 실제 화면을 찍어(스크린샷·짧은 영상) 장표에 넣는다. 덱 기획 때 촬영을 먼저 제안하고(보여줄 원인→결과, 필요하면 테스트 데이터 만들기·지우기, 실제로 나가는 알림 여부, 로그인), 촬영 순서도 승인받은 뒤 찍는다
- `spigen_capture.js` 추가 — 사용자 PC의 Chrome(없으면 Edge)을 추가 설치 없이 조종해 시나리오대로 PNG·mp4를 만든다. 승인 안 된 위험 버튼과 확인 못 한 클릭은 누르지 않고 멈춘다. 로그인은 찍기 전용 창에 사용자가 직접 하고, "촬영 로그인 지워줘"로 지운다
- `image(path=...)` / `full_image(path=...)` / `video(path=...)` 추가 — 찍은 파일을 덱 옆 "<덱 제목> — 촬영 파일" 폴더에 올려 삽입. 이미지는 넣는 몇 초만 링크 공개 후 바로 해제, 영상은 Drive 파일로 들어가 장표 안에서 재생
- macOS에서 검증, Windows는 미검증

### v2.1 (2026-10-20)
- **기획 강화** (2026-07-05) — 빌드 전 덱 기획 게이트(목적·청중·핵심 결론·분위기·밀도 전략), 슬라이드별 주장 게이트, 화면 구성 판단법 추가
- **글 규칙 개정** (2026-10-20) — 어조 금지 목록을 "장표 한 장만 보고 상황과 다음 판단을 아는 글" 목표와 구조 규칙 7개로 교체 (헤더는 대상·첫 줄은 결론, 완료·확인 중·정할 것 분리, 정할 것은 끝에 번호 질문 등)
- AI-slop 체크 → 빌드 전 점검 질문 8개로 교체
- V2.1과 충돌하는 v6 잔재 문서 제거 (planning/execution/gallery/preflight)
- **글 다듬기** (2026-11-28) — 빌드 전에 AI가 글을 세 가지로 스스로 한 번 고쳐 쓴다: 한 줄에 사실 하나 / 되물을 말은 숫자·이름·날짜로 / 같은 사실은 덱 전체에서 한 자리. 사용자 승인 단계는 없음
- **머리 디자인 변경** (2026-11-28) — 아이브로우는 오른쪽 위, 제목 위에 오렌지 막대. 제목과 막대는 주제 첫 장에만 두고, 같은 주제가 이어지는 장은 아이브로우만 남긴 채 내용부터 시작

### v2.0 (2026-06-13)
- **디자인 자유 / 출력만 고정** 철학으로 전면 개편
- **V3 리치 블록 추가** — `stat_row()` 큰 숫자 메트릭, `bars()` 가로 바 차트, `progress()` 진행률 바, `timeline()` 마일스톤 타임라인, `badge()` 시맨틱 상태 칩, `image()` / `full_image()` 이미지 삽입
- **시맨틱 컬러 토큰 보강** — `warn`(YELLOW 계열), badge/하이라이트용 틴트 배경(`good_bg`/`warn_bg`/`bad_bg`) dark·light 양 테마 내장
- **고정 4종 확정**: 표지 / 브랜드 토큰(폰트·컬러) / 어조(간결·정확, 서술형 금지) / 시각 원칙 4종(시선흐름·정렬·강조 절제·장수 최소)
- 카드 레이아웃 제한 제거 — 나열은 오픈 레이아웃 기본, 카드는 강조·묶음에만 사용
- 요약 페이지 금지, 장수 최소 원칙 도입
- 빌드 스크립트 경로 `~/.agents/skills/` 통일 (`/Users/...` 하드코딩 제거)
- 중간 산출물 없음 원칙 유지 — Slides API 직접 생성만 사용

### v1.0 (2026-05-08)
- 최초 외부 공유 버전
- 강조 카드 3종 (`emphasis="full"/"dim"/None`) 및 사용 제한 룰 확립
- full 카드 텍스트 테마 바탕색 자동 적용 (dark=검정, light=흰색)
- eyebrow 오렌지 카운트 제외 규칙 명시
- dim 단독 사용 금지 / full·dim 각각 normal 초과 금지 / 슬라이드당 각 1개 상한
- Q4 테마 선택 명시화, 다크 배경 #000000, 카드 본문 9pt, 라벨 accent 오렌지
- `craft-design-rules.md` — 범용 디자인 craft 규칙 (80/20 소울 등)

## 라이선스

Spigen Korea 디자인부문 패키지디자인팀 운영.
Spigen 사내 사용 목적으로 제작된 스킬이며, 무단 재배포·인용은 삼가 주세요.
