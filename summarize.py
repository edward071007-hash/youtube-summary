"""겸손방송국 프로그램 영상을 챕터별로 Gemini에 요약시켜 텔레그램으로 보낸다.

사용법:
  python summarize.py newsfactory              # 오늘 영상을 기다렸다가 요약·전송
  python summarize.py noon --date 2026-10-30   # 지난 영상 요약(기다리지 않음)
  python summarize.py newsfactory --dry-run    # 텔레그램 대신 화면에 출력
"""
import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

CHANNEL_ID = "UCAAvO0ehWox1bbym3rXKBZw"  # @gyeomsonisnothing
PROGRAMS = {
    "newsfactory": {"name": "김어준의 겸손은힘들다 뉴스공장", "title_keyword": "김어준의 겸손은힘들다 뉴스공장", "skip_chapters": ["겸손pick", "스포츠공장", "음악회", "오밀희", "겸손공장"],
                    "skip_topics": "스포츠, 음악·공연, 요리·음식, 패션, 쇼핑·상품 소개, 건축·인테리어", "start_hour": 10},
    "noon": {"name": "12시에 만나요", "title_keyword": "12시에 만나요", "skip_chapters": ["방송시작"], "skip_topics": None, "start_hour": 13},
}
KST = timezone(timedelta(hours=9))
POLL_INTERVAL_SEC = 3 * 60
MAX_WAIT_SEC = 90 * 60
TELEGRAM_MAX_LEN = 4000
NS = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015", "media": "http://search.yahoo.com/mrss/"}
CHAPTER_LINE = re.compile(r"^\s*((?:\d{1,2}:)?\d{1,2}:\d{2})\s+(.+?)\s*$")


