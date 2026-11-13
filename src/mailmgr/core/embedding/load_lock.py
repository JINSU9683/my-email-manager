"""무거운 ML 라이브러리 import와 모델·토크나이저 적재를 프로세스 전체에서 한 번에 하나씩만 하게 한다.

`transformers`·`sentence_transformers`는 지연 import 모듈이라, 한 스레드가 모델을 만드는 중에 다른
스레드가 처음 `from transformers import AutoTokenizer`를 하면 `ImportError`가 난다(서버 시작 때 검색
준비 스레드와 적재 스레드의 경합). 이 잠금은 다른 잠금을 쥔 채 새로 잡는 쪽만 있고, 쥔 채로 다른
잠금을 잡지 않는 말단 잠금이다.
"""

from __future__ import annotations

from threading import RLock

ml_load_lock = RLock()
