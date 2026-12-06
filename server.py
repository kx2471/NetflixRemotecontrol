#!/usr/bin/env python3
"""넷플릭스 리모컨: iPhone에서 Mac Chrome 넷플릭스를 조작 (건너뛰기, 재생/일시정지, 10초 이동, 이전/다음 화).

실행: python3 server.py [포트]  (표준 라이브러리만 사용, 기본 포트 8000)
"""
import json
import re
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = 8000  # 기본 포트. 실행할 때 `python3 server.py 9000` 처럼 바꿀 수 있음

# ---------------------------------------------------------------------------
# 넷플릭스 탭 안에서 실행할 JavaScript (전부 고정 문자열).
# 폰에서 온 요청은 아래 ACTIONS 중 하나를 "고르기만" 하고, 스크립트에 값이 섞이지 않음.
# 넷플릭스가 버튼 선택자를 바꾸면 SKIP_JS의 SELECTORS / *_WORDS 와 NEXT_JS의 선택자를 고치면 됨.
# ---------------------------------------------------------------------------

# 공통 도우미: 넷플릭스 내부 플레이어 API, 에피소드 목록 (in_page()로 페이지 안에서 실행됨)
HELPERS = r"""
function nfPlayer() {
  try {
    var vp = netflix.appContext.state.playerApp.getAPI().videoPlayer;
    var ids = vp.getAllPlayerSessionIds();
    return ids.length ? vp.getVideoPlayerBySessionId(ids[ids.length - 1]) : null;
  } catch (e) { return null; }
}
function nfVideo() { return document.querySelector("video"); }
function nfShow() {
  var st = netflix.appContext.state.playerApp.getState();
  var cur = String(location.pathname.split("/")[2] || "");
  var md = st.videoPlayer.videoMetadata[cur];
  var m = md._metadataObject || md._metadata || (md.getMetadata && md.getMetadata()._metadata);
  return { video: m.video, cur: cur };
}
function nfEpisodes() {
  try {
    var sh = nfShow(), v = sh.video, cur = sh.cur;
    var eps = [];
    v.seasons.forEach(function (s) {
      s.episodes.forEach(function (e) { eps.push(String(e.id || e.episodeId)); });
    });
    var i = eps.indexOf(String(v.currentEpisode || cur));
    return { list: eps, index: i };
  } catch (e) { return null; }
}
function nfGoEpisode(offset) {
  var ep = nfEpisodes();
  if (!ep || ep.index < 0) return false;
  var target = ep.list[ep.index + offset];
  if (!target) return false;
  location.href = "/watch/" + target;
  return true;
}
function nfKey(key, code) {
  var el = document.querySelector('[data-uia="player"]') || document.body;
  ["keydown", "keyup"].forEach(function (type) {
    el.dispatchEvent(new KeyboardEvent(type, { key: key, keyCode: code, which: code, bubbles: true }));
  });
}
"""

# 반환값: "intro" | "recap" | "next" | "skip" | "no_button"
SKIP_JS = r"""
(function () {
  var SELECTORS = [
    ["intro", '[data-uia="player-skip-intro"]'],
    ["recap", '[data-uia="player-skip-recap"]'],
    ["next",  '[data-uia="next-episode-seamless-button"]']
  ];
  function press(el) {
    var b = (el.tagName === "BUTTON") ? el : (el.querySelector("button") || el);
    b.click();
  }
  for (var i = 0; i < SELECTORS.length; i++) {
    var el = document.querySelector(SELECTORS[i][1]);
    if (el) { press(el); return SELECTORS[i][0]; }
  }
  var NEXT_WORDS = ["다음 화", "Next Episode"];
  var SKIP_WORDS = ["건너뛰기", "Skip"];
  var buttons = document.querySelectorAll("button");
  for (var j = 0; j < buttons.length; j++) {
    var t = buttons[j].textContent || "";
    for (var k = 0; k < NEXT_WORDS.length; k++) {
      if (t.indexOf(NEXT_WORDS[k]) !== -1) { buttons[j].click(); return "next"; }
    }
    for (var m = 0; m < SKIP_WORDS.length; m++) {
      if (t.indexOf(SKIP_WORDS[m]) !== -1) { buttons[j].click(); return "skip"; }
    }
  }
  return "no_button";
})();
"""

