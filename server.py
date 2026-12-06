#!/usr/bin/env python3
"""넷플릭스·유튜브 리모컨: iPhone에서 Mac Chrome의 넷플릭스/유튜브를 조작.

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

# 재생/일시정지 전환 (결과로 바뀐 뒤 상태를 돌려줌)
TOGGLE_JS = r"""
(function () {
  var p = nfPlayer();
  if (p) { if (p.isPaused()) { p.play(); return "play"; } p.pause(); return "pause"; }
  var v = nfVideo();
  if (v) { if (v.paused) { v.play(); return "play"; } v.pause(); return "pause"; }
  return "no_player";
})();
"""

# 음소거 전환 (결과로 바뀐 뒤 상태를 돌려줌)
MUTE_JS = r"""
(function () {
  var p = nfPlayer();
  if (p) { var m = !p.isMuted(); p.setMuted(m); return m ? "muted" : "unmuted"; }
  var v = nfVideo();
  if (v) { v.muted = !v.muted; return v.muted ? "muted" : "unmuted"; }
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
            var pics = (e.thumbs || []).concat(e.stills || []);
            pics.sort(function (x, y) { return Math.abs(x.w - 480) - Math.abs(y.w - 480); });  // 폰에 맞는 크기
            return { id: id, n: e.seq || ei + 1, title: e.title || "", current: id === now,
                     synopsis: e.synopsis || "", thumb: pics.length ? pics[0].url : "",
                     runtime: e.runtime || 0, watched: (e.bookmark && e.bookmark.offset) || 0 };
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
    # 유튜브처럼 Trusted Types / nonce 보안 정책이 있는 페이지에서도 넣을 수 있게
    # 정책 객체로 감싸고 페이지 스크립트의 nonce를 붙인다.
    return ("(function(){var d=document.documentElement;d.removeAttribute('data-nfr');"
            "var s=document.createElement('script'),code=" + json.dumps(main) + ";"
            "var n=document.querySelector('script[nonce]');if(n&&n.nonce)s.nonce=n.nonce;"
            "if(window.trustedTypes&&trustedTypes.createPolicy){if(!window.__remotePolicy){"
            "window.__remotePolicy=trustedTypes.createPolicy('remote-'+Date.now()+Math.random().toString(36).slice(2),"
            "{createScript:function(x){return x;}});}code=window.__remotePolicy.createScript(code);}"
            "s.textContent=code;d.appendChild(s);s.remove();var r=d.getAttribute('data-nfr');"
            "d.removeAttribute('data-nfr');return r===null?'blocked':r;})();")


# 넷플릭스 내부 API가 필요한 것들은 페이지 안에서 실행
PLAY_JS, PAUSE_JS, TOGGLE_JS, MUTE_JS, BACK10_JS, FWD10_JS, NEXT_JS, PREV_JS, EPISODES_JS = (
    in_page("(function(){" + HELPERS + "return " + js.strip().rstrip(";") + ";})()") for js in
    (PLAY_JS, PAUSE_JS, TOGGLE_JS, MUTE_JS, BACK10_JS, FWD10_JS, NEXT_JS, PREV_JS, EPISODES_JS))

# 진행 막대(위치 ms)와 음량 막대(0~100)는 숫자가 요청에서 오므로,
# 스크립트를 숫자 자리 앞(*_HEAD)과 뒤(*_TAIL)로 나눠 두고
# Python에서 숫자 범위 검사 + AppleScript에서 정수로 변환한 값만 그 사이에 끼운다.
SEEK_HEAD, SEEK_TAIL = in_page("(function(){" + HELPERS + "return " + r"""
(function () {
  var p = nfPlayer(); if (!p) return "no_player";
  var d = p.getDuration ? p.getDuration() : Infinity;
  p.seek(Math.max(0, Math.min(d, __MS__))); return "seek";
})()
""".strip() + ";})()").split("__MS__")

VOLUME_HEAD, VOLUME_TAIL = in_page("(function(){" + HELPERS + "return " + r"""
(function () {
  var n = Math.max(0, Math.min(100, __VOL__)) / 100;
  var p = nfPlayer();
  if (p) { p.setVolume(n); if (n > 0 && p.isMuted()) p.setMuted(false); return "volume"; }
  var v = nfVideo();
  if (v) { v.volume = n; if (n > 0) v.muted = false; return "volume"; }
  return "no_player";
})()
""".strip() + ";})()").split("__VOL__")

# 지금 보는 작품 정보 + 장면: DRM 때문에 영상 캡처는 검게 나오므로, 재생바 미리보기용 장면(트릭플레이, 10초 단위 320x180 JPEG)을 쓴다.
FRAME_JS = in_page("(function(){" + HELPERS + "return " + r"""
(function () {
  var p = nfPlayer(); if (!p) return "no_player";
  var t = p.getCurrentTime(), d = p.getDuration ? p.getDuration() : 0, img = "";
  try {
    var f = p.getTrickPlayFrame(t);
    if (f && f.image && f.image.length) {
      var b = f.image, s = "";
      for (var i = 0; i < b.length; i += 8192) {
        s += String.fromCharCode.apply(null, Array.prototype.slice.call(b, i, i + 8192));
      }
      img = "data:image/jpeg;base64," + btoa(s);
    }
  } catch (e) {}
  var info = { show: "", season: "", n: 0, title: "" };
  try {
    var sh = nfShow(), v = sh.video, now = String(v.currentEpisode || sh.cur);
    info.show = v.title || "";
    (v.seasons || []).forEach(function (se, si) {
      (se.episodes || []).forEach(function (e, ei) {
        if (String(e.id || e.episodeId) === now) {
          info.season = se.longName || se.title || ("시즌 " + (si + 1));
          info.n = e.seq || ei + 1; info.title = e.title || "";
        }
      });
    });
  } catch (e) {}
  return JSON.stringify({ img: img, t: t, d: d, paused: p.isPaused ? p.isPaused() : false, info: info,
                         fs: !!document.fullscreenElement,
                         vol: p.getVolume ? Math.round(p.getVolume() * 100) : 100,
                         muted: p.isMuted ? p.isMuted() : false });
})()
""".strip() + ";})()")

# 경로 → (실행할 JS, 성공으로 볼 결과값들)
ACTIONS = {
    "skip":   (SKIP_JS,   ("intro", "recap", "next", "skip")),
    "play":   (PLAY_JS,   ("play",)),
    "toggle": (TOGGLE_JS, ("play", "pause")),
    "mute":   (MUTE_JS,   ("muted", "unmuted")),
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

NUMBER_APPLESCRIPT = r"""
on run argv
  set num to (item 3 of argv) as integer
  set js to (item 1 of argv) & (num as text) & (item 2 of argv)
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

# 전체화면 전환.
# 켜기: 브라우저는 실제 키 입력 같은 사용자 동작 직후에만 전체화면을 허용한다.
#       그래서 탭을 앞으로 가져와 아무 기능 없는 F13 키를 한 번 보내고(→ 잠깐 허용 상태가 됨),
#       그 사이에 페이지의 전체화면 버튼을 누른다. 'f' 단축키는 한글 입력 상태에서 'ㄹ'이 되어 안 먹으므로 쓰지 않음.
#       → macOS '손쉬운 사용' 권한 필요.
# 해제: 스크립트로 바로 가능해서 키 입력 없이 처리.
FS_STATE_JS = "document.fullscreenElement ? 'on' : 'off';"
# 넷플릭스 전체화면 켜기 (F13 키 직후 실행됨): 넷플릭스 버튼이 보이면 그것, 아니면 플레이어 영역을 직접
NF_FS_ENTER_JS = r"""
(function () {
  var b = document.querySelector('[data-uia="control-fullscreen-enter"]');
  if (b) { b.click(); return "fs_on"; }
  var el = document.querySelector('[data-uia="watch-video"]') || document.querySelector(".watch-video") ||
           document.documentElement;
  el.requestFullscreen(); return "fs_on";
})();
"""
FS_EXIT_JS = "document.exitFullscreen(); 'ok';"
FULLSCREEN_APPLESCRIPT = r"""
on run argv
  set stateJs to item 1 of argv
  set exitJs to item 2 of argv
  set enterJs to item 3 of argv
  if application "Google Chrome" is not running then return "no_netflix_tab"
  tell application "Google Chrome"
    repeat with w in windows
      set i to 0
      repeat with t in tabs of w
        set i to i + 1
        if (URL of t) contains "netflix.com/watch" then
          if ((execute t javascript stateJs) as text) is "on" then
            execute t javascript exitJs
            return "fs_off"
          end if
          if minimized of w then set minimized of w to false
          set active tab index of w to i
          set index of w to 1
          activate
          delay 0.4
          tell application "System Events" to key code 105
          delay 0.15
          return (execute t javascript enterJs) as text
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
    if ("-1719" in stderr or "-25211" in stderr or "keystroke" in stderr
            or "키 입력" in stderr or "손쉬운 사용" in stderr or "assistive" in stderr):
        return ("손쉬운 사용 권한 없음: 시스템 설정 → 개인정보 보호 및 보안 → 손쉬운 사용에서 "
                "서버를 실행한 터미널 앱을 켜세요 (전체화면 켜기에만 필요)")
    if "-1743" in stderr or "Not authorized" in stderr or "권한" in stderr:
        return ("권한 없음: 시스템 설정 → 개인정보 보호 및 보안 → 자동화에서 "
                "터미널의 'Google Chrome' 및 'System Events' 제어를 켜세요")
    if "JavaScript" in stderr or "자바스크립트" in stderr:
        return ("Chrome 설정 꺼짐: Chrome 메뉴 보기 → 개발자 → "
                "'Apple Events의 자바스크립트 허용'을 켜세요")
    return "AppleScript 오류: " + (stderr.strip() or "알 수 없음")


def osascript(script, *args):
    """(결과 문자열, None) 또는 (None, 오류 응답 dict)"""
    try:
        p = subprocess.run(
            ["osascript", "-e", script, *args],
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
    # 썸네일은 넷플릭스 이미지 서버(https) 주소만 통과
    for season in data.get("seasons", []):
        for ep in season.get("episodes", []):
            if not str(ep.get("thumb", "")).startswith("https://"):
                ep["thumb"] = ""
    return {"ok": True, "show": data.get("show", ""), "seasons": data.get("seasons", [])}


def get_frame():
    result, err = osascript(APPLESCRIPT, FRAME_JS)
    if err:
        return err
    try:
        data = json.loads(result)
    except ValueError:
        return {"ok": False, "reason": result}
    return {"ok": True, "image": data.get("img", ""), "time": data.get("t", 0),
            "duration": data.get("d", 0), "paused": bool(data.get("paused")),
            "info": data.get("info") or {}, "fullscreen": bool(data.get("fs")),
            "volume": data.get("vol", 100), "muted": bool(data.get("muted"))}


def toggle_fullscreen():
    result, err = osascript(FULLSCREEN_APPLESCRIPT, FS_STATE_JS, FS_EXIT_JS, NF_FS_ENTER_JS)
    if err:
        return err
    if result in ("fs_on", "fs_off"):
        return {"ok": True, "clicked": result}
    return {"ok": False, "reason": result}


def seek_to(ms):
    # 숫자(정수 ms, 0 ~ 10시간)만 허용
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not 0 <= ms <= 36000000:
        return {"ok": False, "reason": "잘못된 위치"}
    result, err = osascript(NUMBER_APPLESCRIPT, SEEK_HEAD, SEEK_TAIL, str(int(ms)))
    if err:
        return err
    if result == "seek":
        return {"ok": True, "clicked": "seek"}
    return {"ok": False, "reason": result}


def set_volume(vol):
    # 숫자(0 ~ 100)만 허용
    if isinstance(vol, bool) or not isinstance(vol, (int, float)) or not 0 <= vol <= 100:
        return {"ok": False, "reason": "잘못된 음량"}
    result, err = osascript(NUMBER_APPLESCRIPT, VOLUME_HEAD, VOLUME_TAIL, str(int(vol)))
    if err:
        return err
    if result == "volume":
        return {"ok": True, "clicked": "volume"}
    return {"ok": False, "reason": result}


def goto_episode(epid):
    if not (isinstance(epid, str) and re.fullmatch(r"\d{1,12}", epid)):
        return {"ok": False, "reason": "잘못된 에피소드"}
    result, err = osascript(GOTO_APPLESCRIPT, epid)
    if err:
        return err
    if result == "goto":
        return {"ok": True, "clicked": "goto"}
    return {"ok": False, "reason": result}


# ===========================================================================
# 유튜브
# 유튜브 탭(www.youtube.com)의 플레이어(#movie_player)를 페이지 안에서 조작한다.
# 추천 영상은 유튜브 페이지 안에서 홈 피드를 따로 불러오므로(fetch), 탭이 이동하지 않아
# 탐색하는 동안 재생 중인 영상이 멈추지 않는다.
# ===========================================================================

YT_HELPERS = r"""
function ytPlayer() {
  if (location.pathname !== "/watch") return null;
  var p = document.getElementById("movie_player");
  return (p && p.getPlayerState) ? p : null;
}
function ytClick(sel) {
  var b = document.querySelector(sel);
  if (b && b.offsetParent !== null) { b.click(); return true; }
  return false;
}
"""


def yt_in_page(body):
    return in_page("(function(){" + YT_HELPERS + "return " + body.strip().rstrip(";") + ";})()")


YT_STATE_JS = yt_in_page(r"""
(function () {
  var p = ytPlayer(); if (!p) return "no_video";
  var vd = p.getVideoData ? p.getVideoData() : {};
  return JSON.stringify({
    id: vd.video_id || "", title: vd.title || "", channel: vd.author || "",
    t: p.getCurrentTime(), d: p.getDuration(), state: p.getPlayerState(),
    muted: p.isMuted(), vol: p.getVolume(), fs: !!document.fullscreenElement,
    ad: p.classList.contains("ad-showing")
  });
})()
""")

YT_ACTIONS_JS = {
    "toggle": r"""
(function () {
  var p = ytPlayer(); if (!p) return "no_video";
  if (p.getPlayerState() === 1) { p.pauseVideo(); return "pause"; }
  p.playVideo(); return "play";
})()""",
    "back10": r"""
(function () {
  var p = ytPlayer(); if (!p) return "no_video";
  p.seekTo(Math.max(0, p.getCurrentTime() - 10), true); return "back10";
})()""",
    "fwd10": r"""
(function () {
  var p = ytPlayer(); if (!p) return "no_video";
  p.seekTo(Math.min(p.getDuration(), p.getCurrentTime() + 10), true); return "fwd10";
})()""",
    # 광고의 '건너뛰기' 버튼이 나왔을 때만 누른다 (유튜브가 허용하는 건너뛰기)
    "skip": r"""
(function () {
  if (!ytPlayer()) return "no_video";
  if (ytClick(".ytp-skip-ad-button, .ytp-ad-skip-button-modern, .ytp-ad-skip-button")) return "ad_skip";
  return "no_ad_button";
})()""",
    "next": r"""
(function () {
  var p = ytPlayer(); if (!p) return "no_video";
  if (ytClick(".ytp-next-button")) return "next";
  p.nextVideo(); return "next";
})()""",
    # 재생목록이면 이전 버튼, 아니면 이 탭의 이전 페이지(보통 이전 영상)로
    "prev": r"""
(function () {
  if (ytClick(".ytp-prev-button")) return "prev";
  history.back(); return "prev";
})()""",
    "mute": r"""
(function () {
  var p = ytPlayer(); if (!p) return "no_video";
  if (p.isMuted()) { p.unMute(); return "unmuted"; }
  p.mute(); return "muted";
})()""",
}
YT_ACTIONS_JS = {k: yt_in_page(v) for k, v in YT_ACTIONS_JS.items()}
YT_OK = {
    "toggle": ("play", "pause"), "back10": ("back10",), "fwd10": ("fwd10",),
    "skip": ("ad_skip",), "next": ("next",), "prev": ("prev",), "mute": ("muted", "unmuted"),
}
YT_FAIL = ("no_video", "no_youtube_tab", "no_ad_button")

# 숫자 하나가 들어가는 것들 (위치: 초, 음량: 0~100) — 넷플릭스와 같은 방식
YT_SEEK_HEAD, YT_SEEK_TAIL = yt_in_page(r"""
(function () {
  var p = ytPlayer(); if (!p) return "no_video";
  p.seekTo(Math.max(0, Math.min(p.getDuration(), __NUM__)), true); return "seek";
})()""").split("__NUM__")
YT_VOLUME_HEAD, YT_VOLUME_TAIL = yt_in_page(r"""
(function () {
  var p = ytPlayer(); if (!p) return "no_video";
  var n = Math.max(0, Math.min(100, __NUM__));
  p.setVolume(n); if (n > 0 && p.isMuted()) p.unMute(); return "volume";
})()""").split("__NUM__")

# 추천(홈 피드). 비동기 fetch라 시작 스크립트가 결과를 <html data-ytr="...">에 남기고,
# AppleScript가 0.25초마다 읽어서 가져온다. '더 보기' 토큰·이미 본 영상 목록도 페이지 안에 보관(요청 값 아님).
YT_FEED_START = r"""
(function () {
  var root = document.documentElement;
  function done(x) { root.setAttribute("data-ytr", typeof x === "string" ? x : JSON.stringify(x)); }
  function text(x) {
    if (!x) return "";
    if (typeof x === "string") return x;
    if (x.simpleText) return x.simpleText;
    if (x.content) return x.content;
    if (x.runs) return x.runs.map(function (r) { return r.text; }).join("");
    return "";
  }
  function findDuration(o) {
    var found = "";
    (function walk(v) {
      if (found || !v || typeof v !== "object") return;
      if (typeof v.text === "string" && /^\d{1,2}(:\d{2}){1,2}$/.test(v.text)) { found = v.text; return; }
      for (var k in v) walk(v[k]);
    })(o);
    return found;
  }
  function fromVideoRenderer(v) {
    return { id: v.videoId, title: text(v.title), channel: text(v.ownerText || v.longBylineText || v.shortBylineText),
             meta: [text(v.shortViewCountText || v.viewCountText), text(v.publishedTimeText)].filter(Boolean).join(" · "),
             dur: text(v.lengthText) };
  }
  function fromLockup(l) {
    var m = (l.metadata || {}).lockupMetadataViewModel || {};
    var rows = (((m.metadata || {}).contentMetadataViewModel || {}).metadataRows) || [];
    // 행이 몇 개든 칸을 차례로 모아서: 첫 칸은 채널, 나머지는 조회수·업로드 시기
    var parts = [];
    rows.forEach(function (r) {
      (r.metadataParts || []).forEach(function (p) {
        var t = parts.length ? (p.accessibilityLabel || text(p.text)) : text(p.text);
        if (t) parts.push(t);
      });
    });
    return { id: l.contentId, title: text(m.title), channel: parts[0] || "",
             meta: parts.slice(1).join(" · "), dur: findDuration(l.contentImage) };
  }
  function parse(j) {
    // 다음 쪽 토큰은 목록 끝의 continuationItemRenderer 것만 쓴다
    // (위쪽 필터 칩 '실시간' 등에도 토큰이 있어서 아무거나 집으면 엉뚱한 목록이 나옴)
    var out = [], seen = {}, cont = "";
    (function walk(v) {
      if (!v || typeof v !== "object") return;
      if (Array.isArray(v)) { v.forEach(walk); return; }
      if (v.videoRenderer && v.videoRenderer.videoId) {
        var a = fromVideoRenderer(v.videoRenderer);
        if (!seen[a.id]) { seen[a.id] = 1; out.push(a); }
        return;
      }
      if (v.lockupViewModel && /VIDEO/.test(v.lockupViewModel.contentType || "")) {
        var b = fromLockup(v.lockupViewModel);
        if (b.id && !seen[b.id]) { seen[b.id] = 1; out.push(b); }
        return;
      }
      if (v.continuationItemRenderer) {
        var c = v.continuationItemRenderer.continuationEndpoint || {};
        if (c.continuationCommand && c.continuationCommand.token) cont = c.continuationCommand.token;
        return;
      }
      if (v.chipCloudRenderer || v.feedFilterChipBarRenderer) return;
      for (var k in v) walk(v[k]);
    })(j);
    return { videos: out, cont: cont };
  }
  function sha1(s) {
    return crypto.subtle.digest("SHA-1", new TextEncoder().encode(s)).then(function (b) {
      return Array.prototype.map.call(new Uint8Array(b), function (x) { return ("0" + x.toString(16)).slice(-2); }).join("");
    });
  }
  function cookie(name) {
    var m = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
    return m ? m[1] : "";
  }
  function api(endpoint, extra) {
    var body = { context: ytcfg.get("INNERTUBE_CONTEXT") };
    for (var k in extra) body[k] = extra[k];
    var sid = cookie("SAPISID") || cookie("__Secure-3PAPISID");
    var ts = Math.floor(Date.now() / 1000);
    return (sid ? sha1(ts + " " + sid + " " + location.origin) : Promise.resolve(""))
      .then(function (h) {
        var headers = { "Content-Type": "application/json", "X-Origin": location.origin,
                        "X-Goog-AuthUser": String(ytcfg.get("SESSION_INDEX") || 0) };
        if (h) headers["Authorization"] = "SAPISIDHASH " + ts + "_" + h;
        return fetch("/youtubei/v1/" + endpoint + "?prettyPrint=false", {
          method: "POST", credentials: "include", headers: headers, body: JSON.stringify(body) });
      })
      .then(function (r) { return r.json(); })
      .then(parse);
  }
  // 이미 보여준 영상은 빼고 모은다. 모자라면 다음 쪽을 몇 번 더 받아 채운다.
  function collect(endpoint, first, seen, want, pages) {
    var got = [];
    function step(extra, left) {
      return api(endpoint, extra).then(function (res) {
        res.videos.forEach(function (v) { if (!seen[v.id]) { seen[v.id] = 1; got.push(v); } });
        window.__remoteFeed.cont = res.cont;
        if (got.length < want && res.cont && left > 1) return step({ continuation: res.cont }, left - 1);
        return { videos: got, more: !!res.cont };
      });
    }
    return step(first, pages);
  }
  // 검색어는 16진수(0-9a-f)로만 들어온다 → 여기서 글자로 되돌린다
  function unhex(h) {
    var b = new Uint8Array(h.length / 2);
    for (var i = 0; i < b.length; i++) b[i] = parseInt(h.substr(i * 2, 2), 16);
    return new TextDecoder().decode(b);
  }
  root.setAttribute("data-ytr", "pending");
  try {
    if (!window.ytcfg || !ytcfg.get || !ytcfg.get("INNERTUBE_CONTEXT")) { done("not_ready"); return "started"; }
    var MODE = "__MODE__", Q = "__Q__";
    var F = window.__remoteFeed || (window.__remoteFeed = { kind: "browse", cont: "", homeSeen: {}, searchSeen: {} });
    var job;
    if (MODE === "home") {
      // 새로고침할 때마다 이전에 보여준 것 말고 새 추천으로
      F.kind = "browse";
      job = collect("browse", { browseId: "FEwhat_to_watch" }, F.homeSeen, 16, 4).then(function (r) {
        if (r.videos.length) return r;
        F.homeSeen = {};  // 추천을 다 돌았으면 처음부터 다시
        return collect("browse", { browseId: "FEwhat_to_watch" }, F.homeSeen, 16, 1);
      });
    } else if (MODE === "search") {
      if (!/^([0-9a-f]{2}){1,200}$/.test(Q)) { done("error:bad_query"); return "started"; }
      F.kind = "search"; F.searchSeen = {};
      job = collect("search", { query: unhex(Q) }, F.searchSeen, 10, 2);
    } else {
      if (!F.cont) { done({ videos: [], more: false }); return "started"; }
      job = collect(F.kind, { continuation: F.cont }, F.kind === "search" ? F.searchSeen : F.homeSeen, 8, 3);
    }
    job.then(done).catch(function (e) { done("error:" + e); });
  } catch (e) { done("error:" + e); }
  return "started";
})()"""
# 시작 스크립트. 검색어 자리(__Q__)는 숫자처럼 앞/뒤로 나눠 두고, 검사한 16진수만 끼운다.
YT_FEED_HEAD, YT_FEED_TAIL = yt_in_page(YT_FEED_START.replace("__MODE__", "home")).split("__Q__")
YT_MORE_HEAD, YT_MORE_TAIL = yt_in_page(YT_FEED_START.replace("__MODE__", "more")).split("__Q__")
YT_SEARCH_HEAD, YT_SEARCH_TAIL = yt_in_page(YT_FEED_START.replace("__MODE__", "search")).split("__Q__")
YT_READ_JS = r"""
(function () {
  var d = document.documentElement, r = d.getAttribute("data-ytr");
  if (r === null || r === "pending") return "pending";
  d.removeAttribute("data-ytr");
  return r;
})();
"""

# 유튜브 탭 찾기: 재생 중인 영상 탭(/watch)을 먼저, 없으면 아무 유튜브 탭.
_YT_FIND = r"""
  set target to missing value
  tell application "Google Chrome"
    repeat with passNo from 1 to 2
      if passNo is 1 then
        set needle to "://www.youtube.com/watch"
      else
        set needle to "://www.youtube.com/"
      end if
      repeat with w in windows
        repeat with t in tabs of w
          if target is missing value and (URL of t) contains needle then set target to contents of t
        end repeat
      end repeat
    end repeat
  end tell
"""

# 버튼 동작 / 상태 읽기 (재생 중인 영상 탭에서만)
YT_APPLESCRIPT = r"""
on run argv
  set js to item 1 of argv
  if application "Google Chrome" is not running then return "no_youtube_tab"
  tell application "Google Chrome"
    repeat with w in windows
      repeat with t in tabs of w
        if (URL of t) contains "://www.youtube.com/watch" then
          return (execute t javascript js) as text
        end if
      end repeat
    end repeat
  end tell
  return "no_youtube_tab"
end run
"""

# 전체화면 켜기 (F13 키 직후 실행됨): 유튜브 전체화면 버튼, 없으면 플레이어를 직접
YT_FS_ENTER_JS = yt_in_page(r"""
(function () {
  if (ytClick(".ytp-fullscreen-button")) return "fs_on";
  var p = document.getElementById("movie_player");
  if (p && p.requestFullscreen) { p.requestFullscreen(); return "fs_on"; }
  return "no_video";
})()""")

YT_NUMBER_APPLESCRIPT = NUMBER_APPLESCRIPT.replace("netflix.com/watch", "://www.youtube.com/watch") \
                                          .replace("no_netflix_tab", "no_youtube_tab")
YT_FULLSCREEN_APPLESCRIPT = FULLSCREEN_APPLESCRIPT.replace("netflix.com/watch", "://www.youtube.com/watch") \
                                                  .replace("no_netflix_tab", "no_youtube_tab")

# 추천 불러오기: 유튜브 탭이 하나도 없으면 Chrome에 유튜브 홈 탭을 연다("opened").
YT_FEED_APPLESCRIPT = r"""
on run argv
  set q to item 4 of argv
  repeat with c in characters of q
    if "0123456789abcdef" does not contain (c as text) then return "bad_query"
  end repeat
  set startJs to (item 1 of argv) & q & (item 2 of argv)
  set readJs to item 3 of argv
  if application "Google Chrome" is not running then return "no_chrome"
""" + _YT_FIND + r"""
  tell application "Google Chrome"
    if target is missing value then
      if (count of windows) is 0 then make new window
      tell front window to make new tab with properties {URL:"https://www.youtube.com/"}
      return "opened"
    end if
    if loading of target then return "not_ready"
    execute target javascript startJs
    repeat 48 times
      delay 0.25
      set r to (execute target javascript readJs) as text
      if r is not "pending" then return r
    end repeat
  end tell
  return "timeout"
end run
"""

# 영상 고르기: 영상 ID(형식 검사함)를 인자로 받아 유튜브 탭 주소만 바꾼다. 탭이 없으면 새로 연다.
YT_PLAY_APPLESCRIPT = r"""
on run argv
  set vid to item 1 of argv
  set u to "https://www.youtube.com/watch?v=" & vid
  if application "Google Chrome" is not running then
    tell application "Google Chrome" to activate
    delay 1
  end if
""" + _YT_FIND + r"""
  tell application "Google Chrome"
    if target is missing value then
      if (count of windows) is 0 then make new window
      tell front window to make new tab with properties {URL:u}
    else
      set URL of target to u
    end if
  end tell
  return "goto"
end run
"""

YT_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")


def yt_action(name):
    result, err = osascript(YT_APPLESCRIPT, YT_ACTIONS_JS[name])
    if err:
        return err
    if result in YT_OK[name]:
        return {"ok": True, "clicked": result}
    if result in YT_FAIL:
        return {"ok": False, "reason": result}
    return {"ok": False, "reason": "알 수 없는 결과: " + result}


def yt_state():
    result, err = osascript(YT_APPLESCRIPT, YT_STATE_JS)
    if err:
        return err
    try:
        d = json.loads(result)
    except ValueError:
        return {"ok": False, "reason": result}
    vid = d.get("id", "")
    return {"ok": True, "id": vid if YT_ID_RE.fullmatch(vid) else "", "title": d.get("title", ""),
            "channel": d.get("channel", ""), "time": d.get("t", 0), "duration": d.get("d", 0),
            "paused": d.get("state") != 1, "muted": bool(d.get("muted")),
            "volume": d.get("vol", 100), "fullscreen": bool(d.get("fs")), "ad": bool(d.get("ad"))}


def yt_feed(mode="home", query=""):
    """mode: home(새 추천) / more(이어서) / search(검색).
    검색어는 UTF-8 16진수로 바꿔 0-9a-f 글자만 스크립트 자리에 끼운다(스크립트로 해석될 수 없음)."""
    if mode == "search":
        if not isinstance(query, str) or not query.strip() or len(query) > 100:
            return {"ok": False, "reason": "검색어를 입력하세요"}
        q = query.strip().encode("utf-8").hex()
        if len(q) > 400:
            return {"ok": False, "reason": "검색어가 너무 김"}
        head, tail = YT_SEARCH_HEAD, YT_SEARCH_TAIL
    else:
        q = ""
        head, tail = (YT_MORE_HEAD, YT_MORE_TAIL) if mode == "more" else (YT_FEED_HEAD, YT_FEED_TAIL)
    result, err = osascript(YT_FEED_APPLESCRIPT, head, tail, YT_READ_JS, q)
    if err:
        return err
    if result in ("opened", "not_ready", "timeout", "no_chrome", "bad_query"):
        return {"ok": False, "reason": "yt_" + result}
    try:
        d = json.loads(result)
    except ValueError:
        return {"ok": False, "reason": "추천을 읽지 못함: " + result[:80]}
    videos = [v for v in d.get("videos", []) if YT_ID_RE.fullmatch(str(v.get("id", "")))]
    return {"ok": True, "videos": videos, "more": bool(d.get("more"))}


def yt_play(vid):
    if not (isinstance(vid, str) and YT_ID_RE.fullmatch(vid)):
        return {"ok": False, "reason": "잘못된 영상"}
    result, err = osascript(YT_PLAY_APPLESCRIPT, vid)
    if err:
        return err
    return {"ok": True, "clicked": "goto"} if result == "goto" else {"ok": False, "reason": result}


def _number(value, low, high):
    return (not isinstance(value, bool) and isinstance(value, (int, float)) and low <= value <= high)


def yt_seek(sec):
    if not _number(sec, 0, 86400):
        return {"ok": False, "reason": "잘못된 위치"}
    result, err = osascript(YT_NUMBER_APPLESCRIPT, YT_SEEK_HEAD, YT_SEEK_TAIL, str(int(sec)))
    if err:
        return err
    return {"ok": True, "clicked": "seek"} if result == "seek" else {"ok": False, "reason": result}


def yt_volume(vol):
    if not _number(vol, 0, 100):
        return {"ok": False, "reason": "잘못된 음량"}
    result, err = osascript(YT_NUMBER_APPLESCRIPT, YT_VOLUME_HEAD, YT_VOLUME_TAIL, str(int(vol)))
    if err:
        return err
    return {"ok": True, "clicked": "volume"} if result == "volume" else {"ok": False, "reason": result}


def yt_fullscreen():
    result, err = osascript(YT_FULLSCREEN_APPLESCRIPT, FS_STATE_JS, FS_EXIT_JS, YT_FS_ENTER_JS)
    if err:
        return err
    if result in ("fs_on", "fs_off"):
        return {"ok": True, "clicked": result}
    return {"ok": False, "reason": result}


# 첫 화면: 리모컨 고르기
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

  /* 로고 (각 회사 공식 서버의 공식 로고 파일). 못 불러오면 글자 이름을 대신 보여줌 */
  .choice:has(.logo) { justify-content: center; align-items: center; text-align: center; gap: 12px; }
  .logo { display: block; height: clamp(44px, 13vw, 64px); width: auto; max-width: 80%; }
  .choice strong { display: none; }
  .choice.no-logo strong { display: block; }
  .choice.no-logo .logo { display: none; }

  /* 넷플릭스: 로고 규정대로 검은 바탕 */
  .netflix {
    background: linear-gradient(180deg, #1c1c1c 0%, #000 55%);
    color: #fff;
    box-shadow:
      0 var(--travel) 0 #3a0a0d,
      0 calc(var(--travel) + 18px) 50px rgba(229, 9, 20, .18),
      inset 0 2px 0 rgba(255, 255, 255, .12);
  }
  .netflix span { color: #b3b3b3; }
  .netflix.down { transform: translateY(var(--travel));
    box-shadow: 0 0 0 #3a0a0d, inset 0 2px 0 rgba(255, 255, 255, .1); }

  /* 유튜브: 유튜브 다크 화면 색 */
  .youtube {
    background: linear-gradient(180deg, #2a2a2a 0%, #0f0f0f 55%);
    color: #fff;
    box-shadow:
      0 var(--travel) 0 #000,
      0 calc(var(--travel) + 18px) 50px rgba(255, 0, 0, .12),
      inset 0 2px 0 rgba(255, 255, 255, .12);
  }
  .youtube span { color: #aaa; }
  .youtube.down { transform: translateY(var(--travel)); box-shadow: 0 0 0 #000; }
  .choice:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 6px; }

  @media (prefers-reduced-motion: reduce) { .choice { transition: none; } }
</style>
</head>
<body>
<h1>무엇을 조작할까요?</h1>
<a class="choice netflix" href="/netflix" aria-label="넷플릭스">
  <img class="logo" src="https://upload.wikimedia.org/wikipedia/commons/0/08/Netflix_2015_logo.svg" alt="" onerror="this.parentNode.classList.add('no-logo')">
  <strong>넷플릭스</strong>
  <span>Mac Chrome에서 재생 중</span>
</a>
<a class="choice youtube" href="/youtube" aria-label="유튜브">
  <img class="logo" src="https://www.gstatic.com/youtube/img/branding/youtubelogo/svg/youtubelogo_dark.svg" alt="" onerror="this.parentNode.classList.add('no-logo')">
  <strong>유튜브</strong>
  <span>추천 영상 고르고 조작하기</span>
</a>
<script>
  document.querySelectorAll(".choice").forEach(function (n) {
    n.addEventListener("pointerdown", function () { n.classList.add("down"); });
    ["pointerup", "pointercancel", "pointerleave"].forEach(function (e) {
      n.addEventListener(e, function () { n.classList.remove("down"); });
    });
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
  body { height: 100dvh; }
  body {
    background: radial-gradient(120% 80% at 50% 38%, #1d2246 0%, var(--night) 55%, var(--night-deep) 100%);
    color: var(--mist);
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", sans-serif;
    touch-action: manipulation; -webkit-user-select: none; user-select: none;
    -webkit-touch-callout: none; overflow: hidden;
    display: flex; flex-direction: column;
    padding: calc(env(safe-area-inset-top) + 8px) 22px calc(env(safe-area-inset-bottom) + 18px);
  }

  #back { align-self: flex-start; min-height: 40px; display: flex; align-items: center;
    padding: 0 4px; margin-bottom: 6px; flex-shrink: 0; color: var(--mist); font-size: 16px; font-weight: 600;
    text-decoration: none; }
  #back:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 2px; border-radius: 8px; }

  /* 지금 보는 장면: 화면 위쪽의 주인공 */
  #now { flex-shrink: 0; }
  #thumb { position: relative; width: 100%; aspect-ratio: 16 / 9; border-radius: 24px; overflow: hidden;
    background: #1b2047; box-shadow: inset 0 0 0 1px rgba(169, 176, 214, .12), 0 18px 40px rgba(0, 0, 0, .35); }
  #thumb img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  #thumb img[src=""] { display: none; }
  #empty { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
    padding: 20px; text-align: center; font-size: 15px; color: var(--mist); }
  #now.has-shot #empty { display: none; }
  #paused { position: absolute; inset: 0; display: none; align-items: center; justify-content: center;
    background: rgba(10, 13, 34, .45); }
  #paused svg { width: 18%; fill: #fff; }
  #now.is-paused #paused { display: flex; }

  /* 진행 막대: 끌어서 이동 */
  #seek { -webkit-appearance: none; appearance: none; display: block; width: 100%; height: 36px;
    margin: 8px 0 0; background: transparent; touch-action: none; cursor: pointer;
    --pct: 0%; }
  #seek::-webkit-slider-runnable-track { height: 6px; border-radius: 3px;
    background: linear-gradient(90deg, var(--amber) var(--pct), #2b3166 var(--pct)); }
  #seek::-moz-range-track { height: 6px; border-radius: 3px;
    background: linear-gradient(90deg, var(--amber) var(--pct), #2b3166 var(--pct)); }
  #seek::-webkit-slider-thumb { -webkit-appearance: none; width: 22px; height: 22px; margin-top: -8px;
    border-radius: 50%; background: var(--amber-lit); box-shadow: 0 2px 8px rgba(0, 0, 0, .45); }
  #seek::-moz-range-thumb { width: 22px; height: 22px; border: none; border-radius: 50%; background: var(--amber-lit); }
  #seek.dragging::-webkit-slider-thumb { transform: scale(1.25); }
  #seek:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 2px; border-radius: 8px; }
  #times { display: flex; justify-content: space-between; margin-top: -4px;
    font-size: 13px; font-weight: 600; color: var(--mist); font-variant-numeric: tabular-nums; }
  #seek.dragging + #times #cur { color: var(--amber-lit); }

  #show { margin: 12px 0 2px; font-size: 18px; font-weight: 800; letter-spacing: -0.02em; line-height: 1.3;
    color: #fff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #ep { margin: 0; font-size: 15px; line-height: 1.35; color: var(--mist);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

  /* 음량: 음소거 키 + 막대 */
  #volrow { display: flex; align-items: center; gap: 12px; margin-top: 12px; }
  #mute { flex-shrink: 0; width: 44px; height: 44px; border: none; border-radius: 22px; cursor: pointer;
    background: #252b5c; color: #dfe3ff; display: flex; align-items: center; justify-content: center;
    box-shadow: 0 4px 0 #0e1230; transition: transform .07s, box-shadow .07s; }
  #mute.down { transform: translateY(4px); box-shadow: 0 0 0 #0e1230; }
  #mute svg { width: 22px; height: 22px; fill: currentColor; }
  #mute .i-off { display: none; }
  #mute.muted { background: var(--rose); color: var(--ink); }
  #mute.muted .i-on { display: none; }
  #mute.muted .i-off { display: block; }
  #mute:focus-visible, #vol:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 2px; }
  #vol { -webkit-appearance: none; appearance: none; flex: 1; height: 36px; margin: 0;
    background: transparent; touch-action: none; cursor: pointer; --pct: 100%; }
  #vol::-webkit-slider-runnable-track { height: 6px; border-radius: 3px;
    background: linear-gradient(90deg, #dfe3ff var(--pct), #2b3166 var(--pct)); }
  #vol::-moz-range-track { height: 6px; border-radius: 3px;
    background: linear-gradient(90deg, #dfe3ff var(--pct), #2b3166 var(--pct)); }
  #vol::-webkit-slider-thumb { -webkit-appearance: none; width: 20px; height: 20px; margin-top: -7px;
    border-radius: 50%; background: #fff; box-shadow: 0 2px 8px rgba(0, 0, 0, .45); }
  #vol::-moz-range-thumb { width: 20px; height: 20px; border: none; border-radius: 50%; background: #fff; }
  #volrow.muted #vol { opacity: .4; }
  #volnum { width: 3ch; text-align: right; font-size: 13px; font-weight: 600; color: var(--mist);
    font-variant-numeric: tabular-nums; }

  #msg {
    flex-shrink: 0; height: 40px; margin-top: auto;
    display: flex; align-items: center; justify-content: center; text-align: center;
    font-size: 18px; font-weight: 600; line-height: 1.4; letter-spacing: -0.01em;
    opacity: 0; transition: opacity .2s;
  }
  #msg.on { opacity: 1; }
  #msg.ok { color: var(--amber-lit); }
  #msg.err { color: var(--rose); font-size: 15px; font-weight: 500; }

  /* 아래쪽 작은 키들: 같은 리모컨의 어두운 고무 키 */
  #pad { display: grid; grid-template-columns: repeat(12, 1fr); gap: 12px 10px;
    padding-bottom: 8px; flex-shrink: 0; }
  .key {
    height: clamp(64px, 10vh, 96px); border: none; border-radius: 20px; cursor: pointer;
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
  /* 건너뛰기는 가장 자주 쓰니 호박색 키로 */
  .key.amber { background: linear-gradient(180deg, var(--amber-lit) 0%, var(--amber) 45%, #eaa82c 100%);
    color: var(--ink); box-shadow: 0 7px 0 var(--amber-side), inset 0 1px 0 rgba(255, 255, 255, .5); }
  .key.amber span { color: var(--ink); font-weight: 800; }
  .key.amber.down { box-shadow: 0 0 0 var(--amber-side), inset 0 1px 0 rgba(255, 255, 255, .4); }
  #fs .i-exit { display: none; }
  #fs.on .i-exit { display: block; }
  #fs.on .i-enter { display: none; }
  #toggle .i-play { display: none; }
  #toggle.paused .i-play { display: block; }
  #toggle.paused .i-pause { display: none; }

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
  #close:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 2px; }
  #list { flex: 1; overflow-y: auto; -webkit-overflow-scrolling: touch; padding: 0 16px 24px; }
  #list h3 { position: sticky; top: 0; margin: 0; padding: 14px 6px 8px; background: var(--night);
    font-size: 15px; font-weight: 700; color: var(--mist); }
  /* 회차: 누르면 그 자리에서 펼쳐짐 */
  .ep { margin-bottom: 8px; border-radius: 18px; background: #1b2047; overflow: hidden; }
  .ep.now { box-shadow: inset 0 0 0 2px var(--amber); }
  .ep-head { display: flex; align-items: baseline; gap: 14px; width: 100%; min-height: 56px;
    padding: 15px 16px; border: none; background: none; color: #dfe3ff; font: inherit;
    text-align: left; cursor: pointer; }
  .ep-head b { min-width: 2ch; font-size: 17px; font-weight: 800; color: var(--mist); font-variant-numeric: tabular-nums; }
  .ep.now .ep-head b { color: var(--amber); }
  .ep-head .t { flex: 1; font-size: 16px; line-height: 1.35; }
  .ep-head .m { font-size: 13px; color: var(--mist); white-space: nowrap; }
  .ep-head .chev { width: 16px; height: 16px; fill: var(--mist); align-self: center;
    transition: transform .25s; }
  .ep.open .ep-head .chev { transform: rotate(180deg); }
  .ep-head:active { background: rgba(255, 255, 255, .04); }
  .ep-body { display: grid; grid-template-rows: 0fr; transition: grid-template-rows .28s cubic-bezier(.2, .8, .2, 1); }
  .ep.open .ep-body { grid-template-rows: 1fr; }
  .ep-inner { overflow: hidden; }
  .ep-pad { padding: 0 16px 16px; }
  .ep-pic { position: relative; aspect-ratio: 16 / 9; border-radius: 12px; overflow: hidden; background: #252b5c; }
  .ep-pic img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .ep-pic .w { position: absolute; left: 0; right: 0; bottom: 0; height: 4px; background: rgba(0, 0, 0, .45); }
  .ep-pic .w i { display: block; height: 100%; background: var(--amber); }
  .ep-syn { margin: 12px 2px 14px; font-size: 15px; line-height: 1.55; color: #c9cee9; }
  .ep-play { display: flex; align-items: center; justify-content: center; gap: 8px; width: 100%; height: 52px;
    border: none; border-radius: 14px; cursor: pointer; font: inherit; font-size: 17px; font-weight: 800;
    background: linear-gradient(180deg, var(--amber-lit) 0%, var(--amber) 50%, #eaa82c 100%); color: var(--ink);
    box-shadow: 0 5px 0 var(--amber-side); transition: transform .07s, box-shadow .07s; }
  .ep-play:active { transform: translateY(5px); box-shadow: 0 0 0 var(--amber-side); }
  .ep-play svg { width: 20px; height: 20px; fill: currentColor; }
  .ep-head:focus-visible, .ep-play:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: -3px; }
  #listmsg { padding: 40px 22px; text-align: center; font-size: 17px; color: var(--mist); }
  .key.down { transform: translateY(7px); box-shadow: 0 0 0 #0e1230, inset 0 1px 0 rgba(255, 255, 255, .1); }
  .key:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 4px; }

  @media (prefers-reduced-motion: reduce) {
    #msg, .key, #sheet, .ep-body, .ep-head .chev, .ep-play, #mute { transition: none; }
  }
</style>
</head>
<body>
<a id="back" href="/">‹ 처음으로</a>
<section id="now" aria-label="지금 보는 것">
  <div id="thumb">
    <img id="shot" src="" alt="">
    <p id="empty">넷플릭스 확인 중</p>
    <div id="paused" aria-hidden="true"><svg viewBox="0 0 24 24"><rect x="5.5" y="4" width="4.5" height="16" rx="1.4"/><rect x="14" y="4" width="4.5" height="16" rx="1.4"/></svg></div>
  </div>
  <input id="seek" type="range" min="0" max="0" step="1000" value="0" aria-label="재생 위치">
  <div id="times"><span id="cur">0:00</span><span id="dur">0:00</span></div>
  <p id="show"></p>
  <p id="ep"></p>
  <div id="volrow">
    <button id="mute" data-action="mute" aria-label="음소거">
      <svg class="i-on" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9.5h3.2L11.6 5.6A.9.9 0 0 1 13 6.3v11.4a.9.9 0 0 1-1.4.7L7.2 14.5H4a1 1 0 0 1-1-1v-3a1 1 0 0 1 1-1z"/><path d="M15.6 8.4a1 1 0 0 1 1.4.1 5.4 5.4 0 0 1 0 7 1 1 0 1 1-1.5-1.3 3.4 3.4 0 0 0 0-4.4 1 1 0 0 1 .1-1.4z"/><path d="M18.2 5.6a1 1 0 0 1 1.4 0 9.2 9.2 0 0 1 0 12.8 1 1 0 1 1-1.4-1.4 7.2 7.2 0 0 0 0-10 1 1 0 0 1 0-1.4z"/></svg>
      <svg class="i-off" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9.5h3.2L11.6 5.6A.9.9 0 0 1 13 6.3v11.4a.9.9 0 0 1-1.4.7L7.2 14.5H4a1 1 0 0 1-1-1v-3a1 1 0 0 1 1-1z"/><path d="M16.3 9.3a1 1 0 0 1 1.4 0l1.3 1.3 1.3-1.3a1 1 0 1 1 1.4 1.4L20.4 12l1.3 1.3a1 1 0 0 1-1.4 1.4L19 13.4l-1.3 1.3a1 1 0 0 1-1.4-1.4l1.3-1.3-1.3-1.3a1 1 0 0 1 0-1.4z"/></svg>
    </button>
    <input id="vol" type="range" min="0" max="100" step="1" value="100" aria-label="음량">
    <span id="volnum">100</span>
  </div>
</section>
<div id="msg" role="status" aria-live="polite"></div>
<div id="pad">
  <button class="key" data-action="back10">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4V1L7 5l5 4V6a7 7 0 1 1-7 7H3a9 9 0 1 0 9-9z"/><text x="12" y="16.2" font-size="6.5" font-weight="800" text-anchor="middle">10</text></svg>
    <span>10초 전</span>
  </button>
  <button class="key" id="toggle" data-action="toggle">
    <svg class="i-pause" viewBox="0 0 24 24" aria-hidden="true"><rect x="5.5" y="4" width="4.5" height="16" rx="1.4"/><rect x="14" y="4" width="4.5" height="16" rx="1.4"/></svg>
    <svg class="i-play" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15a1 1 0 0 0 1.5.86l12.4-7.5a1 1 0 0 0 0-1.72L8.5 3.64A1 1 0 0 0 7 4.5z"/></svg>
    <span id="toggleLabel">일시정지</span>
  </button>
  <button class="key amber" data-action="skip">
    <svg viewBox="0 0 120 80" aria-hidden="true"><path d="M6 8 Q6 2 11.5 5 L52 34.6 Q57 38 52 41.4 L11.5 75 Q6 78 6 72 Z"/><path d="M50 8 Q50 2 55.5 5 L96 34.6 Q101 38 96 41.4 L55.5 75 Q50 78 50 72 Z"/><rect x="102" y="4" width="12" height="72" rx="6"/></svg>
    <span>건너뛰기</span>
  </button>
  <button class="key" data-action="fwd10">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4V1l5 4-5 4V6a7 7 0 1 0 7 7h2a9 9 0 1 1-9-9z"/><text x="12" y="16.2" font-size="6.5" font-weight="800" text-anchor="middle">10</text></svg>
    <span>10초 후</span>
  </button>
  <button class="key" data-action="prev">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4.5" y="5" width="2.6" height="14" rx="1.2"/><path d="M19.5 6.2v11.6a.9.9 0 0 1-1.4.74L9.6 12.74a.9.9 0 0 1 0-1.48l8.5-5.8a.9.9 0 0 1 1.4.74z"/></svg>
    <span>이전 화</span>
  </button>
  <button class="key" id="eps">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="3" height="3" rx="1"/><rect x="8" y="5.4" width="13" height="2.2" rx="1.1"/><rect x="3" y="10.5" width="3" height="3" rx="1"/><rect x="8" y="10.9" width="13" height="2.2" rx="1.1"/><rect x="3" y="16" width="3" height="3" rx="1"/><rect x="8" y="16.4" width="13" height="2.2" rx="1.1"/></svg>
    <span>목록</span>
  </button>
  <button class="key" id="fs" data-action="fullscreen">
    <svg class="i-enter" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9V5a1 1 0 0 1 1-1h4a1 1 0 1 1 0 2H6v3a1 1 0 1 1-2 0zm11-4a1 1 0 0 1 1-1h3a1 1 0 0 1 1 1v4a1 1 0 1 1-2 0V6h-2a1 1 0 0 1-1-1zM5 14a1 1 0 0 1 1 1v3h3a1 1 0 1 1 0 2H5a1 1 0 0 1-1-1v-4a1 1 0 0 1 1-1zm14 0a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1h-4a1 1 0 1 1 0-2h3v-3a1 1 0 0 1 1-1z"/></svg>
    <svg class="i-exit" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1H5a1 1 0 1 1 0-2h3V5a1 1 0 0 1 1-1zm6 0a1 1 0 0 1 1 1v3h3a1 1 0 1 1 0 2h-4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1zM4 15a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v4a1 1 0 1 1-2 0v-3H5a1 1 0 0 1-1-1zm10 0a1 1 0 0 1 1-1h4a1 1 0 1 1 0 2h-3v3a1 1 0 1 1-2 0z"/></svg>
    <span id="fsLabel">전체화면</span>
  </button>
  <button class="key" data-action="next">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="16.9" y="5" width="2.6" height="14" rx="1.2"/><path d="M4.5 6.2v11.6a.9.9 0 0 0 1.4.74l8.5-5.8a.9.9 0 0 0 0-1.48l-8.5-5.8a.9.9 0 0 0-1.4.74z"/></svg>
    <span>다음 화</span>
  </button>
</div>
<section id="sheet" role="dialog" aria-modal="true" aria-labelledby="showtitle">
  <header><h2 id="showtitle">에피소드</h2><button id="close" aria-label="닫기">✕</button></header>
  <div id="list"></div>
</section>
<script>
  var msg = document.getElementById("msg");
  var timer = null, busy = false;
  var DONE = {
    intro: "인트로 넘김", recap: "이전 줄거리 넘김", next: "다음 화로 이동", skip: "건너뜀",
    play: "재생", pause: "일시정지", back10: "10초 뒤로", fwd10: "10초 앞으로", prev: "이전 화로 이동",
    fs_on: "전체화면", fs_off: "전체화면 해제", muted: "음소거", unmuted: "음소거 해제"
  };
  var REASON = {
    no_button: "넘길 버튼 없음", no_netflix_tab: "넷플릭스 탭 없음",
    no_player: "재생 중인 영상 없음", no_next: "다음 화 없음", no_prev: "이전 화 없음",
    no_episodes: "에피소드 목록 없음 (영화이거나 목록을 못 읽음)"
  };
  var OFFLINE = "Mac의 server.py가 꺼져 있거나 Wi-Fi가 다릅니다";

  function show(text, kind, ms) {
    msg.textContent = text;
    msg.className = "on " + kind;
    clearTimeout(timer);
    timer = setTimeout(function () { msg.className = kind; }, ms);
  }
  function fail(d) {
    if (REASON[d.reason]) show(REASON[d.reason], "", 2000);
    else show(d.reason, "err", 5000);  // 설정/권한 오류는 읽을 시간을 더
  }

  // 지금 보는 것 + 진행 막대
  var now = document.getElementById("now"), shot = document.getElementById("shot");
  var emptyEl = document.getElementById("empty");
  var showEl = document.getElementById("show"), epEl = document.getElementById("ep");
  var curEl = document.getElementById("cur"), durEl = document.getElementById("dur");
  var seek = document.getElementById("seek");
  var toggle = document.getElementById("toggle"), toggleLabel = document.getElementById("toggleLabel");
  var fsKey = document.getElementById("fs"), fsLabel = document.getElementById("fsLabel");
  var muteKey = document.getElementById("mute"), volrow = document.getElementById("volrow");
  var vol = document.getElementById("vol"), volnum = document.getElementById("volnum");
  var volDragging = false;
  var state = { time: 0, duration: 0, paused: true, at: 0 };
  var dragging = false, nowBusy = false, nowTimer = null;

  function clock(ms) {
    var s = Math.max(0, Math.floor(ms / 1000)), h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
    s = s % 60;
    return (h ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (s < 10 ? "0" : "") + s;
  }
  function setPaused(paused) {
    state.paused = paused;
    now.classList.toggle("is-paused", paused);
    toggle.classList.toggle("paused", paused);       // 멈춰 있으면 '재생' 키로
    toggleLabel.textContent = paused ? "재생" : "일시정지";
  }
  function setFullscreen(on) {
    fsKey.classList.toggle("on", on);
    fsLabel.textContent = on ? "해제" : "전체화면";
    fsKey.setAttribute("aria-label", on ? "전체화면 해제" : "전체화면");
  }
  function setMuted(m) {
    muteKey.classList.toggle("muted", m); volrow.classList.toggle("muted", m);
    muteKey.setAttribute("aria-label", m ? "음소거 해제" : "음소거");
  }
  function drawVol(v) {
    if (!volDragging) vol.value = v;
    vol.style.setProperty("--pct", v + "%");
    volnum.textContent = v;
  }
  function drawBar(t) {
    var d = state.duration;
    seek.max = d; if (!dragging) seek.value = t;
    seek.style.setProperty("--pct", d ? Math.min(100, t / d * 100) + "%" : "0%");
    curEl.textContent = clock(t); durEl.textContent = clock(d);
  }
  // 서버를 5초마다 부르는 사이에도 막대가 흐르도록 폰에서 시간을 이어서 계산
  setInterval(function () {
    if (dragging || state.paused || !state.duration) return;
    drawBar(Math.min(state.duration, state.time + (Date.now() - state.at)));
  }, 1000);

  function refreshNow() {
    if (nowBusy || document.hidden || dragging) return;
    nowBusy = true;
    fetch("/frame", { method: "POST" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (dragging) return;
        if (!d.ok) {
          shot.src = ""; now.classList.remove("has-shot");
          emptyEl.textContent = REASON[d.reason] || "넷플릭스를 읽지 못함";
          showEl.textContent = ""; epEl.textContent = "";
          state.duration = 0; drawBar(0); setPaused(true);
          return;
        }
        var i = d.info || {};
        if (d.image) { shot.src = d.image; now.classList.add("has-shot"); }
        shot.alt = i.show ? i.show + " 장면" : "";
        showEl.textContent = i.show || "넷플릭스";
        epEl.textContent = i.season ? i.season + " " + i.n + "화" + (i.title ? " " + i.title : "") : "";
        state.time = d.time; state.duration = d.duration; state.at = Date.now();
        setPaused(d.paused);
        drawBar(d.time);
        setFullscreen(d.fullscreen);
        setMuted(d.muted);
        if (!volDragging) drawVol(d.volume);
      })
      .catch(function () {})
      .finally(function () { nowBusy = false; });
  }
  function soon(ms) { clearTimeout(nowTimer); nowTimer = setTimeout(refreshNow, ms || 900); }
  refreshNow();
  setInterval(refreshNow, 5000);
  document.addEventListener("visibilitychange", refreshNow);

  // 진행 막대: 끄는 동안은 시간만 보여주고, 손을 떼면 그 위치로 이동
  seek.addEventListener("input", function () {
    dragging = true; seek.classList.add("dragging");
    drawBar(Number(seek.value));
  });
  seek.addEventListener("change", function () {
    var ms = Number(seek.value);
    if (navigator.vibrate) navigator.vibrate(20);
    fetch("/seek", { method: "POST", headers: { "Content-Type": "application/json" },
                     body: JSON.stringify({ ms: ms }) })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.ok) { state.time = ms; state.at = Date.now(); show(clock(ms) + "로 이동", "ok", 2000); }
        else fail(d);
      })
      .catch(function () { show(OFFLINE, "err", 5000); })
      .finally(function () { dragging = false; seek.classList.remove("dragging"); soon(1200); });
  });

  // 음량 막대: 끄는 동안 숫자만 바꾸고, 손을 떼면 적용
  vol.addEventListener("input", function () { volDragging = true; drawVol(Number(vol.value)); });
  vol.addEventListener("change", function () {
    var v = Number(vol.value);
    fetch("/volume", { method: "POST", headers: { "Content-Type": "application/json" },
                       body: JSON.stringify({ vol: v }) })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.ok) { show("음량 " + v, "ok", 1500); if (v > 0) setMuted(false); }
        else fail(d);
      })
      .catch(function () { show(OFFLINE, "err", 5000); })
      .finally(function () { volDragging = false; soon(1200); });
  });

  // 키들
  function send(el) {
    if (busy) return;
    busy = true;
    if (navigator.vibrate) navigator.vibrate(30);
    fetch("/" + el.dataset.action, { method: "POST" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) { fail(d); return; }
        show(DONE[d.clicked] || d.clicked, "ok", 2000);
        if (d.clicked === "play" || d.clicked === "pause") {
          state.time = Number(seek.value); state.at = Date.now();
          setPaused(d.clicked === "pause");
        }
        if (d.clicked === "fs_on" || d.clicked === "fs_off") setFullscreen(d.clicked === "fs_on");
        if (d.clicked === "muted" || d.clicked === "unmuted") setMuted(d.clicked === "muted");
        soon();
      })
      .catch(function () { show(OFFLINE, "err", 5000); })
      .finally(function () { busy = false; });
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
        list.innerHTML = ""; openItem = null;
        var current = null;
        d.seasons.forEach(function (s) {
          var h = document.createElement("h3");
          h.textContent = s.title;
          list.appendChild(h);
          s.episodes.forEach(function (e) { var item = buildEpisode(e); if (e.current) current = item; });
        });
        if (current) current.scrollIntoView({ block: "center" });
      })
      .catch(function () { listMessage(OFFLINE); });
  });
  document.getElementById("close").addEventListener("click", closeSheet);
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeSheet(); });

  var openItem = null;
  function el(tag, cls, text) {
    var x = document.createElement(tag);
    if (cls) x.className = cls;
    if (text != null) x.textContent = text;
    return x;
  }
  function minutes(sec) { return sec ? Math.round(sec / 60) + "분" : ""; }

  function buildEpisode(e) {
    var item = el("div", "ep" + (e.current ? " now" : ""));
    var head = el("button", "ep-head");
    var bodyId = "ep-" + e.id;
    head.setAttribute("aria-expanded", "false");
    head.setAttribute("aria-controls", bodyId);
    if (e.current) head.setAttribute("aria-current", "true");
    head.appendChild(el("b", "", e.n));
    head.appendChild(el("span", "t", e.title));
    head.appendChild(el("span", "m", e.current ? "보는 중" : minutes(e.runtime)));
    head.insertAdjacentHTML("beforeend", '<svg class="chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M5.3 8.3a1 1 0 0 1 1.4 0L12 13.6l5.3-5.3a1 1 0 1 1 1.4 1.4l-6 6a1 1 0 0 1-1.4 0l-6-6a1 1 0 0 1 0-1.4z"/></svg>');

    var body = el("div", "ep-body"); body.id = bodyId;
    var inner = el("div", "ep-inner"), pad = el("div", "ep-pad");
    var built = false;
    function fill() {  // 펼칠 때 처음 한 번만 그림을 불러옴
      if (built) return; built = true;
      if (e.thumb) {
        var pic = el("div", "ep-pic"), img = el("img");
        img.src = e.thumb; img.alt = e.n + "화 " + e.title;
        img.onerror = function () { pic.remove(); };
        pic.appendChild(img);
        if (e.watched && e.runtime) {
          var w = el("div", "w"), bar = el("i");
          bar.style.width = Math.min(100, e.watched / e.runtime * 100) + "%";
          w.appendChild(bar); pic.appendChild(w);
        }
        pad.appendChild(pic);
      }
      if (e.synopsis) pad.appendChild(el("p", "ep-syn", e.synopsis));
      var play = el("button", "ep-play");
      play.insertAdjacentHTML("beforeend", '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15a1 1 0 0 0 1.5.86l12.4-7.5a1 1 0 0 0 0-1.72L8.5 3.64A1 1 0 0 0 7 4.5z"/></svg>');
      play.appendChild(el("span", "", "지금 재생"));
      play.addEventListener("click", function () { goto(e); });
      pad.appendChild(play);
    }
    inner.appendChild(pad); body.appendChild(inner);
    item.appendChild(head); item.appendChild(body);

    head.addEventListener("click", function () {
      var opening = !item.classList.contains("open");
      if (openItem && openItem !== item) setOpen(openItem, false);
      if (opening) fill();
      setOpen(item, opening);
      if (opening) setTimeout(function () { item.scrollIntoView({ block: "nearest", behavior: "smooth" }); }, 300);
    });
    list.appendChild(item);
    return item;
  }
  function setOpen(item, open) {
    item.classList.toggle("open", open);
    item.querySelector(".ep-head").setAttribute("aria-expanded", open ? "true" : "false");
    openItem = open ? item : (openItem === item ? null : openItem);
  }

  function goto(e) {
    if (navigator.vibrate) navigator.vibrate(30);
    fetch("/goto", { method: "POST", headers: { "Content-Type": "application/json" },
                     body: JSON.stringify({ id: e.id }) })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        closeSheet();
        if (d.ok) { show(e.n + "화로 이동", "ok", 2000); setTimeout(refreshNow, 4000); }
        else show(REASON[d.reason] || d.reason, REASON[d.reason] ? "" : "err", 5000);
      })
      .catch(function () { closeSheet(); show(OFFLINE, "err", 5000); });
  }
