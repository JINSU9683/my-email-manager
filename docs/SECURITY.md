---
type: Security Policy
title: 프로젝트 보안 정책
description: 주요 보안 원칙과 위협 모델
status: draft
---

# SECURITY.md

Last Updated: 2026-11-08

프로젝트의 보안 정책과 위협 모델을 기록한다.

## 위협 모델

| 위협 | 완화 |
|---|---|
| TODO | TODO |

## 시크릿·민감 데이터 처리
<!-- 시크릿 저장·주입·로깅 정책 -->

- 시크릿은 `.env` 등 Git 추적 제외 파일로 관리하며, 예시는 `.env.example`에만 둔다. (`.gitignore` 반영됨)