PLAY_JS = r"""
(function () {
  var p = nfPlayer(); if (p) { p.play(); return "play"; }
  var v = nfVideo(); if (v) { v.play(); return "play"; }
  return "no_player";
})();
"""

PAUSE_JS = r"""
(function () {
  var p = nfPlayer(); if (p) { p.pause(); return "pause"; }
  var v = nfVideo(); if (v) { v.pause(); return "pause"; }
  return "no_player";
})();
"""

# 넷플릭스는 video.currentTime을 직접 바꾸면 오류가 나서 내부 API(ms 단위)로 이동
BACK10_JS = r"""
(function () {
  var p = nfPlayer();
  if (p) { p.seek(Math.max(0, p.getCurrentTime() - 10000)); return "back10"; }
  if (nfVideo()) { nfKey("ArrowLeft", 37); return "back10"; }
  return "no_player";
})();
"""

FWD10_JS = r"""
(function () {
  var p = nfPlayer();
  if (p) {
    var end = p.getDuration ? p.getDuration() : Infinity;
    p.seek(Math.min(end, p.getCurrentTime() + 10000)); return "fwd10";
  }
  if (nfVideo()) { nfKey("ArrowRight", 39); return "fwd10"; }
  return "no_player";
})();
"""

NEXT_JS = r"""
(function () {
  var b = document.querySelector('[data-uia="next-episode-seamless-button"]') ||
          document.querySelector('[data-uia="control-next"]');
  if (b) { b.click(); return "next"; }
  if (nfGoEpisode(1)) return "next";
  return "no_next";
})();
"""

# 넷플릭스 웹엔 '이전 화' 버튼이 없어서 에피소드 목록에서 바로 앞 화로 이동
PREV_JS = r"""
(function () {
  if (nfGoEpisode(-1)) return "prev";
  return "no_prev";
})();
"""

# 에피소드 목록을 JSON 문자열로 반환 (영화이거나 목록을 못 읽으면 "no_episodes")
EPISODES_JS = r"""
(function () {
  try {
    var sh = nfShow(), v = sh.video, cur = sh.cur;
    if (!v.seasons || !v.seasons.length) return "no_episodes";
    var now = String(v.currentEpisode || cur);
    return JSON.stringify({
      show: v.title || "",
      seasons: v.seasons.map(function (s, si) {
        return {
          title: s.longName || s.title || ("시즌 " + (s.seq || si + 1)),
          episodes: s.episodes.map(function (e, ei) {
            var id = String(e.id || e.episodeId);
            return { id: id, n: e.seq || ei + 1, title: e.title || "", current: id === now };
          })
        };
      })
    });
  } catch (e) { return "no_episodes"; }
})();
"""



def in_page(code):
    """AppleScript의 JS는 페이지와 분리된 공간에서 돌아서 넷플릭스 내부 객체(netflix)가 안 보인다.
    그래서 <script>를 페이지에 넣어 실행하고, 결과는 <html data-nfr="...">로 받아온다.
    code는 위에 정의된 고정 문자열만 들어온다(요청 값 아님)."""
    expr = code.strip().rstrip(";")
    main = ("(function(){var r;try{r=" + expr + ";}catch(e){r='error:'+e;}"
            "document.documentElement.setAttribute('data-nfr',String(r));})();")
    return ("(function(){var d=document.documentElement;d.removeAttribute('data-nfr');"
            "var s=document.createElement('script');s.textContent=" + json.dumps(main) + ";"
            "d.appendChild(s);s.remove();var r=d.getAttribute('data-nfr');"
            "d.removeAttribute('data-nfr');return r===null?'blocked':r;})();")


# 넷플릭스 내부 API가 필요한 것들은 페이지 안에서 실행
PLAY_JS, PAUSE_JS, BACK10_JS, FWD10_JS, NEXT_JS, PREV_JS, EPISODES_JS = (
    in_page("(function(){" + HELPERS + "return " + js.strip().rstrip(";") + ";})()") for js in
    (PLAY_JS, PAUSE_JS, BACK10_JS, FWD10_JS, NEXT_JS, PREV_JS, EPISODES_JS))