</script>
</body>
</html>
"""


# 유튜브 리모컨 화면 (처음엔 추천 영상, 고르면 리모컨)
YOUTUBE_PAGE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="유튜브 리모컨">
<meta name="theme-color" content="#141833">
<title>유튜브 리모컨</title>
<style>
  :root {
    --night: #141833;
    --night-deep: #0a0d22;
    --amber: #f5b841;
    --amber-lit: #ffd677;
    --amber-side: #a9711a;
    --ink: #2b1d05;
    --mist: #a9b0d6;
    --rose: #f59a8b;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; height: 100%; }
  body {
    height: 100dvh;
    background: radial-gradient(120% 80% at 50% 38%, #1d2246 0%, var(--night) 55%, var(--night-deep) 100%);
    color: var(--mist);
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", sans-serif;
    touch-action: manipulation; -webkit-user-select: none; user-select: none;
    -webkit-touch-callout: none; overflow: hidden;
    display: flex; flex-direction: column;
    padding: calc(env(safe-area-inset-top) + 8px) 22px calc(env(safe-area-inset-bottom) + 18px);
  }
  button { font: inherit; }

  #back { align-self: flex-start; min-height: 40px; display: flex; align-items: center;
    padding: 0 4px; margin-bottom: 6px; flex-shrink: 0; color: var(--mist); font-size: 16px; font-weight: 600;
    text-decoration: none; }
  #back:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 2px; border-radius: 8px; }

  /* 지금 보는 영상 */
  #now { flex-shrink: 0; }
  #thumb { position: relative; width: 100%; aspect-ratio: 16 / 9; border-radius: 24px; overflow: hidden;
    background: #1b2047; box-shadow: inset 0 0 0 1px rgba(169, 176, 214, .12), 0 18px 40px rgba(0, 0, 0, .35); }
  #thumb img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  #thumb img[src=""] { display: none; }
  #empty { position: absolute; inset: 0; margin: 0; display: flex; align-items: center; justify-content: center;
    padding: 20px; text-align: center; font-size: 15px; color: var(--mist); }
  #now.has-shot #empty { display: none; }
  #paused { position: absolute; inset: 0; display: none; align-items: center; justify-content: center;
    background: rgba(10, 13, 34, .45); }
  #paused svg { width: 18%; fill: #fff; }
  #now.is-paused #paused { display: flex; }
  #adbadge { position: absolute; top: 12px; left: 12px; display: none; padding: 4px 10px; border-radius: 8px;
    background: var(--amber); color: var(--ink); font-size: 13px; font-weight: 800; }
  #now.is-ad #adbadge { display: block; }

  /* 결과 알림: 화면 높이를 아끼려고 영상 그림 위에 띄움 */
  #msg { position: absolute; left: 50%; bottom: 12px; transform: translateX(-50%); max-width: calc(100% - 24px);
    padding: 8px 14px; border-radius: 12px; background: rgba(10, 13, 34, .82);
    font-size: 15px; font-weight: 700; line-height: 1.35; text-align: center; color: #fff;
    opacity: 0; transition: opacity .2s; pointer-events: none; }
  #msg.on { opacity: 1; }
  #msg.ok { color: var(--amber-lit); }
  #msg.err { color: var(--rose); font-weight: 600; }

  /* 진행 막대 */
  #seek { -webkit-appearance: none; appearance: none; display: block; width: 100%; height: 36px;
    margin: 8px 0 0; background: transparent; touch-action: none; cursor: pointer; --pct: 0%; }
  #seek::-webkit-slider-runnable-track { height: 6px; border-radius: 3px;
    background: linear-gradient(90deg, var(--amber) var(--pct), #2b3166 var(--pct)); }
  #seek::-moz-range-track { height: 6px; border-radius: 3px;
    background: linear-gradient(90deg, var(--amber) var(--pct), #2b3166 var(--pct)); }
  #seek::-webkit-slider-thumb { -webkit-appearance: none; width: 22px; height: 22px; margin-top: -8px;
    border-radius: 50%; background: var(--amber-lit); box-shadow: 0 2px 8px rgba(0, 0, 0, .45); }
  #seek::-moz-range-thumb { width: 22px; height: 22px; border: none; border-radius: 50%; background: var(--amber-lit); }
  #seek.dragging::-webkit-slider-thumb { transform: scale(1.25); }
  #seek:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 2px; border-radius: 8px; }
  #times { display: flex; justify-content: space-between; margin-top: -4px;
    font-size: 13px; font-weight: 600; color: var(--mist); font-variant-numeric: tabular-nums; }
  #seek.dragging + #times #cur { color: var(--amber-lit); }

  #show { margin: 10px 0 2px; font-size: 17px; font-weight: 800; letter-spacing: -0.02em; line-height: 1.3;
    color: #fff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #ep { margin: 0; font-size: 14px; line-height: 1.35; color: var(--mist);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

  /* 음량 */
  #volrow { display: flex; align-items: center; gap: 12px; margin-top: 10px; }
  #mute { flex-shrink: 0; width: 44px; height: 44px; border: none; border-radius: 22px; cursor: pointer;
    background: #252b5c; color: #dfe3ff; display: flex; align-items: center; justify-content: center;
    box-shadow: 0 4px 0 #0e1230; transition: transform .07s, box-shadow .07s; }
  #mute.down { transform: translateY(4px); box-shadow: 0 0 0 #0e1230; }
  #mute svg { width: 22px; height: 22px; fill: currentColor; }
  #mute .i-off { display: none; }
  #mute.muted { background: var(--rose); color: var(--ink); }
  #mute.muted .i-on { display: none; }
  #mute.muted .i-off { display: block; }
  #mute:focus-visible, #vol:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 2px; }
  #vol { -webkit-appearance: none; appearance: none; flex: 1; height: 36px; margin: 0;
    background: transparent; touch-action: none; cursor: pointer; --pct: 100%; }
  #vol::-webkit-slider-runnable-track { height: 6px; border-radius: 3px;
    background: linear-gradient(90deg, #dfe3ff var(--pct), #2b3166 var(--pct)); }
  #vol::-moz-range-track { height: 6px; border-radius: 3px;
    background: linear-gradient(90deg, #dfe3ff var(--pct), #2b3166 var(--pct)); }
  #vol::-webkit-slider-thumb { -webkit-appearance: none; width: 20px; height: 20px; margin-top: -7px;
    border-radius: 50%; background: #fff; box-shadow: 0 2px 8px rgba(0, 0, 0, .45); }
  #vol::-moz-range-thumb { width: 20px; height: 20px; border: none; border-radius: 50%; background: #fff; }
  #volrow.muted #vol { opacity: .4; }
  #volnum { width: 3ch; text-align: right; font-size: 13px; font-weight: 600; color: var(--mist);
    font-variant-numeric: tabular-nums; }

  /* 키 */
  #pad { display: grid; grid-template-columns: repeat(12, 1fr); gap: 12px 10px;
    margin-top: auto; padding: 14px 0 8px; flex-shrink: 0; }
  .key {
    grid-column: span 3; height: clamp(58px, 9vh, 92px); border: none; border-radius: 20px; cursor: pointer;
    background: linear-gradient(180deg, #2f3670 0%, #252b5c 100%);
    color: #dfe3ff; touch-action: manipulation;
    box-shadow: 0 7px 0 #0e1230, inset 0 1px 0 rgba(255, 255, 255, .14);
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 6px;
    transition: transform .07s ease-out, box-shadow .07s ease-out;
  }
  .key.wide { grid-column: span 4; }
  .key.full { grid-column: span 12; height: 54px; flex-direction: row; gap: 10px; }
  .key svg { width: 28px; height: 28px; fill: currentColor; }
  .key.full svg { width: 22px; height: 22px; }
  .key span { font-size: 13px; font-weight: 600; letter-spacing: -0.01em; color: var(--mist); }
  .key.full span { font-size: 16px; font-weight: 700; color: #dfe3ff; }
  .key.down { transform: translateY(7px); box-shadow: 0 0 0 #0e1230, inset 0 1px 0 rgba(255, 255, 255, .1); }
  .key:focus-visible { outline: 3px solid var(--amber-lit); outline-offset: 4px; }
  .key.amber { background: linear-gradient(180deg, var(--amber-lit) 0%, var(--amber) 45%, #eaa82c 100%);
    color: var(--ink); box-shadow: 0 7px 0 var(--amber-side), inset 0 1px 0 rgba(255, 255, 255, .5); }
  .key.amber span { color: var(--ink); font-weight: 800; }
  .key.amber.down { box-shadow: 0 0 0 var(--amber-side), inset 0 1px 0 rgba(255, 255, 255, .4); }
  #toggle .i-play { display: none; }
  #toggle.paused .i-play { display: block; }
  #toggle.paused .i-pause { display: none; }
  #fs .i-exit { display: none; }
  #fs.on .i-exit { display: block; }
  #fs.on .i-enter { display: none; }

  /* 추천 영상: 화면 전체를 덮는 시트. 탐색하는 동안 Mac의 영상은 그대로 재생됨 */
  #feed { position: fixed; inset: 0; z-index: 10; display: flex; flex-direction: column;
    background: var(--night);
    padding: calc(env(safe-area-inset-top) + 10px) 0 env(safe-area-inset-bottom);
    transform: translateY(100%); visibility: hidden;
    transition: transform .3s cubic-bezier(.2, .8, .2, 1), visibility 0s .3s; }
  #feed.open { transform: none; visibility: visible; transition: transform .3s cubic-bezier(.2, .8, .2, 1); }
  #feed header { display: flex; align-items: center; gap: 10px; padding: 0 16px 10px 22px; }
  #feed h2 { flex: 1; margin: 0; font-size: 24px; font-weight: 800; letter-spacing: -0.03em; color: #fff; }
  .round { width: 44px; height: 44px; border: none; border-radius: 22px; background: #252b5c;
    color: #dfe3ff; display: flex; align-items: center; justify-content: center; cursor: pointer; flex-shrink: 0; }
  .round svg { width: 22px; height: 22px; fill: currentColor; }
  .round:focus-visible, #playing:focus-visible, .vcard:focus-visible, #feedmsg button:focus-visible {
    outline: 3px solid var(--amber-lit); outline-offset: 2px; }
  #homeLink { display: flex; text-decoration: none; }
  #search { position: relative; margin: 0 16px 12px; }
  #search svg.lens { position: absolute; left: 14px; top: 50%; width: 20px; height: 20px; margin-top: -10px;
    fill: #7d84b3; pointer-events: none; }
  #q { width: 100%; height: 48px; padding: 0 48px 0 44px; border: 2px solid transparent; border-radius: 24px;
    background: #1f2552; color: #fff; font: inherit; font-size: 17px; outline: none; -webkit-appearance: none; appearance: none; }
  #q::placeholder { color: #7d84b3; }
  #q::-webkit-search-cancel-button { display: none; }
  #q:focus { border-color: var(--amber); }
  #clearQ { position: absolute; right: 4px; top: 4px; width: 40px; height: 40px; border: none; border-radius: 20px;
    background: transparent; color: var(--mist); display: none; align-items: center; justify-content: center; cursor: pointer; }
  #clearQ.on { display: flex; }
  #clearQ svg { width: 20px; height: 20px; fill: currentColor; }
  #clearQ:focus-visible { outline: 3px solid var(--amber-lit); }
  #playing { display: none; align-items: center; gap: 12px; margin: 0 16px 12px; padding: 10px 14px 10px 10px;
    border: none; border-radius: 16px; background: #1f2552; color: #dfe3ff; text-align: left; cursor: pointer; }
  #playing.on { display: flex; }
  #playing img { width: 72px; aspect-ratio: 16 / 9; object-fit: cover; border-radius: 8px; flex-shrink: 0; background: #252b5c; }
  #playing div { flex: 1; min-width: 0; }
  #playing small { display: block; font-size: 12px; font-weight: 700; color: var(--amber); }
  #playing b { display: block; font-size: 15px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #playing svg { width: 18px; height: 18px; fill: var(--mist); flex-shrink: 0; }
  #list { flex: 1; overflow-y: auto; -webkit-overflow-scrolling: touch; padding: 0 16px 24px; }
  .vcard { display: block; width: 100%; margin: 0 0 22px; padding: 0; border: none; background: none;
    color: #dfe3ff; text-align: left; cursor: pointer; }
  .vcard .pic { position: relative; aspect-ratio: 16 / 9; border-radius: 16px; overflow: hidden; background: #1b2047; }
  .vcard .pic img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .vcard .dur { position: absolute; right: 8px; bottom: 8px; padding: 2px 6px; border-radius: 6px;
    background: rgba(0, 0, 0, .78); color: #fff; font-size: 12px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .vcard .vt { margin: 10px 2px 4px; font-size: 16px; font-weight: 700; line-height: 1.35; color: #fff;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .vcard .vm { margin: 0 2px; font-size: 13px; line-height: 1.4; color: var(--mist); }
  .vcard:active .pic { filter: brightness(1.15); }
  #feedmsg { padding: 36px 22px; text-align: center; font-size: 16px; line-height: 1.5; color: var(--mist); }
  #feedmsg button { margin-top: 14px; padding: 12px 20px; border: none; border-radius: 14px;
    background: #252b5c; color: #dfe3ff; font-weight: 700; cursor: pointer; }
  #sentinel { height: 1px; }

  @media (prefers-reduced-motion: reduce) {
    #msg, .key, #feed, #mute { transition: none; }
  }
</style>
</head>
<body>
<a id="back" href="/">‹ 처음으로</a>
<section id="now" aria-label="지금 보는 영상">
  <div id="thumb">
    <img id="shot" src="" alt="">
    <p id="empty">유튜브 확인 중</p>
    <span id="adbadge">광고</span>
    <div id="paused" aria-hidden="true"><svg viewBox="0 0 24 24"><rect x="5.5" y="4" width="4.5" height="16" rx="1.4"/><rect x="14" y="4" width="4.5" height="16" rx="1.4"/></svg></div>
    <div id="msg" role="status" aria-live="polite"></div>
  </div>
  <input id="seek" type="range" min="0" max="0" step="1" value="0" aria-label="재생 위치">
  <div id="times"><span id="cur">0:00</span><span id="dur">0:00</span></div>
  <p id="show"></p>
  <p id="ep"></p>
  <div id="volrow">
    <button id="mute" data-action="mute" aria-label="음소거">
      <svg class="i-on" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9.5h3.2L11.6 5.6A.9.9 0 0 1 13 6.3v11.4a.9.9 0 0 1-1.4.7L7.2 14.5H4a1 1 0 0 1-1-1v-3a1 1 0 0 1 1-1z"/><path d="M15.6 8.4a1 1 0 0 1 1.4.1 5.4 5.4 0 0 1 0 7 1 1 0 1 1-1.5-1.3 3.4 3.4 0 0 0 0-4.4 1 1 0 0 1 .1-1.4z"/><path d="M18.2 5.6a1 1 0 0 1 1.4 0 9.2 9.2 0 0 1 0 12.8 1 1 0 1 1-1.4-1.4 7.2 7.2 0 0 0 0-10 1 1 0 0 1 0-1.4z"/></svg>
      <svg class="i-off" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9.5h3.2L11.6 5.6A.9.9 0 0 1 13 6.3v11.4a.9.9 0 0 1-1.4.7L7.2 14.5H4a1 1 0 0 1-1-1v-3a1 1 0 0 1 1-1z"/><path d="M16.3 9.3a1 1 0 0 1 1.4 0l1.3 1.3 1.3-1.3a1 1 0 1 1 1.4 1.4L20.4 12l1.3 1.3a1 1 0 0 1-1.4 1.4L19 13.4l-1.3 1.3a1 1 0 0 1-1.4-1.4l1.3-1.3-1.3-1.3a1 1 0 0 1 0-1.4z"/></svg>
    </button>
    <input id="vol" type="range" min="0" max="100" step="1" value="100" aria-label="음량">
    <span id="volnum">100</span>
  </div>
</section>
<div id="pad">
  <button class="key" data-action="back10">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4V1L7 5l5 4V6a7 7 0 1 1-7 7H3a9 9 0 1 0 9-9z"/><text x="12" y="16.2" font-size="6.5" font-weight="800" text-anchor="middle">10</text></svg>
    <span>10초 전</span>
  </button>
  <button class="key" id="toggle" data-action="toggle">
    <svg class="i-pause" viewBox="0 0 24 24" aria-hidden="true"><rect x="5.5" y="4" width="4.5" height="16" rx="1.4"/><rect x="14" y="4" width="4.5" height="16" rx="1.4"/></svg>
    <svg class="i-play" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15a1 1 0 0 0 1.5.86l12.4-7.5a1 1 0 0 0 0-1.72L8.5 3.64A1 1 0 0 0 7 4.5z"/></svg>
    <span id="toggleLabel">일시정지</span>
  </button>
  <button class="key amber" data-action="skip">
    <svg viewBox="0 0 120 80" aria-hidden="true"><path d="M6 8 Q6 2 11.5 5 L52 34.6 Q57 38 52 41.4 L11.5 75 Q6 78 6 72 Z"/><path d="M50 8 Q50 2 55.5 5 L96 34.6 Q101 38 96 41.4 L55.5 75 Q50 78 50 72 Z"/><rect x="102" y="4" width="12" height="72" rx="6"/></svg>
    <span>광고 넘기기</span>
  </button>
  <button class="key" data-action="fwd10">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4V1l5 4-5 4V6a7 7 0 1 0 7 7h2a9 9 0 1 1-9-9z"/><text x="12" y="16.2" font-size="6.5" font-weight="800" text-anchor="middle">10</text></svg>
    <span>10초 후</span>
  </button>
  <button class="key wide" data-action="prev">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4.5" y="5" width="2.6" height="14" rx="1.2"/><path d="M19.5 6.2v11.6a.9.9 0 0 1-1.4.74L9.6 12.74a.9.9 0 0 1 0-1.48l8.5-5.8a.9.9 0 0 1 1.4.74z"/></svg>
    <span>이전 영상</span>
  </button>
  <button class="key wide" id="fs" data-action="fullscreen">
    <svg class="i-enter" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9V5a1 1 0 0 1 1-1h4a1 1 0 1 1 0 2H6v3a1 1 0 1 1-2 0zm11-4a1 1 0 0 1 1-1h3a1 1 0 0 1 1 1v4a1 1 0 1 1-2 0V6h-2a1 1 0 0 1-1-1zM5 14a1 1 0 0 1 1 1v3h3a1 1 0 1 1 0 2H5a1 1 0 0 1-1-1v-4a1 1 0 0 1 1-1zm14 0a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1h-4a1 1 0 1 1 0-2h3v-3a1 1 0 0 1 1-1z"/></svg>
    <svg class="i-exit" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1H5a1 1 0 1 1 0-2h3V5a1 1 0 0 1 1-1zm6 0a1 1 0 0 1 1 1v3h3a1 1 0 1 1 0 2h-4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1zM4 15a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v4a1 1 0 1 1-2 0v-3H5a1 1 0 0 1-1-1zm10 0a1 1 0 0 1 1-1h4a1 1 0 1 1 0 2h-3v3a1 1 0 1 1-2 0z"/></svg>
    <span id="fsLabel">전체화면</span>
  </button>
  <button class="key wide" data-action="next">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="16.9" y="5" width="2.6" height="14" rx="1.2"/><path d="M4.5 6.2v11.6a.9.9 0 0 0 1.4.74l8.5-5.8a.9.9 0 0 0 0-1.48l-8.5-5.8a.9.9 0 0 0-1.4.74z"/></svg>
    <span>다음 영상</span>
  </button>
  <button class="key full" id="openFeed">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="8" height="7" rx="2"/><rect x="13" y="4" width="8" height="7" rx="2"/><rect x="3" y="13" width="8" height="7" rx="2"/><rect x="13" y="13" width="8" height="7" rx="2"/></svg>
    <span>추천 영상 보기</span>
  </button>
</div>

<section id="feed" role="dialog" aria-modal="true" aria-labelledby="feedTitle">
  <header>
    <a id="homeLink" class="round" href="/" aria-label="처음으로"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15.7 5.3a1 1 0 0 1 0 1.4L10.4 12l5.3 5.3a1 1 0 0 1-1.4 1.4l-6-6a1 1 0 0 1 0-1.4l6-6a1 1 0 0 1 1.4 0z"/></svg></a>
    <h2 id="feedTitle">추천</h2>
    <button id="reload" class="round" aria-label="새로 불러오기"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5a7 7 0 1 0 6.7 9h-2.1A5 5 0 1 1 12 7c1.4 0 2.6.6 3.5 1.5L13 11h7V4l-2.5 2.5A8.9 8.9 0 0 0 12 5z"/></svg></button>
  </header>
  <form id="search" role="search" action="#">
    <svg class="lens" viewBox="0 0 24 24" aria-hidden="true"><path d="M10.5 4a6.5 6.5 0 0 1 5.2 10.4l4 4a1 1 0 0 1-1.4 1.4l-4-4A6.5 6.5 0 1 1 10.5 4zm0 2a4.5 4.5 0 1 0 0 9 4.5 4.5 0 0 0 0-9z"/></svg>
    <input id="q" type="search" name="q" placeholder="유튜브 검색" enterkeyhint="search" autocomplete="off" maxlength="100" aria-label="유튜브 검색">
    <button id="clearQ" type="button" aria-label="검색 지우고 추천으로"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6.7 5.3 12 10.6l5.3-5.3a1 1 0 1 1 1.4 1.4L13.4 12l5.3 5.3a1 1 0 0 1-1.4 1.4L12 13.4l-5.3 5.3a1 1 0 0 1-1.4-1.4l5.3-5.3-5.3-5.3a1 1 0 0 1 1.4-1.4z"/></svg></button>
  </form>
  <button id="playing" aria-label="재생 중인 영상의 리모컨으로">
    <img id="playingPic" src="" alt="">
    <div><small>재생 중</small><b id="playingTitle"></b></div>
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8.3 5.3a1 1 0 0 1 1.4 0l6 6a1 1 0 0 1 0 1.4l-6 6a1 1 0 0 1-1.4-1.4l5.3-5.3-5.3-5.3a1 1 0 0 1 0-1.4z"/></svg>
  </button>
  <div id="list"></div>
</section>

<script>
  var msg = document.getElementById("msg");
  var timer = null, busy = false;
  var DONE = {
    play: "재생", pause: "일시정지", back10: "10초 뒤로", fwd10: "10초 앞으로", ad_skip: "광고 넘김",
    next: "다음 영상", prev: "이전 영상", fs_on: "전체화면", fs_off: "전체화면 해제",
    muted: "음소거", unmuted: "음소거 해제", goto: "재생 시작"
  };
  var REASON = {
    no_video: "재생 중인 영상 없음", no_youtube_tab: "유튜브 영상 탭 없음", no_ad_button: "넘길 광고 없음",
    yt_opened: "Mac에서 유튜브를 여는 중", yt_not_ready: "유튜브를 불러오는 중", yt_timeout: "유튜브 응답이 늦음",
    yt_no_chrome: "Mac에서 Chrome이 꺼져 있음", yt_bad_query: "검색어를 읽지 못함"
  };
  var OFFLINE = "Mac의 server.py가 꺼져 있거나 Wi-Fi가 다릅니다";

  function post(path, data) {
    var opt = { method: "POST" };
    if (data) { opt.headers = { "Content-Type": "application/json" }; opt.body = JSON.stringify(data); }
    return fetch("/yt/" + path, opt).then(function (r) { return r.json(); });
  }
  function show(text, kind, ms) {
    msg.textContent = text;
    msg.className = "on " + kind;
    clearTimeout(timer);
    timer = setTimeout(function () { msg.className = kind; }, ms);
  }
  function fail(d) {
    if (REASON[d.reason]) show(REASON[d.reason], "", 2000);
    else show(d.reason, "err", 5000);
  }
  function thumbOf(id, size) { return "https://i.ytimg.com/vi/" + id + "/" + size + ".jpg"; }
  function clock(sec) {
    var s = Math.max(0, Math.floor(sec)), h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
    s = s % 60;
    return (h ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (s < 10 ? "0" : "") + s;
  }

  // ---- 리모컨 ----
  var now = document.getElementById("now"), shot = document.getElementById("shot");
  var emptyEl = document.getElementById("empty");
  var showEl = document.getElementById("show"), epEl = document.getElementById("ep");
  var curEl = document.getElementById("cur"), durEl = document.getElementById("dur");
  var seek = document.getElementById("seek");
  var toggle = document.getElementById("toggle"), toggleLabel = document.getElementById("toggleLabel");
  var fsKey = document.getElementById("fs"), fsLabel = document.getElementById("fsLabel");
  var muteKey = document.getElementById("mute"), volrow = document.getElementById("volrow");
  var vol = document.getElementById("vol"), volnum = document.getElementById("volnum");
  var state = { id: "", time: 0, duration: 0, paused: true, at: 0, title: "" };
  var dragging = false, volDragging = false, nowBusy = false, nowTimer = null;

  function setPaused(paused) {
    state.paused = paused;
    now.classList.toggle("is-paused", paused);
    toggle.classList.toggle("paused", paused);
    toggleLabel.textContent = paused ? "재생" : "일시정지";
  }
  function setFullscreen(on) {
    fsKey.classList.toggle("on", on);
    fsLabel.textContent = on ? "해제" : "전체화면";
    fsKey.setAttribute("aria-label", on ? "전체화면 해제" : "전체화면");
  }
  function setMuted(m) {
    muteKey.classList.toggle("muted", m); volrow.classList.toggle("muted", m);
    muteKey.setAttribute("aria-label", m ? "음소거 해제" : "음소거");
  }
  function drawVol(v) {
    if (!volDragging) vol.value = v;
    vol.style.setProperty("--pct", v + "%");
    volnum.textContent = v;
  }
  function drawBar(t) {
    var d = state.duration;
    seek.max = d; if (!dragging) seek.value = t;
    seek.style.setProperty("--pct", d ? Math.min(100, t / d * 100) + "%" : "0%");
    curEl.textContent = clock(t); durEl.textContent = clock(d);
  }
  function setVideo(id, title, channel) {
    if (id && id !== state.id) { shot.src = thumbOf(id, "hqdefault"); now.classList.add("has-shot"); }
    state.id = id; state.title = title || "";
    shot.alt = title || "";
    showEl.textContent = title || "";
    epEl.textContent = channel || "";
    updatePlaying();
  }
  setInterval(function () {
    if (dragging || state.paused || !state.duration) return;
    drawBar(Math.min(state.duration, state.time + (Date.now() - state.at) / 1000));
  }, 1000);

  function refreshNow() {
    if (nowBusy || document.hidden || dragging) return;
    nowBusy = true;
    post("state")
      .then(function (d) {
        if (dragging) return;
        if (!d.ok) {
          shot.src = ""; now.classList.remove("has-shot", "is-ad");
          emptyEl.textContent = REASON[d.reason] || "유튜브를 읽지 못함";
          state.id = ""; showEl.textContent = ""; epEl.textContent = "";
          state.duration = 0; drawBar(0); setPaused(true); updatePlaying();
          return;
        }
        setVideo(d.id, d.title, d.channel);
        now.classList.toggle("is-ad", d.ad);
        state.time = d.time; state.duration = d.duration; state.at = Date.now();
        setPaused(d.paused);
        drawBar(d.time);
        setFullscreen(d.fullscreen);
        setMuted(d.muted);
        if (!volDragging) drawVol(d.volume);
      })
      .catch(function () {})
      .finally(function () { nowBusy = false; });
  }
  function soon(ms) { clearTimeout(nowTimer); nowTimer = setTimeout(refreshNow, ms || 900); }
  setInterval(refreshNow, 5000);
  document.addEventListener("visibilitychange", refreshNow);

  seek.addEventListener("input", function () {
    dragging = true; seek.classList.add("dragging");
    drawBar(Number(seek.value));
  });
  seek.addEventListener("change", function () {
    var sec = Number(seek.value);
    if (navigator.vibrate) navigator.vibrate(20);
    post("seek", { sec: sec })
      .then(function (d) {
        if (d.ok) { state.time = sec; state.at = Date.now(); show(clock(sec) + "로 이동", "ok", 2000); }
        else fail(d);
      })
      .catch(function () { show(OFFLINE, "err", 5000); })
      .finally(function () { dragging = false; seek.classList.remove("dragging"); soon(1200); });
  });

  vol.addEventListener("input", function () { volDragging = true; drawVol(Number(vol.value)); });
  vol.addEventListener("change", function () {
    var v = Number(vol.value);
    post("volume", { vol: v })
      .then(function (d) {
        if (d.ok) { show("음량 " + v, "ok", 1500); if (v > 0) setMuted(false); }
        else fail(d);
      })
      .catch(function () { show(OFFLINE, "err", 5000); })
      .finally(function () { volDragging = false; soon(1200); });
  });

  function send(el) {
    if (busy) return;
    busy = true;
    if (navigator.vibrate) navigator.vibrate(30);
    post(el.dataset.action)
      .then(function (d) {
        if (!d.ok) { fail(d); return; }
        show(DONE[d.clicked] || d.clicked, "ok", 2000);
        if (d.clicked === "play" || d.clicked === "pause") {
          state.time = Number(seek.value); state.at = Date.now();
          setPaused(d.clicked === "pause");
        }
        if (d.clicked === "fs_on" || d.clicked === "fs_off") setFullscreen(d.clicked === "fs_on");
        if (d.clicked === "muted" || d.clicked === "unmuted") setMuted(d.clicked === "muted");
        soon(d.clicked === "next" || d.clicked === "prev" ? 2500 : 900);
      })
      .catch(function () { show(OFFLINE, "err", 5000); })
      .finally(function () { busy = false; });
  }
  function pressable(el, onClick) {
    el.addEventListener("pointerdown", function () { el.classList.add("down"); });
    ["pointerup", "pointercancel", "pointerleave"].forEach(function (e) {
      el.addEventListener(e, function () { el.classList.remove("down"); });
    });
    el.addEventListener("click", onClick);
  }
  document.querySelectorAll("[data-action]").forEach(function (el) {
    pressable(el, function () { send(el); });
  });

  // ---- 추천 영상 ----
  var feed = document.getElementById("feed"), list = document.getElementById("list");
  var playing = document.getElementById("playing");
  var feedBusy = false, hasMore = false, loaded = false, retries = 0;
  var feedMode = "home", feedQuery = "", feedSeq = 0;
  var qInput = document.getElementById("q"), clearQ = document.getElementById("clearQ");
  var feedTitle = document.getElementById("feedTitle");
  var sentinel = document.createElement("div"); sentinel.id = "sentinel";

  function el(tag, cls, text) {
    var x = document.createElement(tag);
    if (cls) x.className = cls;
    if (text != null) x.textContent = text;
    return x;
  }
  function updatePlaying() {
    var on = !!state.id;
    playing.classList.toggle("on", on);
    if (on) {
      document.getElementById("playingPic").src = thumbOf(state.id, "mqdefault");
      document.getElementById("playingTitle").textContent = state.title || "재생 중인 영상";
    }
  }
  function openFeed() {
    feed.classList.add("open");
    if (!loaded) loadFeed(false);
  }
  function closeFeed() { feed.classList.remove("open"); refreshNow(); }

  function feedMessage(text, withRetry) {
    var box = document.getElementById("feedmsg") || el("div");
    box.id = "feedmsg"; box.textContent = text;
    if (withRetry) {
      var b = el("button", "", "다시 불러오기");
      b.addEventListener("click", function () { loadFeed(false); });
      box.appendChild(el("br")); box.appendChild(b);
    }
    list.appendChild(box);
  }
  function clearFeedMessage() { var m = document.getElementById("feedmsg"); if (m) m.remove(); }

  function card(v) {
    var b = el("button", "vcard");
    var pic = el("div", "pic"), img = el("img");
    img.src = thumbOf(v.id, "mqdefault"); img.alt = ""; img.loading = "lazy";
    pic.appendChild(img);
    if (v.dur) pic.appendChild(el("span", "dur", v.dur));
    b.appendChild(pic);
    b.appendChild(el("p", "vt", v.title));
    b.appendChild(el("p", "vm", [v.channel, v.meta].filter(Boolean).join(" · ")));
    b.addEventListener("click", function () { play(v); });
    return b;
  }

  // 추천/검색 결과 불러오기. 새로 부를 때는 이전 요청 결과가 늦게 와도 무시
  function loadFeed(more) {
    if (more && feedBusy) return;
    var seq = ++feedSeq;
    feedBusy = true;
    var searching = feedMode === "search";
    feedTitle.textContent = searching ? "검색 결과" : "추천";
    if (!more) {
      list.innerHTML = ""; hasMore = false; list.scrollTop = 0;
      feedMessage(searching ? "검색하는 중" : "새 추천 영상을 불러오는 중");
    }
    post(more ? "more" : (searching ? "search" : "feed"), searching && !more ? { q: feedQuery } : undefined)
      .then(function (d) {
        if (seq !== feedSeq) return "stale";
        clearFeedMessage();
        if (!d.ok) {
          // 유튜브 탭을 막 열었거나 아직 로딩 중이면 잠시 뒤 다시
          if ((d.reason === "yt_opened" || d.reason === "yt_not_ready") && retries < 8) {
            retries++;
            feedMessage(REASON[d.reason]);
            setTimeout(function () { if (seq === feedSeq) { feedBusy = false; loadFeed(more); } }, d.reason === "yt_opened" ? 3500 : 1500);
            return "wait";
          }
          feedMessage(REASON[d.reason] || d.reason, true);
          return;
        }
        retries = 0; loaded = true;
        if (!more && !d.videos.length) { feedMessage(searching ? "검색 결과가 없습니다" : "추천 영상이 없습니다", !searching); return; }
        d.videos.forEach(function (v) { list.appendChild(card(v)); });
        hasMore = d.more;
        list.appendChild(sentinel);
      })
      .catch(function () { if (seq === feedSeq) { clearFeedMessage(); feedMessage(OFFLINE, true); } })
      .then(function (r) { if (r !== "wait" && seq === feedSeq) feedBusy = false; });
  }
  // 목록 끝에 닿으면 더 불러오기
  new IntersectionObserver(function (entries) {
    if (entries[0].isIntersecting && hasMore && !feedBusy) loadFeed(true);
  }, { root: list, rootMargin: "600px" }).observe(sentinel);

  function play(v) {
    if (navigator.vibrate) navigator.vibrate(30);
    post("play", { id: v.id })
      .then(function (d) {
        if (!d.ok) { fail(d); return; }
        setVideo(v.id, v.title, v.channel);
        state.time = 0; state.duration = 0; drawBar(0); setPaused(false);
        closeFeed();
        show("재생 시작", "ok", 2000);
        soon(3000);
      })
      .catch(function () { show(OFFLINE, "err", 5000); });
  }

  pressable(document.getElementById("openFeed"), function () {
    if (navigator.vibrate) navigator.vibrate(30);
    openFeed();
  });
  playing.addEventListener("click", closeFeed);
  // 새로고침 = 검색을 끝내고, 이전에 보여준 것과 다른 새 추천으로
  function showHome() {
    feedMode = "home"; feedQuery = ""; qInput.value = ""; clearQ.classList.remove("on");
    retries = 0; loadFeed(false);
  }
  document.getElementById("reload").addEventListener("click", showHome);
  clearQ.addEventListener("click", showHome);
  qInput.addEventListener("input", function () { clearQ.classList.toggle("on", qInput.value.length > 0); });
  document.getElementById("search").addEventListener("submit", function (e) {
    e.preventDefault();
    var q = qInput.value.trim();
    if (!q) return;
    qInput.blur();
    feedMode = "search"; feedQuery = q; retries = 0;
    loadFeed(false);
  });

  // 처음 들어오면 추천부터
  refreshNow();
  openFeed();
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

    def log_message(self, fmt, *args):
        # 썸네일은 2초마다 불러서 로그가 넘치므로 숨김
        line = args[0] if args else ""
        if "/frame" not in line and "/yt/state" not in line:
            super().log_message(fmt, *args)

    def do_GET(self):
        pages = {"/": HOME_PAGE, "/netflix": NETFLIX_PAGE, "/youtube": YOUTUBE_PAGE}
        if self.path in pages:
            self._send(200, "text/html; charset=utf-8", pages[self.path])
        else:
            self._send(404, "text/plain; charset=utf-8", "not found")

    def _body_value(self, key):
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 1024)
            return json.loads(self.rfile.read(length) or b"{}").get(key)
        except (ValueError, AttributeError):
            return None

    def do_POST(self):
        name = self.path.lstrip("/")
        if name.startswith("yt/"):
            result = self._youtube(name[3:])
        elif name in ACTIONS:
            result = run_action(name)
        elif name == "episodes":
            result = get_episodes()
        elif name == "frame":
            result = get_frame()
        elif name == "fullscreen":
            result = toggle_fullscreen()
        elif name in ("goto", "seek", "volume"):
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 1024)
                body = json.loads(self.rfile.read(length) or b"{}")
                value = body.get({"goto": "id", "seek": "ms", "volume": "vol"}[name])
            except (ValueError, AttributeError):
                value = None
            handler = {"goto": goto_episode, "seek": seek_to, "volume": set_volume}[name]
            result = handler(value)
        else:
            result = None
        if result is not None:
            self._send(200, "application/json; charset=utf-8",
                       json.dumps(result, ensure_ascii=False))
        else:
            self._send(404, "text/plain; charset=utf-8", "not found")

    def _youtube(self, name):
        if name in YT_ACTIONS_JS:
            return yt_action(name)
        if name == "state":
            return yt_state()
        if name == "feed":
            return yt_feed("home")
        if name == "more":
            return yt_feed("more")
        if name == "search":
            return yt_feed("search", self._body_value("q"))
        if name == "fullscreen":
            return yt_fullscreen()
        if name == "play":
            return yt_play(self._body_value("id"))
        if name == "seek":
            return yt_seek(self._body_value("sec"))
        if name == "volume":
            return yt_volume(self._body_value("vol"))
        return None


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
