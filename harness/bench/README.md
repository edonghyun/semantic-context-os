# 다중 사용자 검색 기준선

각 사용자가 같은 검색어로 자기 전용 문서와 공유 문서를 찾을 수 있는지, 그 검색의 HTTP 왕복 시간이 같은 빌드를 다시 실행했을 때 얼마나 달라지는지 측정한다. A·B는 비교할 두 실행의 이름이다. 각 실행에는 합성 사용자 두 명이 모두 참여한다.

## 실행과 재생

저장소 루트에서 실행한다. 매번 새 출력 디렉터리를 지정한다. 표본을 수집하려면 JDK 21과 PostgreSQL 17의 서버·클라이언트 명령, 해당 PostgreSQL에 설치한 pgvector가 필요하다.

```sh
harness/bench/bench run --out harness/build/search-baseline --pairs 6
harness/bench/bench compare harness/build/search-baseline/A.json harness/build/search-baseline/B.json > harness/build/search-baseline/comparison.json
```

각 쌍의 양쪽에서 새 PostgreSQL 클러스터와 데몬을 띄우고 같은 고정 벡터를 반환하는 로컬 임베딩 서버를 사용한다. 두 사용자가 동시에 요청한다. 기본값은 사용자당 워밍업 5회와 측정 50회다. 측정 구간은 클라이언트의 인증 요청 전송 직전부터 응답 본문 수신 완료까지다.

두 JSON 파일을 함께 보관하면 Python 3만으로 다시 비교할 수 있다. 저장된 응답의 문서 ID를 정답과 대조하므로 양쪽에서 같은 문서가 빠져도 정확성 실패로 나온다. 원문, 본문, 인증 토큰은 재생에 필요하지 않다. CI의 재생 검사를 로컬에서 실행하려면 다음 명령을 쓴다.

```sh
python3 -m unittest discover -s harness/bench/tests -v
```

## 결과 읽기

먼저 정확성과 예정·시도·성공 건수를 본다. 모든 필수 문서를 찾고 허용 문서만 반환했는지와, 성공한 검색의 Recall@k를 따로 읽는다. 실행별 p95는 성공한 요청을 정렬해 95번째 백분위에 처음 도달하는 표본의 지연이다. 실패와 시간 초과도 시도 수에 포함된다.

같은 빌드 A/A의 쌍별 차이는 이 장비와 시나리오에서 관측한 편차다. 초기 6쌍은 실행 순서 AB와 BA를 세 쌍씩 배치한다. 첫 파일럿의 수치로 릴리스 차단 기준이나 장비 예산을 정하지 않는다.

같은 데이터에서 후보 JAR을 시험하려면 수집 시 `--candidate-jar PATH`를 지정한다. 같은 빌드에서 규모만 바꾸려면 `--hidden 0 --candidate-hidden 100`처럼 숨겨진 문서 수를 지정하고 `bench compare`에 `--axis scale`을 준다. 테스트에 포함한 정책 파일의 임계값은 지연 판정 동작을 검증하는 합성 값이다.

## 2026-12-09 로컬 파일럿

같은 JAR로 AB·BA 각 3쌍을 실행했다. 각 실행의 측정 요청 100건이 모두 성공했다. 전체 1,200건에서 필수 문서 누락·권한 위반·시간 초과는 0건이고 Recall@5는 1.0이었다. 쌍별 p95 차이(B−A)의 중앙값은 −0.434ms, 범위는 −0.561~+0.740ms였다. 공유 개발 장비에서 측정했으며 성능 판정은 보류했다. [표본 A](baselines/2026-12-09/A.json) · [표본 B](baselines/2026-12-09/B.json) · [쌍별 p95와 비교 결과](baselines/2026-12-09/comparison.json)