# 경로 → (실행할 JS, 성공으로 볼 결과값들)
ACTIONS = {
    "skip":   (SKIP_JS,   ("intro", "recap", "next", "skip")),
    "play":   (PLAY_JS,   ("play",)),
    "pause":  (PAUSE_JS,  ("pause",)),
    "back10": (BACK10_JS, ("back10",)),
    "fwd10":  (FWD10_JS,  ("fwd10",)),
    "next":   (NEXT_JS,   ("next",)),
    "prev":   (PREV_JS,   ("prev",)),
}
FAIL_CODES = ("no_button", "no_netflix_tab", "no_player", "no_next", "no_prev", "no_episodes")

# ---------------------------------------------------------------------------
# AppleScript (고정 문자열). JS는 osascript 인자로 넘겨서 따옴표 이스케이프 문제를 피함.
# Chrome이 꺼져 있으면 실행시키지 않고 no_netflix_tab 반환.
# windows 에는 뒤에 있거나 최소화된 창도 포함됨.
# ---------------------------------------------------------------------------
APPLESCRIPT = r"""
on run argv
  set js to item 1 of argv
  if application "Google Chrome" is not running then return "no_netflix_tab"
  tell application "Google Chrome"
    repeat with w in windows
      repeat with t in tabs of w
        if (URL of t) contains "netflix.com/watch" then
          return (execute t javascript js) as text
        end if
      end repeat
    end repeat
  end tell
  return "no_netflix_tab"
end run
"""

# 에피소드 이동: JS를 만들지 않고, 숫자만 허용한 ID를 인자로 받아 탭 주소만 바꾼다.
GOTO_APPLESCRIPT = r"""
on run argv
  set epid to item 1 of argv
  if application "Google Chrome" is not running then return "no_netflix_tab"
  tell application "Google Chrome"
    repeat with w in windows
      repeat with t in tabs of w
        if (URL of t) contains "netflix.com/watch" then
          set URL of t to "https://www.netflix.com/watch/" & epid
          return "goto"
        end if
      end repeat
    end repeat
  end tell
  return "no_netflix_tab"
end run
"""


def explain_error(stderr):
    """osascript 오류 메시지를 알기 쉬운 문장으로 바꾼다."""
    if "-1743" in stderr or "Not authorized" in stderr or "권한" in stderr:
        return ("권한 없음: 시스템 설정 → 개인정보 보호 및 보안 → 자동화에서 "
                "터미널의 'Google Chrome' 제어를 켜세요")
    if "JavaScript" in stderr or "자바스크립트" in stderr:
        return ("Chrome 설정 꺼짐: Chrome 메뉴 보기 → 개발자 → "
                "'Apple Events의 자바스크립트 허용'을 켜세요")
    return "AppleScript 오류: " + (stderr.strip() or "알 수 없음")


