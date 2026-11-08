---
type: Design
title: "ADR-0007: 로컬 웹앱과 자체 UI, 기성 RAG 앱은 개조하지 않음"
description: 127.0.0.1 웹앱(FastAPI + React)으로 만들고 Open WebUI 등 기성 앱이나 Outlook 추가 기능을 쓰지 않는 결정
status: accepted
date: 2026-11-08
---

# ADR-0007: 로컬 웹앱과 자체 UI, 기성 RAG 앱은 개조하지 않음

앱은 `127.0.0.1`에서만 열리는 Python 서버(FastAPI)와 브라우저 화면(React + TypeScript)으로 만든다. 필요하면 데스크톱 창(pywebview)으로 감싼다. 메일 전용 기능, 즉 기간·인물 필터, Outlook과 같은 메일 뷰어, 스레드 관계도, 토픽 다이제스트 탭, 판단함, 단계별 모델·프롬프트 설정을 모두 갖춘 기성 앱이 없어서 UI를 직접 만든다.

## Considered Options

- **기성 RAG 앱 개조**(Open WebUI, kotaemon, RAGFlow, AnythingLLM, Onyx, Dify): 메일 전용 필터·뷰어·스레드 화면이 없고, 상당수가 Docker를 요구한다. kotaemon의 인용 뷰어 구조만 참고한다.
- **Outlook 웹 추가 기능(Office.js)**: Outlook 안에서 바로 쓸 수 있지만 HTTPS, 사내 배포 정책이 필요하고 PST에 접근할 수 없다. 핵심 기능이 안정된 뒤 보조 화면으로 다시 검토한다.
- **Streamlit·Gradio**: 시제품은 빠르지만 메일 뷰어와 복잡한 탭 구성에 한계가 있다.