def load_dotenv():
    """로컬 시험용: 같은 폴더의 .env에서 KEY=VALUE를 읽는다."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.strip().split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


def http_get(url):
    # 유튜브 RSS는 간헐적으로 404·500을 돌려주므로 몇 번 다시 시도한다
    for attempt in range(5):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return response.read().decode("utf-8")
        except urllib.error.URLError:
            if attempt == 4:
                raise
            time.sleep(10)


def http_post_json(url, body, headers=None, timeout=60):
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def to_seconds(timestamp):
    seconds = 0
    for part in timestamp.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds


def parse_chapters(description):
    chapters = []
    for line in description.splitlines():
        match = CHAPTER_LINE.match(line)
        if match:
            chapters.append({"timestamp": match[1], "start": to_seconds(match[1]), "title": match[2], "end": None})
    for current, following in zip(chapters, chapters[1:]):
        current["end"] = following["start"]
    return chapters


def find_video(program, target_date):
    """RSS에서 해당 날짜 프로그램 영상을 찾는다. 챕터가 아직 없으면 None."""
    feed = ET.fromstring(http_get(f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}"))
    date_pattern = re.compile(rf"{target_date.year}년\s*0?{target_date.month}월\s*0?{target_date.day}일")
    for entry in feed.findall("atom:entry", NS):
        title = entry.findtext("atom:title", "", NS)
        if program["title_keyword"] not in title or not date_pattern.search(title):
            continue
        description = entry.findtext("media:group/media:description", "", NS)
        chapters = parse_chapters(description)
        if len(chapters) < 2:
            return None
        return {"id": entry.findtext("yt:videoId", "", NS), "title": title, "description": description, "chapters": chapters}
    return None


class VideoNotReady(Exception):
    """방금 올라온 영상을 유튜브가 아직 처리 중이라 Gemini가 읽지 못한다(HTTP 400)."""


def call_gemini(body, models):
    """앞 모델부터 시도해 응답 텍스트를 돌려준다."""
    last_error = ""
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(4):
            try:
                result = http_post_json(url, body, {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=600)
                return "".join(part.get("text", "") for part in result["candidates"][0]["content"]["parts"]).strip()
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8")
                last_error = f"HTTP {error.code}"
                print(f"Gemini 오류({model}) HTTP {error.code}: {detail[:500]}", file=sys.stderr)
                # 영상 처리 전이면 다른 모델도 똑같이 실패하니 바로 알린다(부른 쪽이 기다렸다 다시 시도)
                if error.code == 400 and "cannot be processed" in detail:
                    raise VideoNotReady("유튜브가 아직 영상을 처리 중")
                # 하루 한도면 기다려도 소용없으니 바로 다음 모델로
                if error.code == 429 and "PerDay" in detail:
                    break
                # 분당 한도(429)나 일시 장애(500·503)면 짧게 쉬고 여러 번 다시 시도
                if error.code in (429, 500, 503) and attempt < 3:
                    time.sleep(15)
                    continue
                break
    raise RuntimeError(last_error)


def pick_skip_topic_chapters(program, video):
    """설명란을 보고 skip_topics에 해당하는 챕터의 시작 시각을 고른다. 실패하면 아무것도 빼지 않는다."""
    chapter_list = "\n".join(f"{c['timestamp']} {c['title']}" for c in video["chapters"])
    prompt = (
        "다음은 유튜브 방송의 영상 설명란과 챕터 목록이다. 설명란에는 꼭지별로 다룬 주제가 적혀 있다.\n"
        f"---\n{video['description']}\n---\n챕터 목록:\n{chapter_list}\n---\n"
        f"주제가 {program['skip_topics']}인 챕터를 골라라. 시사·정치·경제·국제·사회·건강·과학기술 꼭지와 외국인 패널의 생활·문화 이야기는 고르지 않는다.\n"
        "판단이 애매하면 고르지 않는다. 고른 챕터의 시작 시각만 JSON 문자열 배열로 답하라. 예: [\"02:04:27\"]"
    )
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"responseMimeType": "application/json"}}
    try:
        return set(json.loads(call_gemini(body, [os.environ.get("GEMINI_MODEL", "gemini-flash-latest"), "gemini-3.5-flash-lite"])))
    except Exception as error:
        print(f"챕터 주제 판단 실패, 모두 요약: {error}", file=sys.stderr)
        return set()


def summarize_chapter(program, video, chapter, target_date):
    video_metadata = {"startOffset": f"{chapter['start']}s"}
    if chapter["end"] is not None:
        video_metadata["endOffset"] = f"{chapter['end']}s"
    prompt = (
        f"이 영상은 유튜브 방송 「{program['name']}」 {target_date:%Y-%m-%d} 방송 중 \"{chapter['title']}\" 꼭지 구간이다.\n"
        "아래 영상 설명란은 출연자 이름과 다룬 주제를 확인하는 참고용이다.\n"
        f"---\n{video['description']}\n---\n"
        "이 구간을 보지 않은 사람이 내용을 파악할 수 있도록 한국어로 요약하라.\n"
        "- 누가 어떤 주장을 했고 그 근거나 사례가 무엇이었는지 담는다.\n"
        "- 다룬 주제별로 나눠 모든 줄을 글머리표(•)로 시작한다. 전체 5~10줄, 줄 사이에 빈 줄을 넣지 않는다.\n"
        "- 인사말이나 머리말 없이 첫 줄부터 바로 글머리표로 시작한다.\n"
        "- 마크다운 기호(*, #)를 쓰지 말고 평문과 글머리표만 쓴다.\n"
        "- 영상에 나오지 않은 내용을 추측해 넣지 않는다."
    )
    body = {
        "contents": [{"parts": [
            {"fileData": {"fileUri": f"https://www.youtube.com/watch?v={video['id']}"}, "videoMetadata": video_metadata},
            {"text": prompt},
        ]}],
        "generationConfig": {"mediaResolution": "MEDIA_RESOLUTION_LOW"},
    }
    # 무료 등급은 모델별 하루 요청 수(20회)가 따로라, 앞 모델이 막히면 다음 모델로 넘어간다
    return call_gemini(body, [os.environ.get("GEMINI_MODEL", "gemini-flash-latest"), "gemini-3.5-flash-lite"])


def build_messages(program, video, target_date, summaries):
    header = f"<b>📺 {html.escape(program['name'])}</b> {target_date:%Y-%m-%d}\nhttps://youtu.be/{video['id']}"
    blocks = []
    for chapter, summary in summaries:
        link = f"https://youtu.be/{video['id']}?t={chapter['start']}"
        blocks.append(f"<b><a href=\"{link}\">{chapter['timestamp']}</a> {html.escape(chapter['title'])}</b>\n{html.escape(summary)}")
    messages, current = [], header
    for block in blocks:
        if len(current) + len(block) + 2 > TELEGRAM_MAX_LEN:
            messages.append(current)
            current = block
        else:
            current += "\n\n" + block
    messages.append(current)
    return messages


def send_telegram(text):
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
    http_post_json(url, {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text, "parse_mode": "HTML", "disable_web_page_preview": True})


def now_kst():
    return datetime.now(KST)


def backup_target_date(program_key, now):
    """예비 실행은 깃허브가 몇 시간씩 늦게 돌린다. 방송 시각 전이면 직전 평일 방송이 맡은 날짜다."""
    day = now.date()
    if now.hour < PROGRAMS[program_key]["start_hour"]:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def list_dispatch_runs():
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs?event=workflow_dispatch&per_page=30"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))["workflow_runs"]


def dispatched_already(program_key, target_date, runs):
    """그날(KST) 회사 PC 신호(workflow_dispatch)로 같은 프로그램이 이미 돌았나. 실행 이름 끝이 프로그램 키다."""
    for run in runs:
        created = datetime.strptime(run["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(KST)
        if run["event"] == "workflow_dispatch" and run["display_title"].endswith(program_key) and created.date() == target_date:
            return True
    return False


def main():
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("program", choices=PROGRAMS)
    parser.add_argument("--date", help="YYYY-MM-DD. 지정하면 기다리지 않는다")
    parser.add_argument("--dry-run", action="store_true", help="텔레그램 대신 화면에 출력")
    parser.add_argument("--backup", action="store_true", help="깃허브 예비 예약 실행: 신호 실행이 있었으면 건너뛰고, 기다리지 않는다")
    args = parser.parse_args()

    program = PROGRAMS[args.program]
    target_date = date.fromisoformat(args.date) if args.date else datetime.now(KST).date()
    output = print if args.dry_run else send_telegram

    if args.backup:
        target_date = backup_target_date(args.program, now_kst())
        if dispatched_already(args.program, target_date, list_dispatch_runs()):
            print(f"{target_date} {args.program}: 회사 PC 신호로 이미 실행됨, 건너뜀", file=sys.stderr)
            return

    deadline = time.time() + (MAX_WAIT_SEC if args.date is None and not args.backup else 0)
    last_error = ""
    while True:
        try:
            video = find_video(program, target_date)
        except urllib.error.URLError as error:
            video, last_error = None, f"\n(마지막 오류: {error})"
        if video:
            break
        if time.time() >= deadline:
            message = f"📺 {program['name']} {target_date:%Y-%m-%d}\n챕터가 붙은 영상을 찾지 못했습니다.{last_error}"
            # 예비 실행은 영상이 없어도 알리지 않는다(새벽 헛알림 방지)
            if args.backup:
                print(message, file=sys.stderr)
            else:
                output(message)
            return
        time.sleep(POLL_INTERVAL_SEC)
    print(f"찾음: {video['title']} ({video['id']}), 챕터 {len(video['chapters'])}개", file=sys.stderr)

    skip_timestamps = pick_skip_topic_chapters(program, video) if program["skip_topics"] else set()
    print(f"주제로 뺀 챕터: {sorted(skip_timestamps)}", file=sys.stderr)

    summaries = []
    ready_deadline = time.time() + MAX_WAIT_SEC
    for chapter in video["chapters"]:
        if any(skip in chapter["title"] for skip in program["skip_chapters"]) or chapter["timestamp"] in skip_timestamps:
            continue
        while True:
            try:
                summary = summarize_chapter(program, video, chapter, target_date)
            except VideoNotReady as error:
                if time.time() < ready_deadline:
                    print(f"{error}, {POLL_INTERVAL_SEC // 60}분 뒤 다시 시도", file=sys.stderr)
                    time.sleep(POLL_INTERVAL_SEC)
                    continue
                summary = f"(요약 실패: {error}. 영상에서 직접 확인해 주세요)"
            except Exception as error:
                summary = f"(요약 실패: {error}. 영상에서 직접 확인해 주세요)"
            break
        print(f"요약 완료: {chapter['timestamp']} {chapter['title']}", file=sys.stderr)
        summaries.append((chapter, summary))

    for message in build_messages(program, video, target_date, summaries):
        output(message)


if __name__ == "__main__":
    main()