def osascript(script, arg):
    """(결과 문자열, None) 또는 (None, 오류 응답 dict)"""
    try:
        p = subprocess.run(
            ["osascript", "-e", script, arg],
            capture_output=True, text=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return None, {"ok": False, "reason": "응답 시간 초과 (Chrome이 응답하지 않음)"}
    except Exception as e:  # osascript 자체 실행 실패 등
        return None, {"ok": False, "reason": "실행 실패: %s" % e}
    if p.returncode != 0:
        return None, {"ok": False, "reason": explain_error(p.stderr)}
    return p.stdout.strip(), None


def run_action(name):
    js, ok_codes = ACTIONS[name]
    result, err = osascript(APPLESCRIPT, js)
    if err:
        return err
    if result in ok_codes:
        return {"ok": True, "clicked": result}
    if result in FAIL_CODES:
        return {"ok": False, "reason": result}
    return {"ok": False, "reason": "알 수 없는 결과: " + result}


def get_episodes():
    result, err = osascript(APPLESCRIPT, EPISODES_JS)
    if err:
        return err
    if result in ("no_episodes", "no_netflix_tab"):
        return {"ok": False, "reason": result}
    try:
        data = json.loads(result)
    except ValueError:
        return {"ok": False, "reason": "no_episodes"}
    return {"ok": True, "show": data.get("show", ""), "seasons": data.get("seasons", [])}


def goto_episode(epid):
    if not (isinstance(epid, str) and re.fullmatch(r"\d{1,12}", epid)):
        return {"ok": False, "reason": "잘못된 에피소드"}
    result, err = osascript(GOTO_APPLESCRIPT, epid)
    if err:
        return err
    if result == "goto":
        return {"ok": True, "clicked": "goto"}
    return {"ok": False, "reason": result}


# 첫 화면: 리모컨 고르기 (유튜브는 아직 꺼둠)
HOME_PAGE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="리모컨">
<meta name="theme-color" content="#141833">
<title>리모컨</title>
<style>
  :root {
    --night: #141833;
    --night-deep: #0a0d22;
    --amber: #f5b841;
    --amber-lit: #ffd677;
    --amber-side: #a9711a;
    --ink: #2b1d05;
    --mist: #a9b0d6;
    --travel: 12px;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; height: 100%; }
  body {
    background: radial-gradient(120% 80% at 50% 38%, #1d2246 0%, var(--night) 55%, var(--night-deep) 100%);
    color: var(--mist);
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", sans-serif;
    touch-action: manipulation; -webkit-user-select: none; user-select: none;
    -webkit-touch-callout: none; overflow: hidden;
    display: flex; flex-direction: column; gap: 22px;
    padding: calc(env(safe-area-inset-top) + 28px) 22px calc(env(safe-area-inset-bottom) + 30px);
  }
  h1 { margin: 0 4px; font-size: 26px; font-weight: 800; letter-spacing: -0.03em; color: #fff; }

  .choice {
    flex: 1; display: flex; flex-direction: column; justify-content: flex-end; gap: 6px;
    padding: 26px 28px; border-radius: 40px; text-decoration: none;
    margin-bottom: var(--travel);
    transition: transform .07s ease-out, box-shadow .07s ease-out;
  }
  .choice strong { font-size: clamp(38px, 11vw, 56px); font-weight: 800; letter-spacing: -0.04em; line-height: 1.05; }
  .choice span { font-size: 17px; font-weight: 600; }

  .netflix {
    background: linear-gradient(180deg, var(--amber-lit) 0%, var(--amber) 38%, #eaa82c 100%);
    color: var(--ink);
    box-shadow:
      0 var(--travel) 0 var(--amber-side),
      0 calc(var(--travel) + 18px) 50px rgba(245, 184, 65, .2),
      inset 0 2px 0 rgba(255, 255, 255, .55);
  }
  .netflix span { color: rgba(43, 29, 5, .72); }
  .netflix.down { transform: translateY(var(--travel));
    box-shadow: 0 0 0 var(--amber-side), inset 0 2px 0 rgba(255, 255, 255, .4); }
  .netflix:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 6px; }

  /* 아직 동작이 정해지지 않은 키: 눌리지 않게 꺼둠 */
  .youtube {
    background: #1b2047; color: #59608c;
    box-shadow: 0 var(--travel) 0 #0e1230;
    border: 2px dashed #2f3670;
    cursor: not-allowed;
  }

  @media (prefers-reduced-motion: reduce) { .choice { transition: none; } }
</style>
</head>
<body>
<h1>무엇을 조작할까요?</h1>
<a class="choice netflix" href="/netflix">
  <strong>넷플릭스</strong>
  <span>Mac Chrome에서 재생 중</span>
</a>
<div class="choice youtube" aria-disabled="true">
  <strong>유튜브</strong>
  <span>준비 중</span>
</div>
<script>
  var n = document.querySelector(".netflix");
  n.addEventListener("pointerdown", function () { n.classList.add("down"); });
  ["pointerup", "pointercancel", "pointerleave"].forEach(function (e) {
    n.addEventListener(e, function () { n.classList.remove("down"); });
  });
</script>
</body>
</html>
"""

# 넷플릭스 리모컨 화면
NETFLIX_PAGE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="넷플 리모컨">
<meta name="theme-color" content="#141833">
<title>넷플 리모컨</title>
<style>
  :root {
    --night: #141833;      /* 불 끈 거실 */
    --night-deep: #0a0d22;
    --amber: #f5b841;      /* 백라이트 키 */
    --amber-lit: #ffd677;
    --amber-side: #a9711a; /* 키 옆면 */
    --ink: #2b1d05;
    --mist: #a9b0d6;
    --rose: #f59a8b;
    --travel: 12px;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; height: 100%; }
  body {
    background: radial-gradient(120% 80% at 50% 38%, #1d2246 0%, var(--night) 55%, var(--night-deep) 100%);
    color: var(--mist);
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", sans-serif;
    touch-action: manipulation; -webkit-user-select: none; user-select: none;
    -webkit-touch-callout: none; overflow: hidden;
    display: flex; flex-direction: column;
    padding: calc(env(safe-area-inset-top) + 8px) 22px calc(env(safe-area-inset-bottom) + 18px);
  }

  #back { align-self: flex-start; min-height: 44px; display: flex; align-items: center;
    padding: 0 4px; margin-bottom: 8px; color: var(--mist); font-size: 16px; font-weight: 600;
    text-decoration: none; }
  #back:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 2px; border-radius: 8px; }

  /* 리모컨의 큰 고무 키 하나 */
  #skip {
    flex: 1; width: 100%; margin-bottom: var(--travel);
    border: none; border-radius: 48px; cursor: pointer;
    background: linear-gradient(180deg, var(--amber-lit) 0%, var(--amber) 38%, #eaa82c 100%);
    color: var(--ink);
    box-shadow:
      0 var(--travel) 0 var(--amber-side),
      0 calc(var(--travel) + 18px) 50px rgba(245, 184, 65, .22),
      inset 0 2px 0 rgba(255, 255, 255, .55),
      inset 0 -6px 18px rgba(169, 113, 26, .35);
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3vh;
    font: inherit; touch-action: manipulation;
    transition: transform .07s ease-out, box-shadow .07s ease-out, filter .2s;
  }
  #skip.down {
    transform: translateY(var(--travel));
    box-shadow:
      0 0 0 var(--amber-side),
      0 6px 24px rgba(245, 184, 65, .18),
      inset 0 2px 0 rgba(255, 255, 255, .4),
      inset 0 -2px 10px rgba(169, 113, 26, .4);
  }
  #skip.busy { filter: saturate(.75) brightness(.92); }
  #skip:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 6px; }

  #glyph { width: min(38vw, 22vh); height: auto; overflow: visible; }
  #glyph .arrows { transition: transform .32s cubic-bezier(.2, .8, .2, 1), opacity .32s; }
  #skip.sent #glyph .arrows { transform: translateX(16px); }
  #skip.miss #glyph .arrows { opacity: .35; }

  #label {
    font-size: clamp(40px, 12vw, 64px); font-weight: 800;
    letter-spacing: -0.04em; line-height: 1;
  }

  #msg {
    min-height: 52px; padding: 10px 0 6px;
    display: flex; align-items: center; justify-content: center; text-align: center;
    font-size: 19px; font-weight: 600; line-height: 1.4; letter-spacing: -0.01em;
    opacity: 0; transition: opacity .2s;
  }
  #msg.on { opacity: 1; }
  #msg.ok { color: var(--amber-lit); }
  #msg.err { color: var(--rose); font-size: 16px; font-weight: 500; }

  /* 아래쪽 작은 키들: 같은 리모컨의 어두운 고무 키 */
  #pad { display: grid; grid-template-columns: repeat(12, 1fr); gap: 12px 10px;
    padding-bottom: 8px; }
  .key {
    height: 78px; border: none; border-radius: 22px; cursor: pointer;
    background: linear-gradient(180deg, #2f3670 0%, #252b5c 100%);
    color: #dfe3ff; font: inherit; touch-action: manipulation;
    box-shadow: 0 7px 0 #0e1230, inset 0 1px 0 rgba(255, 255, 255, .14);
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 6px;
    transition: transform .07s ease-out, box-shadow .07s ease-out;
  }
  .key { grid-column: span 3; }
  .key.wide { grid-column: span 4; }
  .key.row { flex-direction: row; gap: 8px; }
  .key svg { width: 28px; height: 28px; fill: currentColor; }
  .key span { font-size: 13px; font-weight: 600; letter-spacing: -0.01em; color: var(--mist); }
  .key.row span { font-size: 15px; color: #dfe3ff; }

  /* 에피소드 목록: 아래에서 올라오는 시트 */
  #sheet { position: fixed; inset: 0; z-index: 10; display: flex; flex-direction: column;
    background: var(--night);
    padding: calc(env(safe-area-inset-top) + 14px) 0 env(safe-area-inset-bottom);
    transform: translateY(100%); visibility: hidden;
    transition: transform .28s cubic-bezier(.2, .8, .2, 1), visibility 0s .28s; }
  #sheet.open { transform: none; visibility: visible; transition: transform .28s cubic-bezier(.2, .8, .2, 1); }
  #sheet header { display: flex; align-items: center; gap: 12px; padding: 0 16px 12px 22px; }
  #sheet h2 { flex: 1; margin: 0; font-size: 22px; font-weight: 800; letter-spacing: -0.03em; color: #fff;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #close { width: 44px; height: 44px; border: none; border-radius: 22px; background: #252b5c;
    color: #dfe3ff; font-size: 22px; line-height: 1; cursor: pointer; }
  #close:focus-visible, .ep:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 2px; }
  #list { flex: 1; overflow-y: auto; -webkit-overflow-scrolling: touch; padding: 0 16px 24px; }
  #list h3 { position: sticky; top: 0; margin: 0; padding: 14px 6px 8px; background: var(--night);
    font-size: 15px; font-weight: 700; color: var(--mist); }
  .ep { display: flex; align-items: baseline; gap: 14px; width: 100%; min-height: 56px;
    padding: 14px 16px; margin-bottom: 6px; border: none; border-radius: 16px;
    background: #1b2047; color: #dfe3ff; font: inherit; text-align: left; cursor: pointer; }
  .ep b { min-width: 2ch; font-size: 17px; font-weight: 800; color: var(--mist); font-variant-numeric: tabular-nums; }
  .ep span { font-size: 16px; line-height: 1.35; }
  .ep.now { background: var(--amber); color: var(--ink); }
  .ep.now b { color: var(--ink); }
  .ep:active { filter: brightness(1.2); }
  #listmsg { padding: 40px 22px; text-align: center; font-size: 17px; color: var(--mist); }
  .key.down { transform: translateY(7px); box-shadow: 0 0 0 #0e1230, inset 0 1px 0 rgba(255, 255, 255, .1); }
  .key:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 4px; }

  @media (prefers-reduced-motion: reduce) {
    #skip, #glyph .arrows, #msg, .key, #sheet { transition: none; }
    #skip.sent #glyph .arrows { transform: none; }
  }
</style>
</head>
<body>
<a id="back" href="/">‹ 처음으로</a>
<button id="skip" data-action="skip" aria-describedby="msg">
  <svg id="glyph" viewBox="0 0 120 80" aria-hidden="true">
    <g class="arrows" fill="currentColor">
      <path d="M6 8 Q6 2 11.5 5 L52 34.6 Q57 38 52 41.4 L11.5 75 Q6 78 6 72 Z"/>
      <path d="M50 8 Q50 2 55.5 5 L96 34.6 Q101 38 96 41.4 L55.5 75 Q50 78 50 72 Z"/>
      <rect x="102" y="4" width="12" height="72" rx="6"/>
    </g>
  </svg>
  <span id="label">건너뛰기</span>
</button>
<div id="msg" role="status" aria-live="polite"></div>
<div id="pad">
  <button class="key" data-action="back10">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4V1L7 5l5 4V6a7 7 0 1 1-7 7H3a9 9 0 1 0 9-9z"/><text x="12" y="16.2" font-size="6.5" font-weight="800" text-anchor="middle">10</text></svg>
    <span>10초 전</span>
  </button>
  <button class="key" data-action="play">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15a1 1 0 0 0 1.5.86l12.4-7.5a1 1 0 0 0 0-1.72L8.5 3.64A1 1 0 0 0 7 4.5z"/></svg>
    <span>재생</span>
  </button>
  <button class="key" data-action="pause">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5.5" y="4" width="4.5" height="16" rx="1.4"/><rect x="14" y="4" width="4.5" height="16" rx="1.4"/></svg>
    <span>일시정지</span>
  </button>
  <button class="key" data-action="fwd10">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4V1l5 4-5 4V6a7 7 0 1 0 7 7h2a9 9 0 1 1-9-9z"/><text x="12" y="16.2" font-size="6.5" font-weight="800" text-anchor="middle">10</text></svg>
    <span>10초 후</span>
  </button>
  <button class="key wide row" data-action="prev">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4.5" y="5" width="2.6" height="14" rx="1.2"/><path d="M19.5 6.2v11.6a.9.9 0 0 1-1.4.74L9.6 12.74a.9.9 0 0 1 0-1.48l8.5-5.8a.9.9 0 0 1 1.4.74z"/></svg>
    <span>이전 화</span>
  </button>
  <button class="key wide row" id="eps">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="3" height="3" rx="1"/><rect x="8" y="5.4" width="13" height="2.2" rx="1.1"/><rect x="3" y="10.5" width="3" height="3" rx="1"/><rect x="8" y="10.9" width="13" height="2.2" rx="1.1"/><rect x="3" y="16" width="3" height="3" rx="1"/><rect x="8" y="16.4" width="13" height="2.2" rx="1.1"/></svg>
    <span>목록</span>
  </button>
  <button class="key wide row" data-action="next">
    <span>다음 화</span>
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="16.9" y="5" width="2.6" height="14" rx="1.2"/><path d="M4.5 6.2v11.6a.9.9 0 0 0 1.4.74l8.5-5.8a.9.9 0 0 0 0-1.48l-8.5-5.8a.9.9 0 0 0-1.4.74z"/></svg>
  </button>
</div>
<section id="sheet" role="dialog" aria-modal="true" aria-labelledby="showtitle">
  <header><h2 id="showtitle">에피소드</h2><button id="close" aria-label="닫기">✕</button></header>
  <div id="list"></div>
</section>
<script>
  var btn = document.getElementById("skip");
  var msg = document.getElementById("msg");
  var timer = null, glyphTimer = null, busy = false;
  var DONE = {
    intro: "인트로 넘김", recap: "이전 줄거리 넘김", next: "다음 화로 이동", skip: "건너뜀",
    play: "재생", pause: "일시정지", back10: "10초 뒤로", fwd10: "10초 앞으로", prev: "이전 화로 이동"
  };
  var REASON = {
    no_button: "넘길 버튼 없음", no_netflix_tab: "넷플릭스 탭 없음",
    no_player: "재생 중인 영상 없음", no_next: "다음 화 없음", no_prev: "이전 화 없음",
    no_episodes: "에피소드 목록 없음 (영화이거나 목록을 못 읽음)"
  };

  function show(text, kind, ms) {
    msg.textContent = text;
    msg.className = "on " + kind;
    clearTimeout(timer);
    timer = setTimeout(function () { msg.className = kind; }, ms);
  }
  function flash(cls) {
    btn.classList.remove("sent", "miss");
    btn.classList.add(cls);
    clearTimeout(glyphTimer);
    glyphTimer = setTimeout(function () { btn.classList.remove(cls); }, 600);
  }

  function send(el) {
    if (busy) return;
    busy = true;
    var isSkip = el === btn;
    if (navigator.vibrate) navigator.vibrate(30);
    if (isSkip) btn.classList.add("busy");
    fetch("/" + el.dataset.action, { method: "POST" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.ok) { if (isSkip) flash("sent"); show(DONE[d.clicked] || d.clicked, "ok", 2000); }
        else if (REASON[d.reason]) { if (isSkip) flash("miss"); show(REASON[d.reason], "", 2000); }
        else { if (isSkip) flash("miss"); show(d.reason, "err", 5000); }  // 설정/권한 오류는 읽을 시간을 더
      })
      .catch(function () { if (isSkip) flash("miss"); show("Mac의 server.py가 꺼져 있거나 Wi-Fi가 다릅니다", "err", 5000); })
      .finally(function () { busy = false; btn.classList.remove("busy"); });
  }

  // iOS에서 :active가 불안정해서 눌림 상태를 직접 관리
  document.querySelectorAll("[data-action]").forEach(function (el) {
    el.addEventListener("pointerdown", function () { el.classList.add("down"); });
    ["pointerup", "pointercancel", "pointerleave"].forEach(function (e) {
      el.addEventListener(e, function () { el.classList.remove("down"); });
    });
    el.addEventListener("click", function () { send(el); });
  });

  // 에피소드 목록
  var sheet = document.getElementById("sheet");
  var list = document.getElementById("list");
  var title = document.getElementById("showtitle");
  var epsBtn = document.getElementById("eps");

  function listMessage(text) {
    list.innerHTML = "";
    var d = document.createElement("p");
    d.id = "listmsg"; d.textContent = text;
    list.appendChild(d);
  }
  function openSheet() { sheet.classList.add("open"); document.getElementById("close").focus(); }
  function closeSheet() { sheet.classList.remove("open"); epsBtn.focus(); }

  epsBtn.addEventListener("pointerdown", function () { epsBtn.classList.add("down"); });
  ["pointerup", "pointercancel", "pointerleave"].forEach(function (e) {
    epsBtn.addEventListener(e, function () { epsBtn.classList.remove("down"); });
  });
  epsBtn.addEventListener("click", function () {
    if (navigator.vibrate) navigator.vibrate(30);
    title.textContent = "에피소드";
    listMessage("불러오는 중");
    openSheet();
    fetch("/episodes", { method: "POST" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) { listMessage(REASON[d.reason] || d.reason); return; }
        title.textContent = d.show || "에피소드";
        list.innerHTML = "";
        var current = null;
        d.seasons.forEach(function (s) {
          var h = document.createElement("h3");
          h.textContent = s.title;
          list.appendChild(h);
          s.episodes.forEach(function (e) {
            var b = document.createElement("button");
            b.className = "ep" + (e.current ? " now" : "");
            var n = document.createElement("b"); n.textContent = e.n;
            var t = document.createElement("span"); t.textContent = e.title;
            b.appendChild(n); b.appendChild(t);
            if (e.current) { b.setAttribute("aria-current", "true"); current = b; }
            b.addEventListener("click", function () { goto(e); });
            list.appendChild(b);
          });
        });
        if (current) current.scrollIntoView({ block: "center" });
      })
      .catch(function () { listMessage("Mac의 server.py가 꺼져 있거나 Wi-Fi가 다릅니다"); });
  });
  document.getElementById("close").addEventListener("click", closeSheet);
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeSheet(); });

  function goto(e) {
    if (navigator.vibrate) navigator.vibrate(30);
    fetch("/goto", { method: "POST", headers: { "Content-Type": "application/json" },
                     body: JSON.stringify({ id: e.id }) })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        closeSheet();
        if (d.ok) show(e.n + "화로 이동", "ok", 2000);
        else show(REASON[d.reason] || d.reason, REASON[d.reason] ? "" : "err", 5000);
      })
      .catch(function () { closeSheet(); show("Mac의 server.py가 꺼져 있거나 Wi-Fi가 다릅니다", "err", 5000); });
  }
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, status, ctype, body):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        pages = {"/": HOME_PAGE, "/netflix": NETFLIX_PAGE}
        if self.path in pages:
            self._send(200, "text/html; charset=utf-8", pages[self.path])
        else:
            self._send(404, "text/plain; charset=utf-8", "not found")

    def do_POST(self):
        name = self.path.lstrip("/")
        if name in ACTIONS:
            result = run_action(name)
        elif name == "episodes":
            result = get_episodes()
        elif name == "goto":
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 1024)
                epid = json.loads(self.rfile.read(length) or b"{}").get("id")
            except (ValueError, AttributeError):
                epid = None
            result = goto_episode(epid)
        else:
            result = None
        if result is not None:
            self._send(200, "application/json; charset=utf-8",
                       json.dumps(result, ensure_ascii=False))
        else:
            self._send(404, "text/plain; charset=utf-8", "not found")


def local_ip():
    """같은 Wi-Fi에서 접속할 Mac의 로컬 IP. (UDP connect는 실제로 패킷을 보내지 않음)"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    server = HTTPServer(("0.0.0.0", port), Handler)
    print("넷플릭스 리모컨 실행 중")
    print("  iPhone에서 접속: http://%s:%d" % (local_ip(), port))
    print("  이 Mac에서:     http://localhost:%d" % port)
    print("  종료: Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n종료")
