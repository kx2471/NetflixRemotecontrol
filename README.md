# 넷플릭스 리모컨

Mac Chrome에서 넷플릭스를 볼 때, iPhone의 버튼 하나로 인트로·이전 줄거리·엔딩(다음 화)을 넘깁니다.

> 같은 Wi-Fi 안에서만 쓰는 용도이며 **인증이 없습니다** (같은 네트워크의 누구나 버튼을 누를 수 있음).

## 실행

```
python3 server.py
```

터미널에 나오는 주소(예: `http://192.168.0.12:8000`)를 iPhone Safari로 엽니다.

## 사전 설정 (한 번만)

1. Chrome 메뉴 **보기 → 개발자 → "Apple Events의 자바스크립트 허용"** (영문 Chrome: View → Developer → Allow JavaScript from Apple Events) 켜기
2. 처음 버튼을 누를 때 macOS가 **"터미널이 Google Chrome을 제어하려고 합니다"** 라고 물으면 **허용**
   - 놓쳤다면: 시스템 설정 → 개인정보 보호 및 보안 → **자동화** → 터미널 아래 Google Chrome 켜기
3. iPhone Safari에서 주소 접속 → **공유 → 홈 화면에 추가** (앱처럼 전체 화면으로 열림)

## 문제 해결

- **"넘길 버튼 없음"인데 화면에 버튼이 보일 때**: 넷플릭스가 버튼 선택자를 바꾼 경우입니다.
  `server.py` 위쪽 `SKIP_JS` 안의 `SELECTORS`(data-uia 값)와 `NEXT_WORDS` / `SKIP_WORDS`(버튼 글자)를 고치세요.
  새 값은 Chrome에서 버튼 우클릭 → 검사로 `data-uia` 속성을 확인하면 됩니다.
- **"넷플릭스 탭 없음"**: Chrome 탭 주소가 `netflix.com/watch/...` 인지 확인.
- **"Chrome 설정 꺼짐" / "권한 없음"**: 위 사전 설정 1, 2번 확인.
- **iPhone에서 접속이 안 될 때**: 같은 Wi-Fi인지, macOS 방화벽이 Python 수신을 막지 않는지 확인.
