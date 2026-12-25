# 03-scaling: 증설 신호와 병목

[블로그 3편](https://blog.atomai.click/eks-scaling-signals/)의 코드와 결과입니다. 질문과 합격 기준, 측정 중에 바꾼 것은 [CRITERIA.md](CRITERIA.md)에 있습니다.

1편의 클러스터(저장소 루트의 `scripts/`) 위에 시험용 앱, Aurora PostgreSQL, metrics-server를 더하고 1편의 OpenSearch를 그대로 씁니다.

| 파일 | 하는 일 |
|---|---|
| `app/` | CPU를 쓰는 서버, DB를 쓰는 서버, 일정한 평균으로 보내는 클라이언트, OpenSearch 상태를 읽는 `probe`. 바이너리 하나 |
| `terraform/` | Aurora writer와 reader(`db.r7g.large`), 보안 그룹, 파라미터 그룹(`max_connections` 100), metrics-server |
| `deploy.sh`, `manifests/` | 배포와 제거. `down`은 Aurora가 정말 없어졌는지까지 확인 |
| `measure_cpu.py` | A. throttling과 증설 신호 |
| `measure_db.py` | B. DB connection |
| `measure_reader.py` | C. Aurora reader의 증설과 축소 |
| `measure_search.py`, `reduce.py` | D. OpenSearch search 노드의 증설과 축소. 원본은 `$WORK/scaling`에 두고 `reduce.py`가 `results/`로 줄임 |
| `test_scaling.py`, `app/main_test.go` | 집계와 앱의 테스트 |
| `results/` | 회차별 결과. 주소와 이름은 넣지 않음 |

## 실행

```bash
# 저장소 루트에서. lab.env 등 준비는 루트 README를 따릅니다
scripts/01-infra.sh && scripts/02-tunnel.sh start && scripts/03-platform.sh
cd 03-scaling
./deploy.sh image && ./deploy.sh aurora && ./deploy.sh servers
./deploy.sh users            # 07-search.sh up보다 먼저. 읽기만 하는 probe 계정이 들어간다
../scripts/07-search.sh up && python3 ../bench/search.py prepare && ./deploy.sh search

source ../scripts/lib.sh; lab_env; set +e
mv results results.published; mkdir results   # 결과가 있는 회차는 건너뛰므로 옮겨 둔다

# A
python3 measure_cpu.py calibrate && python3 measure_cpu.py throttle
INFLIGHT_TARGET=0.98 envsubst '${INFLIGHT_TARGET}' <manifests/scalers.yaml | kubectl apply -f -   # throttle-70의 limit이 보인 처리 중 요청의 중앙값
python3 measure_cpu.py signal
# B
DB_INFLIGHT=5 envsubst '${DB_INFLIGHT}' <manifests/dbscaler.yaml | kubectl apply -f -
python3 measure_db.py
# C
python3 measure_reader.py calibrate && python3 measure_reader.py run
# D
for Z in a b c; do Z=$Z SEARCH_CPU=0.56 envsubst '${Z} ${SEARCH_CPU}' <manifests/searchscaler.yaml | kubectl apply -f -; done
python3 measure_search.py prepare && python3 measure_search.py capacity
python3 measure_search.py overhead 400 && python3 measure_search.py load 400 900
python3 reduce.py && python3 measure_search.py sizes

./deploy.sh down             # 반드시 클러스터보다 먼저
cd .. && scripts/99-down.sh
```

- Aurora는 `lab.env`의 서브넷에 만들고 공개 접근을 끕니다. 5432 포트는 이 클러스터의 노드 보안 그룹에서만 들어옵니다.
- DB 비밀번호는 클러스터의 Secret에서 만들어 Terraform의 write-only 인자로 넘깁니다. state와 출력에 남지 않습니다.
- 다른 워크로드가 함께 쓰는 OpenSearch에서는 실행하지 마세요. `noars` 조건은 클러스터 전체의 설정을 바꿉니다.

## 결과를 읽을 때

- `signal-young-1`은 판정에 쓰지 않은 관찰 1회다. Pod가 뜬 지 5분이 안 됐을 때 부하를 올려 CPU 신호가 멈췄다.
- `db-ready-void-*`는 무효다. readiness probe가 아직 여는 중인 연결까지 셌다. `db-over-*`와 `db-budget-*`의 `connections`에도 여는 중인 연결이 들어 있어 DB의 실제 연결 수가 아니다. 다시 잰 `db-ready-*`는 `connections`(쓸 수 있는 연결)와 `opening`(여는 중)을 나눠 적었다.
- `db-over-4`는 관찰 1회다. 쓸 수 있는 연결과 여는 중인 연결을 나눠 세려고 더 돌렸고 판정에는 쓰지 않았다. `db-cloudwatch`는 회차별 CloudWatch 값이다. `DatabaseConnections`는 DB 세션이 아니라 TCP 연결을 세므로 한도 100보다 크게 나온다.
- `reader-calibration`의 마지막 단계(초당 2,200건)에서 실패한 요청은 모두 연결을 새로 맺는 `renewed`의 것이다(`failed_by`). 이 구분은 측정 로그에서 옮겼다.
- `search-sizes`의 크기는 계획(0.16, 2, 10GB)보다 크다. 그 전의 시험에서 색인한 문서가 쌓였다. 이유는 CRITERIA의 변경 기록에 있다.
- 지연은 히스토그램 칸의 위쪽 경계다. 실제보다 크게 나올 수 있고 작게 나오지는 않는다.
