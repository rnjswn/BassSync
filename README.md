# BassSync

벡터 PDF 베이스 악보(일반 오선지 + 4선 TAB)를 자동으로 파싱·렌더링하고, YouTube/로컬 음원과 실시간으로 동기화하는 Python 데스크톱 플레이어입니다.

## 주요 기능

* **9단계 악보 분석 파이프라인:** PDF 벡터 데이터에서 시스템/마디 경계, 박자표 변화, 4선 TAB 음표·주법, 보컬 멜로디·가사, 도돌이표·볼타(1·2번 엔딩)·D.S./Coda 연주 순서를 자동 추출합니다.
* **깔끔한 악보 재합성 & 워터마크 제거:** 불투명 배경과 연한 워터마크를 알파 채널로 분리해 제거하고, 오선지와 4선 TAB을 끊김 없는 단일 가로 스트립 이미지로 재렌더링합니다.
* **다중 회차(`<2x>`) 자동 전환:** 반복 구간에서 1회차와 2회차 TAB 프렛이 다른 경우 재생 시점에 맞춰 해당 회차 악보 이미지로 자동 교체합니다.
* **무지연 연속 스크롤 & 반응형 뷰어:** 대칭 이동 평균 카메라 곡선과 지터 필터링 오디오 시계로 60fps 연속 스크롤을 제공하며, 창 크기에 비례해 악보가 Aspect-Fit으로 확대·축소됩니다.
* **다중 싱크 앵커 & 음원 자동 연결:** 곡 정보로 YouTube 음원을 검색·추출(`yt-dlp`)해 로컬 DB에 연결하며, 1마디/첫 가사/임의 지점에 다중 싱크 앵커와 음량 설정을 프로젝트별로 저장합니다.

## 프로젝트 구조

```text
BassSync/
├── main.py                  # CLI 진입점 (analyze / run / play / search / projects / videos)
├── paths.py                 # 프로젝트 공통 경로 정의
├── common/                  # 해시, 슬러그, 원자적 JSON 입출력 유틸
├── core/                    # 9단계 파이프라인 실행기 및 프로젝트 저장소
├── score_analysis/          # PDF 레이아웃·박자표·TAB·보컬·구조 분석 및 악보/TAB 렌더러
├── sync/                    # 공통 타임라인 기반 실시간 재생 상태 조회
├── player/                  # PySide6 데스크톱 플레이어 (시계, 곡선, 캔버스, 메인 창)
└── youtube/                 # YouTube 검색(Data API + yt-dlp), 음원 추출, SQLite DB
```

## 설치 및 요구 사항

* Python 3.10 이상
* `ffmpeg` (음원 추출용, 시스템 `PATH`에 등록 필요)

```bash
git clone https://github.com/rnjswn/BassSync.git
cd BassSync
pip install -r requirements.txt
```

> YouTube 검색은 `YOUTUBE_API_KEY` 환경 변수 없이도 `yt-dlp`로 자동 동작합니다. YouTube Data API v3를 사용하려면 `.env.example`을 참고해 환경 변수를 설정하세요.

## 사용 방법

```bash
# 1. PDF 악보 분석부터 음원 연결·재생까지 한 번에 실행 (기존 분석이 있으면 자동 재사용)
python main.py run "scores/sample_score.pdf"

# 2. PDF 악보만 분석 (BPM·박자표 자동 인식, 필요 시 수동 지정 가능)
python main.py analyze "scores/sample_score.pdf"
python main.py analyze "scores/sample_score.pdf" --bpm 120 --meter-changes 1:4,17:3,33:4

# 3. 분석 완료된 프로젝트 목록 확인 및 재생
python main.py projects
python main.py play "projects/<프로젝트폴더명>"

# 4. 연결된 YouTube 영상 검색 또는 변경
python main.py search "projects/<프로젝트폴더명>"
python main.py set-video "projects/<프로젝트폴더명>" <11자리_VIDEO_ID>
```

## 플레이어 단축키

| 단축키 | 기능 |
| :--- | :--- |
| `Space` | 재생 / 일시정지 |
| `←` / `→` | 3초 뒤로 / 앞으로 탐색 |
| `↑` / `↓` | 음량 ±5% 조절 |
| `M` | 음소거 토글 |
| `1` | 현재 재생 시점을 1마디 시작에 동기화 |
| `L` | 현재 재생 시점을 첫 가사 시작에 동기화 |
| `A` | 현재 위치에 구간 싱크 앵커 추가 |

## 저작권 안내

이 저장소에는 저작권이 있는 악보 PDF나 추출된 음원 파일이 포함되어 있지 않습니다. 사용자가 적법하게 보유한 악보와 음원을 개인 연습 용도로만 사용해 주세요.

## 지원 악보 형식 (중요)

BassSync는 PDF 내부의 **벡터(선·기호) 및 텍스트 좌표 데이터**를 직접 파싱해 마디, TAB 숫자, 반복 기호를 분석합니다.

- **지원:** 악보 제작 프로그램(Guitar Pro, Finale, Sibelius, MuseScore 등)이나 공식 악보 사이트에서 내보낸 **벡터 기반 디지털 PDF**
- **미지원:** 종이 악보를 촬영하거나 스캔해서 만든 **이미지 기반(래스터) PDF** (OCR/OMR 방식이 아니므로 분석 불가)