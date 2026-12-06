#!/usr/bin/env python3
"""넷플릭스 리모컨: iPhone에서 버튼 하나로 Mac Chrome 넷플릭스의 인트로/엔딩 넘기기.

실행: python3 server.py  (표준 라이브러리만 사용)
"""
import json
import socket
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = 8000

# ---------------------------------------------------------------------------
# 넷플릭스 탭 안에서 실행할 JavaScript (고정 문자열)
# 넷플릭스가 버튼 선택자를 바꾸면 여기 SELECTORS / KEYWORDS 부분을 고치면 됨.
# 반환값: "intro" | "recap" | "next" | "skip" | "no_button"
# ---------------------------------------------------------------------------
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


def explain_error(stderr):
    """osascript 오류 메시지를 알기 쉬운 문장으로 바꾼다."""
    if "-1743" in stderr or "Not authorized" in stderr or "권한" in stderr:
        return ("권한 없음: 시스템 설정 → 개인정보 보호 및 보안 → 자동화에서 "
                "터미널의 'Google Chrome' 제어를 켜세요")
    if "JavaScript" in stderr:
        return ("Chrome 설정 꺼짐: Chrome 메뉴 보기 → 개발자 → "
                "'Apple 이벤트의 JavaScript 허용'을 켜세요")
    return "AppleScript 오류: " + (stderr.strip() or "알 수 없음")


def do_skip():
    try:
        p = subprocess.run(
            ["osascript", "-e", APPLESCRIPT, SKIP_JS],
            capture_output=True, text=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "응답 시간 초과 (Chrome이 응답하지 않음)"}
    except Exception as e:  # osascript 자체 실행 실패 등
        return {"ok": False, "reason": "실행 실패: %s" % e}

    if p.returncode != 0:
        return {"ok": False, "reason": explain_error(p.stderr)}

    result = p.stdout.strip()
    if result in ("intro", "recap", "next", "skip"):
        return {"ok": True, "clicked": result}
    if result in ("no_button", "no_netflix_tab"):
        return {"ok": False, "reason": result}
    return {"ok": False, "reason": "알 수 없는 결과: " + result}


PAGE = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="넷플 리모컨">
<meta name="theme-color" content="#000000">
<title>넷플 리모컨</title>
<style>
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; height: 100%; background: #000; color: #fff;
    font-family: -apple-system, BlinkMacSystemFont, sans-serif;
    touch-action: manipulation; -webkit-user-select: none; user-select: none;
    -webkit-touch-callout: none; overflow: hidden; }
  body { display: flex; flex-direction: column; padding:
    calc(env(safe-area-inset-top) + 20px) 20px calc(env(safe-area-inset-bottom) + 20px); }
  #skip { flex: 1; width: 100%; border: none; border-radius: 32px;
    background: #e50914; color: #fff; font-size: 52px; font-weight: 800;
    touch-action: manipulation; transition: transform .08s, background .08s; }
  #skip:active { transform: scale(.97); background: #b20710; }
  #skip:disabled { opacity: .6; }
  #msg { height: 72px; display: flex; align-items: center; justify-content: center;
    text-align: center; font-size: 20px; color: #bbb; padding-top: 12px; }
</style>
</head>
<body>
<button id="skip">건너뛰기</button>
<div id="msg"></div>
<script>
  var btn = document.getElementById("skip");
  var msg = document.getElementById("msg");
  var timer = null;
  var CLICKED = { intro: "인트로 넘김", recap: "이전 줄거리 넘김", next: "다음 화로 이동", skip: "건너뜀" };
  var REASON = { no_button: "넘길 버튼 없음", no_netflix_tab: "넷플릭스 탭 없음" };

  function show(text, ms) {
    msg.textContent = text;
    clearTimeout(timer);
    timer = setTimeout(function () { msg.textContent = ""; }, ms);
  }

  btn.addEventListener("click", function () {
    if (navigator.vibrate) navigator.vibrate(30);
    btn.disabled = true;
    fetch("/skip", { method: "POST" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.ok) show(CLICKED[d.clicked] || d.clicked, 2000);
        else if (REASON[d.reason]) show(REASON[d.reason], 2000);
        else show(d.reason, 5000);   // 설정/권한 오류는 읽을 시간을 조금 더
      })
      .catch(function () { show("서버 연결 실패", 2000); })
      .finally(function () { btn.disabled = false; });
  });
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
        if self.path == "/":
            self._send(200, "text/html; charset=utf-8", PAGE)
        else:
            self._send(404, "text/plain; charset=utf-8", "not found")

    def do_POST(self):
        if self.path == "/skip":
            result = do_skip()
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
    server = HTTPServer(("0.0.0.0", PORT), Handler)
    print("넷플릭스 리모컨 실행 중")
    print("  iPhone에서 접속: http://%s:%d" % (local_ip(), PORT))
    print("  종료: Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n종료")
